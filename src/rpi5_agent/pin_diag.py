"""Single-flight pin measurements, isolated from the read-only CAN/UART collector."""

import hashlib
import json
import os
import re
import signal
import subprocess
from collections import deque
from datetime import datetime
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, StrictBool

from rpi5_agent.config import PinTarget, Settings
from rpi5_agent.pi.jig_v6 import CONTROL_PATH
from rpi5_agent.pin_faults import diagnose
from rpi5_agent.pin_store import PinStore
from rpi5_agent.pin_verdict import cli_verdict, pins_verdict

ROOT = Path(__file__).parent
MODEL = json.loads((ROOT / "pin_data/jig_model.json").read_text(encoding="utf-8"))
FAULTS = {fault["id"]: fault for fault in MODEL["faults"]}
SSH_TARGET = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.@:\[\]-]*")
INFO_FIELDS = (
    "model os kernel arch cpu cores clock_mhz memory_mb available_mb storage_gb used_gb "
    "temp_c throttled uptime_s i2c spi uart python package_count packages"
).split()
HEADER = (
    "3.3 V",
    "5 V",
    2,
    "5 V",
    3,
    "GND",
    4,
    14,
    "GND",
    15,
    17,
    18,
    27,
    "GND",
    22,
    23,
    "3.3 V",
    24,
    10,
    "GND",
    9,
    25,
    11,
    8,
    "GND",
    7,
    0,
    1,
    5,
    "GND",
    6,
    12,
    13,
    "GND",
    19,
    16,
    26,
    20,
    "GND",
    21,
)
RANK = {"unknown": 0, "ok": 1, "suspect": 2, "fault": 3}
FAKE_INTERVAL = 0.3
REMOTE_STOP_SECONDS = 8
TIMEOUT = "시간 초과로 진단을 멈췄습니다. 연결과 전원을 확인하세요."
DISCONNECTED = "진단 중 연결이 끊겼습니다. 전원과 연결을 확인하세요."


