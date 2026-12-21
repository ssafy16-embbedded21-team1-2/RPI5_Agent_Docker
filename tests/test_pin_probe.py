"""핀 측정 프로그램의 동작과 정리 경로. 하드웨어 명령은 전부 가짜로 대체한다."""

import errno
import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

fcntl = pytest.importorskip("fcntl")

from rpi5_agent.pi import jig_v6 as jig  # noqa: E402
from rpi5_agent.pi import pin_probe as probe  # noqa: E402

MODEL = json.loads((Path(jig.__file__).parents[1] / "pin_data/jig_model.json").read_bytes())


def test_proven_script_and_route_order():
    assert hashlib.sha256(Path(jig.__file__).read_bytes()).hexdigest() == MODEL["script_sha256"]
    assert [list(route) for route in jig.routes(7)] == MODEL["routes"]


@pytest.fixture
def events(monkeypatch, tmp_path):
    events = []
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(probe, "emit", lambda kind, **data: events.append({"type": kind, **data}))
    monkeypatch.setattr(probe, "_file", lambda _: "")
    monkeypatch.setattr(probe, "I2C_DEVICE", tmp_path / "i2c-1")
    monkeypatch.setattr(probe, "_command", Pinctrl(False, jig_mode=True))
    return events


class Board:
    """레지스터 쓰기 순서와 GPIO 출력 개수를 기록하는 가상 보드."""

    def __init__(self):
        self.regs = bytearray(22)
        self.regs[20:] = b"\x12\x34"
        self.writes = []
        self.pulls = {}
        self.mode = self.pulls
        self.tx = None
        self.driven = set()
        self.clock = 0
        self.en_reads = 0
        self.closed = False
        self.no_mcp = False
        self.slow = self.stuck = None
        self.before_drive = None
        self.all_fail = self.one_error = False
        self.selections = []
        self.flips = []
        self.pull_reads = 0

    def start(self, mcp):
        assert mcp

    def reg(self, reg, value=None):
        if value is not None:
            self.writes.append((reg, value))
        if self.no_mcp:
            raise OSError(errno.EREMOTEIO, "test")
        if value is not None:
            self.regs[reg] = value
            self.written = self.clock
        elif reg in (0x12, 0x13):
            # 빠진 EN 선은 놓고 10 ms가 지나면 1로도 읽힌다(실측). 놓자마자 읽어야 한다.
            assert self.clock == self.written
            port, bit = divmod(self.en_reads % 16, 8)
            assert self.writes[-2:] == [(port, 255 ^ (1 << bit)), (port, 255)]
            assert self.regs[:2] == b"\xff\xff" and self.regs[20:] == b"\0\0"
            self.en_reads += 1
            # PA1은 4회만 1이라 정상 EN으로 세면 안 된다.
            word = jig.EN_MASK | (2 if self.en_reads <= 64 else 0)
            return (word >> (8 * port)) & 255
        else:
            return self.regs[reg]

    def claim(self, g, mode):
        if self.tx == g:
            self.tx = None
        self.pulls[g] = mode

    def now(self):
        return self.clock

    def wait(self, delay):
        self.clock += delay

    def drive(self, g, value):
        assert self.tx in (None, g)
        assert g != self.stuck
        if self.tx is None:
            m, n = self.channels
            self.flip = self.channels[m] ^ jig.CHANNEL[m][g]
            if self.flip:
                self.flips.append((g, self.selections[-1][1], m, n, self.flip))
        self.driven.add(g)
        self.tx = g
        self.edge = self.clock
        self.value = value
        if self.before_drive:
            self.before_drive()

    def read(self, g):
        if self.tx is None:
            self.pull_reads += 1
            if g == self.stuck:
                return 1
            if self.stuck and g == 11 and self.pull_reads < 24:
                return 0
        if self.tx is None or self.isolation or self.all_fail or self.flip:
            return int(self.pulls[g] == "up")
        if self.one_error:
            self.one_error = False
            return 1 - self.value
        if self.tx == self.slow and not self.value and self.clock - self.edge < 0.08:
            return 1
        return self.value

    def close(self):
        if self.writes:
            assert self.writes[-2:] == [(0, 255), (1, 255)]
        self.tx = None
        self.closed = True


