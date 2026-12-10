import json
import threading
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from rpi5_agent.api import create_app
from rpi5_agent.assessment import evaluate_live_aide_ecu
from rpi5_agent.config import Settings
from rpi5_agent.evidence_summary import build_model_payload
from rpi5_agent.hw_collector import (
    GPIO_PROBE_SLOTS,
    CanCollectorBuffer,
    UartCollectorBuffer,
    create_collector_http_server,
    read_gpio_probe_slots,
)
from rpi5_agent.models import DiagnosticProfile, Scenario, ToolCall, ToolError, ToolResult
from rpi5_agent.specification import AIDE_ECU_SPECIFICATION
from rpi5_agent.tools.collection import BENCH_READ_TOOLS, PRODUCT_READ_TOOLS, collect_evidence
from rpi5_agent.tools.live_provider import HttpHardwareProvider


def _healthy_can_evidence(
    *,
    thermal_missing: bool = False,
    a_fault_flags: int = 0x00,
    fan_state: int = 2,
    fault_code: int = 0x00,
    fan_rpm: int = 1500,
) -> list[ToolResult]:
    results = [
        ToolResult(
            tool="can.bus_state",
            target="can0",
            status="ok",
            source="live_can",
            transport="socketcan",
            schema_version=AIDE_ECU_SPECIFICATION.id,
            validity="valid",
            freshness="fresh",
            data={
                "state": "active",
                "operstate": "UP",
                "can_state": "ERROR-ACTIVE",
                "rx_errors": 0,
                "tx_errors": 0,
                "bus_errors": 0,
            },
        ),
        ToolResult(
            tool="can.capture",
            target="a_fan_cmd",
            status="ok",
            source="live_can",
            origin_ecu="board_a",
            transport="socketcan",
            schema_version=AIDE_ECU_SPECIFICATION.id,
            validity="valid",
            freshness="fresh",
            data={
                "can_id": "0x100",
                "frame_count_in_window": 10,
                "valid_frame_count_in_window": 10,
                "invalid_frame_count_in_window": 0,
                "sequence_gap_count": 0,
                "consecutive_frozen_count": 0,
                "age_ms": 20.0,
                "duty_target": 80,
            },
        ),
        ToolResult(
            tool="can.capture",
            target="b_fan_status",
            status="ok",
            source="live_can",
            origin_ecu="board_b",
            transport="socketcan",
            schema_version=AIDE_ECU_SPECIFICATION.id,
            validity="valid",
            freshness="fresh",
            data={
                "can_id": "0x340",
                "frame_count_in_window": 10,
                "valid_frame_count_in_window": 10,
                "invalid_frame_count_in_window": 0,
                "sequence_gap_count": 0,
                "consecutive_frozen_count": 0,
                "age_ms": 20.0,
                "fan_rpm": fan_rpm,
                "duty_actual": 80,
                "fan_state": fan_state,
                "fault_code": fault_code,
            },
        ),
    ]
    if thermal_missing:
        results.append(
            ToolResult(
                tool="can.capture",
                target="a_thermal_status",
                status="ok",
                source="live_can",
                origin_ecu="board_a",
                transport="socketcan",
                schema_version=AIDE_ECU_SPECIFICATION.id,
                validity="unknown",
                freshness="unknown",
                data={
                    "can_id": "0x300",
                    "frame_count_in_window": 0,
                    "valid_frame_count_in_window": 0,
                    "invalid_frame_count_in_window": 0,
                    "sequence_gap_count": 0,
                    "consecutive_frozen_count": 0,
                },
            )
        )
    else:
        results.append(
            ToolResult(
                tool="can.capture",
                target="a_thermal_status",
                status="ok",
                source="live_can",
                origin_ecu="board_a",
                transport="socketcan",
                schema_version=AIDE_ECU_SPECIFICATION.id,
                validity="valid",
                freshness="fresh",
                data={
                    "can_id": "0x300",
                    "frame_count_in_window": 10,
                    "valid_frame_count_in_window": 10,
                    "invalid_frame_count_in_window": 0,
                    "sequence_gap_count": 0,
                    "consecutive_frozen_count": 0,
                    "age_ms": 20.0,
                    "temp_degc": 42.0 if not (a_fault_flags & 0x01) else None,
                    "temp_valid": not bool(a_fault_flags & 0x01),
                    "duty_target": 80,
                    "a_state": 1,
                    "thermal_state": 3 if (a_fault_flags & 0x01) else 0,
                    "fault_flags": a_fault_flags,
                },
            )
        )
    return results


