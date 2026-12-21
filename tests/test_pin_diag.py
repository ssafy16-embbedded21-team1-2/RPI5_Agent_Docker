"""Test the actual subprocess boundary without connecting to hardware."""

import json
import os
import sys
import time

import pytest
from fastapi.testclient import TestClient

from rpi5_agent import pin_diag
from rpi5_agent.api import create_app
from rpi5_agent.config import Settings
from rpi5_agent.pin_store import PinStore

API = "/pin-diag/api/"
DESTINATION = "private-bench.invalid"
KEY = "private-test-file"


def _client(tmp_path, **overrides):
    return TestClient(
        create_app(Settings(_env_file=None, pin_diag_state_dir=str(tmp_path), **overrides))
    )


def _start(client, device="pi", mode="info", **fields):
    response = client.post(API + "run", json={"device": device, "mode": mode, **fields})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def _state(client, device="pi"):
    response = client.get(API + "state", params={"device": device})
    assert response.is_success
    assert DESTINATION not in response.text and KEY not in response.text
    return response.json()


def _wait(client, device="pi"):
    worker = client.app.state.pin_runner.worker
    worker.join(timeout=5)
    assert not worker.is_alive()
    return _state(client, device)


@pytest.fixture
def stub(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("POSIX ssh stub requires Unix")
    ssh = tmp_path / "ssh"
    ssh.write_text("""#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path
root=Path(__file__).parent
if sys.argv[-1].startswith("kill "):
    (root/"signal").write_text(json.dumps(sys.argv[1:]))
    sys.exit(1 if os.getenv("REFUSED") else 0)
(root/"args").write_text(json.dumps(sys.argv[1:]))
bundle=sys.stdin.buffer.read()
(root/"stdin").write_bytes(bundle)
compile(bundle,"<bundle>","exec")
def emit(kind,**fields):
    print(json.dumps(dict(type=kind,**fields)),flush=True)
def cleanup(*args):
    (root/"stopped").touch()
    if not os.getenv("DROP_END"):
        emit("end",restored=True)
    sys.exit(0)
signal.signal(signal.SIGTERM,cleanup)
if "FAILURE" in os.environ:
    print(os.environ["FAILURE"],sys.argv[1:],file=sys.stderr)
    sys.exit(255)
emit("start",device_hash=os.getenv("DIGEST","a"*12),pid=json.loads(os.getenv("PROBE_PID","3986741")))
print(sys.argv[-2])
print("separate text")
emit("phase",message="측정 중")
emit("progress",done=4,total=16)
if os.getenv("HOLD"):
    while os.getenv("DROP_END") or not (root/"signal").exists():
        time.sleep(.01)
    emit("error",code="cancelled",message="진단을 중지했어요.")
    emit("end",restored=True)
elif os.getenv("DETECTED"):
    emit("result",data={"header":"jig","header_detected":True,"mcp":True,
                        "pins":{"10":{"up":"hi","down":"hi"}}})
    emit("end",restored=True)
elif os.getenv("I2C_OFF"):
    emit("error",code="i2c_off",message="I²C 통신이 꺼져 있어요.")
    emit("end",restored=True)
elif os.getenv("JIG_RESULT"):
    emit("result",data=json.loads(os.environ["JIG_RESULT"]))
    emit("end",restored=True)
elif not os.getenv("INCOMPLETE"):
    emit("result",data={"model":os.getenv("BOARD","Pi"),"serial":"never-show"})
    emit("end",restored=True)
""")
    ssh.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return dict(pin_diag_runner="ssh", pin_diag_ssh_target=DESTINATION, pin_diag_ssh_key=KEY)


def test_page_content_type_and_confirm(tmp_path):
    with _client(tmp_path) as client:
        page = client.get("/pin-diag")
        assert page.headers["cache-control"] == "no-cache" and "핀 진단" in page.text
        for path in (API + "run", API + "cancel", "/pin-diag/chat"):
            assert client.post(path, content="{}").status_code == 415
            assert (
                client.post(path, json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code
                == 403
            )
        for mode in ("cli", "jig", "pins"):
            body = {"device": "pi3", "mode": mode}
            assert client.post(API + "run", json=body).status_code == 400
            assert client.post(API + "run", json={**body, "confirm": 1}).status_code == 422
        for bad in (
            {"mode": "cli && other"},
            {"header": "other"},
            {"scenario": "open:999"},
            {"scenario": "open:031+031"},
            {"scenario": "open:031+999"},
        ):
            response = client.post(API + "run", json={"mode": "info", "device": "pi3", **bad})
            assert response.status_code in (400, 422)
        assert client.get(API + "state?device=unknown").status_code == 404
        assert client.post(API + "cancel", json={}).status_code == 409


def test_ssh_bundle_and_history(tmp_path, stub):
    with _client(tmp_path, **stub) as client:
        job = _start(client)
        state = _wait(client)
        assert state["latest"]["id"] == job and state["latest"]["status"] == "success"
        assert state["connected"] and state["info"]["model"] == "Pi"
        assert state["devices"] == [dict(id="pi", label="Raspberry Pi")]
        assert "never-show" not in str(state)
        assert len(state["pins"]) == 40
        assert client.get(API + "history").json() == [state["latest"]]
        assert json.loads((tmp_path / "args").read_text()) == [
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-i",
            KEY,
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=10",
            DESTINATION,
            "exec timeout -k 5s 300s python3 -B -u -",
        ]
        bundle = (tmp_path / "stdin").read_text()
        for name in ("pin_probe", "jig_v6"):
            assert repr((pin_diag.ROOT / f"pi/{name}.py").read_bytes()) in bundle
        assert "probe.main('info', 'empty')" in bundle and DESTINATION not in bundle
        record = (tmp_path / "boards.json").read_text()
        assert "separate text" in record and "separate text" not in str(state)
        assert all(value not in record for value in (DESTINATION, KEY, "never-show"))


@pytest.mark.skipif(sys.platform == "win32", reason="pin_probe local runner requires POSIX")
def test_local_stdin_bootstrap_info_only(tmp_path, monkeypatch):
    # Execute only the read-only information mode on the test PC. No GPIO access.
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    with _client(tmp_path, pin_diag_runner="local") as client:
        _start(client)
        state = _wait(client)
        assert state["latest"]["status"] == "success" and state["info"]["python"]
        assert "serial" not in state["info"] and "hostname" not in state["info"]


def _start_held_cli(client):
    job = _start(client, mode="cli", header="jig", confirm=True)
    deadline = time.monotonic() + 3
    while not (running := _state(client)["running"])["done"]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert (running["message"], running["done"], running["total"]) == ("측정 중", 4, 16)
    assert "pid" not in running
    return job


def test_progress_cancel_and_lock(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("HOLD", "1")
    with _client(tmp_path, **stub) as client:
        job = _start_held_cli(client)
        assert client.post(API + "run", json={"mode": "info", "device": "pi"}).status_code == 409
        assert client.post(API + "cancel", json={}).json()["id"] == job
        state = _wait(client)
        assert state["running"] is None and state["latest"]["status"] == "cancelled"
        assert state["latest"]["restored"] and not (tmp_path / "stopped").exists()
        assert state["latest"]["message"] == "진단을 중지했고 핀을 원래 상태로 돌렸습니다."
        args = json.loads((tmp_path / "args").read_text())
        assert json.loads((tmp_path / "signal").read_text()) == [*args[:-1], "kill -TERM 3986741"]
        for record in (
            state,
            client.get(API + "history").text,
            (tmp_path / "boards.json").read_text(),
        ):
            assert "pid" not in str(record) and "3986741" not in str(record)
        assert "probe.main('cli', 'jig')" in (tmp_path / "stdin").read_text()


@pytest.mark.parametrize("pid", [None, True, 1, -1, 0, 2.5, 99999999, "22 && echo invalid"])
def test_invalid_pid_does_not_send_a_remote_signal(tmp_path, stub, monkeypatch, pid):
    monkeypatch.setenv("HOLD", "1")
    monkeypatch.setenv("DROP_END", "1")
    monkeypatch.setenv("PROBE_PID", json.dumps(pid))
    with _client(tmp_path, **stub) as client:
        _start_held_cli(client)
        client.post(API + "cancel", json={})
        assert "입력 복귀를 확인하지 못했습니다" in _wait(client)["latest"]["message"]
        assert (tmp_path / "stopped").exists() and not (tmp_path / "signal").exists()


@pytest.mark.parametrize("refused", [True, False])
def test_stop_without_confirmation_warns_after_fallback(tmp_path, stub, monkeypatch, refused):
    monkeypatch.setenv("HOLD", "1")
    monkeypatch.setenv("DROP_END", "1")
    if refused:
        monkeypatch.setenv("REFUSED", "1")
    assert pin_diag.REMOTE_STOP_SECONDS == 8
    monkeypatch.setattr(pin_diag, "REMOTE_STOP_SECONDS", 0.5)
    with _client(tmp_path, **stub) as client:
        _start_held_cli(client)
        client.post(API + "cancel", json={})
        latest = _wait(client)["latest"]
        assert (tmp_path / "signal").exists() and (tmp_path / "stopped").exists()
        assert latest["restored"] is None and "입력 복귀를 확인하지 못했습니다" in latest["message"]


@pytest.mark.skipif(sys.platform == "win32", reason="pin_probe local runner requires POSIX")
def test_local_stop_reads_end_without_ssh(tmp_path, stub, monkeypatch):
    # Run the same stub in place of the local interpreter. Never run a real GPIO test.
    interpreter = tmp_path / "python3"
    script = (tmp_path / "ssh").read_text().split("\n", 1)[1]
    interpreter.write_text(f"#!{sys.executable}\n" + script)
    interpreter.chmod(0o700)
    monkeypatch.setenv("HOLD", "1")
    with _client(tmp_path, pin_diag_runner="local") as client:
        _start_held_cli(client)
        client.post(API + "cancel", json={})
        latest = _wait(client)["latest"]
        assert latest["restored"] and "원래 상태로 돌렸습니다" in latest["message"]
        assert (tmp_path / "stopped").exists() and not (tmp_path / "signal").exists()


def test_header_detection_and_i2c_off_reach_browser(tmp_path, stub, monkeypatch):
    with _client(tmp_path, **stub) as client:
        monkeypatch.setenv("DETECTED", "1")
        _start(client, mode="cli", confirm=True)
        state = _wait(client)
        assert state["cli"]["header"] == "jig" and state["cli"]["header_detected"]
        assert state["pins"][18]["status"] == "suspect"
        monkeypatch.delenv("DETECTED")
        monkeypatch.setenv("I2C_OFF", "1")
        _start(client, mode="jig", confirm=True)
        latest = _wait(client)["latest"]
        assert latest["code"] == "i2c_off" and "I²C" in latest["message"]


def test_timeout_and_proven_hash(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("HOLD", "1")
    with _client(tmp_path, **stub, pin_diag_run_timeout_seconds=0.5) as client:
        with monkeypatch.context() as patch:
            patch.setitem(pin_diag.MODEL, "script_sha256", "0" * 64)
            response = client.post(API + "run", json={"device": "pi", "mode": "info"})
            assert response.status_code == 409 and "검증본" in response.text
            assert not (tmp_path / "stdin").exists()
        _start(client)
        assert "시간 초과" in _wait(client)["latest"]["message"]
        assert (tmp_path / "stopped").exists()


@pytest.mark.parametrize(
    ("failure", "notice"),
    [
        ("Connection refused", "꺼졌"),
        ("Permission denied", "인증"),
        ("Host key verification failed", "호스트 키"),
        ("Connection timed out", "시간 초과"),
        ("Connection closed", "끊겼"),
        ("Connection reset by peer", "끊겼"),
    ],
)
def test_ssh_errors_preserve_last_info(tmp_path, stub, monkeypatch, failure, notice):
    with _client(tmp_path, **stub) as client:
        _start(client)
        info = _wait(client)["info"]
        monkeypatch.setenv("FAILURE", failure)
        _start(client)
        state = _wait(client)
        assert state["info"] == info and not state["connected"]
        assert notice in state["latest"]["message"] and failure not in str(state)
        assert KEY not in client.get(API + "history").text


def test_new_board_same_label_restart_and_broken_file(tmp_path, stub, monkeypatch):
    targets = [dict(id="bench", label="테스트", ssh=DESTINATION, key=KEY)]
    monkeypatch.setenv("PIN_DIAG_TARGETS", json.dumps(targets))
    with _client(tmp_path, **stub) as client:
        _start(client, "bench")
        first = _wait(client, "bench")
        assert first["devices"] == [dict(id="bench", label="테스트")]
    with _client(tmp_path, **stub) as client:
        assert _state(client, "bench") == first
        monkeypatch.setenv("DIGEST", "b" * 12)
        monkeypatch.setenv("BOARD", "New board")
        _start(client, "bench")
        second = _wait(client, "bench")
        assert second["info"]["model"] == "New board" and second["chat_id"] != first["chat_id"]
        assert len(client.get(API + "history?device=bench").json()) == 1
        monkeypatch.setenv("DIGEST", "a" * 12)
        monkeypatch.setenv("INCOMPLETE", "1")
        _start(client, "bench")
        again = _wait(client, "bench")
        assert again["chat_id"] == first["chat_id"] and again["info"] == first["info"]
        assert "끊겼" in again["latest"]["message"]
    (tmp_path / "boards.json").write_text("{invalid")
    with _client(tmp_path, **stub) as client:
        assert not _state(client, "bench")["info"]
        assert next(tmp_path.glob("boards.broken-*.json")).read_text() == "{invalid"


def test_limits_and_separate_examples(tmp_path):
    store = PinStore(str(tmp_path), False)
    board = store.identify("test", "a" * 12)
    for i in range(55):
        store.save(board, {"id": i})
    assert [s["id"] for s in PinStore(str(tmp_path), False).get("test")["history"]] == list(
        range(54, 4, -1)
    )
    assert not PinStore(str(tmp_path), True).get("test")["history"]


@pytest.mark.parametrize("status", ["unknown", "ok", "suspect", "fault"])
def test_same_status_prefers_jig_even_when_cli_is_newer(status):
    cli = dict(status=status, reason="안쪽 검사", evidence=["CLI"], at="2026-12-20T12:00:00")
    jig = dict(status=status, reason="신호 검사", evidence=["지그"], at="2026-12-19T12:00:00")
    pin = pin_diag._pins({"cli_pins": {"10": cli}, "jig_pins": {"10": jig}})[18]
    assert pin["cli"] == cli and pin["jig"] == jig
    assert all(pin[key] == value for key, value in jig.items())


def test_select_readings_survive_ssh_for_jig_and_pins(tmp_path, stub, monkeypatch):
    data = pin_diag._example(pin_diag.RunRequest(device="pi", mode="jig", scenario="open:134"))
    data["select"]["L1"][3] = [3, 8]
    monkeypatch.setenv("JIG_RESULT", json.dumps(data))
    with _client(tmp_path, **stub) as client:
        for mode, key in (("jig", "jig"), ("pins", "pin_result")):
            _start(client, mode=mode, confirm=True)
            state = _wait(client)
            assert state["latest"]["status"] == "success"
            assert state[key]["select"] == data["select"]


def test_fake_select_uses_control_paths():
    def readings(scenario):
        body = pin_diag.RunRequest(device="pi3", mode="jig", scenario=scenario)
        return pin_diag._example(body)["select"]

    assert readings("ok") == readings("no_mcp") == readings("open:134+125") == {}
    for scenario, hits in (
        ("open:031", set()),
        ("pi5_faults", set()),
        ("open:134+036", {("L1", 3)}),
        ("open:121", {("L2", 0), ("R2", 0)}),
        ("open:138+142", {("R1", 2), ("R2", 1)}),
    ):
        assert readings(scenario) == {
            mux: [[6 if (mux, bit) in hits else 0, 16] for bit in range(4)]
            for mux in ("L1", "L2", "R1", "R2")
        }


def test_two_devices_and_worst_method(tmp_path, monkeypatch):
    monkeypatch.setattr(pin_diag, "FAKE_INTERVAL", 0)
    with _client(tmp_path) as client:

        def measure(device, mode, scenario="ok"):
            _start(client, device, mode, scenario=scenario, confirm=True)
            state = _wait(client, device)
            assert state["latest"]["status"] == "success"
            return state

        unknown = _state(client, "pi5")
        assert [d["id"] for d in unknown["devices"]] == ["pi3", "pi5"]
        assert sum(p["status"] == "unknown" for p in unknown["pins"]) == 28
        assert sum(p["status"] == "na" for p in unknown["pins"]) == 12
        command = {"device": "pi5", "mode": "pins", "confirm": True}
        assert client.post(API + "run", json=command).status_code == 409
        measure("pi3", "info")
        measure("pi3", "jig")
        assert measure("pi5", "jig", "no_mcp")["jig"]["status"] == "control"
        assert client.post(API + "run", json=command).status_code == 409
        assert len(measure("pi5", "jig", "open:130")["jig"]["suspect"]) == 2
        assert measure("pi5", "jig", "open:031")["jig"]["confirmed"][0]["id"] == "031"
        for pair in ("031+069", "131+068"):
            jig = measure("pi5", "jig", "open:" + pair)["jig"]
            assert {link["id"] for link in jig["confirmed"]} == set(pair.split("+"))
        assert measure("pi5", "jig", "swap:031+032")["jig"]["status"] == "fault"
        jig = measure("pi5", "jig", "pi5_faults")["jig"]
        assert jig["status"] == "ok" and jig["pin_notes"] == {"12": "low"}
        assert jig["excluded"] == {"10": "hi"}
        assert "baseline" not in client.app.state.pin_runner.store.get("pi5")
        faulty = measure("pi5", "pins", "pi5_faults")["pins"]
        assert [p["gpio"] for p in faulty if p["status"] == "fault"] == [10, 12]
        assert "Pi 3" in str(faulty[18]["evidence"]) and "500" in str(faulty[31]["evidence"])
        assert all("전원으로 실제" in faulty[i]["reason"] for i in (0, 38))
        merged = measure("pi5", "cli")["pins"]
        for i in (18, 31):
            assert merged[i]["cli"]["status"] == "ok" and merged[i]["status"] == "fault"
            assert merged[i]["at"] == faulty[i]["at"] and merged[i]["at"] < merged[i]["cli"]["at"]
        assert not _state(client, "pi3")["pin_result"]


def test_pins_run_rejudges_jig_instead_of_blaming_pins(tmp_path, monkeypatch):
    # 실물에서 지그 점검 뒤 #134를 빼고 핀 진단만 했더니 멀쩡한 핀 24개가 의심으로 나왔다.
    monkeypatch.setattr(pin_diag, "FAKE_INTERVAL", 0)
    with _client(tmp_path) as client:

        def check(mode, scenario):
            _start(client, "pi3", mode, confirm=True, scenario=scenario)
            state = _wait(client, "pi3")
            found = [c["id"] for c in state["jig"]["confirmed"]]
            return state["jig"]["status"], found, {p["status"] for p in state["pins"]}

        assert check("jig", "ok")[:2] == ("ok", [])
        status, found, pins = check("pins", "open:134")
        assert (status, found) == ("fault", ["134"])
        assert not pins & {"fault", "suspect"}
        assert check("pins", "ok")[:2] == ("ok", [])
        assert check("pins", "no_mcp")[0] == "control"


@pytest.mark.parametrize("condition", ["stuck", "delayed"])
def test_partial_check_does_not_create_or_replace_baseline(tmp_path, monkeypatch, condition):
    monkeypatch.setattr(pin_diag, "FAKE_INTERVAL", 0)
    sample = pin_diag._example(pin_diag.RunRequest(device="pi5", mode="jig", scenario="pi5_faults"))
    if condition == "stuck":
        sample["fails_low"] = "0"
    else:
        sample["skipped"] = "0"
        sample["excluded"] = {}
        sample["fails_low"] = format(
            sum(1 << i for i, route in enumerate(pin_diag.MODEL["routes"]) if route[0] == 12), "x"
        )
    with _client(tmp_path) as client:

        def check():
            _start(client, "pi5", "jig", confirm=True)
            assert _wait(client, "pi5")["jig"]["status"] == "ok"
            return client.app.state.pin_runner.store.get("pi5").get("baseline")

        with monkeypatch.context() as patch:
            patch.setattr(pin_diag, "_example", lambda _: sample)
            assert check() is None
        baseline = check()
        assert baseline
        monkeypatch.setattr(pin_diag, "_example", lambda _: sample)
        assert check() == baseline
