import json
from datetime import UTC, datetime, timedelta
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from rpi5_agent.api import create_app
from rpi5_agent.assessment import evaluate, evaluate_live_aide_ecu
from rpi5_agent.config import Settings, build_live_specification
from rpi5_agent.evidence_summary import build_model_payload
from rpi5_agent.hw_collector import (
    CanCollectorBuffer,
    UartCollectorBuffer,
    compute_alive_counter_gap,
    create_collector_http_server,
    is_alive_counter_frozen,
    parse_a_fan_cmd_frame,
    parse_a_thermal_status_frame,
    parse_b_fan_status_frame,
    parse_ip_link_can_json,
)
from rpi5_agent.llm import RoutedSummarizer
from rpi5_agent.models import LLMTarget
from rpi5_agent.specification import LiveAideEcuSpecification, LiveHwTestSpecification
from rpi5_agent.tools.collection import collect_evidence
from rpi5_agent.tools.live_provider import HttpHardwareProvider


def _adapter_up(state: str = "ERROR-ACTIVE", operstate: str = "UP") -> dict:
    return {
        "operstate": operstate,
        "can_state": state,
        "bitrate_bps": 500000,
        "rx_packets": 300,
        "tx_packets": 10,
        "rx_errors": 0,
        "tx_errors": 0,
        "bus_errors": 0,
        "rx_dropped": 0,
        "rx_missed": 0,
    }


def _start_test_collector(
    can_buffer: CanCollectorBuffer,
    uart_buffer: UartCollectorBuffer,
    *,
    adapter_state: str = "ERROR-ACTIVE",
    operstate: str = "UP",
):
    server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=can_buffer,
        uart_buffer=uart_buffer,
        adapter_reader=lambda _iface: _adapter_up(adapter_state, operstate),
        port_probe=lambda: False,
    )
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    worker.start()
    return server, worker, f"http://127.0.0.1:{server.server_port}"


def _build_a_thermal_bytes(
    *,
    temp_raw: int = 0x01A4,
    duty_target: int = 58,
    reserved_b3_4: int = 0,
    a_state: int = 1,
    thermal_state: int = 0,
    fault_flags: int = 0,
    alive_cnt: int = 7,
) -> bytes:
    state_byte = (a_state & 0x0F) | ((thermal_state & 0x0F) << 4)
    return (
        temp_raw.to_bytes(2, "little", signed=True)
        + bytes([duty_target])
        + reserved_b3_4.to_bytes(2, "little", signed=False)
        + bytes([state_byte, fault_flags, alive_cnt])
    )


def _build_b_fan_bytes(
    *,
    fan_rpm: int = 1500,
    duty_actual: int = 58,
    fan_state: int = 2,
    fault_code: int = 0,
    vs_mv: int = 5000,
    alive_cnt: int = 7,
) -> bytes:
    return (
        fan_rpm.to_bytes(2, "little", signed=False)
        + bytes([duty_actual, fan_state, fault_code])
        + vs_mv.to_bytes(2, "little", signed=False)
        + bytes([alive_cnt])
    )


def _record_healthy_aide_bus(buf: CanCollectorBuffer, now: datetime) -> None:
    ts = now - timedelta(milliseconds=40)
    buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 07"), dlc=8, rx_utc=ts)
    buf.record_frame(0x300, bytes.fromhex("A4 01 3A 00 00 01 00 07"), dlc=8, rx_utc=ts)
    buf.record_frame(0x340, _build_b_fan_bytes(fan_rpm=1500, duty_actual=58), dlc=8, rx_utc=ts)


def test_parse_phase2_reference_frames_and_boundary_rejections():
    cmd_ok = parse_a_fan_cmd_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 07"), dlc=8)
    assert cmd_ok == {"valid": True, "dlc": 8, "duty_target": 58, "alive_counter": 7}

    cmd_fail_duty = parse_a_fan_cmd_frame(0x100, bytes.fromhex("64 00 00 00 00 00 00 08"), dlc=8)
    assert cmd_fail_duty == {"valid": True, "dlc": 8, "duty_target": 100, "alive_counter": 8}

    assert (
        parse_a_fan_cmd_frame(0x100, bytes.fromhex("65 00 00 00 00 00 00 08"), dlc=8)["valid"]
        is False
    )
    assert (
        parse_a_fan_cmd_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00"), dlc=7)["valid"] is False
    )

    th_ok = parse_a_thermal_status_frame(0x300, bytes.fromhex("A4 01 3A 00 00 01 00 07"), dlc=8)
    assert th_ok == {
        "valid": True,
        "dlc": 8,
        "temp_degc": 42.0,
        "temp_valid": True,
        "duty_target": 58,
        "a_state": 1,
        "thermal_state": 0,
        "fault_flags": 0,
        "alive_counter": 7,
    }

    th_failsafe = parse_a_thermal_status_frame(
        0x300, bytes.fromhex("FF 7F 64 00 00 32 01 08"), dlc=8
    )
    assert th_failsafe["valid"] is True
    assert th_failsafe["temp_degc"] is None
    assert th_failsafe["temp_valid"] is False
    assert th_failsafe["duty_target"] == 100
    assert th_failsafe["a_state"] == 2
    assert th_failsafe["thermal_state"] == 3
    assert th_failsafe["fault_flags"] == 0x01

    th_neg = parse_a_thermal_status_frame(
        0x300, _build_a_thermal_bytes(temp_raw=-55, reserved_b3_4=0xFFFF), dlc=8
    )
    assert th_neg["valid"] is True
    assert th_neg["temp_degc"] == -5.5
    assert th_neg["temp_valid"] is True
    assert "vib_rms_mg" not in th_neg
    assert "vib_valid" not in th_neg

    assert (
        parse_a_thermal_status_frame(0x300, _build_a_thermal_bytes(a_state=4), dlc=8)["valid"]
        is False
    )
    assert (
        parse_a_thermal_status_frame(0x300, _build_a_thermal_bytes(thermal_state=4), dlc=8)["valid"]
        is False
    )
    assert (
        parse_a_thermal_status_frame(0x300, _build_a_thermal_bytes(duty_target=101), dlc=8)["valid"]
        is False
    )

    fan_ok = parse_b_fan_status_frame(0x340, bytes.fromhex("DC 05 3C 02 00 00 00 07"), dlc=8)
    assert fan_ok == {
        "valid": True,
        "dlc": 8,
        "fan_rpm": 1500,
        "duty_actual": 60,
        "fan_state": 2,
        "fault_code": 0,
        "vs_mv": 0,
        "vs_valid": True,
        "alive_counter": 7,
    }
    parsed_failsafe = parse_b_fan_status_frame(0x340, _build_b_fan_bytes(fan_state=5), dlc=8)
    assert parsed_failsafe["valid"] is True
    assert parsed_failsafe["fan_state"] == 5
    assert parse_b_fan_status_frame(0x340, _build_b_fan_bytes(fan_state=6), dlc=8)["valid"] is False
    assert (
        parse_b_fan_status_frame(0x340, _build_b_fan_bytes(duty_actual=101), dlc=8)["valid"]
        is False
    )