def test_settings_bench_gpio_slots_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    default = Settings()
    assert default.bench_gpio_slots == ()
    assert default.bench_gpio_window_ms == 1000
    assert "gpio.read_signals" in BENCH_READ_TOOLS
    assert "gpio.read_signals" not in PRODUCT_READ_TOOLS

    monkeypatch.setenv("BENCH_GPIO_SLOTS", " hall_pulse , board_a_heartbeat,hall_pulse ")
    monkeypatch.setenv("BENCH_GPIO_WINDOW_MS", "500")
    parsed = Settings()
    assert parsed.bench_gpio_slots == ("hall_pulse", "board_a_heartbeat")
    assert parsed.bench_gpio_window_ms == 500

    with pytest.raises(ValidationError):
        Settings(bench_gpio_slots=("unknown_slot",))

    with pytest.raises(ValueError, match="Unknown GPIO probe slot"):
        read_gpio_probe_slots(("unknown_slot",))


def test_collector_gpio_http_endpoint_opt_in_and_read_only() -> None:
    can_buffer = CanCollectorBuffer()
    uart_buffer = UartCollectorBuffer()
    reader_calls: list[tuple[tuple[str, ...], int]] = []

    def fake_gpio_reader(slots: tuple[str, ...], window_ms: int) -> dict[str, Any]:
        reader_calls.append((slots, window_ms))
        return {
            "status": "ok",
            "backend": "gpiod",
            "window_ms": window_ms,
            "slots": {
                slot: {
                    "bcm_pin": GPIO_PROBE_SLOTS[slot]["bcm_pin"],
                    "physical_pin": GPIO_PROBE_SLOTS[slot]["physical_pin"],
                    "level": 1,
                    "edge_count": 20,
                    "freq_hz": 10.0,
                    "stuck_low": False,
                    "stuck_high": False,
                }
                for slot in slots
            },
        }

    server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=can_buffer,
        uart_buffer=uart_buffer,
        adapter_reader=lambda _: {"operstate": "UP", "can_state": "ERROR-ACTIVE"},
        port_probe=lambda: False,
        gpio_reader=fake_gpio_reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        # Empty slots returns empty snapshot without touching hardware reader.
        with urlopen(f"{base_url}/snapshot/gpio", timeout=3) as resp:
            empty_body = json.loads(resp.read().decode("utf-8"))
        assert empty_body == {"status": "ok", "backend": "gpiod", "window_ms": 1000, "slots": {}}
        assert reader_calls == []

        # Valid slots call mock reader with clamped window_ms.
        with urlopen(
            f"{base_url}/snapshot/gpio?slots=hall_pulse,i2c_sda&window_ms=50", timeout=3
        ) as r:
            body = json.loads(r.read().decode("utf-8"))
        assert body["status"] == "ok"
        assert body["window_ms"] == 100
        assert body["slots"]["hall_pulse"]["bcm_pin"] == 5
        assert body["slots"]["i2c_sda"]["physical_pin"] == 32
        assert reader_calls == [(("hall_pulse", "i2c_sda"), 100)]

        # Unknown slot -> 400.
        with pytest.raises(HTTPError) as exc_info:
            urlopen(f"{base_url}/snapshot/gpio?slots=bad_slot", timeout=3)
        assert exc_info.value.code == 400

        # Invalid window_ms -> 400.
        with pytest.raises(HTTPError) as exc_win:
            urlopen(f"{base_url}/snapshot/gpio?window_ms=abc", timeout=3)
        assert exc_win.value.code == 400

        # Read-only HTTP enforcement -> POST 405.
        post_req = Request(f"{base_url}/snapshot/gpio", data=b"{}", method="POST")
        with pytest.raises(HTTPError) as exc_post:
            urlopen(post_req, timeout=3)
        assert exc_post.value.code == 405
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_assessment_can_gpio_cross_check_rules_and_product_profile_gate() -> None:
    # 1. Product profile blocks gpio.read_signals cleanly and produces zero GPIO findings.
    class StubProvider:
        def plan(self, scenario: Scenario) -> list[ToolCall]:
            del scenario
            return [ToolCall(tool="gpio.read_signals", target="rpi5_gpio")]

        def read(self, call: ToolCall, scenario: Scenario) -> ToolResult:
            raise AssertionError("Product profile must block gpio.read_signals before calling read")

    blocked = collect_evidence(StubProvider(), Scenario.HEALTHY, DiagnosticProfile.PRODUCT)
    assert blocked[0].status == "unavailable"
    assert blocked[0].error == ToolError(code="tool_not_allowed", reason="profile_disabled")
    product_findings = evaluate_live_aide_ecu(_healthy_can_evidence() + blocked)
    assert all(not f.code.startswith("GPIO_") for f in product_findings)

    def _gpio_result(data: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool="gpio.read_signals",
            target="rpi5_gpio",
            status="ok",
            source="manual_measurement",
            origin_ecu="rpi5_gpio",
            transport="direct",
            schema_version=AIDE_ECU_SPECIFICATION.id,
            validity="valid",
            freshness="fresh",
            data={"window_ms": 1000, **data},
        )

    # 2. NO_ROTATION + hall_pulse edges > 0 -> Board B firmware mismatch.
    f1 = evaluate_live_aide_ecu(
        _healthy_can_evidence(fan_rpm=0, fan_state=3, fault_code=0x01, a_fault_flags=0x08)
        + [_gpio_result({"hall_pulse_edges": 40, "hall_pulse_freq_hz": 20.0})]
    )
    assert "GPIO_HALL_PULSE_PRESENT_BOARD_B_MISMATCH" in [f.code for f in f1]

    # 3. NO_ROTATION + hall_pulse edges == 0 -> hardware absence confirmed.
    f2 = evaluate_live_aide_ecu(
        _healthy_can_evidence(fan_rpm=0, fan_state=3, fault_code=0x01, a_fault_flags=0x08)
        + [_gpio_result({"hall_pulse_edges": 0, "hall_pulse_freq_hz": 0.0})]
    )
    assert "GPIO_HALL_PULSE_ABSENT_CONFIRMED" in [f.code for f in f2]

    # 4. A_THERMAL_STATUS missing + heartbeat edges > 0 -> CAN path fault.
    f3 = evaluate_live_aide_ecu(
        _healthy_can_evidence(thermal_missing=True) + [_gpio_result({"board_a_heartbeat_edges": 4})]
    )
    assert "GPIO_BOARD_A_ALIVE_CAN_PATH_FAULT" in [f.code for f in f3]

    # 5. A_THERMAL_STATUS missing + heartbeat edges == 0 -> Board A MCU stalled.
    f4 = evaluate_live_aide_ecu(
        _healthy_can_evidence(thermal_missing=True) + [_gpio_result({"board_a_heartbeat_edges": 0})]
    )
    assert "GPIO_BOARD_A_MCU_STALLED" in [f.code for f in f4]

    # 6. TEMP_SENSOR fault + I2C SDA stuck low -> I2C bus stuck low.
    f5 = evaluate_live_aide_ecu(
        _healthy_can_evidence(a_fault_flags=0x01)
        + [_gpio_result({"i2c_sda_stuck_low": True, "i2c_scl_stuck_low": False})]
    )
    assert "GPIO_I2C_BUS_STUCK_LOW" in [f.code for f in f5]

    # 7. Healthy CAN + healthy GPIO emits no GPIO errors and preserves allowlisted LLM scalars.
    gpio_ok = _gpio_result(
        {"hall_pulse_edges": 50, "hall_pulse_freq_hz": 25.0, "unknown_raw_dump": "secret"}
    )
    f_ok = evaluate_live_aide_ecu(_healthy_can_evidence() + [gpio_ok])
    assert all(f.severity == "info" for f in f_ok)
    payload = build_model_payload(_healthy_can_evidence() + [gpio_ok], f_ok)
    gpio_entry = next(item for item in payload["evidence"] if item["tool"] == "gpio.read_signals")
    assert gpio_entry["data"]["hall_pulse_freq_hz"] == 25.0
    assert "unknown_raw_dump" not in gpio_entry["data"]