class PinRoute(APIRoute):
    """Check the request before body decoding. Never echo a rejected request."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def checked(request: Request):
            if request.method == "POST":
                if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
                    raise HTTPException(403, "진단 화면에서 직접 요청하세요.")
                content = request.headers.get("content-type", "").split(";")[0].strip().lower()
                if content != "application/json":
                    raise HTTPException(415, "JSON 형식으로 요청하세요.")
            try:
                return await handle(request)
            except RequestValidationError:
                raise HTTPException(422, "요청 항목과 입력값을 확인하세요.") from None

        return checked


router = APIRouter(prefix="/pin-diag", route_class=PinRoute)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device: str
    mode: Literal["info", "cli", "jig", "pins"]
    confirm: StrictBool = False
    header: Literal["empty", "jig"] = "empty"
    scenario: str = "ok"


def _bundle(body: RunRequest) -> bytes:
    source = (ROOT / "pi/jig_v6.py").read_bytes()
    if hashlib.sha256(source).hexdigest() != MODEL["script_sha256"]:
        raise HTTPException(409, "지그 프로그램이 검증본과 달라 실행할 수 없습니다.")
    probe = (ROOT / "pi/pin_probe.py").read_bytes()
    return (
        "import sys, types\n"
        "jig = sys.modules['jig_v6'] = types.ModuleType('jig_v6')\n"
        f"exec({source!r}, vars(jig))\n"
        "probe = sys.modules['pin_probe'] = types.ModuleType('pin_probe')\n"
        f"exec({probe!r}, vars(probe))\n"
        f"sys.exit(probe.main({body.mode!r}, {body.header!r}))\n"
    ).encode()


def _command(config: Settings, target: PinTarget) -> list[str]:
    if config.pin_diag_runner == "local":
        return ["python3", "-B", "-u", "-"]
    if not SSH_TARGET.fullmatch(target.ssh):
        raise HTTPException(400, "서버의 SSH 연결 설정을 확인하세요.")
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes"]
    if target.key:
        ssh.extend(["-i", os.path.expanduser(target.key)])
    ssh.extend(["-o", f"ConnectTimeout={config.pin_diag_ssh_connect_timeout}"])
    seconds = config.pin_diag_run_timeout_seconds
    command = f"exec timeout -k 5s {seconds:g}s python3 -B -u -"
    return [*ssh, "-o", "ServerAliveInterval=10", target.ssh, command]


def _failure(code: int, stderr: str) -> str:
    err = stderr.lower()
    if code in (124, 137) or "timed out" in err or "connection timeout" in err:
        return TIMEOUT
    if "host key verification failed" in err or "identification has changed" in err:
        return "저장된 호스트 키와 일치하지 않습니다. 기기가 맞는지 확인하세요."
    if "permission denied" in err or "authentication" in err:
        return "인증에 실패했습니다. 서버의 SSH 키 설정을 확인하세요."
    if any(word in err for word in ("closed", "broken pipe", "reset by", "lost connection")):
        return DISCONNECTED
    if code == 255:
        return "연결할 수 없습니다. 전원이 꺼졌거나 네트워크에 연결되지 않았을 수 있습니다."
    return "측정 프로그램을 실행하지 못했습니다. 기기 설정을 확인하세요."


def _pins(board: dict) -> list[dict]:
    pins = []
    for number, value in enumerate(HEADER, 1):
        gpio = value if isinstance(value, int) else None
        pin = dict(number=number, gpio=gpio, name=f"GPIO{gpio}" if gpio is not None else value)
        latest = dict(status="unknown", reason="아직 진단하지 않았습니다.", evidence=[], at=None)
        for method in ("cli", "jig"):
            result = board.get(method + "_pins", {}).get(str(gpio))
            pin[method] = result
            # 같은 등급이면 나중에 비교하는 지그의 근거와 측정 시각을 함께 쓴다.
            if result and RANK[result["status"]] >= RANK[latest["status"]]:
                latest = result
        if gpio is None:
            reason = "전원과 접지(GND)는 진단 대상이 아닙니다."
            if number in (1, 39) and any(
                board.get(key, {}).get("mcp") for key in ("jig", "pin_result")
            ):
                reason += " 지그 전원으로 실제 사용됐습니다."
            latest.update(status="na", reason=reason)
        pins.append({**pin, **latest})
    return pins


def _scenarios() -> dict:
    choices = {"ok": "정상", "pi5_faults": "GPIO10 고착 · GPIO12 느림", "no_mcp": "지그 응답 없음"}
    choices["open:031+069"] = "#031 · #069 함께 빠짐"
    for key, link in MODEL["links"].items():
        choices[f"open:{key}"] = f"#{key} 빠짐 · {link['name']}"
    for key, fault in FAULTS.items():
        if fault["kind"] == "swap":
            a, b = fault["links"]
            choices[key] = f"#{a} · #{b} 뒤바뀜"
    return choices


def _open_pair(scenario):
    match = re.fullmatch(r"open:([0-9]{3})\+([0-9]{3})", scenario)
    if match and match[1] != match[2] and all(k in MODEL["links"] for k in match.groups()):
        # A blind component has no measurable effect in the model.
        return tuple(FAULTS.get("open:" + k, {}) for k in match.groups())


def _example(body: RunRequest) -> dict:
    scenario = body.scenario
    if body.mode == "info":
        fast = body.device == "pi5"
        return dict(
            model="Raspberry Pi 5 Model B" if fast else "Raspberry Pi 3 Model B Plus",
            os="Debian GNU/Linux 12",
            kernel="6.6.51",
            arch="aarch64",
            cores=4,
            cpu="Cortex-A76" if fast else "Cortex-A53",
            clock_mhz=2400 if fast else 1400,
            memory_mb=8192 if fast else 1024,
            available_mb=6426 if fast else 612,
            storage_gb=32,
            used_gb=10.4,
            temp_c=46.2,
            throttled="0x0",
            uptime_s=12820,
            i2c=True,
            spi=False,
            uart=True,
            python="3.11.2",
            package_count=1248,
            packages={
                "python3": "3.11.2",
                "python3-lgpio": "0.2.2",
                "i2c-tools": "4.3",
                "python3-smbus": "4.3",
                "gcc": "12.2",
                "git": "2.39.2",
                "raspi-utils": "20240601",
            },
        )
    if body.mode == "cli":
        pins = {str(g): dict(mode="ip", up="hi", down="lo") for g in range(28)}
        for g in (2, 3):
            pins[str(g)] = dict(mode="a0", level="hi")
        for g in MODEL["pins"]:
            pins[str(g)].update(high="hi", low="lo")
        if scenario == "pi5_faults":
            stuck = dict(up="hi", down="hi")
            slow = dict(up="hi", down="lo", high="hi", low="hi", low_ms=500)
            pins["10"] = dict(mode="ip", **stuck, rechecks=[stuck] * 5)
            pins["12"] = dict(mode="ip", **slow, rechecks=[slow] * 5)
        return dict(
            header=body.header,
            pins=pins,
            mcp=scenario != "no_mcp" if body.header == "jig" else None,
        )

    fault = FAULTS.get(scenario, {})
    if pair := _open_pair(scenario):
        a, b = pair
        expected = MODEL["enable_bits"].values()
        fault = {
            "mcp": a.get("mcp", True) and b.get("mcp", True),
            "en": sorted(set(a.get("en", expected)).intersection(b.get("en", expected))),
            **{
                k: format(int(a.get(k, "0"), 16) | int(b.get(k, "0"), 16), "x")
                for k in ("fails", "iso")
            },
        }
    mcp = fault.get("mcp", scenario != "no_mcp")
    data = dict(
        mcp=mcp,
        control={str(g): dict(mode="a0", level="hi") for g in (2, 3)},
        registers=mcp,
        en_found=fault.get("en", sorted(MODEL["enable_bits"].values()) if mcp else []),
        en_noise=[],
        excluded={},
        select={},
        timing={},
        iso=fault.get("iso", "0"),
        flaky="0",
        skipped="0",
        fails_high=fault.get("fails", "0"),
        fails_low=fault.get("fails", "0"),
    )
    if not mcp:
        data["errno"] = 121
    if scenario == "pi5_faults":
        data["excluded"] = {"10": "hi"}
        skip = slow = 0
        paths = {}
        for i, (tx, rx, m, _) in enumerate(MODEL["routes"]):
            if 10 in (tx, rx):
                skip |= 1 << i
            elif tx == 12:
                slow |= 1 << i
                paths.setdefault(m, dict(route=i, high_ms=[5] * 3, low_ms=[490, 500, 510]))
        data.update(skipped=f"{skip:x}", fails_low=f"{slow:x}")
        if body.mode == "pins":
            data["timing"] = {"12": list(paths.values())}
    if mcp and any(int(data[k], 16) for k in ("fails_high", "fails_low", "flaky")):
        opened = (
            set(scenario.removeprefix("open:").split("+"))
            if scenario.startswith("open:")
            else set()
        )
        data["select"] = {
            mux: [[6 if opened.intersection(paths[f"S{k}"]) else 0, 16] for k in range(4)]
            for mux, paths in CONTROL_PATH.items()
        }
    return data


def _redact(target: PinTarget, text: str) -> str:
    for value in (target.key, target.ssh, *target.ssh.split("@")):
        if value:
            text = re.sub(
                r"(?<![a-zA-Z0-9_])" + re.escape(value) + r"(?![a-zA-Z0-9_])", "[비공개]", text
            )
    return re.sub(
        r"[\w.-]+@[\w.:-]+|(?:\d+\.){3}\d+|\b[a-fA-F0-9]{12,}\b"
        r"|(?<!\w)(?=[a-fA-F0-9:]*::|(?:[a-fA-F0-9]{1,4}:){7})"
        r"(?:[a-fA-F0-9]{0,4}:){2,7}[a-fA-F0-9]{0,4}(?!\w)",
        "[비공개]",
        text,
    )


def _selected(record, keys):
    return {k: record[k] for k in keys.split() if k in record} if record else None


class Run:
    def __init__(self, body: RunRequest, target: PinTarget):
        self.body = body
        self.target = target
        self.started = monotonic()
        self.id = uuid4().hex
        self.progress = dict(message="기기에 연결하고 있어요.", done=0, total=0)
        self.stop = Event()
        self.cancelled = False
        self.error = ""
        self.error_code = None
        self.remote_pid = None
        self.digest = None
        self.started_probe = False
        self.timed_out = False
        self.data = None
        self.restored = None
        self.log = deque(maxlen=100)

    def public(self):
        return dict(
            id=self.id,
            device=self.body.device,
            mode=self.body.mode,
            elapsed=int(monotonic() - self.started),
            **self.progress,
        )

    def line(self, line: str):
        try:
            event = json.loads(line)
        except ValueError:
            # Keep diagnostic text separate from the evidence and never return it to clients.
            if not re.search(r"@|[/\\]|::", line) and _redact(self.target, line) == line:
                self.log.append(line.strip()[:256])
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "start" and not self.started_probe:
            self.started_probe = True
            pid = event.get("pid")
            if type(pid) is int and 1 < pid <= 4194304:
                self.remote_pid = pid
            digest = event.get("device_hash")
            if isinstance(digest, str) and re.fullmatch("[0-9a-f]{12}", digest):
                self.digest = digest
        elif kind == "phase":
            self.progress.update(message=_redact(self.target, event["message"]), done=0, total=0)
        elif kind == "progress":
            self.progress.update(done=int(event["done"]), total=int(event["total"]))
        elif kind == "result":
            data = event["data"]
            if self.body.mode == "info":
                data = {k: data[k] for k in INFO_FIELDS if k in data}
                for key, value in data.items():
                    if isinstance(value, str):
                        data[key] = _redact(self.target, value)
                if not re.fullmatch(r"0x[0-9a-fA-F]{1,8}", str(data.get("throttled"))):
                    data.pop("throttled", None)
            elif self.body.mode == "cli":
                data = _selected(data, "header header_detected mcp pins")
                for pin in data["pins"].values():
                    if pin.get("skip"):
                        pin["skip"] = _redact(self.target, pin["skip"])
            else:
                data = _selected(
                    data,
                    "mcp errno control registers en_found en_noise excluded fails_high fails_low "
                    "flaky skipped iso iso_skipped timing select",
                )
            self.data = data
        elif kind == "error":
            self.error = event["message"]
            if event.get("code") == "i2c_off":
                self.error_code = "i2c_off"
        elif kind == "end":
            self.remote_pid = None
            self.restored = event["restored"] is True

    def example(self):
        def emit(kind, **fields):
            self.line(json.dumps(dict(type=kind, **fields)))

        emit("start", device_hash=hashlib.sha256(self.body.device.encode()).hexdigest()[:12])
        phases = {
            "info": ["기기와 운영체제를 확인하고 있어요.", "설치된 프로그램을 확인하고 있어요."],
            "cli": ["핀에 약한 신호를 주고 읽고 있어요.", "핀을 움직여 반응 속도를 재고 있어요."],
            "jig": [
                "제어 핀과 지그의 응답을 확인하고 있어요.",
                "회로의 신호 경로를 확인하고 있어요.",
            ],
            "pins": [
                "신호를 보낼 수 있는 핀을 확인하고 있어요.",
                "핀 사이에 신호를 보내고 있어요.",
            ],
        }[self.body.mode]
        data = _example(self.body)
        for step in range(12):
            if step % 6 == 0:
                emit("phase", message=phases[step // 6])
            elif step == 10 and data.get("select"):
                emit("phase", message="길을 고르는 선이 제대로 움직이는지 하나씩 확인하고 있어요.")
            emit("progress", done=step, total=12)
            if self.stop.wait(FAKE_INTERVAL):
                emit("end", restored=True)
                return
        emit("result", data=data)
        emit("end", restored=True)

    def _watch(self, process, limit):
        timed_out = not self.stop.wait(limit)
        if process.poll() is not None:
            return
        pid = self.remote_pid
        if self.cancelled and process.args[0] == "ssh" and pid is not None:
            # Keep the first connection open for the probe's end event.
            deadline = monotonic() + REMOTE_STOP_SECONDS
            try:
                subprocess.run(
                    [*process.args[:-1], f"kill -TERM {pid}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=REMOTE_STOP_SECONDS,
                    check=True,
                    start_new_session=True,
                )
                process.wait(timeout=max(0, deadline - monotonic()))
                return
            except (OSError, subprocess.SubprocessError):
                if process.poll() is not None:
                    return
        # SIGTERM lets the probe release the MUX before returning GPIOs to inputs.
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        finally:
            if timed_out:
                self.timed_out = True

    def execute(self, command, bundle, limit):
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            watcher = Thread(target=self._watch, args=(process, limit))
            watcher.start()
            errors = deque(maxlen=20)
            reader = Thread(target=errors.extend, args=(process.stderr,))
            reader.start()
            try:
                try:
                    with process.stdin:
                        process.stdin.write(bundle)
                except BrokenPipeError:
                    pass
                for line in process.stdout:
                    self.line(line.decode(errors="replace"))
                code = process.wait()
            finally:
                self.stop.set()
                watcher.join()
                reader.join()
            if self.timed_out or code in (124, 137):
                self.error = TIMEOUT
            elif code == 255 and self.started_probe:
                self.error = DISCONNECTED
            elif code and not self.error:
                self.error = _failure(code, b"".join(errors).decode(errors="replace"))


def _record(store: PinStore, board: dict, run: Run, at: str):
    mode, data = run.body.mode, run.data
    if mode == "info":
        board["info"] = dict(data, at=at)
    elif mode == "jig":
        result = diagnose(MODEL, data)
        board["jig"] = dict(data, **result, at=at)
        if (
            result["status"] == "ok"
            and not data["excluded"]
            and not result["pin_notes"]
            and run.restored
        ):
            model = board.get("info", {}).get("model") or "다른 라즈베리파이"
            board["baseline"] = dict(model=model, at=at)
    else:
        if mode == "cli":
            verdicts = cli_verdict(data)
            board["cli"] = dict(data, at=at)
            key = "cli_pins"
        else:
            # 핀 진단도 모든 경로를 잰다. 지그를 이 측정값으로 다시 판정해야
            # 지난 점검 뒤에 빠진 선을 핀 이상으로 잘못 알리지 않는다.
            board["jig"] = dict(data, **diagnose(MODEL, data), at=at)
            verdicts = pins_verdict(
                MODEL, data, board["jig"], store.baseline(board), board.get("cli")
            )
            board["pin_result"] = dict(data, at=at)
            key = "jig_pins"
        board[key] = {gpio: dict(v, at=at) for gpio, v in verdicts.items()}


class PinRunner:
    def __init__(self, settings: Settings):
        self.config = settings
        fake = settings.pin_diag_runner == "fake"
        targets = settings.pin_diag_targets or [
            PinTarget(
                id="pi",
                label="Raspberry Pi",
                ssh=settings.pin_diag_ssh_target,
                key=settings.pin_diag_ssh_key,
            )
        ]
        if fake:
            targets = [
                PinTarget(id="pi3", label="Pi 3B+ (예시)", ssh=""),
                PinTarget(id="pi5", label="Pi 5 (예시)", ssh=""),
            ]
        self.targets = {t.id: t for t in targets}
        self.scenarios = _scenarios() if fake else {}
        self.store = PinStore(settings.pin_diag_state_dir, fake)
        self.lock = Lock()
        self.active = None
        self.worker = None

    def redact(self, text: str) -> str:
        for target in self.targets.values():
            text = _redact(target, text)
        return text

    def _device(self, device):
        if not device:
            device = next(iter(self.targets))
        if device not in self.targets:
            raise HTTPException(404, "등록된 기기를 선택하세요.")
        return device

    def state(self, device):
        with self.lock:
            device = self._device(device)
            board = self.store.get(device)
            history = board["history"]
            return {
                "device": device,
                "chat_id": board["chat_id"],
                "devices": [
                    dict(id=t.id, label=_redact(t, t.label)) for t in self.targets.values()
                ],
                "runner": self.config.pin_diag_runner,
                "connected": board.get("connected"),
                "info": board.get("info"),
                "pins": _pins(board),
                "running": self.active.public() if self.active else None,
                "latest": history[0] if history else None,
                "cli": _selected(board.get("cli"), "at header header_detected mcp"),
                "jig": _selected(
                    board.get("jig"),
                    "at mcp errno control registers en_found en_noise excluded status confirmed "
                    "suspect summary evidence passed guidance tested failed blind pin_notes select",
                ),
                "pin_result": _selected(board.get("pin_result"), "at mcp excluded select"),
                "scenarios": [dict(id=k, label=v) for k, v in self.scenarios.items()],
            }

    def history(self, device):
        with self.lock:
            return list(self.store.get(self._device(device))["history"])

    def start(self, body):
        with self.lock:
            if self.active:
                raise HTTPException(409, "다른 진단이 실행 중입니다.")
            if body.mode != "info" and not body.confirm:
                raise HTTPException(400, "배선과 주의 사항을 확인한 뒤 시작하세요.")
            if body.device not in self.targets:
                raise HTTPException(404, "등록된 기기를 선택하세요.")
            if body.mode == "pins":
                jig = self.store.get(body.device).get("jig")
                if not jig or jig["status"] == "control":
                    raise HTTPException(409, "먼저 지그 점검을 마치고 제어 핀을 확인하세요.")
            run = Run(body, self.targets[body.device])
            command = bundle = None
            if self.scenarios:
                if body.scenario not in self.scenarios and not _open_pair(body.scenario):
                    raise HTTPException(400, "예시를 다시 선택하세요.")
            else:
                if body.scenario != "ok":
                    raise HTTPException(400, "실물 진단에서는 예시를 선택할 수 없습니다.")
                command = _command(self.config, run.target)
                bundle = _bundle(body)
            self.active = run
            self.worker = Thread(target=self._work, args=(run, command, bundle), daemon=True)
            self.worker.start()
            return {"id": run.id}

    def _work(self, run, command, bundle):
        try:
            if command is None:
                run.example()
            else:
                run.execute(command, bundle, self.config.pin_diag_run_timeout_seconds)
        except OSError:
            run.error = "연결 프로그램을 실행할 수 없습니다. 서버 설정을 확인하세요."
        except Exception:
            run.error = "측정 응답을 읽지 못했습니다."
        with self.lock:
            try:
                self._finish(run)
            finally:
                self.active = None

    def _finish(self, run):
        at = datetime.now().astimezone().isoformat()
        device = run.body.device
        board = self.store.get(device)
        if run.started_probe:
            board = self.store.identify(device, run.digest)
            board["connected"] = True
        elif not run.cancelled:
            board["connected"] = False
        status = "error"
        if run.cancelled:
            status = "cancelled"
            message = "진단을 중지했습니다."
            if run.restored and run.body.mode != "info":
                message = "진단을 중지했고 핀을 원래 상태로 돌렸습니다."
        elif run.error:
            message = self.redact(run.error)
            if run.error in (DISCONNECTED, TIMEOUT):
                board["connected"] = False
        elif not run.started_probe or run.restored is None or not isinstance(run.data, dict):
            message = DISCONNECTED
            board["connected"] = False
        else:
            try:
                _record(self.store, board, run, at)
                status = "success"
                message = "진단이 끝났습니다."
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                message = "측정값이 올바르지 않아 판정하지 못했습니다."
        if run.body.mode != "info" and run.restored is not True and run.started_probe:
            message += " 입력 복귀를 확인하지 못했습니다. 전원을 끄고 연결을 확인하세요."
            if status == "success":
                status = "error"
        summary = dict(
            id=run.id,
            mode=run.body.mode,
            status=status,
            message=message,
            restored=run.restored,
            at=at,
        )
        if status == "error" and run.error_code:
            summary["code"] = run.error_code
        if run.log:
            board["log"] = list(run.log)
        try:
            self.store.save(board, summary)
        except OSError:
            summary.update(
                status="error", message="기록을 저장하지 못했습니다. 저장 공간과 권한을 확인하세요."
            )

    def cancel(self):
        with self.lock:
            if not self.active:
                raise HTTPException(409, "실행 중인 진단이 없습니다.")
            self.active.cancelled = True
            self.active.progress.update(message="출력을 끄고 핀을 원래 상태로 돌리고 있어요.")
            self.active.stop.set()
            return {"id": self.active.id}

    def close(self):
        with self.lock:
            if self.active:
                self.active.cancelled = True
                self.active.stop.set()
        if self.worker:
            self.worker.join(timeout=REMOTE_STOP_SECONDS + 6)


@router.get("", include_in_schema=False)
def page() -> FileResponse:
    return FileResponse(ROOT / "static" / "pin_diag.html", headers={"Cache-Control": "no-cache"})


@router.get("/api/state")
def state(request: Request, device: str = "") -> dict:
    return request.app.state.pin_runner.state(device)


@router.get("/api/history")
def history(request: Request, device: str = "") -> list[dict]:
    return request.app.state.pin_runner.history(device)


@router.post("/api/run", status_code=202)
def run(request: Request, body: RunRequest) -> dict:
    return request.app.state.pin_runner.start(body)


@router.post("/api/cancel")
def cancel(request: Request) -> dict:
    return request.app.state.pin_runner.cancel()