def test_collector_buffer_tracks_multiple_streams_and_separates_gap_from_freeze():
    assert compute_alive_counter_gap(7, 7) == 0
    assert is_alive_counter_frozen(7, 7) is True
    assert is_alive_counter_frozen(7, 8) is False

    t0 = datetime(2026, 11, 25, 6, 0, 0, tzinfo=UTC)
    buf = CanCollectorBuffer()
    buf.record_frame(0x100, b"\xa5\x5a\x00\x01", dlc=4, rx_utc=t0)
    buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 07"), dlc=8, rx_utc=t0)
    buf.record_frame(0x300, bytes.fromhex("A4 01 3A 00 00 01 00 07"), dlc=8, rx_utc=t0)
    # Repeat alive_cnt=7 three more times on 0x340 (consecutive_frozen_count == 3, gap == 0).
    for step in range(4):
        buf.record_frame(
            0x340,
            _build_b_fan_bytes(alive_cnt=7),
            dlc=8,
            rx_utc=t0 + timedelta(milliseconds=100 * step),
        )

    snap_frozen = buf.snapshot(
        interface="can0", adapter=_adapter_up(), now=t0 + timedelta(milliseconds=320)
    )
    assert set(snap_frozen["streams"].keys()) == {"0x100", "0x100:dlc8", "0x300", "0x340"}
    b_stream = snap_frozen["streams"]["0x340"]
    assert b_stream["consecutive_frozen_count"] == 3
    assert b_stream["sequence_gap_count"] == 0

    # Advancing alive_cnt to 8 clears the frozen counter without adding a gap.
    buf.record_frame(
        0x340,
        _build_b_fan_bytes(alive_cnt=8),
        dlc=8,
        rx_utc=t0 + timedelta(milliseconds=400),
    )
    snap_resumed = buf.snapshot(
        interface="can0", adapter=_adapter_up(), now=t0 + timedelta(milliseconds=420)
    )
    assert snap_resumed["streams"]["0x340"]["consecutive_frozen_count"] == 0
    assert snap_resumed["streams"]["0x340"]["sequence_gap_count"] == 0


