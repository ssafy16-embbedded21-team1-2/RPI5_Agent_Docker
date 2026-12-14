import json
import threading
from types import SimpleNamespace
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
    CD74HC4067_DEFAULT_PINS,
    CD74HC4067_PROBE_SLOTS,
    GPIO_PROBE_SLOTS,
    CanCollectorBuffer,
    UartCollectorBuffer,
    create_collector_http_server,
    read_gpio_probe_slots,
    read_gpio_probe_slots_cd74hc4067,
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


def _make_fake_gpiod(
    *,
    raise_on_wait: bool = False,
) -> tuple[Any, list[tuple[str, Any]]]:
    actions: list[tuple[str, Any]] = []
    val_active = object()
    val_inactive = object()
    dir_in = object()
    dir_out = object()
    bias_disabled = object()
    edge_both = object()

    class FakeRequest:
        def __init__(self) -> None:
            self.pin_values: dict[int, Any] = {
                pin: val_inactive for pin in CD74HC4067_DEFAULT_PINS.values()
            }
            self.pin_values[CD74HC4067_DEFAULT_PINS["en"]] = val_active
            self.glitch_pending = False
            self.poll_step = 0

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: object) -> None:
            actions.append(("close", None))

        def set_value(self, pin: int, value: Any) -> None:
            bit = 1 if value is val_active else 0
            self.pin_values[pin] = value
            actions.append(("set", (pin, bit)))
            if pin == CD74HC4067_DEFAULT_PINS["en"] and value is val_inactive:
                # Simulate a switching transient edge right when EN asserts LOW.
                self.glitch_pending = True
                self.poll_step = 0

        def wait_edge_events(self, *, timeout: Any) -> bool:
            if raise_on_wait and self.poll_step > 0:
                raise OSError("simulated gpiod read failure")
            if self.glitch_pending and timeout.total_seconds() == 0:
                return True
            if timeout.total_seconds() > 0 and self.poll_step == 0:
                self.poll_step += 1
                return True
            return False

        def read_edge_events(self) -> list[Any]:
            if self.glitch_pending:
                self.glitch_pending = False
                actions.append(("drain_glitch", 1))
                return [SimpleNamespace(line_offset=CD74HC4067_DEFAULT_PINS["sig"])]
            sig_pin = CD74HC4067_DEFAULT_PINS["sig"]
            return [SimpleNamespace(line_offset=sig_pin) for _ in range(10)]

        def get_value(self, pin: int) -> Any:
            assert pin == CD74HC4067_DEFAULT_PINS["sig"]
            s0 = 1 if self.pin_values[CD74HC4067_DEFAULT_PINS["s0"]] is val_active else 0
            s1 = 1 if self.pin_values[CD74HC4067_DEFAULT_PINS["s1"]] is val_active else 0
            s2 = 1 if self.pin_values[CD74HC4067_DEFAULT_PINS["s2"]] is val_active else 0
            s3 = 1 if self.pin_values[CD74HC4067_DEFAULT_PINS["s3"]] is val_active else 0
            channel = s0 | (s1 << 1) | (s2 << 2) | (s3 << 3)
            return val_active if channel in {0, 12} else val_inactive

    fake_gpiod = SimpleNamespace(
        line=SimpleNamespace(
            Value=SimpleNamespace(ACTIVE=val_active, INACTIVE=val_inactive),
            Direction=SimpleNamespace(INPUT=dir_in, OUTPUT=dir_out),
            Bias=SimpleNamespace(DISABLED=bias_disabled),
            Edge=SimpleNamespace(BOTH=edge_both),
        ),
        LineSettings=lambda **kwargs: dict(kwargs),
        request_lines=lambda chip, **kwargs: (
            actions.append(("request_lines", (chip, sorted(kwargs["config"])))) or FakeRequest()
        ),
    )
    return fake_gpiod, actions