@pytest.fixture
def board(monkeypatch):
    original = jig.select

    def select(b, channels, enabled):
        b.isolation = len(enabled) == 1
        b.channels = channels
        # 비트를 반대로 주면 GPIO가 없는 빈 채널이 선택될 수도 있다.
        pins = [
            next((g for g, c in jig.CHANNEL[m].items() if c == ch), None)
            for m, ch in channels.items()
        ]
        b.selections.append([*pins, *channels] + (enabled if b.isolation else []))
        return original(b, channels, enabled)

    monkeypatch.setattr(jig, "select", select)
    return Board()


def test_jig_order_and_enable_intersection(board, events):
    assert probe.main("jig", board=board) == 0
    assert events[0]["type"] == "start" and events[0]["pid"] == os.getpid()
    assert board.closed and board.tx is None
    assert board.en_reads == 80 and board.pull_reads == 24 * 6
    assert board.selections == MODEL["isolation"] + MODEL["routes"]
    assert board.writes[:8] == [
        (0, 255),
        (1, 255),
        (20, 0xAA),
        (21, 0x55),
        (20, 0x55),
        (21, 0xAA),
        (20, 0x12),
        (21, 0x34),
    ]
    result = events[-2]["data"]
    assert result["registers"] and result["mcp"]
    assert result["en_found"] == [0, 5, 8, 11] and result["en_noise"] == [1]
    assert result["fails_high"] == result["fails_low"] == result["iso"] == "0"
    assert result["select"] == {} and not board.flips
    assert result["timing"] == {}
    assert [e["done"] for e in events if e["type"] == "progress"] == [*range(50, 1104, 50), 1104]
    assert events[-1] == {"type": "end", "restored": True}


def test_pins_skips_stuck_and_unstable_retries_once_and_times_both_paths(board, events):
    board.slow, board.stuck, board.one_error = 12, 4, True
    assert probe.main("pins", board=board) == 0
    assert not board.driven.intersection({4, 11})
    result = events[-2]["data"]
    assert result["excluded"] == {"4": "hi", "11": "unstable"}
    used = [r for r in MODEL["routes"] if not {4, 11}.intersection(r[:2])]
    assert int(result["skipped"], 16).bit_count() == 1104 - len(used)
    assert int(result["iso_skipped"], 16) != 0
    assert (
        int(result["flaky"], 16)
        == int(result["fails_high"], 16)
        == 1 << MODEL["routes"].index(used[0])
    )
    assert int(result["fails_low"], 16).bit_count() == 42
    assert board.flips and all({tx, rx}.isdisjoint({4, 11, 12}) for tx, rx, *_ in board.flips)
    assert all(not hits for trials in result["select"].values() for hits, _ in trials)
    timing = result["timing"]["12"]
    assert {MODEL["routes"][item["route"]][2] for item in timing} == {"R1", "R2"}
    for item in timing:
        assert item["high_ms"] == [5] * 3
        assert item["low_ms"] == [85] * 3
    assert events[-1]["restored"]


def test_all_failures_are_retried_without_half_second_delay(board, events):
    board.all_fail = True
    assert probe.main("jig", board=board) == 0
    assert len(board.selections) == 16 + 1104 * 2 + 256
    assert board.clock < 36
    data = events[-2]["data"]
    assert int(data["fails_high"], 16).bit_count() == int(data["fails_low"], 16).bit_count() == 1104
    assert data["flaky"] == "0" and not data["timing"]


def test_flaky_route_triggers_select_test_and_requires_both_levels(board, events):
    board.one_error = True

    def read(rx):
        if board.tx is not None and board.flip:
            tx, target, m, n, flip = board.flips[-1]
            assert rx == target and rx != tx
            if (m, flip) == ("L1", 8):
                # L2를 거치면 둘 다 도착하고 R2를 거치면 HIGH만 도착한다.
                return board.value if n == "L2" else 1
        return Board.read(board, rx)

    board.read = read
    assert probe.main("jig", board=board) == 0
    result = events[-2]["data"]
    assert result["flaky"] == result["fails_high"] == "1"
    assert any(
        e.get("message") == "길을 고르는 선이 제대로 움직이는지 하나씩 확인하고 있어요."
        for e in events
    )
    expected = {m: [[0, 16]] * 4 for m in jig.MUX}
    expected["L1"][3] = [8, 16]
    assert result["select"] == expected
    assert len(board.flips) == 256
    for m in jig.MUX:
        for k in range(4):
            group = [r for r in board.flips if r[2] == m and r[4] == 1 << k]
            assert len(group) == 16 and group[:8] == group[8:]
            assert [(jig.CHANNEL[m][r[0]] >> k) & 1 for r in group[:8]] == [0] * 4 + [1] * 4
            partners = [r[3] for r in group]
            assert partners == partners[:2] * 8 and len(set(partners)) == 2
            assert all(jig.CTRL[m]["S0"] != jig.CTRL[n]["S0"] for n in partners)
    assert board.closed and events[-1]["restored"]