def test_healthy_3node_aide_bus_yields_all_info_and_uses_zero_token_template():
    now = datetime.now(UTC)
    can_buf = CanCollectorBuffer()
    _record_healthy_aide_bus(can_buf, now)
    server, worker, base_url = _start_test_collector(
        can_buf, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification()
        provider = HttpHardwareProvider(base_url=base_url, specification=spec)
        calls = provider.plan(None)  # type: ignore[arg-type]
        assert [c.tool for c in calls] == [
            "can.bus_state",
            "can.capture",
            "can.capture",
            "can.capture",
        ]
        evidence = collect_evidence(provider, None, Settings(_env_file=None).diagnostic_profile)  # type: ignore[arg-type]
        findings = evaluate(evidence, spec=spec)
        assert {item.code for item in findings} == {
            "LOCAL_ADAPTER_ACTIVE",
            "A_FAN_CMD_FRESH",
            "A_THERMAL_STATUS_FRESH",
            "B_FAN_STATUS_FRESH",
        }
        assert all(item.severity == "info" for item in findings)

        summarizer = RoutedSummarizer(
            Settings(_env_file=None, llm_enabled=True, external_llm_enabled=False)
        )
        summary = summarizer.summarize(evidence, findings, target=LLMTarget.AUTO)
        assert summary.routing is not None
        assert summary.routing.backend == "template"
        assert summary.routing.reason == "deterministic_template"
        assert summary.metadata.input_tokens == 0
        assert summary.metadata.output_tokens == 0
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


@pytest.mark.parametrize(
    ("setup_mode", "expected_present", "expected_absent"),
    [
        (
            "bmp280_failsafe_ok",
            {
                "A_FAN_CMD_FRESH",
                "A_THERMAL_STATUS_FRESH",
                "BOARD_A_FAILSAFE_ACTIVE",
                "BOARD_A_FAULT_TEMP_SENSOR",
            },
            {"BOARD_A_FAILSAFE_DUTY_VIOLATION", "BOARD_A_TEMP_INVALID"},
        ),
        (
            "bmp280_failsafe_duty_violation",
            {
                "BOARD_A_FAILSAFE_ACTIVE",
                "BOARD_A_FAILSAFE_DUTY_VIOLATION",
                "BOARD_A_FAULT_TEMP_SENSOR",
            },
            set(),
        ),
        (
            "over_temp_not_sensor_fault",
            {"THERMAL_STATE_OVER_TEMP"},
            {"BOARD_A_FAULT_TEMP_SENSOR", "BOARD_A_FAILSAFE_ACTIVE"},
        ),
        (
            "thermal_warning",
            {"THERMAL_STATE_WARNING"},
            {"THERMAL_STATE_OVER_TEMP", "BOARD_A_FAULT_TEMP_SENSOR"},
        ),
        (
            "reserved_fault_bit1_and_simultaneous_timeout",
            {
                "BOARD_A_FAULT_UNKNOWN_FLAG",
                "BOARD_A_FAULT_FAN_STATUS_TIMEOUT",
                "CROSS_BOARD_B_STATUS_ABSENT_CONFIRMED",
                "B_FAN_STATUS_MISSING",
            },
            {"BOARD_A_FAULT_VIB_SENSOR", "BOARD_A_VIB_INVALID"},
        ),
        (
            "board_a_rx_path_suspected",
            {
                "BOARD_A_FAULT_FAN_STATUS_TIMEOUT",
                "B_FAN_STATUS_FRESH",
                "CROSS_BOARD_A_RX_PATH_SUSPECTED",
            },
            {"CROSS_BOARD_B_STATUS_ABSENT_CONFIRMED"},
        ),
        (
            "board_a_cmd_absent_confirmed",
            {"A_FAN_CMD_MISSING", "FAN_FAULT_CMD_TIMEOUT", "CROSS_BOARD_A_CMD_ABSENT_CONFIRMED"},
            {"CROSS_BOARD_B_RX_PATH_SUSPECTED"},
        ),
        (
            "board_b_rx_path_suspected",
            {"A_FAN_CMD_FRESH", "FAN_FAULT_CMD_TIMEOUT", "CROSS_BOARD_B_RX_PATH_SUSPECTED"},
            {"CROSS_BOARD_A_CMD_ABSENT_CONFIRMED"},
        ),
        (
            "test_modes_active",
            {"BOARD_A_TEST_MODE_ACTIVE", "FAN_TEST_MODE_ACTIVE"},
            {"BOARD_A_FAILSAFE_ACTIVE"},
        ),
    ],
)
def test_evaluate_live_aide_ecu_fault_and_cross_correlation_scenarios(
    setup_mode, expected_present, expected_absent
):
    now = datetime.now(UTC)
    ts = now - timedelta(milliseconds=30)
    buf = CanCollectorBuffer()

    if setup_mode == "bmp280_failsafe_ok":
        buf.record_frame(0x100, bytes.fromhex("64 00 00 00 00 00 00 08"), dlc=8, rx_utc=ts)
        buf.record_frame(0x300, bytes.fromhex("FF 7F 64 00 00 32 01 08"), dlc=8, rx_utc=ts)
        buf.record_frame(0x340, _build_b_fan_bytes(duty_actual=100, fan_rpm=2800), dlc=8, rx_utc=ts)
    elif setup_mode == "bmp280_failsafe_duty_violation":
        buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 08"), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x300,
            _build_a_thermal_bytes(
                temp_raw=0x7FFF, duty_target=58, a_state=2, thermal_state=3, fault_flags=0x01
            ),
            dlc=8,
            rx_utc=ts,
        )
        buf.record_frame(0x340, _build_b_fan_bytes(), dlc=8, rx_utc=ts)
    elif setup_mode == "over_temp_not_sensor_fault":
        buf.record_frame(0x100, bytes.fromhex("64 00 00 00 00 00 00 09"), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x300,
            _build_a_thermal_bytes(
                temp_raw=580, duty_target=100, a_state=1, thermal_state=2, fault_flags=0x00
            ),
            dlc=8,
            rx_utc=ts,
        )
        buf.record_frame(0x340, _build_b_fan_bytes(duty_actual=100, fan_rpm=2900), dlc=8, rx_utc=ts)
    elif setup_mode == "thermal_warning":
        buf.record_frame(0x100, bytes.fromhex("55 00 00 00 00 00 00 09"), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x300,
            _build_a_thermal_bytes(
                temp_raw=490, duty_target=85, a_state=1, thermal_state=1, fault_flags=0x00
            ),
            dlc=8,
            rx_utc=ts,
        )
        buf.record_frame(0x340, _build_b_fan_bytes(duty_actual=85, fan_rpm=2400), dlc=8, rx_utc=ts)
    elif setup_mode == "reserved_fault_bit1_and_simultaneous_timeout":
        buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 09"), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x300,
            _build_a_thermal_bytes(reserved_b3_4=0xFFFF, fault_flags=0x06),
            dlc=8,
            rx_utc=ts,
        )
    elif setup_mode == "board_a_rx_path_suspected":
        buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 09"), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x300,
            _build_a_thermal_bytes(fault_flags=0x04),
            dlc=8,
            rx_utc=ts,
        )
        buf.record_frame(0x340, _build_b_fan_bytes(), dlc=8, rx_utc=ts)
    elif setup_mode == "board_a_cmd_absent_confirmed":
        buf.record_frame(0x300, _build_a_thermal_bytes(fault_flags=0x08), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x340,
            _build_b_fan_bytes(fan_state=3, fault_code=0x03),
            dlc=8,
            rx_utc=ts,
        )
    elif setup_mode == "board_b_rx_path_suspected":
        buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 09"), dlc=8, rx_utc=ts)
        buf.record_frame(0x300, _build_a_thermal_bytes(fault_flags=0x08), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x340,
            _build_b_fan_bytes(fan_state=3, fault_code=0x03),
            dlc=8,
            rx_utc=ts,
        )
    elif setup_mode == "test_modes_active":
        buf.record_frame(0x100, bytes.fromhex("64 00 00 00 00 00 00 09"), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x300,
            _build_a_thermal_bytes(
                temp_raw=0x7FFF, duty_target=100, a_state=3, thermal_state=3, fault_flags=0x01
            ),
            dlc=8,
            rx_utc=ts,
        )
        buf.record_frame(
            0x340,
            _build_b_fan_bytes(fan_rpm=0, duty_actual=0, fan_state=4, fault_code=0x01),
            dlc=8,
            rx_utc=ts,
        )

    server, worker, base_url = _start_test_collector(
        buf, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification()
        provider = HttpHardwareProvider(base_url=base_url, specification=spec)
        evidence = [provider.read(call, None) for call in provider.plan(None)]  # type: ignore[arg-type]
        codes = {item.code for item in evaluate_live_aide_ecu(evidence, spec)}
        assert expected_present <= codes
        assert not (expected_absent & codes)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_alive_freeze_vs_gap_and_bitmask_fault_encoding_and_bus_off_guard():
    now = datetime.now(UTC)
    buf = CanCollectorBuffer()
    buf.record_frame(
        0x100,
        bytes.fromhex("3A 00 00 00 00 00 00 01"),
        dlc=8,
        rx_utc=now - timedelta(milliseconds=220),
    )
    buf.record_frame(
        0x100,
        bytes.fromhex("3A 00 00 00 00 00 00 04"),
        dlc=8,
        rx_utc=now - timedelta(milliseconds=20),
    )
    buf.record_frame(
        0x300, _build_a_thermal_bytes(alive_cnt=5), dlc=8, rx_utc=now - timedelta(milliseconds=20)
    )
    for step in range(4):
        buf.record_frame(
            0x340,
            _build_b_fan_bytes(fan_state=3, fault_code=0x03, alive_cnt=9),
            dlc=8,
            rx_utc=now - timedelta(milliseconds=320 - 100 * step),
        )

    server, worker, base_url = _start_test_collector(
        buf, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")
        provider = HttpHardwareProvider(base_url=base_url, specification=spec)
        evidence = [provider.read(call, None) for call in provider.plan(None)]  # type: ignore[arg-type]
        codes = {item.code for item in evaluate_live_aide_ecu(evidence, spec)}
        assert {
            "A_FAN_CMD_FRESH",
            "A_FAN_CMD_SEQUENCE_GAP",
            "A_THERMAL_STATUS_FRESH",
            "B_FAN_STATUS_ALIVE_FROZEN",
        } <= codes
        assert "B_FAN_STATUS_FRESH" not in codes
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)

    # Bitmask fault decoding when B_FAN_STATUS is fresh.
    buf2 = CanCollectorBuffer()
    ts = now - timedelta(milliseconds=20)
    buf2.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=ts)
    buf2.record_frame(0x300, _build_a_thermal_bytes(alive_cnt=1), dlc=8, rx_utc=ts)
    buf2.record_frame(
        0x340, _build_b_fan_bytes(fan_state=3, fault_code=0x03, alive_cnt=1), dlc=8, rx_utc=ts
    )
    server2, worker2, base_url2 = _start_test_collector(
        buf2, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")
        provider2 = HttpHardwareProvider(base_url=base_url2, specification=spec)
        evidence2 = [provider2.read(call, None) for call in provider2.plan(None)]  # type: ignore[arg-type]
        codes2 = {item.code for item in evaluate_live_aide_ecu(evidence2, spec)}
        assert {"FAN_FAULT_NO_ROTATION", "FAN_FAULT_RPM_DEVIATION"} <= codes2
    finally:
        server2.shutdown()
        server2.server_close()
        worker2.join(timeout=2)

    # Local adapter BUS-OFF stops remote CAN fault misdiagnosis.
    server3, worker3, base_url3 = _start_test_collector(
        CanCollectorBuffer(),
        UartCollectorBuffer(discard_initial_partial=False),
        adapter_state="BUS-OFF",
    )
    try:
        spec = LiveAideEcuSpecification()
        provider3 = HttpHardwareProvider(base_url=base_url3, specification=spec)
        evidence3 = [provider3.read(call, None) for call in provider3.plan(None)]  # type: ignore[arg-type]
        codes3 = {item.code for item in evaluate_live_aide_ecu(evidence3, spec)}
        assert codes3 == {"LOCAL_ADAPTER_BUS_OFF", "REMOTE_STATE_UNKNOWN"}
    finally:
        server3.shutdown()
        server3.server_close()
        worker3.join(timeout=2)


def test_phase2_api_capabilities_diagnose_and_model_payload_guard():
    now = datetime.now(UTC)
    can_buf = CanCollectorBuffer()
    _record_healthy_aide_bus(can_buf, now)
    server, worker, base_url = _start_test_collector(
        can_buf, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        settings = Settings(
            _env_file=None,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            collector_base_url=base_url,
            llm_enabled=False,
        )
        with TestClient(create_app(settings)) as client:
            caps = client.get("/capabilities").json()
            assert caps["mode"] == "live"
            assert caps["assessment_specification_id"] == "aide-ecu-v1"
            assert caps["physical_collection"] is True

            diag = client.post("/diagnose", json={}).json()
            assert diag["mode"] == "live"
            assert diag["assessment_specification_id"] == "aide-ecu-v1"
            assert {item["code"] for item in diag["findings"]} == {
                "LOCAL_ADAPTER_ACTIVE",
                "A_FAN_CMD_FRESH",
                "A_THERMAL_STATUS_FRESH",
                "B_FAN_STATUS_FRESH",
            }
            evidence = create_collector_evidence_fixture(base_url)
            payload = build_model_payload(evidence, evaluate_live_aide_ecu(evidence))
            raw_payload = json.dumps(payload, ensure_ascii=False)
            assert payload["assessment_specification"]["id"] == "aide-ecu-v1"
            assert "secret_raw_frame" not in raw_payload
            assert "MUST_BE_FILTERED" not in raw_payload
            assert len(raw_payload.encode()) <= 6000
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def create_collector_evidence_fixture(base_url: str):
    provider = HttpHardwareProvider(base_url=base_url, specification=LiveAideEcuSpecification())
    calls = provider.plan(None)  # type: ignore[arg-type]
    evidence = [provider.read(call, None) for call in calls]  # type: ignore[arg-type]
    evidence[2].data["secret_raw_frame"] = "MUST_BE_FILTERED"
    return evidence


def test_shared_0x100_dlc4_hw_test_and_dlc8_board_b_cmd_isolation():
    now = datetime.now(UTC)
    ts = now - timedelta(milliseconds=30)

    # Case 1: Both 0x100 DLC 4 (hw_test) and 0x100 DLC 8 (Board B A_FAN_CMD) on the bus.
    buf = CanCollectorBuffer(can_id_scheme="auto")
    buf.record_frame(0x100, b"\xa5\x5a\x00\x05", dlc=4, rx_utc=ts)
    buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 07"), dlc=8, rx_utc=ts)
    buf.record_frame(0x300, bytes.fromhex("A4 01 3A 78 00 01 00 07"), dlc=8, rx_utc=ts)
    buf.record_frame(0x340, _build_b_fan_bytes(fan_rpm=1500, duty_actual=60), dlc=8, rx_utc=ts)

    server, worker, base_url = _start_test_collector(
        buf, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        p1_provider = HttpHardwareProvider(
            base_url=base_url, specification=LiveHwTestSpecification()
        )
        p1_ev = [p1_provider.read(call, None) for call in p1_provider.plan(None)]  # type: ignore[arg-type]
        p1_codes = {item.code for item in evaluate(p1_ev, spec=p1_provider.specification)}
        assert "CAN_TELEMETRY_FRESH" in p1_codes
        assert p1_ev[1].data["dlc"] == 4
        assert p1_ev[1].data["magic_ok"] is True

        p2_spec = build_live_specification(
            Settings(_env_file=None, live_specification="aide_ecu", aide_can_id_scheme="board_b")
        )
        p2_provider = HttpHardwareProvider(base_url=base_url, specification=p2_spec)
        p2_ev = [p2_provider.read(call, None) for call in p2_provider.plan(None)]  # type: ignore[arg-type]
        p2_codes = {item.code for item in evaluate(p2_ev, spec=p2_spec)}
        assert p2_codes == {
            "LOCAL_ADAPTER_ACTIVE",
            "A_FAN_CMD_FRESH",
            "A_THERMAL_STATUS_FRESH",
            "B_FAN_STATUS_FRESH",
        }
        assert p2_ev[1].data["can_id"] == "0x100"
        assert p2_ev[1].data["dlc"] == 8
        assert p2_ev[1].data["duty_target"] == 58
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)

    # Case 2: Only 0x100 DLC 4 present -> Phase 2 board_b must report MISSING, not INVALID.
    buf_only_hw = CanCollectorBuffer(can_id_scheme="auto")
    buf_only_hw.record_frame(0x100, b"\xa5\x5a\x00\x05", dlc=4, rx_utc=ts)
    server2, worker2, base_url2 = _start_test_collector(
        buf_only_hw, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        p2_spec = build_live_specification(
            Settings(_env_file=None, live_specification="aide_ecu", aide_can_id_scheme="board_b")
        )
        p2_provider = HttpHardwareProvider(base_url=base_url2, specification=p2_spec)
        p2_ev = [p2_provider.read(call, None) for call in p2_provider.plan(None)]  # type: ignore[arg-type]
        p2_codes = {item.code for item in evaluate(p2_ev, spec=p2_spec)}
        assert "A_FAN_CMD_MISSING" in p2_codes
        assert "A_FAN_CMD_INVALID" not in p2_codes
    finally:
        server2.shutdown()
        server2.server_close()
        worker2.join(timeout=2)

    # Case 3: Malformed 0x100 DLC 8 -> Phase 2 reports INVALID while Phase 1 DLC 4 stays FRESH.
    buf_bad_dlc8 = CanCollectorBuffer(can_id_scheme="auto")
    buf_bad_dlc8.record_frame(0x100, b"\xa5\x5a\x00\x05", dlc=4, rx_utc=ts)
    buf_bad_dlc8.record_frame(0x100, bytes.fromhex("65 00 00 00 00 00 00 07"), dlc=8, rx_utc=ts)
    server3, worker3, base_url3 = _start_test_collector(
        buf_bad_dlc8, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        p1_provider = HttpHardwareProvider(
            base_url=base_url3, specification=LiveHwTestSpecification()
        )
        p1_codes = {
            item.code
            for item in evaluate([p1_provider.read(call, None) for call in p1_provider.plan(None)])  # type: ignore[arg-type]
        }
        assert "CAN_TELEMETRY_FRESH" in p1_codes

        p2_spec = build_live_specification(
            Settings(_env_file=None, live_specification="aide_ecu", aide_can_id_scheme="board_b")
        )
        p2_provider = HttpHardwareProvider(base_url=base_url3, specification=p2_spec)
        p2_codes = {
            item.code
            for item in evaluate(
                [p2_provider.read(call, None) for call in p2_provider.plan(None)],  # type: ignore[arg-type]
                spec=p2_spec,
            )
        }
        assert "A_FAN_CMD_INVALID" in p2_codes
    finally:
        server3.shutdown()
        server3.server_close()
        worker3.join(timeout=2)


def test_board_b_scheme_e2e_vcan_adapter_and_configurable_timeout():
    vcan_up_json = json.dumps(
        [
            {
                "ifname": "vcan0",
                "flags": ["NOARP", "UP", "LOWER_UP"],
                "operstate": "UNKNOWN",
                "linkinfo": {"info_kind": "vcan"},
                "stats64": {
                    "rx": {"packets": 12, "errors": 0, "dropped": 0},
                    "tx": {"packets": 0, "errors": 0, "dropped": 0},
                },
            }
        ]
    )
    vcan_down_json = json.dumps(
        [
            {
                "ifname": "vcan0",
                "flags": ["NOARP"],
                "operstate": "DOWN",
                "linkinfo": {"info_kind": "vcan"},
            }
        ]
    )
    parsed_up = parse_ip_link_can_json(vcan_up_json, "vcan0")
    assert parsed_up["operstate"] == "UP"
    assert parsed_up["can_state"] == "ERROR-ACTIVE"
    assert parsed_up["bitrate_bps"] is None
    parsed_down = parse_ip_link_can_json(vcan_down_json, "vcan0")
    assert parsed_down["can_state"] == "STOPPED"

    now = datetime.now(UTC)
    ts = now - timedelta(milliseconds=40)
    buf = CanCollectorBuffer(can_id_scheme="board_b")
    buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 07"), dlc=8, rx_utc=ts)
    buf.record_frame(0x300, bytes.fromhex("A4 01 3A 00 00 01 00 07"), dlc=8, rx_utc=ts)
    buf.record_frame(0x340, bytes.fromhex("DC 05 3C 02 00 88 13 07"), dlc=8, rx_utc=ts)

    server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=buf,
        uart_buffer=UartCollectorBuffer(discard_initial_partial=False),
        can_interface="vcan0",
        adapter_reader=lambda _iface: parsed_up,
        port_probe=lambda: False,
    )
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    worker.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        settings = Settings(
            _env_file=None,
            evidence_provider="http_collector",
            live_specification="aide_ecu",
            aide_can_id_scheme="board_b",
            collector_can_interface="vcan0",
            collector_base_url=base_url,
            llm_enabled=False,
        )
        with TestClient(create_app(settings)) as client:
            diag = client.post("/diagnose", json={}).json()
            assert {item["code"] for item in diag["findings"]} == {
                "LOCAL_ADAPTER_ACTIVE",
                "A_FAN_CMD_FRESH",
                "A_THERMAL_STATUS_FRESH",
                "B_FAN_STATUS_FRESH",
            }
            assert all(item["severity"] == "info" for item in diag["findings"])
            captured_ids = [
                item["data"]["can_id"] for item in diag["evidence"] if item["tool"] == "can.capture"
            ]
            assert captured_ids == ["0x100", "0x300", "0x340"]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)

    # Verify A_FAN_CMD 380 ms age: STALE at 300 ms (pjt20) vs FRESH at 500 ms (board_b).
    age_now = datetime.now(UTC)
    age_400_buf = CanCollectorBuffer(can_id_scheme="auto")
    ts_380 = age_now - timedelta(milliseconds=380)
    ts_fresh = age_now - timedelta(milliseconds=20)
    age_400_buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 07"), dlc=8, rx_utc=ts_380)
    age_400_buf.record_frame(
        0x300, bytes.fromhex("A4 01 3A 00 00 01 00 07"), dlc=8, rx_utc=ts_fresh
    )
    age_400_buf.record_frame(0x340, _build_b_fan_bytes(), dlc=8, rx_utc=ts_fresh)

    srv_t, wrk_t, url_t = _start_test_collector(
        age_400_buf, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec_pjt20 = build_live_specification(
            Settings(_env_file=None, live_specification="aide_ecu", aide_can_id_scheme="pjt20")
        )
        prov_pjt20 = HttpHardwareProvider(base_url=url_t, specification=spec_pjt20)
        codes_pjt20 = {
            item.code
            for item in evaluate(
                [prov_pjt20.read(c, None) for c in prov_pjt20.plan(None)],  # type: ignore[arg-type]
                spec=spec_pjt20,
            )
        }
        assert "A_FAN_CMD_STALE" in codes_pjt20

        spec_board_b = build_live_specification(
            Settings(_env_file=None, live_specification="aide_ecu", aide_can_id_scheme="board_b")
        )
        prov_board_b = HttpHardwareProvider(base_url=url_t, specification=spec_board_b)
        codes_board_b = {
            item.code
            for item in evaluate(
                [prov_board_b.read(c, None) for c in prov_board_b.plan(None)],  # type: ignore[arg-type]
                spec=spec_board_b,
            )
        }
        assert "A_FAN_CMD_FRESH" in codes_board_b

        spec_override = build_live_specification(
            Settings(
                _env_file=None,
                live_specification="aide_ecu",
                aide_can_id_scheme="board_b",
                aide_a_cmd_timeout_ms=300,
            )
        )
        prov_override = HttpHardwareProvider(base_url=url_t, specification=spec_override)
        codes_override = {
            item.code
            for item in evaluate(
                [prov_override.read(c, None) for c in prov_override.plan(None)],  # type: ignore[arg-type]
                spec=spec_override,
            )
        }
        assert "A_FAN_CMD_STALE" in codes_override
    finally:
        srv_t.shutdown()
        srv_t.server_close()
        wrk_t.join(timeout=2)


def test_aide_config_blank_overrides_custom_normalization_and_validation():
    blank_settings = Settings(
        _env_file=None,
        live_specification="aide_ecu",
        aide_a_fan_cmd_can_id="",
        aide_a_thermal_status_can_id="  ",
        aide_b_fan_status_can_id="",
        aide_a_cmd_timeout_ms="",  # type: ignore[arg-type]
        aide_status_timeout_ms="",  # type: ignore[arg-type]
    )
    assert blank_settings.aide_a_fan_cmd_can_id is None
    assert blank_settings.aide_a_cmd_timeout_ms is None
    default_spec = build_live_specification(blank_settings)
    assert isinstance(default_spec, LiveAideEcuSpecification)
    assert default_spec.can_id_scheme == "pjt20"
    assert default_spec.a_fan_cmd_can_id == "0x100"
    assert default_spec.a_thermal_status_can_id == "0x300"
    assert default_spec.b_fan_status_can_id == "0x340"

    custom_spec = build_live_specification(
        Settings(
            _env_file=None,
            live_specification="aide_ecu",
            aide_can_id_scheme="pjt20",
            aide_a_fan_cmd_can_id="0x11a",
        )
    )
    assert isinstance(custom_spec, LiveAideEcuSpecification)
    assert custom_spec.can_id_scheme == "custom"
    assert custom_spec.a_fan_cmd_can_id == "0x11A"

    with pytest.raises(ValidationError):
        Settings(_env_file=None, aide_a_fan_cmd_can_id="0x800")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, aide_a_fan_cmd_can_id="not-hex")
    with pytest.raises(ValidationError):
        LiveAideEcuSpecification(
            a_fan_cmd_can_id="0x100",
            a_thermal_status_can_id="0x100",
            b_fan_status_can_id="0x340",
        )


def test_aide_failsafe_state_and_bus_off_bitmask_and_capabilities():
    now = datetime.now(UTC)
    ts = now - timedelta(milliseconds=20)
    buf = CanCollectorBuffer()
    buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=ts)
    buf.record_frame(0x300, _build_a_thermal_bytes(alive_cnt=1), dlc=8, rx_utc=ts)
    buf.record_frame(
        0x340,
        _build_b_fan_bytes(
            fan_rpm=2400,
            duty_actual=100,
            fan_state=5,
            fault_code=0x0C,
            alive_cnt=1,
        ),
        dlc=8,
        rx_utc=ts,
    )
    server, worker, base_url = _start_test_collector(
        buf, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")
        provider = HttpHardwareProvider(base_url=base_url, specification=spec)
        evidence = [provider.read(call, None) for call in provider.plan(None)]  # type: ignore[arg-type]
        findings = evaluate_live_aide_ecu(evidence, spec)
        codes = {item.code for item in findings}
        assert {
            "BOARD_B_FAILSAFE_ACTIVE",
            "FAN_FAULT_CMD_TIMEOUT",
            "FAN_FAULT_CAN_BUS_OFF",
        } <= codes
        assert "FAN_FAULT_UNKNOWN_CODE" not in codes
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)

    buf_unknown = CanCollectorBuffer()
    buf_unknown.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=ts)
    buf_unknown.record_frame(0x300, _build_a_thermal_bytes(alive_cnt=1), dlc=8, rx_utc=ts)
    buf_unknown.record_frame(
        0x340,
        _build_b_fan_bytes(fan_state=5, fault_code=0x10, alive_cnt=1),
        dlc=8,
        rx_utc=ts,
    )
    server_u, worker_u, base_url_u = _start_test_collector(
        buf_unknown, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")
        provider_u = HttpHardwareProvider(base_url=base_url_u, specification=spec)
        evidence_u = [provider_u.read(call, None) for call in provider_u.plan(None)]  # type: ignore[arg-type]
        codes_u = {item.code for item in evaluate_live_aide_ecu(evidence_u, spec)}
        assert {"BOARD_B_FAILSAFE_ACTIVE", "FAN_FAULT_UNKNOWN_CODE"} <= codes_u
    finally:
        server_u.shutdown()
        server_u.server_close()
        worker_u.join(timeout=2)

    app = create_app(
        Settings(
            _env_file=None,
            evidence_provider="fixture",
            live_specification="aide_ecu",
            aide_b_fault_encoding="bitmask",
        )
    )
    with TestClient(app) as client:
        caps = client.get("/capabilities").json()
        assert caps["aide_b_fault_encoding"] == "bitmask"
        root_html = client.get("/").text
        assert "/static/app.js?v=0.1.9" in root_html


def test_aide_board_a_temp_initial_stuck_30s_and_recovery():
    now = datetime.now(UTC)

    # Under 30s unchanged initial temp -> no BOARD_A_TEMP_INITIAL_STUCK.
    buf_under = CanCollectorBuffer()
    t_u0 = now - timedelta(seconds=29)
    t_u1 = now - timedelta(milliseconds=50)
    buf_under.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=t_u1)
    buf_under.record_frame(
        0x300, _build_a_thermal_bytes(temp_raw=267, alive_cnt=1), dlc=8, rx_utc=t_u0
    )
    buf_under.record_frame(
        0x300, _build_a_thermal_bytes(temp_raw=267, alive_cnt=2), dlc=8, rx_utc=t_u1
    )
    buf_under.record_frame(0x340, _build_b_fan_bytes(alive_cnt=1), dlc=8, rx_utc=t_u1)
    srv1, wrk1, url1 = _start_test_collector(
        buf_under, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = build_live_specification(Settings(_env_file=None, live_specification="aide_ecu"))
        assert isinstance(spec, LiveAideEcuSpecification)
        assert spec.temp_initial_stuck_timeout_ms == 30000.0
        provider = HttpHardwareProvider(base_url=url1, specification=spec)
        ev1 = [provider.read(call, None) for call in provider.plan(None)]  # type: ignore[arg-type]
        codes1 = {item.code for item in evaluate_live_aide_ecu(ev1, spec)}
        assert "BOARD_A_TEMP_INITIAL_STUCK" not in codes1
    finally:
        srv1.shutdown()
        srv1.server_close()
        wrk1.join(timeout=2)

    # Over 30s unchanged initial temp with advancing alive_counter -> warning + LLM payload fields.
    buf_stuck = CanCollectorBuffer()
    t_s0 = now - timedelta(seconds=31)
    t_s1 = now - timedelta(milliseconds=20)
    buf_stuck.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=t_s1)
    buf_stuck.record_frame(
        0x300, _build_a_thermal_bytes(temp_raw=267, alive_cnt=1), dlc=8, rx_utc=t_s0
    )
    buf_stuck.record_frame(
        0x300, _build_a_thermal_bytes(temp_raw=267, alive_cnt=2), dlc=8, rx_utc=t_s1
    )
    buf_stuck.record_frame(0x340, _build_b_fan_bytes(alive_cnt=1), dlc=8, rx_utc=t_s1)
    srv2, wrk2, url2 = _start_test_collector(
        buf_stuck, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = build_live_specification(Settings(_env_file=None, live_specification="aide_ecu"))
        assert isinstance(spec, LiveAideEcuSpecification)
        provider2 = HttpHardwareProvider(base_url=url2, specification=spec)
        ev2 = [provider2.read(call, None) for call in provider2.plan(None)]  # type: ignore[arg-type]
        findings2 = evaluate_live_aide_ecu(ev2, spec)
        stuck = [item for item in findings2 if item.code == "BOARD_A_TEMP_INITIAL_STUCK"]
        assert len(stuck) == 1
        assert stuck[0].severity == "warning"

        payload = build_model_payload(ev2, findings2)
        thermal_ev = [item for item in payload["evidence"] if item["target"] == "a_thermal_status"][
            0
        ]
        assert thermal_ev["data"]["temp_ever_changed"] is False
        assert thermal_ev["data"]["temp_unchanged_frame_count"] == 2
        assert thermal_ev["data"]["temp_unchanged_ms"] >= 30000.0

        # 0.1 C change immediately marks temp_ever_changed=True and clears the finding.
        buf_stuck.record_frame(
            0x300,
            _build_a_thermal_bytes(temp_raw=268, alive_cnt=3),
            dlc=8,
            rx_utc=now - timedelta(milliseconds=5),
        )
        ev3 = [provider2.read(call, None) for call in provider2.plan(None)]  # type: ignore[arg-type]
        codes3 = {item.code for item in evaluate_live_aide_ecu(ev3, spec)}
        assert "BOARD_A_TEMP_INITIAL_STUCK" not in codes3
        thermal_ev3 = [item for item in ev3 if item.target == "a_thermal_status"][0]
        assert thermal_ev3.data["temp_ever_changed"] is True
    finally:
        srv2.shutdown()
        srv2.server_close()
        wrk2.join(timeout=2)

    custom_spec = build_live_specification(
        Settings(
            _env_file=None,
            live_specification="aide_ecu",
            aide_temp_initial_stuck_timeout_ms=15000,
        )
    )
    assert isinstance(custom_spec, LiveAideEcuSpecification)
    assert custom_spec.temp_initial_stuck_timeout_ms == 15000.0


def test_aide_board_b_vs_mv_decoding_and_invalid_sentinel():
    parsed_4998 = parse_b_fan_status_frame(
        0x340, _build_b_fan_bytes(fan_rpm=3200, duty_actual=100, vs_mv=4998), dlc=8
    )
    assert parsed_4998["valid"] is True
    assert parsed_4998["vs_mv"] == 4998
    assert parsed_4998["vs_valid"] is True

    parsed_zero = parse_b_fan_status_frame(0x340, _build_b_fan_bytes(vs_mv=0), dlc=8)
    assert parsed_zero["vs_mv"] == 0
    assert parsed_zero["vs_valid"] is True

    parsed_invalid = parse_b_fan_status_frame(0x340, _build_b_fan_bytes(vs_mv=0xFFFF), dlc=8)
    assert parsed_invalid["valid"] is True
    assert parsed_invalid["vs_mv"] is None
    assert parsed_invalid["vs_valid"] is False

    now = datetime.now(UTC)
    ts = now - timedelta(milliseconds=20)
    buf = CanCollectorBuffer()
    buf.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=ts)
    buf.record_frame(0x300, _build_a_thermal_bytes(alive_cnt=1), dlc=8, rx_utc=ts)
    buf.record_frame(
        0x340,
        _build_b_fan_bytes(fan_rpm=0, duty_actual=58, vs_mv=0xFFFF, alive_cnt=1),
        dlc=8,
        rx_utc=ts,
    )
    srv, wrk, url = _start_test_collector(buf, UartCollectorBuffer(discard_initial_partial=False))
    try:
        spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")
        provider = HttpHardwareProvider(base_url=url, specification=spec)
        ev = [provider.read(call, None) for call in provider.plan(None)]  # type: ignore[arg-type]
        fan_ev = [item for item in ev if item.target == "b_fan_status"][0]
        assert fan_ev.field_validity == {"vs_mv": False}
        assert fan_ev.data["vs_mv"] is None
        assert fan_ev.data["vs_valid"] is False

        findings = evaluate_live_aide_ecu(ev, spec)
        vs_findings = [item for item in findings if item.code == "BOARD_B_VS_INVALID"]
        assert len(vs_findings) == 1
        assert vs_findings[0].severity == "warning"

        payload = build_model_payload(ev, findings)
        fan_payload = [item for item in payload["evidence"] if item["target"] == "b_fan_status"][0]
        assert fan_payload["data"]["vs_valid"] is False
        assert fan_payload["data"]["vs_mv"] is None
    finally:
        srv.shutdown()
        srv.server_close()
        wrk.join(timeout=2)


