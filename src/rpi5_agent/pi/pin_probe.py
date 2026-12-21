"""라즈베리파이에서 표준 입력으로 실행하는 핀 측정 프로그램."""

import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

if __package__:
    from . import jig_v6 as jig
else:
    import jig_v6 as jig

PACKAGES = {
    "python3",
    "python3-lgpio",
    "python3-gpiozero",
    "python3-smbus",
    "python3-smbus2",
    "i2c-tools",
    "raspi-utils",
    "raspi-config",
    "raspi-firmware",
    "gcc",
    "git",
    "docker-ce",
    "docker.io",
    "nodejs",
    "openssh-server",
    "rpicam-apps",
    "libcamera-apps",
    "chromium",
    "chromium-browser",
    "firefox",
    "code",
    "vlc",
    "tailscale",
    "mosquitto",
    "nginx",
}
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
FULL = 0xFFFF
I2C_DEVICE = Path("/dev/i2c-1")


def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}, ensure_ascii=False), flush=True)


def _command(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=6).strip()


def _file(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip("\0 \t\r\n")
    except (OSError, UnicodeError):
        return ""


def _cpu_fields():
    return {
        name.strip(): value.strip()
        for name, _, value in (line.partition(":") for line in _file("/proc/cpuinfo").splitlines())
    }


def device_hash():
    serial = _file("/proc/device-tree/serial-number") or _cpu_fields().get("Serial")
    return hashlib.sha256(serial.encode()).hexdigest()[:12] if serial else None


def info():
    cpu = _cpu_fields()
    result = {
        "model": _file("/proc/device-tree/model") or cpu.get("Model"),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "cpu": cpu.get("model name") or cpu.get("Hardware"),
        "cores": os.cpu_count(),
        "python": platform.python_version(),
        "i2c": I2C_DEVICE.exists(),
        "spi": any(Path("/dev").glob("spidev*")),
        "uart": any(Path("/dev").glob("serial[0-9]*"))
        or any(Path("/dev").glob("ttyAMA*"))
        or Path("/dev/ttyS0").exists(),
    }
    with suppress(OSError, subprocess.SubprocessError, UnicodeError):
        for line in _command("env", "LC_ALL=C", "lscpu").splitlines():
            name, _, value = line.partition(":")
            if name.strip() == "Model name" and value.strip():
                result["cpu"] = value.strip()
                break
    os_name = re.search(r"^PRETTY_NAME=(.+)$", _file("/etc/os-release"), re.M)
    if os_name:
        result["os"] = os_name[1].strip("\"'")
    for field, path in (
        ("clock_mhz", "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"),
        ("temp_c", "/sys/class/thermal/thermal_zone0/temp"),
    ):
        with suppress(ValueError):
            result[field] = round(int(_file(path)) / 1000, 1)
    memory = _file("/proc/meminfo")
    for field, name in (("memory_mb", "MemTotal"), ("available_mb", "MemAvailable")):
        value = re.search(rf"^{name}:\s+(\d+)", memory, re.M)
        if value:
            result[field] = round(int(value[1]) / 1024)
    with suppress(ValueError, OverflowError):
        result["uptime_s"] = int(float(_file("/proc/uptime").partition(" ")[0]))
    with suppress(OSError):
        disk = shutil.disk_usage("/")
        result.update(storage_gb=round(disk.total / 2**30, 1), used_gb=round(disk.used / 2**30, 1))
    with suppress(OSError, subprocess.SubprocessError, UnicodeError):
        power = _command("vcgencmd", "get_throttled")
        if re.fullmatch(r"throttled=0x[0-9a-fA-F]+", power):
            result["throttled"] = power.split("=")[1]
    emit("phase", message="설치된 프로그램과 버전을 확인하고 있어요.")
    with suppress(OSError, subprocess.SubprocessError, UnicodeError):
        lines = _command("dpkg-query", "-W", "-f=${db:Status-Status}\t${Package}\t${Version}\n")
        packages = {}
        count = 0
        for line in lines.splitlines():
            fields = line.split("\t")
            if len(fields) == 3 and fields[0] == "installed":
                count += 1
                if fields[1] in PACKAGES:
                    packages[fields[1]] = fields[2]
        result.update(package_count=count, packages=packages)
    return result


def _get(pins):
    text = _command("pinctrl", "get", str(pins))
    return {
        int(g): (mode, pull.strip(), level)
        for g, mode, pull, level in re.findall(
            r"^\s*(\d+):\s*(\w+)\s*([^|\n]*)\|\s*(hi|lo|--)(?=\s|$)", text, re.M
        )
    }


def _set(g, *args):
    _command("pinctrl", "set", str(g), *args)


def _edge(read, want, now, wait, first_ms):
    """첫 판독값과 원하는 값이 처음 관찰된 시각. 읽는 시간만큼 다음 대기를 줄인다."""
    start = now()
    first = None
    for ms in (*range(first_ms, 600, 10), 600):
        remaining = ms / 1000 - (now() - start)
        if remaining > 0:
            wait(remaining)
        elif first is not None and ms < 600:
            continue
        value = read()
        if first is None:
            first = value
        if value == want:
            return first, round((now() - start) * 1000, 1)
        if now() - start >= 0.600:
            break
    return first, None


def _cli_pin(g, allow_drive):
    values = {}

    def level():
        return _get(g)[g][2]

    for key, pull in (("up", "pu"), ("down", "pd")):
        _set(g, "ip", pull)
        time.sleep(0.020)
        values[key] = level()
    if allow_drive and (values["up"], values["down"]) == ("hi", "lo"):
        for key, drive, pull, want in (("high", "dh", "pd", "hi"), ("low", "dl", "pu", "lo")):
            _set(g, "op", drive, pull)
            values[key], values[key + "_ms"] = _edge(level, want, time.monotonic, time.sleep, 20)
        _set(g, "ip", "pd")
    return values


def _input_pull(g, original):
    if original == "--":
        return "pu" if g <= 8 else "pd"
    if original not in ("pu", "pd", "pn"):
        raise ValueError("pull")
    return original


def _probe_mcp(board, result):
    # 첫 바이트를 읽은 직후부터는 통신이 끊겨도 MUX 해제를 확인해야 한다.
    try:
        board.reg(0)
    except (FileNotFoundError, PermissionError, BrokenPipeError):
        raise
    except (OSError, subprocess.CalledProcessError) as exc:
        result.update(mcp=False, errno=getattr(exc, "errno", None))
        return False
    board.mcp_seen = True
    result["mcp"] = True
    return True


def cli(header, board, restore):
    result = {"header": header, "mcp": None, "pins": {}}
    if board is not None and _probe_mcp(board, result):
        if header == "empty":
            result.update(header="jig", header_detected=True)
        jig.off(board)
        if jig.read_word(board, 0) != FULL:
            raise RuntimeError("IODIR")
    emit("phase", message="다른 기능이 쓰는 핀을 제외하고 핀 안쪽 반응을 확인하고 있어요.")
    original = _get("0-27")
    for g in range(28):
        mode, pull, level = original[g]
        pin = result["pins"][str(g)] = {"mode": mode}
        if g in (2, 3) and mode in ("a0", "a3"):
            pin["level"] = level
            if level != "hi":
                pin["rechecks"] = []
                for _ in range(5):
                    time.sleep(0.020)
                    pin["rechecks"].append({"level": _get(g)[g][2]})
        elif mode not in ("ip", "no"):
            pin["skip"] = "다른 기능이 사용 중이라 건너뛰었어요."
        else:
            target = _input_pull(g, pull)
            restore[g] = (mode, pull)
            expected = {"up": "hi", "down": "hi" if g in (2, 3) else "lo"}
            drive = g >= 4
            if drive:
                expected.update(high="hi", low="lo")
            pin.update(_cli_pin(g, drive))
            if any(pin.get(key) != value for key, value in expected.items()):
                pin["rechecks"] = []
                previous = pin
                for _ in range(5):
                    # 한 번이라도 풀을 따라오지 않은 핀은 다시 출력으로 쓰지 않는다.
                    drive = drive and previous["up"] == "hi" and previous["down"] == "lo"
                    previous = _cli_pin(g, drive)
                    pin["rechecks"].append(previous)
            _set(g, mode, target)
        emit("progress", done=g + 1, total=28)
    return result


def _prepare_jig(restore):
    state = _get("4-27")
    if any(state[g][0] not in ("ip", "no") for g in jig.PINS):
        raise RuntimeError("GPIO in use")
    for g in jig.PINS:
        mode, pull, _ = state[g]
        restore[g] = (mode, pull)
        if mode == "no":
            _set(g, "ip", _input_pull(g, pull))


def _restore_inputs(restore):
    if not restore:
        return True
    ok = True
    # 중단 시 출력일 수 있는 마지막 핀을 먼저 입력으로 바꾼다.
    for g in reversed(restore):
        try:
            mode, pull = restore[g]
            _set(g, mode, _input_pull(g, pull))
        except Exception:
            ok = False
    try:
        state = _get("0-27")
        return ok and all(
            state[g][0] == mode and state[g][1] in (pull, _input_pull(g, pull))
            for g, (mode, pull) in restore.items()
        )
    except Exception:
        return False


def _registers(b):
    jig.off(b)
    if jig.read_word(b, 0) != FULL:
        return False
    original = jig.read_word(b, 0x14)
    try:
        for pattern in (0x55AA, 0xAA55):
            jig.write_word(b, 0x14, pattern)
            if jig.read_word(b, 0x14) != pattern:
                return False
    finally:
        jig.write_word(b, 0x14, original)
    return jig.read_word(b, 0x0C) == 0


def _enable_map(b):
    counts = [0] * 16
    jig.write_word(b, 0x14, 0)
    for _ in range(5):
        for bit in range(16):
            port, index = divmod(bit, 8)
            mask = 1 << index
            b.reg(port, 0xFF ^ mask)
            b.wait(0.010)
            # 놓고 기다리면 빠진 선도 1로 떠오른다(실측: 10 ms 뒤 20번 중 7번).
            b.reg(port, 0xFF)
            counts[bit] += bool(b.reg(0x12 + port) & mask)
    return [i for i, n in enumerate(counts) if n == 5], [
        i for i, n in enumerate(counts) if 0 < n < 5
    ]


def _screen(b):
    readings = {g: [] for g in jig.PINS}
    for _ in range(3):
        for pull in ("up", "down"):
            for g in jig.PINS:
                b.claim(g, pull)
            b.wait(0.020)
            for g in jig.PINS:
                readings[g].append(b.read(g))
    excluded = {}
    for g, values in readings.items():
        b.claim(g, "none")
        if values != [1, 0] * 3:
            excluded[str(g)] = "unstable" if len(set(values)) > 1 else ("hi" if values[0] else "lo")
    return excluded


def _sample(b, route, side=None, timed=False, flip=0):
    tx, rx, m, n = route
    channels = {m: jig.CHANNEL[m][tx] ^ flip, n: jig.CHANNEL[n][rx]}
    jig.select(b, channels, [side] if side else [m, n])
    readings = []
    for level, pull in ((1, "down"), (0, "up")):
        b.claim(rx, pull)
        b.drive(tx, 1 - level)
        b.wait(0.001)
        b.drive(tx, level)
        if timed:
            _, ms = _edge(lambda: b.read(rx), level, b.now, b.wait, 5)
            readings.append(ms)
        else:
            b.wait(0.005)
            readings.append(b.read(rx) != (1 - level if side else level))
    b.claim(tx, "none")
    b.claim(rx, "none")
    return readings


def _check_select(b, unsafe, working):
    """송신 쪽 선택선 하나를 반대로 줘도 두 신호가 모두 도착하는지 확인한다."""
    emit("phase", message="길을 고르는 선이 제대로 움직이는지 하나씩 확인하고 있어요.")
    partners = {
        "L1": ("L2", "R2"),
        "L2": ("L1", "R1"),
        "R1": ("R2", "L2"),
        "R2": ("R1", "L1"),
    }
    # 다른 스위치가 0번 채널로 열리거나 가지선이 뒤바뀌어 생기는 우회를 줄인다.
    pins = {m: [g for g in jig.CHANNEL[m] if g not in unsafe] for m in jig.MUX}
    result = {}
    for m in jig.MUX:
        other_zero = {
            g
            for other, channels in jig.CHANNEL.items()
            if other != m
            for g, channel in channels.items()
            if channel == 0
        }
        send_order = sorted(pins[m], key=lambda g: (g in other_zero, (m, g) not in working))
        result[m] = []
        for k in range(4):
            routes = []
            for bit in (0, 1):
                senders = [g for g in send_order if (jig.CHANNEL[m][g] >> k) & 1 == bit]
                for i, tx in enumerate(senders[:4]):
                    n = partners[m][i % 2]
                    receivers = pins[n][i:] + pins[n][:i]
                    # 반전한 채널에 물린 핀과 송신 핀에서 한 비트만 다른 수신 주소는 피한다.
                    flipped = jig.CHANNEL[m][tx] ^ (1 << k)
                    addresses = [ch[tx] for ch in jig.CHANNEL.values() if tx in ch]
                    rx = next(
                        (
                            g
                            for g in receivers
                            if jig.CHANNEL[m].get(g) != flipped
                            and all(
                                (jig.CHANNEL[n][g] ^ addr).bit_count() >= 2 for addr in addresses
                            )
                        ),
                        None,
                    )
                    if rx is not None:
                        routes.append((tx, rx, m, n))
            hits = sum(not any(_sample(b, r, flip=1 << k)) for r in routes * 2)
            result[m].append([hits, 2 * len(routes)])
    return result


def _timing(b, routes, failed, skipped):
    timing = {}
    for g in jig.PINS:
        sent = [i for i, route in enumerate(routes) if route[0] == g and not skipped & (1 << i)]
        bad = [i for i in sent if i in failed]
        if not sent or len(bad) * 10 < 9 * len(sent):
            continue
        emit("phase", message=f"GPIO{g}에서 보낸 신호가 바뀌는 시간을 재고 있어요.")
        paths = {}
        for i in bad:
            paths.setdefault(routes[i][2], i)
        timing[str(g)] = []
        for i in paths.values():
            data = {"route": i, "high_ms": [], "low_ms": []}
            for _ in range(3):
                high, low = _sample(b, routes[i], timed=True)
                data["high_ms"].append(high)
                data["low_ms"].append(low)
            timing[str(g)].append(data)
    return timing


def _paths(b, excluded, measure_time):
    routes = list(jig.routes(7))
    unsafe = set(map(int, excluded))
    iso = iso_skipped = skipped = high = low = flaky = 0
    first = {}
    for route in routes:
        first.setdefault(route[2:], route)
    isolation = [(route, side) for pair, route in first.items() for side in pair]
    for i, (route, side) in enumerate(isolation):
        if unsafe.intersection(route[:2]):
            iso_skipped |= 1 << i
        elif any(_sample(b, route, side)):
            iso |= 1 << i
    emit("phase", message="핀 사이에 신호를 보내고 다른 쪽에 도착하는지 확인하고 있어요.")
    failed = {}
    for i, route in enumerate(routes):
        if unsafe.intersection(route[:2]):
            skipped |= 1 << i
        else:
            sample = _sample(b, route)
            if any(sample):
                failed[i] = sample
                high |= sample[0] << i
                low |= sample[1] << i
        if (i + 1) % 50 == 0 or i + 1 == len(routes):
            emit("progress", done=i + 1, total=len(routes))
    select = {}
    if failed:
        emit("phase", message="신호가 맞지 않았던 길을 한 번 더 확인하고 있어요.")
        for count, (i, previous) in enumerate(failed.items(), 1):
            if _sample(b, routes[i]) != previous:
                flaky |= 1 << i
            if count % 50 == 0 or count == len(failed):
                emit("progress", done=count, total=len(failed))
        # 모든 송신에서 한쪽 신호만 계속 늦는 핀은 선택선 시험의 양쪽에서 뺀다.
        for g in jig.PINS:
            sent = sum(1 << i for i, route in enumerate(routes) if route[0] == g) & ~skipped
            if (high & sent == sent) != (low & sent == sent):
                unsafe.add(g)
        working = {
            (m, tx)
            for i, (tx, rx, m, _) in enumerate(routes)
            if i not in failed and tx not in unsafe and rx not in unsafe
        }
        select = _check_select(b, unsafe, working)
    return {
        "iso": f"{iso:x}",
        "iso_skipped": f"{iso_skipped:x}",
        "skipped": f"{skipped:x}",
        "flaky": f"{flaky:x}",
        "fails_high": f"{high:x}",
        "fails_low": f"{low:x}",
        "select": select,
        "timing": _timing(b, routes, failed, skipped) if measure_time else {},
    }


def check_jig(b, measure_time):
    emit("phase", message="지그와 통신하는 두 핀과 지그의 응답을 확인하고 있어요.")
    control = {
        str(g): {"mode": mode, "level": level} for g, (mode, _, level) in _get("2,3").items()
    }
    if not {"2", "3"} <= control.keys():
        raise ValueError("pinctrl")
    result = {
        "control": control,
        "mcp": False,
        "registers": False,
        "en_found": [],
        "en_noise": [],
        "excluded": {},
        "skipped": f"{(1 << len(list(jig.routes(7)))) - 1:x}",
        "iso": "0",
        "iso_skipped": "ffff",
        "fails_high": "0",
        "fails_low": "0",
        "flaky": "0",
        "select": {},
        "timing": {},
    }
    # 버스 열기와 GPIO 사용 가능 여부 검사는 지그 응답과 별개다.
    b.start(True)
    if not _probe_mcp(b, result):
        return result
    try:
        result["registers"] = _registers(b)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return result
    if not result["registers"]:
        return result
    for g in jig.PINS:
        b.claim(g, "none")
    expected = len(jig.CTRL)
    emit("phase", message=f"지그에서 신호의 길을 여는 선 {expected}개를 찾고 있어요.")
    result["en_found"], result["en_noise"] = _enable_map(b)
    emit("phase", message="움직이지 않는 핀은 안전을 위해 시험에서 빼고 있어요.")
    result["excluded"] = _screen(b)
    emit("phase", message="닫아 둔 길로 신호가 새는지 확인하고 있어요.")
    result.update(_paths(b, result["excluded"], measure_time))
    return result


def _interrupt(*_):
    for sig in SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    raise KeyboardInterrupt


def _cleanup(board, mode, restore):
    """MUX 해제에 실패해도 GPIO 입력 복귀와 장치 닫기를 각각 시도한다."""
    if board is None:
        return _restore_inputs(restore)
    mux = board.mcp_seen
    ok = True
    if mux:
        try:
            jig.off(board)
        except Exception:
            ok = False
    if mode == "cli":
        ok = _restore_inputs(restore) and ok
    else:
        # claim은 모드 변경 중 딕셔너리 항목을 지웠다가 다시 만든다.
        for g in list(getattr(board, "mode", {})):
            try:
                board.claim(g, "none")
            except Exception:
                ok = False
    if mux:
        try:
            ok = jig.read_word(board, 0) == FULL and ok
        except Exception:
            ok = False
    try:
        board.close()
    except Exception:
        ok = False
    if mode != "cli":
        # lgpio가 핀을 놓은 뒤에만 RP1의 no 모드와 원래 풀을 되살릴 수 있다.
        if not mux:
            # MCP 응답 전에는 no 모드였던 핀만 바꿨다.
            restore = {g: state for g, state in restore.items() if state[0] == "no"}
        ok = _restore_inputs(restore) and ok
    return ok


def main(mode, header="empty", board=None):
    """실행 중단과 출력 끊김을 포함해 결과를 내보내기 전에 독립적으로 복구한다."""
    if "/usr/sbin" not in os.get_exec_path():
        os.environ["PATH"] = os.environ.get("PATH", "") + ":/usr/sbin"
    restore = {}
    handlers = {}
    lock = result = error = None
    restored = True
    active = False
    try:
        path = Path(os.getenv("XDG_RUNTIME_DIR") or "/tmp") / "pin-diag.lock"
        lock = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for sig in SIGNALS:
            handlers[sig] = signal.signal(sig, _interrupt)
        emit("start", device_hash=device_hash(), pid=os.getpid())
        if mode == "info":
            emit("phase", message="라즈베리파이 모델과 상태를 읽고 있어요.")
            result = info()
        elif mode in ("jig", "pins") or (mode == "cli" and header in ("empty", "jig")):
            open_device = board is None and I2C_DEVICE.exists()
            if open_device:
                board = jig.Board()
            if board is not None:
                board.mcp_seen = False
            if board is None and (mode != "cli" or header == "jig"):
                error = (
                    "i2c_off",
                    "I²C 통신이 꺼져 있어요. sudo raspi-config → Interface Options → I2C에서 "
                    "켜고 다시 시작하세요.",
                )
            elif mode == "cli":
                active = True
                if open_device:
                    # CLI는 GPIO를 점유하는 Board.start 없이 0x27만 확인한다.
                    # smbus가 없으면 Board.reg가 i2cget과 i2cset을 사용한다.
                    with suppress(ImportError):
                        from smbus import SMBus

                        board.bus = SMBus(1)
                result = cli(header, board, restore)
            else:
                active = True
                _prepare_jig(restore)
                result = check_jig(board, mode == "pins")
        else:
            error = "invalid", "진단 종류와 연결 상태를 확인하세요."
    except BlockingIOError:
        error = "busy", "다른 진단이 실행 중입니다."
    except KeyboardInterrupt:
        error = "cancelled", "진단을 중지했어요."
    except BrokenPipeError:
        error = "disconnected", "진단 중 연결이 끊어졌어요."
    except (ImportError, FileNotFoundError):
        error = "missing", "핀을 읽는 데 필요한 프로그램을 찾지 못했어요."
    except Exception:
        error = "measurement", "핀을 읽지 못했어요. 다른 기능이 핀을 쓰는지 확인하세요."
    finally:
        for sig in handlers:
            signal.signal(sig, signal.SIG_IGN)
        if active:
            restored = _cleanup(board, mode, restore)
        if lock is not None:
            os.close(lock)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    with suppress(BrokenPipeError):
        if error:
            emit("error", code=error[0], message=error[1])
        else:
            emit("result", data=result)
        emit("end", restored=restored)
    return int(error is not None)