def test_cd74hc4067_break_before_make_driver_sequence_and_safety() -> None:
    empty_res = read_gpio_probe_slots_cd74hc4067((), window_ms=1000)
    assert empty_res == {
        "status": "ok",
        "backend": "gpiod_cd74hc4067",
        "window_ms": 1000,
        "slots": {},
    }

    with pytest.raises(ValueError, match="Unknown GPIO probe slot"):
        read_gpio_probe_slots_cd74hc4067(("unknown_mux_slot",))

    fake_gpiod, actions = _make_fake_gpiod()
    clock = {"t": 0.0}
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        clock["t"] += 0.16
        return clock["t"]

    result = read_gpio_probe_slots_cd74hc4067(
        ("hall_pulse", "pwm_activity", "pwr_3v3_a_good"),
        window_ms=900,
        gpiod_module=fake_gpiod,
        sleep_fn=sleeps.append,
        monotonic_fn=fake_monotonic,
    )
    assert result["status"] == "ok"
    assert result["backend"] == "gpiod_cd74hc4067"
    assert result["per_slot_window_ms"] == 300
    assert sleeps == [0.003, 0.003, 0.003]

    # Switching glitch edge drained; only real edges counted -> 10 / (2 * 0.3s) = 16.67 Hz.
    assert result["slots"]["hall_pulse"]["mux_channel"] == 0
    assert result["slots"]["hall_pulse"]["level"] == 1
    assert result["slots"]["hall_pulse"]["edge_count"] == 10
    assert result["slots"]["hall_pulse"]["freq_hz"] == pytest.approx(16.67, abs=0.01)
    assert result["slots"]["pwm_activity"]["mux_channel"] == 4
    assert result["slots"]["pwm_activity"]["level"] == 0
    assert result["slots"]["pwr_3v3_a_good"]["mux_channel"] == 12
    assert result["slots"]["pwr_3v3_a_good"]["level"] == 1

    # Verify break-before-make pin sequence for C12 (binary 1100 -> s0=0, s1=0, s2=1, s3=1).
    en_pin = CD74HC4067_DEFAULT_PINS["en"]
    s0, s1, s2, s3 = (
        CD74HC4067_DEFAULT_PINS["s0"],
        CD74HC4067_DEFAULT_PINS["s1"],
        CD74HC4067_DEFAULT_PINS["s2"],
        CD74HC4067_DEFAULT_PINS["s3"],
    )
    c12_seq = [
        ("set", (en_pin, 1)),
        ("set", (s0, 0)),
        ("set", (s1, 0)),
        ("set", (s2, 1)),
        ("set", (s3, 1)),
        ("set", (en_pin, 0)),
        ("drain_glitch", 1),
        ("set", (en_pin, 1)),
    ]
    joined_set = [item for item in actions if item[0] in {"set", "drain_glitch"}]
    # Expect C12 break-before-make sequence followed by the finally guard setting EN=HIGH.
    assert joined_set[-(len(c12_seq) + 1) : -1] == c12_seq
    assert joined_set[-1] == ("set", (en_pin, 1))

    # Simulated gpiod error still disconnects MUX (EN=HIGH) in finally and returns unavailable.
    err_gpiod, err_actions = _make_fake_gpiod(raise_on_wait=True)
    clock2 = {"t": 0.0}

    def slow_monotonic() -> float:
        clock2["t"] += 0.05
        return clock2["t"]

    err_res = read_gpio_probe_slots_cd74hc4067(
        ("hall_pulse",),
        window_ms=300,
        gpiod_module=err_gpiod,
        sleep_fn=lambda _: None,
        monotonic_fn=slow_monotonic,
    )
    assert err_res["status"] == "unavailable"
    assert err_res["backend"] == "gpiod_cd74hc4067"
    set_actions = [item for item in err_actions if item[0] == "set"]
    assert set_actions[-1] == ("set", (en_pin, 1))