def test_aide_board_b_vs_power_loss_vs_physical_stall_and_undervoltage():
    now = datetime.now(UTC)
    ts = now - timedelta(milliseconds=20)
    spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")

    def _run_case(vs_mv: int, fan_rpm: int, fan_state: int, fault_code: int):
        buf = CanCollectorBuffer()
        buf.record_frame(0x100, bytes.fromhex("46 00 00 00 00 00 00 01"), dlc=8, rx_utc=ts)
        buf.record_frame(0x300, _build_a_thermal_bytes(alive_cnt=1), dlc=8, rx_utc=ts)
        buf.record_frame(
            0x340,
            _build_b_fan_bytes(
                fan_rpm=fan_rpm,
                duty_actual=70,
                fan_state=fan_state,
                fault_code=fault_code,
                vs_mv=vs_mv,
                alive_cnt=1,
            ),
            dlc=8,
            rx_utc=ts,
        )
        srv, wrk, url = _start_test_collector(
            buf, UartCollectorBuffer(discard_initial_partial=False)
        )
        try:
            provider = HttpHardwareProvider(base_url=url, specification=spec)
            ev = [provider.read(call, None) for call in provider.plan(None)]  # type: ignore[arg-type]
            return evaluate_live_aide_ecu(ev, spec)
        finally:
            srv.shutdown()
            srv.server_close()
            wrk.join(timeout=2)

    # 1. 0 V + NO_ROTATION -> power loss confirmed, distinct from physical stall
    power_loss_findings = _run_case(vs_mv=0, fan_rpm=0, fan_state=3, fault_code=0x01)
    power_loss_by_code = {item.code: item for item in power_loss_findings}
    assert "FAN_FAULT_NO_ROTATION" in power_loss_by_code
    assert power_loss_by_code["BOARD_B_VS_POWER_LOSS"].severity == "error"
    assert power_loss_by_code["FAN_NO_ROTATION_POWER_LOSS_CONFIRMED"].severity == "error"
    assert "BOARD_B_VS_UNDERVOLTAGE" not in power_loss_by_code

    # 2. 5 V + NO_ROTATION -> physical stall only (no voltage errors)
    stall_codes = {
        item.code for item in _run_case(vs_mv=5000, fan_rpm=0, fan_state=3, fault_code=0x01)
    }
    assert "FAN_FAULT_NO_ROTATION" in stall_codes
    assert "BOARD_B_VS_POWER_LOSS" not in stall_codes
    assert "FAN_NO_ROTATION_POWER_LOSS_CONFIRMED" not in stall_codes
    assert "BOARD_B_VS_UNDERVOLTAGE" not in stall_codes

    # 3. 2.4 V (< 3,000 mV) -> undervoltage warning only
    uv_by_code = {
        item.code: item for item in _run_case(vs_mv=2400, fan_rpm=900, fan_state=2, fault_code=0)
    }
    assert uv_by_code["BOARD_B_VS_UNDERVOLTAGE"].severity == "warning"
    assert "BOARD_B_VS_POWER_LOSS" not in uv_by_code

    # 4. INIT state (fan_state=0) with 0 V -> exempt
    init_codes = {item.code for item in _run_case(vs_mv=0, fan_rpm=0, fan_state=0, fault_code=0)}
    assert "BOARD_B_VS_POWER_LOSS" not in init_codes
    assert "BOARD_B_VS_UNDERVOLTAGE" not in init_codes

    # 5. Custom voltage thresholds via Settings
    custom_spec = build_live_specification(
        Settings(
            _env_file=None,
            live_specification="aide_ecu",
            aide_fan_vs_min_mv=3200,
            aide_fan_vs_power_loss_mv=400,
        )
    )
    assert isinstance(custom_spec, LiveAideEcuSpecification)
    assert custom_spec.fan_vs_min_mv == 3200
    assert custom_spec.fan_vs_power_loss_mv == 400