def test_live_api_end_to_end_with_bench_gpio_probe() -> None:
    can_buffer = CanCollectorBuffer(can_id_scheme="pjt20")
    uart_buffer = UartCollectorBuffer()
    # Populate A_FAN_CMD (0x100), A_THERMAL_STATUS (0x300), and FAULT B_FAN_STATUS (0x340).
    can_buffer.record_frame(0x100, bytes([100, 0, 0, 0, 0, 0, 0, 1]), dlc=8)
    can_buffer.record_frame(0x300, bytes([0xA4, 0x01, 100, 0, 0, 0x02, 0x08, 1]), dlc=8)
    can_buffer.record_frame(0x340, bytes([0x00, 0x00, 100, 3, 0x01, 0, 0, 1]), dlc=8)

    def fake_gpio_reader(slots: tuple[str, ...], window_ms: int) -> dict[str, Any]:
        assert slots == ("hall_pulse",)
        return {
            "status": "ok",
            "backend": "gpiod",
            "window_ms": window_ms,
            "slots": {
                "hall_pulse": {
                    "bcm_pin": 5,
                    "physical_pin": 29,
                    "level": 1,
                    "edge_count": 32,
                    "freq_hz": 32.0,
                    "stuck_low": False,
                    "stuck_high": False,
                }
            },
        }

    server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=can_buffer,
        uart_buffer=uart_buffer,
        adapter_reader=lambda _: {
            "operstate": "UP",
            "can_state": "ERROR-ACTIVE",
            "bitrate_bps": 500000,
            "rx_packets": 10,
            "tx_packets": 1,
            "rx_errors": 0,
            "tx_errors": 0,
            "bus_errors": 0,
            "rx_dropped": 0,
            "rx_missed": 0,
        },
        port_probe=lambda: False,
        gpio_reader=fake_gpio_reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        bench_settings = Settings(
            diagnostic_profile=DiagnosticProfile.BENCH,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            collector_base_url=f"http://127.0.0.1:{server.server_port}",
            bench_gpio_slots=("hall_pulse",),
            bench_gpio_window_ms=500,
        )
        with TestClient(create_app(bench_settings)) as client:
            caps = client.get("/capabilities").json()
            assert "gpio.read_signals" in caps["allowed_read_tools"]
            diag = client.post("/diagnose", json={"scenario": "healthy", "use_llm": False}).json()
            codes = [item["code"] for item in diag["findings"]]
            assert "FAN_FAULT_NO_ROTATION" in codes
            assert "GPIO_HALL_PULSE_PRESENT_BOARD_B_MISMATCH" in codes

        # Product profile with same provider blocks gpio.read_signals before HTTP fetch.
        product_provider = HttpHardwareProvider(
            base_url=f"http://127.0.0.1:{server.server_port}",
            specification=AIDE_ECU_SPECIFICATION,
            gpio_slots=("hall_pulse",),
            gpio_window_ms=500,
        )
        assert any(c.tool == "gpio.read_signals" for c in product_provider.plan(Scenario.HEALTHY))
        product_evidence = collect_evidence(
            product_provider, Scenario.HEALTHY, DiagnosticProfile.PRODUCT
        )
        gpio_item = next(item for item in product_evidence if item.tool == "gpio.read_signals")
        assert gpio_item.status == "unavailable"
        assert gpio_item.error == ToolError(code="tool_not_allowed", reason="profile_disabled")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_bench_gpio_preview_and_dynamic_per_request_opt_in() -> None:
    can_buffer = CanCollectorBuffer(can_id_scheme="pjt20")
    uart_buffer = UartCollectorBuffer()
    can_buffer.record_frame(0x100, bytes([100, 0, 0, 0, 0, 0, 0, 1]), dlc=8)
    can_buffer.record_frame(0x300, bytes([0xA4, 0x01, 100, 0, 0, 0x02, 0x08, 1]), dlc=8)
    can_buffer.record_frame(0x340, bytes([0x00, 0x00, 100, 3, 0x01, 0, 0, 1]), dlc=8)

    preview_calls: list[tuple[tuple[str, ...], int]] = []

    def fake_gpio_reader(slots: tuple[str, ...], window_ms: int) -> dict[str, Any]:
        preview_calls.append((slots, window_ms))
        return {
            "status": "ok",
            "backend": "gpiod",
            "window_ms": window_ms,
            "slots": {
                slot: {
                    "bcm_pin": GPIO_PROBE_SLOTS[slot]["bcm_pin"],
                    "physical_pin": GPIO_PROBE_SLOTS[slot]["physical_pin"],
                    "level": 1,
                    "edge_count": 24,
                    "freq_hz": 24.0,
                    "stuck_low": False,
                    "stuck_high": False,
                }
                for slot in slots
            },
        }

    server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=can_buffer,
        uart_buffer=uart_buffer,
        adapter_reader=lambda _: {
            "operstate": "UP",
            "can_state": "ERROR-ACTIVE",
            "bitrate_bps": 500000,
            "rx_packets": 10,
            "tx_packets": 1,
            "rx_errors": 0,
            "tx_errors": 0,
            "bus_errors": 0,
            "rx_dropped": 0,
            "rx_missed": 0,
        },
        port_probe=lambda: False,
        gpio_reader=fake_gpio_reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    worker_url = f"http://127.0.0.1:{server.server_port}"
    thread.start()
    try:
        # 1. Fixture mode (even in bench profile) rejects /bench/gpio/preview with 409.
        bench_fixture = Settings(
            _env_file=None,
            diagnostic_profile=DiagnosticProfile.BENCH,
            evidence_provider="fixture",
            llm_enabled=False,
        )
        with TestClient(create_app(bench_fixture)) as client:
            assert client.get("/bench/gpio/preview?slots=hall_pulse").status_code == 409
            assert client.get("/capabilities").json()["bench_gpio_available"] is False

        # 2. Product profile + live collector rejects preview and gpio_slots in /diagnose with 409.
        product_live = Settings(
            _env_file=None,
            diagnostic_profile=DiagnosticProfile.PRODUCT,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            collector_base_url=worker_url,
            llm_enabled=False,
        )
        with TestClient(create_app(product_live)) as client:
            assert client.get("/capabilities").json()["bench_gpio_available"] is False
            assert client.get("/bench/gpio/preview?slots=hall_pulse").status_code == 409
            blocked_diag = client.post("/diagnose", json={"gpio_slots": ["hall_pulse"]})
            assert blocked_diag.status_code == 409

        # 3. Bench + live collector with empty default slots supports preview and opt-in.
        bench_live = Settings(
            _env_file=None,
            diagnostic_profile=DiagnosticProfile.BENCH,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            collector_base_url=worker_url,
            llm_enabled=False,
        )
        with TestClient(create_app(bench_live)) as client:
            caps = client.get("/capabilities").json()
            assert caps["bench_gpio_available"] is True
            assert caps["bench_gpio_slots_default"] == []

            bad_preview = client.get("/bench/gpio/preview?slots=unknown_slot")
            assert bad_preview.status_code == 400

            good_preview = client.get("/bench/gpio/preview?slots=hall_pulse&window_ms=500")
            assert good_preview.status_code == 200
            assert good_preview.json()["slots"]["hall_pulse"]["edge_count"] == 24

            bad_diag = client.post("/diagnose", json={"gpio_slots": ["unknown_slot"]})
            assert bad_diag.status_code == 422

            opt_in_diag = client.post(
                "/diagnose",
                json={"use_llm": False, "gpio_slots": ["hall_pulse"]},
            )
            assert opt_in_diag.status_code == 200
            codes = [item["code"] for item in opt_in_diag.json()["findings"]]
            assert "GPIO_HALL_PULSE_PRESENT_BOARD_B_MISMATCH" in codes

            # Default /diagnose without gpio_slots stays 0-wiring when BENCH_GPIO_SLOTS is empty.
            preview_calls.clear()
            default_diag = client.post("/diagnose", json={"use_llm": False})
            assert default_diag.status_code == 200
            assert all(
                not item["code"].startswith("GPIO_") for item in default_diag.json()["findings"]
            )
            assert preview_calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
