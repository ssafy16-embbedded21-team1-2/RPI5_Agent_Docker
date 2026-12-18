import json
from pathlib import Path
from threading import Thread

from fastapi.testclient import TestClient

from rpi5_agent.api import create_app
from rpi5_agent.audit_log import DiagJsonlLogger
from rpi5_agent.config import Settings
from rpi5_agent.hw_collector import (
    CanCollectorBuffer,
    CollectorActiveDiagConfig,
    UartCollectorBuffer,
    create_collector_http_server,
)
from rpi5_agent.models import Diagnosis, Finding, Scenario, ToolResult


def _sample_diagnosis(
    *,
    req_id: str,
    scenario: Scenario = Scenario.HEALTHY,
    severity: str = "info",
    code: str = "ALL_OK",
    fan_state: int = 2,
) -> Diagnosis:
    return Diagnosis(
        request_id=req_id,
        mode="live",
        assessment_specification_id="aide-ecu-v1",
        scenario=scenario,
        evidence=[
            ToolResult(
                tool="can.capture",
                target="b_fan_status",
                status="ok",
                source="live_can",
                validity="valid",
                freshness="fresh",
                data={"fan_state": fan_state, "duty_actual": 60},
            )
        ],
        findings=[Finding(code=code, severity=severity, message="점검 메시지")],  # type: ignore[arg-type]
        summary="[실측 데이터]\n관측: 정상 동작 중",
    )


def test_audit_log_creation_and_recent_endpoint(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            _env_file=None,
            evidence_provider="fixture",
            diag_log_enabled=True,
            diag_log_dir=str(tmp_path),
            diag_log_mode="all",
        )
    )
    with TestClient(app) as client:
        caps = client.get("/capabilities").json()
        assert caps["diag_log_enabled"] is True
        assert caps["diag_log_mode"] == "all"
        assert caps["diag_log_max_bytes"] == 5 * 1024 * 1024
        assert caps["diag_log_backup_count"] == 5
        assert caps["diag_log_writable"] is True

        r1 = client.post("/diagnose", json={"scenario": "bms_timeout"})
        r2 = client.post("/diagnose", json={"scenario": "healthy"})
        assert r1.status_code == 200
        assert r2.status_code == 200

        recent = client.get("/logs/recent?limit=10")
        assert recent.status_code == 200
        body = recent.json()
        assert body["enabled"] is True
        assert body["writable"] is True
        assert body["count"] == 2
        assert [rec["scenario"] for rec in body["records"]] == ["healthy", "bms_timeout"]
        assert body["records"][0]["event_type"] == "diagnose"

    log_file = tmp_path / "diagnostics.jsonl"
    assert log_file.is_file()
    raw_lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 2
    assert "원인" in raw_lines[0] or "관측" in raw_lines[0]

    # Also verify POST /diag/active logs event_type="active_diag".
    def fake_exchanger(
        iface: str, *, tx_can_id: int, rx_can_id: int, tx_frame: bytes, timeout_ms: float
    ) -> dict:
        del iface, tx_can_id, rx_can_id, tx_frame, timeout_ms
        return {"status": "ok", "response_hex": "0100070004320403"}

    collector = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=CanCollectorBuffer(),
        uart_buffer=UartCollectorBuffer(discard_initial_partial=False),
        adapter_reader=lambda _iface: {"operstate": "UP", "can_state": "ERROR-ACTIVE"},
        port_probe=lambda: False,
        active_diag_spec=CollectorActiveDiagConfig(enabled=True),
        active_diag_exchanger=fake_exchanger,
    )
    thread = Thread(target=collector.serve_forever, daemon=True)
    thread.start()
    try:
        live_app = create_app(
            Settings(
                _env_file=None,
                evidence_provider="http_collector",
                collector_base_url=f"http://127.0.0.1:{collector.server_port}",
                live_specification="aide_ecu",
                active_diag_enabled=True,
                diag_log_enabled=True,
                diag_log_dir=str(tmp_path),
            )
        )
        with TestClient(live_app) as client:
            active_resp = client.post(
                "/diag/active", json={"target": "board_b", "diag_item": "identity_boot"}
            )
            assert active_resp.status_code == 200
            recent = client.get("/logs/recent?limit=5").json()
            assert recent["records"][0]["event_type"] == "active_diag"
            assert recent["records"][0]["target"] == "board_b"
            assert recent["records"][0]["diag_item"] == "identity_boot"
    finally:
        collector.shutdown()
        collector.server_close()
        thread.join(timeout=2)