def test_cd74hc4067_collector_http_agent_and_evidence_summary() -> None:
    with pytest.raises(ValidationError, match="bench_gpio_backend='cd74hc4067'"):
        Settings(bench_gpio_backend="direct", bench_gpio_slots=("board_b_heartbeat",))

    mux_settings = Settings(
        _env_file=None,
        diagnostic_profile=DiagnosticProfile.BENCH,
        evidence_provider="http_collector",
        live_specification="aide_ecu",
        bench_gpio_backend="cd74hc4067",
        bench_gpio_slots=("board_b_heartbeat", "pwr_3v3_a_good"),
    )
    assert mux_settings.bench_gpio_slots == ("board_b_heartbeat", "pwr_3v3_a_good")

    can_buffer = CanCollectorBuffer(can_id_scheme="pjt20")
    uart_buffer = UartCollectorBuffer()
    can_buffer.record_frame(0x100, bytes([80, 0, 0, 0, 0, 0, 0, 1]), dlc=8)
    can_buffer.record_frame(0x300, bytes([0xA4, 0x01, 80, 0, 0, 0x01, 0x00, 1]), dlc=8)
    can_buffer.record_frame(0x340, bytes([0xDC, 0x05, 80, 2, 0x00, 0, 0, 1]), dlc=8)

    def fake_mux_reader(slots: tuple[str, ...], window_ms: int) -> dict[str, Any]:
        return {
            "status": "ok",
            "backend": "gpiod_cd74hc4067",
            "window_ms": window_ms,
            "per_slot_window_ms": max(50, window_ms // len(slots)),
            "slots": {
                slot: {
                    "mux_channel": CD74HC4067_PROBE_SLOTS[slot]["mux_channel"],
                    "bcm_pin": 22,
                    "physical_pin": 15,
                    "level": 1,
                    "edge_count": 6,
                    "freq_hz": 12.0,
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
        gpio_reader=fake_mux_reader,
        gpio_backend="cd74hc4067",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    base_url = f"http://127.0.0.1:{server.server_port}"
    thread.start()
    try:
        with urlopen(f"{base_url}/health", timeout=3) as resp:
            assert json.loads(resp.read().decode("utf-8"))["gpio_backend"] == "cd74hc4067"

        post_req = Request(f"{base_url}/snapshot/gpio", data=b"{}", method="POST")
        with pytest.raises(HTTPError) as exc_post:
            urlopen(post_req, timeout=3)
        assert exc_post.value.code == 405

        # Direct backend rejects C5..C15 slots with 400 (preview) and 422 (diagnose).
        direct_live = Settings(
            _env_file=None,
            diagnostic_profile=DiagnosticProfile.BENCH,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            collector_base_url=base_url,
            bench_gpio_backend="direct",
            llm_enabled=False,
        )
        with TestClient(create_app(direct_live)) as client:
            assert client.get("/capabilities").json()["bench_gpio_backend"] == "direct"
            assert client.get("/bench/gpio/preview?slots=board_b_heartbeat").status_code == 400
            bad_diag = client.post("/diagnose", json={"gpio_slots": ["board_b_heartbeat"]})
            assert bad_diag.status_code == 422

        # CD74HC4067 backend supports all 16 slots across preview, diagnose, and evidence summary.
        mux_live = Settings(
            _env_file=None,
            diagnostic_profile=DiagnosticProfile.BENCH,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            collector_base_url=base_url,
            bench_gpio_backend="cd74hc4067",
            llm_enabled=False,
        )
        with TestClient(create_app(mux_live)) as client:
            caps = client.get("/capabilities").json()
            assert caps["bench_gpio_backend"] == "cd74hc4067"
            assert len(caps["bench_gpio_supported_slots"]) == 16

            prev = client.get("/bench/gpio/preview?slots=board_b_heartbeat,can_rx_a&window_ms=500")
            assert prev.status_code == 200
            assert prev.json()["backend"] == "gpiod_cd74hc4067"
            assert prev.json()["slots"]["can_rx_a"]["mux_channel"] == 9

            diag = client.post(
                "/diagnose",
                json={"use_llm": False, "gpio_slots": ["board_b_heartbeat", "pwr_3v3_a_good"]},
            )
            assert diag.status_code == 200
            diag_body = diag.json()
            gpio_ev = next(e for e in diag_body["evidence"] if e["tool"] == "gpio.read_signals")
            assert gpio_ev["data"]["backend"] == "gpiod_cd74hc4067"
            assert gpio_ev["data"]["per_slot_window_ms"] == 500
            assert gpio_ev["data"]["board_b_heartbeat_edges"] == 6
            assert gpio_ev["data"]["pwr_3v3_a_good_level"] == 1

            # Verify evidence_summary allowlist preserves C5..C15 scalars for LLM.
            ev_models = [ToolResult.model_validate(item) for item in diag_body["evidence"]]
            model_payload = build_model_payload(ev_models, [])
            summary_gpio = next(
                item for item in model_payload["evidence"] if item["tool"] == "gpio.read_signals"
            )
            assert summary_gpio["data"]["board_b_heartbeat_edges"] == 6
            assert summary_gpio["data"]["pwr_3v3_a_good_level"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