def test_cancel_during_select_test_restores_mux_and_gpio(board, events):
    board.one_error = True

    def interrupt():
        if board.flips:
            signal.raise_signal(signal.SIGTERM)

    board.before_drive = interrupt
    assert probe.main("jig", board=board) == 1
    assert board.flips and board.closed and board.tx is None
    assert board.regs[:2] == b"\xff\xff" and set(board.pulls.values()) == {"none"}
    assert events[-2]["code"] == "cancelled" and events[-1]["restored"]


@pytest.mark.parametrize("stop", [*probe.SIGNALS, RuntimeError, BrokenPipeError])
def test_failure_during_output_still_releases_mux_then_gpio(stop, board, events):
    saved = {s: signal.getsignal(s) for s in probe.SIGNALS}

    def interrupt():
        if stop in probe.SIGNALS:
            assert signal.getsignal(stop) is probe._interrupt
            signal.raise_signal(stop)
        raise stop()

    def close():
        assert all(signal.getsignal(s) == signal.SIG_IGN for s in probe.SIGNALS)
        assert board.tx is None and set(board.pulls.values()) == {"none"}
        signal.raise_signal(signal.SIGTERM)
        Board.close(board)

    board.before_drive = interrupt
    board.close = close
    assert probe.main("jig", board=board) == 1
    assert board.closed and board.tx is None
    assert events[-2]["type"] == "error"
    assert events[-1]["restored"]
    assert {s: signal.getsignal(s) for s in probe.SIGNALS} == saved


def test_closed_stdout_during_progress_also_stops_all_outputs(board, events, monkeypatch):
    def disconnected(kind, **fields):
        if board.driven:
            raise BrokenPipeError

    monkeypatch.setattr(probe, "emit", disconnected)
    assert probe.main("jig", board=board) == 1
    assert board.driven and board.closed and board.tx is None
    assert board.regs[:2] == b"\xff\xff"


def test_mcp_no_response_preserves_control_and_skips_mux_cleanup(board, events):
    board.no_mcp = True
    assert probe.main("jig", board=board) == 0
    data = events[-2]["data"]
    assert data["control"] == {
        "2": {"mode": "a0", "level": "hi"},
        "3": {"mode": "a3", "level": "hi"},
    }
    assert not data["mcp"] and data["errno"] == errno.EREMOTEIO
    assert data["select"] == {}
    assert not board.driven and not board.writes and board.closed and events[-1]["restored"]


@pytest.mark.parametrize("mode,header", [("jig", "empty"), ("pins", "empty"), ("cli", "jig")])
def test_i2c_off_stops_before_touching_pins(mode, header, events, monkeypatch):
    monkeypatch.setattr(probe, "_command", lambda *_: pytest.fail("GPIO 접근"))
    assert probe.main(mode, header) == 1
    assert events[-2]["code"] == "i2c_off"
    assert "sudo raspi-config → Interface Options → I2C" in events[-2]["message"]
    assert events[-1]["restored"]


@pytest.mark.parametrize("mode", ["cli", "jig", "pins"])
def test_mcp_lost_after_first_reply_cannot_confirm_cleanup(mode, board, events):
    def disconnect(reg, value=None):
        result = Board.reg(board, reg, value)
        board.no_mcp = True
        return result

    board.reg = disconnect
    probe.main(mode, "jig", board)
    assert board.closed and not board.driven
    assert board.writes[-2:] == [(0, 255), (1, 255)]
    assert not events[-1]["restored"]


@pytest.mark.parametrize(
    "error", [RuntimeError(), FileNotFoundError(), subprocess.CalledProcessError(1, "test")]
)
def test_start_error_never_misdiagnosed_as_wiring_failure(error, board, events):
    def start(mcp):
        raise error

    board.start = start
    assert probe.main("jig", board=board) == 1
    assert not board.driven and board.closed
    assert events[-2]["type"] == "error"
    assert all(event["type"] != "result" for event in events)