def test_aide_board_a_init_temp_invalid_exempt_and_updated_messages():
    now = datetime.now(UTC)
    ts = now - timedelta(milliseconds=20)

    # 1. a_state=0 (INIT), temp=0x7FFF, thermal_state=3, fault_flags=0 -> no BOARD_A_TEMP_INVALID
    buf_init = CanCollectorBuffer()
    buf_init.record_frame(0x100, bytes.fromhex("64 00 00 00 00 00 00 01"), dlc=8, rx_utc=ts)
    buf_init.record_frame(
        0x300,
        _build_a_thermal_bytes(
            temp_raw=0x7FFF,
            duty_target=100,
            a_state=0,
            thermal_state=3,
            fault_flags=0x00,
            alive_cnt=1,
        ),
        dlc=8,
        rx_utc=ts,
    )
    buf_init.record_frame(0x340, _build_b_fan_bytes(alive_cnt=1), dlc=8, rx_utc=ts)
    srv_i, wrk_i, url_i = _start_test_collector(
        buf_init, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")
        provider_i = HttpHardwareProvider(base_url=url_i, specification=spec)
        ev_i = [provider_i.read(call, None) for call in provider_i.plan(None)]  # type: ignore[arg-type]
        codes_i = {item.code for item in evaluate_live_aide_ecu(ev_i, spec)}
        assert "BOARD_A_INIT_STATE" in codes_i
        assert "BOARD_A_TEMP_INVALID" not in codes_i
    finally:
        srv_i.shutdown()
        srv_i.server_close()
        wrk_i.join(timeout=2)

    # 2. a_state=1 (NORMAL), temp=0x7FFF, thermal_state=3, fault_flags=0 -> BOARD_A_TEMP_INVALID
    buf_norm = CanCollectorBuffer()
    buf_norm.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=ts)
    buf_norm.record_frame(
        0x300,
        _build_a_thermal_bytes(
            temp_raw=0x7FFF,
            duty_target=58,
            a_state=1,
            thermal_state=3,
            fault_flags=0x00,
            alive_cnt=1,
        ),
        dlc=8,
        rx_utc=ts,
    )
    buf_norm.record_frame(0x340, _build_b_fan_bytes(alive_cnt=1), dlc=8, rx_utc=ts)
    srv_n, wrk_n, url_n = _start_test_collector(
        buf_norm, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")
        provider_n = HttpHardwareProvider(base_url=url_n, specification=spec)
        ev_n = [provider_n.read(call, None) for call in provider_n.plan(None)]  # type: ignore[arg-type]
        codes_n = {item.code for item in evaluate_live_aide_ecu(ev_n, spec)}
        assert "BOARD_A_TEMP_INVALID" in codes_n
    finally:
        srv_n.shutdown()
        srv_n.server_close()
        wrk_n.join(timeout=2)

    # 3. THERMAL_STATE_OVER_TEMP omits 55°C and FAN_FAULT_CAN_BUS_OFF mentions 50프레임
    buf_msg = CanCollectorBuffer()
    buf_msg.record_frame(0x100, bytes.fromhex("64 00 00 00 00 00 00 01"), dlc=8, rx_utc=ts)
    buf_msg.record_frame(
        0x300,
        _build_a_thermal_bytes(
            temp_raw=305,
            duty_target=100,
            a_state=1,
            thermal_state=2,
            fault_flags=0x00,
            alive_cnt=1,
        ),
        dlc=8,
        rx_utc=ts,
    )
    buf_msg.record_frame(
        0x340,
        _build_b_fan_bytes(
            fan_rpm=3000, duty_actual=100, fan_state=2, fault_code=0x08, alive_cnt=1
        ),
        dlc=8,
        rx_utc=ts,
    )
    srv_m, wrk_m, url_m = _start_test_collector(
        buf_msg, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = LiveAideEcuSpecification(b_fault_encoding="bitmask")
        provider_m = HttpHardwareProvider(base_url=url_m, specification=spec)
        ev_m = [provider_m.read(call, None) for call in provider_m.plan(None)]  # type: ignore[arg-type]
        findings_m = evaluate_live_aide_ecu(ev_m, spec)
        over_temp = [item for item in findings_m if item.code == "THERMAL_STATE_OVER_TEMP"]
        bus_off = [item for item in findings_m if item.code == "FAN_FAULT_CAN_BUS_OFF"]
        assert len(over_temp) == 1
        assert "55°C" not in over_temp[0].message
        assert len(bus_off) == 1
        assert "50프레임" in bus_off[0].message
    finally:
        srv_m.shutdown()
        srv_m.server_close()
        wrk_m.join(timeout=2)


def test_aide_board_a_runtime_and_test_mode_temp_stuck():
    now = datetime.now(UTC)

    # 1. TEST mode (a_state=3) unchanged for 5s -> below 8s threshold (no false positive).
    buf_t5 = CanCollectorBuffer()
    t5_recent = now - timedelta(milliseconds=20)
    buf_t5.record_frame(0x100, bytes.fromhex("64 00 00 00 00 00 00 01"), dlc=8, rx_utc=t5_recent)
    buf_t5.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=267, a_state=1, alive_cnt=1),
        dlc=8,
        rx_utc=now - timedelta(seconds=10),
    )
    buf_t5.record_frame(
        0x300,
        _build_a_thermal_bytes(
            temp_raw=310, duty_target=100, a_state=3, thermal_state=2, alive_cnt=2
        ),
        dlc=8,
        rx_utc=now - timedelta(seconds=5),
    )
    buf_t5.record_frame(
        0x300,
        _build_a_thermal_bytes(
            temp_raw=310, duty_target=100, a_state=3, thermal_state=2, alive_cnt=3
        ),
        dlc=8,
        rx_utc=t5_recent,
    )
    buf_t5.record_frame(0x340, _build_b_fan_bytes(alive_cnt=1), dlc=8, rx_utc=t5_recent)
    srv_t5, wrk_t5, url_t5 = _start_test_collector(
        buf_t5, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = build_live_specification(Settings(_env_file=None, live_specification="aide_ecu"))
        assert isinstance(spec, LiveAideEcuSpecification)
        assert spec.temp_test_stuck_timeout_ms == 8000.0
        assert spec.temp_runtime_stuck_timeout_ms == 60000.0
        prov = HttpHardwareProvider(base_url=url_t5, specification=spec)
        ev = [prov.read(call, None) for call in prov.plan(None)]  # type: ignore[arg-type]
        codes = {item.code for item in evaluate_live_aide_ecu(ev, spec)}
        assert "BOARD_A_TEST_MODE_ACTIVE" in codes
        assert "BOARD_A_TEMP_STUCK" not in codes
    finally:
        srv_t5.shutdown()
        srv_t5.server_close()
        wrk_t5.join(timeout=2)

    # 2. TEST mode (a_state=3) unchanged for 9s after prior change -> BOARD_A_TEMP_STUCK warning.
    buf_t9 = CanCollectorBuffer()
    t9_recent = now - timedelta(milliseconds=20)
    buf_t9.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=t9_recent)
    buf_t9.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=267, a_state=1, alive_cnt=1),
        dlc=8,
        rx_utc=now - timedelta(seconds=12),
    )
    buf_t9.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=268, a_state=3, alive_cnt=2),
        dlc=8,
        rx_utc=now - timedelta(seconds=9),
    )
    buf_t9.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=268, a_state=3, alive_cnt=3),
        dlc=8,
        rx_utc=t9_recent,
    )
    buf_t9.record_frame(0x340, _build_b_fan_bytes(alive_cnt=1), dlc=8, rx_utc=t9_recent)
    srv_t9, wrk_t9, url_t9 = _start_test_collector(
        buf_t9, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = build_live_specification(Settings(_env_file=None, live_specification="aide_ecu"))
        assert isinstance(spec, LiveAideEcuSpecification)
        prov = HttpHardwareProvider(base_url=url_t9, specification=spec)
        ev = [prov.read(call, None) for call in prov.plan(None)]  # type: ignore[arg-type]
        findings = evaluate_live_aide_ecu(ev, spec)
        stuck = [item for item in findings if item.code == "BOARD_A_TEMP_STUCK"]
        assert len(stuck) == 1
        assert stuck[0].severity == "warning"
        assert "TEST" in stuck[0].message
        assert all(item.code != "BOARD_A_TEMP_INITIAL_STUCK" for item in findings)
    finally:
        srv_t9.shutdown()
        srv_t9.server_close()
        wrk_t9.join(timeout=2)

    # 3. Normal runtime unchanged 35s (<60s) -> not emitted.
    buf_r35 = CanCollectorBuffer()
    r35_recent = now - timedelta(milliseconds=20)
    buf_r35.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=r35_recent)
    buf_r35.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=267, a_state=1, alive_cnt=1),
        dlc=8,
        rx_utc=now - timedelta(seconds=65),
    )
    buf_r35.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=268, a_state=1, alive_cnt=2),
        dlc=8,
        rx_utc=now - timedelta(seconds=35),
    )
    buf_r35.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=268, a_state=1, alive_cnt=3),
        dlc=8,
        rx_utc=r35_recent,
    )
    buf_r35.record_frame(0x340, _build_b_fan_bytes(alive_cnt=1), dlc=8, rx_utc=r35_recent)
    srv_r35, wrk_r35, url_r35 = _start_test_collector(
        buf_r35, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = build_live_specification(Settings(_env_file=None, live_specification="aide_ecu"))
        assert isinstance(spec, LiveAideEcuSpecification)
        prov = HttpHardwareProvider(base_url=url_r35, specification=spec)
        ev = [prov.read(call, None) for call in prov.plan(None)]  # type: ignore[arg-type]
        codes = {item.code for item in evaluate_live_aide_ecu(ev, spec)}
        assert "BOARD_A_TEMP_STUCK" not in codes
    finally:
        srv_r35.shutdown()
        srv_r35.server_close()
        wrk_r35.join(timeout=2)

    # 4. Normal runtime unchanged 61s (>=60s) -> BOARD_A_TEMP_STUCK warning, cleared on change.
    buf_r61 = CanCollectorBuffer()
    r61_recent = now - timedelta(milliseconds=20)
    buf_r61.record_frame(0x100, bytes.fromhex("3A 00 00 00 00 00 00 01"), dlc=8, rx_utc=r61_recent)
    buf_r61.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=267, a_state=1, alive_cnt=1),
        dlc=8,
        rx_utc=now - timedelta(seconds=65),
    )
    buf_r61.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=268, a_state=1, alive_cnt=2),
        dlc=8,
        rx_utc=now - timedelta(seconds=61),
    )
    buf_r61.record_frame(
        0x300,
        _build_a_thermal_bytes(temp_raw=268, a_state=1, alive_cnt=3),
        dlc=8,
        rx_utc=r61_recent,
    )
    buf_r61.record_frame(0x340, _build_b_fan_bytes(alive_cnt=1), dlc=8, rx_utc=r61_recent)
    srv_r61, wrk_r61, url_r61 = _start_test_collector(
        buf_r61, UartCollectorBuffer(discard_initial_partial=False)
    )
    try:
        spec = build_live_specification(Settings(_env_file=None, live_specification="aide_ecu"))
        assert isinstance(spec, LiveAideEcuSpecification)
        prov = HttpHardwareProvider(base_url=url_r61, specification=spec)
        ev = [prov.read(call, None) for call in prov.plan(None)]  # type: ignore[arg-type]
        findings = evaluate_live_aide_ecu(ev, spec)
        stuck = [item for item in findings if item.code == "BOARD_A_TEMP_STUCK"]
        assert len(stuck) == 1
        assert stuck[0].severity == "warning"

        buf_r61.record_frame(
            0x300,
            _build_a_thermal_bytes(temp_raw=269, a_state=1, alive_cnt=4),
            dlc=8,
            rx_utc=now - timedelta(milliseconds=5),
        )
        ev_recovered = [prov.read(call, None) for call in prov.plan(None)]  # type: ignore[arg-type]
        codes_recovered = {item.code for item in evaluate_live_aide_ecu(ev_recovered, spec)}
        assert "BOARD_A_TEMP_STUCK" not in codes_recovered
    finally:
        srv_r61.shutdown()
        srv_r61.server_close()
        wrk_r61.join(timeout=2)

    custom_spec = build_live_specification(
        Settings(
            _env_file=None,
            live_specification="aide_ecu",
            aide_temp_runtime_stuck_timeout_ms=45000,
            aide_temp_test_stuck_timeout_ms=12000,
        )
    )
    assert isinstance(custom_spec, LiveAideEcuSpecification)
    assert custom_spec.temp_runtime_stuck_timeout_ms == 45000.0
    assert custom_spec.temp_test_stuck_timeout_ms == 12000.0
