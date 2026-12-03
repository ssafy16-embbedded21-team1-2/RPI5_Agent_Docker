import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread

import pytest
from fastapi.testclient import TestClient

from rpi5_agent.api import create_app
from rpi5_agent.config import Settings
from rpi5_agent.hw_collector import (
    CanCollectorBuffer,
    UartCollectorBuffer,
    create_collector_http_server,
)

ROOT = Path(__file__).resolve().parent.parent
SIM_PATH = ROOT / "scripts" / "vcan_phase2_sim.py"


def load_sim_module():
    spec = importlib.util.spec_from_file_location("vcan_phase2_sim", SIM_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("scheme", ["pjt20", "board_b"])
def test_all_vcan_phase2_sim_scenarios_trigger_expected_findings(scheme):
    sim = load_sim_module()
    can_buf = CanCollectorBuffer(can_id_scheme=scheme)
    server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=can_buf,
        uart_buffer=UartCollectorBuffer(discard_initial_partial=False),
        adapter_reader=lambda _iface: {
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
        },
        port_probe=lambda: False,
    )
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    worker.start()

    try:
        settings = Settings(
            _env_file=None,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            aide_can_id_scheme=scheme,
            collector_base_url=f"http://127.0.0.1:{server.server_port}",
            llm_enabled=False,
        )
        alive_cf = 1
        with TestClient(create_app(settings)) as client:
            for name, scenario in sim.SCENARIOS.items():
                frozen_th = alive_cf
                now = datetime.now(UTC)
                for idx in range(5):
                    ts = now - timedelta(milliseconds=(5 - idx) * 10)
                    alive_th = frozen_th if scenario.freeze_a_thermal_alive else alive_cf
                    for can_id, payload in sim.encode_scenario_frames(
                        scenario, alive_cmd_fan=alive_cf, alive_thermal=alive_th
                    ):
                        can_buf.record_frame(can_id, payload, dlc=8, rx_utc=ts)
                    alive_cf = (alive_cf + 1) & 0xFF

                diag = client.post("/diagnose", json={"use_llm": False}).json()
                actual = {item["code"] for item in diag["findings"]}
                missing = [code for code in scenario.expected_findings if code not in actual]
                assert not missing, f"{name} ({scheme}) missing {missing}; got {actual}"
                assert not any(code.endswith("_INVALID") for code in actual)
                assert not any(code.endswith("_MISSING") for code in actual)

            # Confirm ALIVE_FROZEN clears once normal incrementing telemetry resumes.
            now = datetime.now(UTC)
            for idx in range(2):
                ts = now - timedelta(milliseconds=(2 - idx) * 10)
                for can_id, payload in sim.encode_scenario_frames(
                    sim.SCENARIOS["normal"], alive_cmd_fan=alive_cf, alive_thermal=alive_cf
                ):
                    can_buf.record_frame(can_id, payload, dlc=8, rx_utc=ts)
                alive_cf = (alive_cf + 1) & 0xFF
            recovered = client.post("/diagnose", json={"use_llm": False}).json()
            recovered_codes = {item["code"] for item in recovered["findings"]}
            assert "A_THERMAL_STATUS_FRESH" in recovered_codes
            assert "A_THERMAL_STATUS_ALIVE_FROZEN" not in recovered_codes
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