def test_nonzero_gppu_stops_before_drive(board, events):
    board.regs[12] = 1
    assert probe.main("pins", board=board) == 0
    assert not events[-2]["data"]["registers"]
    assert not board.driven and board.closed and events[-1]["restored"]


def test_busy_lock_never_touches_board(board, events, tmp_path):
    with (tmp_path / "pin-diag.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert probe.main("pins", board=board) == 1
        assert events[-2]["code"] == "busy"
        assert not board.writes and not board.closed


class Pinctrl:
    """RP1의 no 모드, BCM2837의 숨은 풀, 출력 지연을 흉내 낸다."""

    def __init__(self, hidden, jig_mode=False):
        self.hidden = hidden
        self.pins = {g: ("ip", "pu" if g <= 8 else "pd") for g in range(28)}
        self.pins[2] = ("a0", "pu")
        if jig_mode:
            self.pins[3] = ("a3", "pu")
        else:
            self.pins[14] = ("a5", "pn")
        if not hidden:
            self.pins[4] = ("no", "pu")
            self.pins[9] = ("no", "pd")
            self.pins[15] = ("no", "pn")
            self.pins[27] = ("no", "pd")
        self.start = self.pins.copy()
        self.outputs = []
        self.clock = 0
        self.interrupt = False
        self.fault = False

    def wait(self, delay):
        self.clock += delay

    def text(self, g):
        mode, *drive, pull = self.pins[g]
        high = g in (2, 3, 10) or pull == "pu"
        if mode == "op":
            high = drive[0] == "dh" or (g == 12 and self.clock - self.edge < 0.495) or g == 8
        if self.hidden:
            pull = "--"
        if self.fault and g == 15 and self.outputs:
            pull = "pu"
        if mode == "no":
            return f" {g}: no    {pull} | -- // GPIO{g} = none"
        return f" {g}: {mode} {' '.join(drive)} {pull} | {'hi' if high else 'lo'} // GPIO{g}"

    def __call__(self, command, verb, pin, *args):
        assert command == "pinctrl"
        if verb == "get":
            if pin in ("0-27", "4-27"):
                return "\n".join(self.text(g) for g in range(int(pin[0]), 28))
            if pin == "2,3":
                return self.text(2) + "\n" + self.text(3)
            return self.text(int(pin))
        g = int(pin)
        assert verb == "set" and self.start[g][0] in ("ip", "no")
        self.pins[g] = args
        if args[0] == "op":
            assert sum(pin[0] == "op" for pin in self.pins.values()) == 1
            self.outputs.append(g)
            self.edge = self.clock
            if self.interrupt:
                raise BrokenPipeError


@pytest.mark.parametrize("mode", ["jig", "pins"])
@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_jig_restores_modes_and_pulls_after_close(mode, hidden, cancel, board, events, monkeypatch):
    pins = Pinctrl(hidden, jig_mode=True)

    def start(mcp):
        for g in jig.PINS:
            assert pins.pins[g] == ("ip", pins.start[g][1])

    def close():
        assert all(pins.pins[g][0] == "ip" for g in jig.PINS)
        Board.close(board)
        # lgpio가 입력을 놓을 때 풀도 해제한다.
        for g in jig.PINS:
            pins.pins[g] = ("ip", "pn")

    board.start = start
    board.close = close
    if cancel:
        board.before_drive = lambda: signal.raise_signal(signal.SIGTERM)
    monkeypatch.setattr(probe, "_command", pins)
    assert probe.main(mode, board=board) == int(cancel)
    if cancel:
        assert events[-2]["code"] == "cancelled"
    assert board.driven and board.closed and board.tx is None
    assert pins.pins == pins.start and events[-1]["restored"]


@pytest.mark.parametrize("hidden", [False, True])
def test_cli_signal_restores_active_pin_and_previous_pins(hidden, events, monkeypatch):
    pins = Pinctrl(hidden)

    def interrupt(*args):
        data = pins(*args)
        if args[1:4] == ("set", "9", "op"):
            signal.raise_signal(signal.SIGTERM)
        return data

    monkeypatch.setattr(probe, "_command", interrupt)
    monkeypatch.setattr(probe.time, "monotonic", lambda: pins.clock)
    monkeypatch.setattr(probe.time, "sleep", pins.wait)
    assert probe.main("cli") == 1
    assert events[-2]["code"] == "cancelled" and pins.outputs[-1] == 9
    assert pins.pins == pins.start and events[-1]["restored"]


def test_no_mcp_still_requires_correct_gpio_mode_after_close(board, events, monkeypatch):
    pins = Pinctrl(False, jig_mode=True)
    board.no_mcp = True

    def failed_restore(*args):
        if args[1:4] == ("set", "9", "no"):
            return
        return pins(*args)

    monkeypatch.setattr(probe, "_command", failed_restore)
    assert probe.main("jig", board=board) == 0
    assert board.closed and not board.writes and pins.pins[9] == ("ip", "pd")
    assert not events[-1]["restored"]


def test_cancel_while_switching_no_to_input_restores_only_changed_pins(board, events, monkeypatch):
    pins = Pinctrl(False, jig_mode=True)
    changed = []

    def interrupt(*args):
        data = pins(*args)
        if args[1] == "set":
            changed.append(args[2:4])
            if args[2:4] == ("9", "ip"):
                signal.raise_signal(signal.SIGTERM)
        return data

    monkeypatch.setattr(probe, "_command", interrupt)
    assert probe.main("jig", board=board) == 1
    assert events[-2]["code"] == "cancelled" and events[-1]["restored"]
    assert changed == [("4", "ip"), ("9", "ip"), ("9", "no"), ("4", "no")]
    assert pins.pins == pins.start and board.closed and not board.writes


def test_busy_gpio_aborts_before_changing_other_modes(board, events, monkeypatch):
    pins = Pinctrl(False)

    def read_only(*args):
        if args[1] == "set":
            pytest.fail("다른 기능이 사용 중인 보드에 쓰기 시도")
        return pins(*args)

    monkeypatch.setattr(probe, "_command", read_only)
    assert probe.main("pins", board=board) == 1
    assert events[-2]["code"] == "measurement" and events[-1]["restored"]
    assert board.closed and not board.writes


@pytest.mark.parametrize("detected", [True, False])
def test_cli_empty_probes_mcp_before_any_pin_output(detected, board, events, monkeypatch, tmp_path):
    pins = Pinctrl(False)
    board.no_mcp = not detected
    (tmp_path / "i2c-1").touch()
    monkeypatch.setitem(sys.modules, "smbus", None)
    monkeypatch.setattr(jig, "Board", lambda: board)

    def pinctrl(*args):
        if args[1] == "set":
            assert bool(board.writes) == detected
            if detected:
                assert board.regs[:2] == b"\xff\xff"
        return pins(*args)

    monkeypatch.setattr(probe, "_command", pinctrl)
    monkeypatch.setattr(probe.time, "monotonic", lambda: pins.clock)
    monkeypatch.setattr(probe.time, "sleep", pins.wait)
    assert probe.main("cli", "empty") == 0
    data = events[-2]["data"]
    assert data["header"] == ("jig" if detected else "empty")
    assert data.get("header_detected", False) is detected
    assert data["mcp"] is detected
    assert data["pins"]["10"]["down"] == "hi" and 10 not in pins.outputs
    assert board.closed and events[-1]["restored"]


def test_cli_autodetect_with_smbus_only(board, events, monkeypatch, tmp_path):
    (tmp_path / "i2c-1").touch()
    pins = Pinctrl(False)
    monkeypatch.setattr(probe, "_command", pins)
    monkeypatch.setattr(probe.time, "monotonic", lambda: pins.clock)
    monkeypatch.setattr(probe.time, "sleep", pins.wait)
    monkeypatch.setattr(jig, "command", lambda *_: pytest.fail("외부 I²C 명령 호출"))

    def access(address, *args):
        assert address == 0x27
        return board.reg(*args)

    bus = SimpleNamespace(read_byte_data=access, write_byte_data=access, close=board.close)
    monkeypatch.setitem(sys.modules, "smbus", SimpleNamespace(SMBus=lambda n: {1: bus}[n]))
    assert probe.main("cli") == 0
    assert events[-2]["data"]["header_detected"]
    assert board.closed and events[-1]["restored"]


@pytest.mark.parametrize("hidden", [False, True])
def test_cli_restore_timing_and_cautious_drive(hidden, events, monkeypatch):
    pins = Pinctrl(hidden)
    monkeypatch.setattr(probe, "_command", pins)
    monkeypatch.setattr(probe.time, "monotonic", lambda: pins.clock)
    monkeypatch.setattr(probe.time, "sleep", pins.wait)
    assert probe.main("cli", "empty") == 0
    assert pins.pins == pins.start and events[-1]["restored"]
    assert events[-2]["data"]["header"] == "empty"
    assert set(pins.outputs) == set(range(4, 28)) - {10, 14}
    result = events[-2]["data"]["pins"]
    assert result["9"]["mode"] == ("ip" if hidden else "no")
    assert result["9"]["high"] == "hi" and result["9"]["low"] == "lo"
    assert result["2"] == {"mode": "a0", "level": "hi"}
    assert result["3"]["up"] == result["3"]["down"] == "hi"
    assert "skip" in result["14"]
    assert {g for g, pin in result.items() if "rechecks" in pin} == {"8", "10", "12"}
    assert len(result["10"]["rechecks"]) == 5 and "high" not in result["10"]
    assert result["8"]["low_ms"] is None
    assert result["12"]["low"] == "hi"
    assert [v["low_ms"] for v in result["12"]["rechecks"]] == [500] * 5


@pytest.mark.parametrize("case", ["readback", "missing", "interrupted"])
def test_cli_with_jig_cleanup(case, board, events, monkeypatch):
    pins = Pinctrl(False)
    pins.fault = case == "readback"
    pins.interrupt = case == "interrupted"
    board.no_mcp = case == "missing"
    monkeypatch.setattr(probe, "_command", pins)
    monkeypatch.setattr(probe.time, "monotonic", lambda: pins.clock)
    monkeypatch.setattr(probe.time, "sleep", pins.wait)
    assert probe.main("cli", "jig", board) == int(pins.interrupt)
    assert board.closed and pins.pins == pins.start
    assert events[-1]["restored"] == (not pins.fault)
    if not pins.interrupt:
        assert events[-2]["data"]["mcp"] == (not board.no_mcp)


@pytest.mark.parametrize("has_lscpu", [False, True])
def test_info_filters_and_hashes_without_touching_gpio(has_lscpu, monkeypatch, tmp_path, capsys):
    files = {
        "/proc/cpuinfo": "Serial: test-serial\nmodel name: test-cpu",
        "/proc/device-tree/model": "test-model",
        "/proc/meminfo": "MemTotal: 8192 kB\nMemAvailable: 2048 kB",
        "/etc/os-release": 'PRETTY_NAME="test-os"',
        "/proc/uptime": "6.52 8.7",
    }

    def read(*args):
        if args == ("env", "LC_ALL=C", "lscpu") and has_lscpu:
            return "Architecture: aarch64\n  Model name:  Cortex-A76\n"
        if args[0] == "env":
            raise FileNotFoundError
        if args[0] == "vcgencmd":
            raise FileNotFoundError
        assert args[0] == "dpkg-query"
        return "installed\tgit\t1\ninstalled\tother\t2\nconfig-files\tnginx\t1"

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(probe, "_file", lambda path: files.get(path, ""))
    monkeypatch.setattr(probe, "_command", read)
    assert probe.main("info") == 0
    output = capsys.readouterr().out
    assert "test-serial" not in output and "other" not in output
    events = list(map(json.loads, output.splitlines()))
    assert events[0]["pid"] == os.getpid() and all("pid" not in e for e in events[1:])
    assert events[0]["device_hash"] == hashlib.sha256(b"test-serial").hexdigest()[:12]
    data = events[-2]["data"]
    assert data["cpu"] == ("Cortex-A76" if has_lscpu else "test-cpu")
    assert data["package_count"] == 2 and data["packages"] == {"git": "1"}
    assert data["memory_mb"] == 8 and data["available_mb"] == 2
    assert data["uptime_s"] == 6 and "throttled" not in data
    assert data["os"] == "test-os" and data["model"] == "test-model"


def test_low_idle_bus_is_only_read_again(events, monkeypatch):
    pins = Pinctrl(False)
    calls = []

    def pinctrl(command, verb, number, *args):
        text = pins(command, verb, number, *args)
        if verb == "get" and number in ("0-27", "2"):
            calls.append(number)
            return text.replace("2: a0  pu | hi", "2: a0  pu | lo")
        return text

    monkeypatch.setattr(probe, "_command", pinctrl)
    monkeypatch.setattr(probe.time, "monotonic", lambda: pins.clock)
    monkeypatch.setattr(probe.time, "sleep", pins.wait)
    assert probe.main("cli") == 0
    assert calls.count("2") == 5 and events[-1]["restored"]
    assert events[-2]["data"]["pins"]["2"]["rechecks"] == [{"level": "lo"}] * 5