def test_audit_log_rotation_and_cross_file_read(tmp_path: Path) -> None:
    logger = DiagJsonlLogger(
        enabled=True,
        log_dir=tmp_path,
        max_bytes=1024,
        backup_count=2,
        mode="all",
    )
    try:
        for idx in range(15):
            assert logger.record_diagnosis(_sample_diagnosis(req_id=f"req-{idx:02d}")) is True

        assert (tmp_path / "diagnostics.jsonl").is_file()
        assert (tmp_path / "diagnostics.jsonl.1").is_file()
        assert (tmp_path / "diagnostics.jsonl.2").is_file()
        assert not (tmp_path / "diagnostics.jsonl.3").exists()

        recent = logger.read_recent(limit=20)
        ids = [item["request_id"] for item in recent]
        assert ids == ["req-14", "req-13", "req-12"]
        rotated_lines = (tmp_path / "diagnostics.jsonl.1").read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["request_id"] for line in rotated_lines] == ["req-13"]
    finally:
        logger.close()


def test_audit_log_changes_and_alerts_dedup_and_repeat(tmp_path: Path) -> None:
    now = [0.0]
    logger = DiagJsonlLogger(
        enabled=True,
        log_dir=tmp_path,
        mode="changes_and_alerts",
        repeat_interval_seconds=60.0,
        clock=lambda: now[0],
    )
    try:
        healthy = _sample_diagnosis(req_id="h-1", severity="info", code="ALL_OK", fan_state=2)
        assert logger.record_diagnosis(healthy, use_llm=False) is True
        now[0] = 10.0
        assert logger.record_diagnosis(healthy, use_llm=False) is False
        now[0] = 120.0
        assert logger.record_diagnosis(healthy, use_llm=False) is False
        assert logger.record_diagnosis(healthy, use_llm=True) is True

        now[0] = 130.0
        alert = _sample_diagnosis(
            req_id="e-1",
            scenario=Scenario.BMS_TIMEOUT,
            severity="error",
            code="BOARD_B_FAILSAFE_ACTIVE",
            fan_state=5,
        )
        assert logger.record_diagnosis(alert, use_llm=False) is True
        now[0] = 150.0
        assert logger.record_diagnosis(alert, use_llm=False) is False
        now[0] = 190.0
        assert logger.record_diagnosis(alert, use_llm=False) is True

        records = logger.read_recent(limit=10)
        assert len(records) == 4
    finally:
        logger.close()


def test_audit_log_fail_open_when_unwritable(tmp_path: Path) -> None:
    blocked_dir = tmp_path / "existing_file"
    blocked_dir.write_text("occupied", encoding="utf-8")

    app = create_app(
        Settings(
            _env_file=None,
            evidence_provider="fixture",
            diag_log_enabled=True,
            diag_log_dir=str(blocked_dir),
        )
    )
    with TestClient(app) as client:
        caps = client.get("/capabilities").json()
        assert caps["diag_log_enabled"] is True
        assert caps["diag_log_writable"] is False

        resp = client.post("/diagnose", json={"scenario": "bms_timeout"})
        assert resp.status_code == 200

        recent = client.get("/logs/recent").json()
        assert recent["writable"] is False
        assert recent["count"] == 0
        assert recent["records"] == []
