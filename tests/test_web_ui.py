import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread

from fastapi.testclient import TestClient

import rpi5_agent
from rpi5_agent.api import create_app
from rpi5_agent.config import Settings
from rpi5_agent.hw_collector import (
    CanCollectorBuffer,
    UartCollectorBuffer,
    create_collector_http_server,
)

STATIC_DIR = Path(rpi5_agent.__file__).resolve().parent / "static"
EXTERNAL_URL_RE = re.compile(r"https?://", re.IGNORECASE)


def _start_live_collector():
    now = datetime.now(UTC)
    ts = now - timedelta(milliseconds=30)
    can_buf = CanCollectorBuffer()
    can_buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 07"), dlc=8, rx_utc=ts)
    can_buf.record_frame(0x300, bytes.fromhex("A4 01 3A 00 00 01 00 07"), dlc=8, rx_utc=ts)
    can_buf.record_frame(0x340, bytes.fromhex("DC 05 3A 02 00 00 00 07"), dlc=8, rx_utc=ts)

    adapter_up = {
        "operstate": "UP",
        "can_state": "ERROR-ACTIVE",
        "bitrate_bps": 500000,
        "rx_packets": 100,
        "tx_packets": 10,
        "rx_errors": 0,
        "tx_errors": 0,
        "bus_errors": 0,
        "rx_dropped": 0,
        "rx_missed": 0,
    }
    server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=can_buf,
        uart_buffer=UartCollectorBuffer(discard_initial_partial=False),
        adapter_reader=lambda _iface: adapter_up,
        port_probe=lambda: False,
    )
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    worker.start()
    return server, worker, f"http://127.0.0.1:{server.server_port}"


def test_web_ui_root_and_static_assets_are_served():
    with TestClient(create_app(Settings(_env_file=None, llm_enabled=False))) as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "text/html" in root_resp.headers.get("content-type", "")
        assert "no-cache" in root_resp.headers.get("cache-control", "")
        for dom_id in (
            "theme-toggle",
            "auto-poll-toggle",
            "ai-analyze-btn",
            "event-log-list",
            "trend-canvas",
            "bench-gpio-panel",
            "gpio-backend-badge",
            "gpio-mux-extra-list",
            "pwm-divider-confirm",
            "gpio-preview-toggle",
            "active-diag-panel",
            "active-diag-target",
            "active-diag-btn-identity_boot",
            "active-diag-btn-can_health",
            "active-diag-btn-fan_hw_selfcheck",
            "active-diag-btn-all",
            "board-b-vs",
            "ai-manual-refs-box",
            "ai-manual-refs-list",
        ):
            assert f'id="{dom_id}"' in root_resp.text
        assert "/static/styles.css?v=0.1.9" in root_resp.text
        assert "/static/app.js?v=0.1.9" in root_resp.text
        assert "pamout" not in root_resp.text.lower()

        css_resp = client.get("/static/styles.css")
        assert css_resp.status_code == 200
        assert "text/css" in css_resp.headers.get("content-type", "")
        assert '[data-theme="light"]' in css_resp.text

        js_resp = client.get("/static/app.js")
        assert js_resp.status_code == 200
        assert "javascript" in js_resp.headers.get("content-type", "")

        diag_resp = client.post("/diagnose", json={"scenario": "healthy"})
        assert diag_resp.status_code == 200
        assert diag_resp.json()["mode"] == "fixture"


def test_web_ui_assets_are_packaged_and_offline_self_contained():
    expected_files = ("index.html", "styles.css", "app.js")
    for filename in expected_files:
        file_path = STATIC_DIR / filename
        assert file_path.is_file(), f"Missing packaged static asset: {file_path}"
        content = file_path.read_text(encoding="utf-8")
        assert not EXTERNAL_URL_RE.search(content), (
            f"External URL dependency found in offline web asset: {filename}"
        )


def test_web_ui_coexists_with_live_aide_ecu_mode():
    server, worker, base_url = _start_live_collector()
    try:
        settings = Settings(
            _env_file=None,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            collector_base_url=base_url,
            llm_enabled=False,
        )
        with TestClient(create_app(settings)) as client:
            assert client.get("/").status_code == 200
            caps = client.get("/capabilities").json()
            assert caps["mode"] == "live"
            assert caps["assessment_specification_id"] == "aide-ecu-v1"
            diag = client.post("/diagnose", json={}).json()
            assert diag["mode"] == "live"
            assert {item["code"] for item in diag["findings"]} == {
                "LOCAL_ADAPTER_ACTIVE",
                "A_FAN_CMD_FRESH",
                "A_THERMAL_STATUS_FRESH",
                "B_FAN_STATUS_FRESH",
            }
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
