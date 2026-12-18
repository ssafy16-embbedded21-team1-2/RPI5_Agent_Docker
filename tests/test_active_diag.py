import json
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from rpi5_agent.active_diag import (
    ActiveDiagClient,
    ActiveDiagPolicyError,
    DisabledActiveDiagTransport,
    IsotpReassembler,
    LoopbackActiveDiagTransport,
    SingleFrameDiagItem,
    SingleFrameResult,
    TransportExchange,
    UdsNrc,
    UdsServiceId,
    assess_active_diag,
    decode_single_frame_response,
    decode_uds_response,
    encode_isotp_flow_control,
    encode_isotp_frames,
    encode_single_frame_request,
    encode_uds_read_did_request,
    encode_uds_read_dtc_request,
    encode_uds_tester_present_request,
    ensure_no_fault_injection,
    ensure_read_only_uds_request,
)
from rpi5_agent.api import create_app
from rpi5_agent.config import Settings, build_active_diag_specification
from rpi5_agent.evidence_summary import build_model_payload
from rpi5_agent.hw_collector import (
    CanCollectorBuffer,
    CollectorActiveDiagConfig,
    UartCollectorBuffer,
    create_collector_http_server,
)
from rpi5_agent.models import ToolError, ToolResult
from rpi5_agent.specification import (
    ACTIVE_DIAG_SPECIFICATION,
    AIDE_ECU_SPECIFICATION,
    ActiveDiagSpecification,
)


def _sf8_spec(*, endianness: str = "little", padding: int = 0x00) -> ActiveDiagSpecification:
    return ActiveDiagSpecification(
        enabled=True,
        protocol="single_frame_v1",
        padding_byte=padding,  # type: ignore[arg-type]
        data_endianness=endianness,  # type: ignore[arg-type]
    )


def _uds_spec(*, endianness: str = "big", padding: int = 0xCC) -> ActiveDiagSpecification:
    return ActiveDiagSpecification(
        enabled=True,
        protocol="uds_isotp",
        padding_byte=padding,  # type: ignore[arg-type]
        data_endianness=endianness,  # type: ignore[arg-type]
    )


def test_active_diag_spec_and_settings_validation() -> None:
    assert ACTIVE_DIAG_SPECIFICATION.enabled is False
    assert ACTIVE_DIAG_SPECIFICATION.protocol == "single_frame_v1"
    assert ACTIVE_DIAG_SPECIFICATION.allow_fault_injection is False

    # Reject duplicate CAN IDs across targets and autonomous fault injection.
    with pytest.raises(ValidationError):
        ActiveDiagSpecification(board_a_tx_can_id="0x680", board_b_tx_can_id="0x680")
    with pytest.raises(ValidationError):
        ActiveDiagSpecification(allow_fault_injection=True)

    # Reject collisions with periodic Aide ECU telemetry IDs (0x100/0x300/0x340).
    for periodic_id in ("0x100", "0x300", "0x340"):
        colliding = ActiveDiagSpecification(board_a_tx_can_id=periodic_id)
        with pytest.raises(ValueError, match="collide"):
            colliding.validate_against_aide_spec(AIDE_ECU_SPECIFICATION)

    # Settings defaults & hex padding parsing.
    default_settings = Settings(_env_file=None)
    assert build_active_diag_specification(default_settings) is ACTIVE_DIAG_SPECIFICATION

    settings = Settings(
        _env_file=None,
        live_specification="aide_ecu",
        active_diag_enabled=True,
        active_diag_protocol="uds_isotp",
        active_diag_padding_byte="0xCC",  # type: ignore[arg-type]
        active_diag_endianness="big",
    )
    built = build_active_diag_specification(settings)
    assert built.enabled is True
    assert built.protocol == "uds_isotp"
    assert built.padding_byte == 0xCC
    assert built.data_endianness == "big"

    bad_settings = Settings(
        _env_file=None,
        live_specification="aide_ecu",
        active_diag_enabled=True,
        active_diag_board_b_rx_can_id="0x340",
    )
    with pytest.raises(ValueError, match="collide"):
        build_active_diag_specification(bad_settings)


def test_candidate_1_single_frame_roundtrip_le_and_be() -> None:
    assert encode_single_frame_request(SingleFrameDiagItem.IDENTITY_BOOT) == bytes.fromhex(
        "0100000000000000"
    )
    assert encode_single_frame_request(
        SingleFrameDiagItem.FAN_HW_SELFCHECK, padding_byte=0xCC
    ) == bytes.fromhex("03CCCCCCCCCCCCCC")

    # 0x01 IDENTITY_BOOT: LE vs BE unpacking
    resp_01_le = bytes([0x01, SingleFrameResult.OK, 0x07, 0x00, 0x04, 0x34, 0x12, 0x03])
    dec_le = decode_single_frame_response(
        resp_01_le, expected_item=SingleFrameDiagItem.IDENTITY_BOOT, endianness="little"
    )
    assert dec_le.status == "ok"
    assert dec_le.data["boot_counter"] == 7
    assert dec_le.data["reset_reason_flags"] == 0x04
    assert dec_le.data["fw_build_tag"] == 0x1234
    assert dec_le.data["capabilities"] == 0x03

    resp_01_be = bytes([0x01, SingleFrameResult.OK, 0x00, 0x07, 0x04, 0x12, 0x34, 0x03])
    dec_be = decode_single_frame_response(
        resp_01_be, expected_item=SingleFrameDiagItem.IDENTITY_BOOT, endianness="big"
    )
    assert dec_be.status == "ok"
    assert dec_be.data["boot_counter"] == 7
    assert dec_be.data["fw_build_tag"] == 0x1234

    # 0x02 CAN_HEALTH (FAULT + last_cmd_age_10ms=52 -> 520 ms)
    resp_02 = bytes([0x02, SingleFrameResult.FAULT, 132, 8, 3, 1, 52, 0x00])
    dec_02 = decode_single_frame_response(
        resp_02, expected_item=SingleFrameDiagItem.CAN_HEALTH, endianness="little"
    )
    assert dec_02.status == "ok"
    assert dec_02.data["diag_result"] == "fault"
    assert dec_02.data["tec"] == 132
    assert dec_02.data["last_cmd_age_ms"] == 520

    # 0x03 FAN_HW_SELFCHECK (LE & invalid result/flag cases)
    resp_03 = bytes([0x03, SingleFrameResult.OK, 60, 0, 0xDC, 0x05, 1, 1])
    dec_03 = decode_single_frame_response(
        resp_03, expected_item=SingleFrameDiagItem.FAN_HW_SELFCHECK
    )
    assert dec_03.status == "ok"
    assert dec_03.data["measured_rpm"] == 1500
    assert dec_03.data["hall_pulse_ok"] is True
    assert dec_03.data["driver_enable"] is True

    unsup = decode_single_frame_response(
        bytes([0x03, SingleFrameResult.UNSUPPORTED, 0, 0, 0, 0, 0, 0])
    )
    assert unsup.status == "unsupported"
    assert unsup.error == ToolError(code="diag_item_unsupported")

    assert decode_single_frame_response(b"\x01\x00").status == "invalid"
    assert decode_single_frame_response(
        bytes([0x02, 0, 0, 0, 0, 0, 0, 0]),
        expected_item=SingleFrameDiagItem.IDENTITY_BOOT,
    ).error == ToolError(code="diag_item_mismatch")
    assert decode_single_frame_response(bytes([0x01, 0x09, 0, 0, 0, 0, 0, 0])).status == "invalid"
    assert decode_single_frame_response(bytes([0x03, 0x00, 0, 0, 0, 0, 2, 1])).status == "invalid"


def test_isotp_segmentation_multiframe_sn_wrapping_and_validation() -> None:
    # Single Frame <= 7B
    sf_pdu = encode_uds_read_did_request(0xF189)
    sf_frames = encode_isotp_frames(sf_pdu, padding_byte=0xCC)
    assert len(sf_frames) == 1
    assert sf_frames[0] == bytes.fromhex("0322F189CCCCCCCC")
    reassembler = IsotpReassembler(max_payload_bytes=128)
    assert reassembler.feed(sf_frames[0]) == sf_pdu
    assert reassembler.needs_flow_control is False

    # Multi-Frame > 105B so SN wraps 0xF -> 0x0 -> 0x1 (6 + 17*7 = 125 bytes)
    large_pdu = bytes(i & 0xFF for i in range(120))
    frames = encode_isotp_frames(large_pdu, padding_byte=0xCC, max_payload_bytes=128)
    assert len(frames) == 18
    assert all(len(frame) == 8 for frame in frames)
    assert frames[0][:2] == bytes([0x10, 120])
    # First CF SN=1, 15th CF (index 15) SN=0xF, 16th CF SN=0x0, 17th CF SN=0x1
    assert frames[1][0] == 0x21
    assert frames[15][0] == 0x2F
    assert frames[16][0] == 0x20
    assert frames[17][0] == 0x21

    fc = encode_isotp_flow_control(flow_status=0x00, block_size=0, st_min_ms=10, padding_byte=0xCC)
    assert fc == bytes.fromhex("30000ACCCCCCCCCC")

    reassembler.reset()
    assembled: bytes | None = None
    for idx, frame in enumerate(frames):
        assembled = reassembler.feed(frame)
        if idx == 0:
            assert reassembler.needs_flow_control is True
    assert assembled == large_pdu
    assert reassembler.needs_flow_control is False

    # Sequence mismatch & invalid frame checks
    bad_frames = list(frames)
    bad_frames[2] = bytes([0x29]) + bad_frames[2][1:]
    reassembler.reset()
    reassembler.feed(bad_frames[0])
    reassembler.feed(bad_frames[1])
    with pytest.raises(ValueError, match="sequence number mismatch"):
        reassembler.feed(bad_frames[2])

    with pytest.raises(ValueError, match="without active First Frame"):
        IsotpReassembler().feed(frames[1])

    with pytest.raises(ValueError, match="First Frame total length"):
        IsotpReassembler(max_payload_bytes=32).feed(bytes([0x10, 64, 0, 0, 0, 0, 0, 0]))

    with pytest.raises(ValueError, match="exactly 8 bytes"):
        IsotpReassembler().feed(b"\x01\x02")


def test_read_only_uds_policy_and_fault_injection_blocks() -> None:
    spec = _uds_spec()

    for forbidden_sid in (0x10, 0x11, 0x14, 0x27, 0x2E, 0x31):
        with pytest.raises(ActiveDiagPolicyError) as exc_info:
            ensure_read_only_uds_request(forbidden_sid, spec=spec, did=0xF190)
        assert exc_info.value.code == "uds_service_not_allowed"

    with pytest.raises(ActiveDiagPolicyError) as did_exc:
        ensure_read_only_uds_request(0x22, spec=spec, did=0xDEAD)
    assert did_exc.value.code == "uds_did_not_allowed"

    # Allowed read-only services pass cleanly
    ensure_read_only_uds_request(0x22, spec=spec, did=0xF189)
    ensure_read_only_uds_request(0x19, spec=spec)
    ensure_read_only_uds_request(0x3E, spec=spec)

    # F-10 fault injection permanently forbidden
    ensure_no_fault_injection(allow_fault_injection=False)
    with pytest.raises(ActiveDiagPolicyError) as fi_exc:
        ensure_no_fault_injection(allow_fault_injection=True)
    assert fi_exc.value.code == "fault_injection_forbidden"


def test_client_disabled_loopback_uds_and_assessment_integration() -> None:
    # 1. Disabled by default (never invokes transport)
    disabled_client = ActiveDiagClient()
    res_disabled = disabled_client.query_single_frame("board_b", SingleFrameDiagItem.IDENTITY_BOOT)
    assert res_disabled.status == "unavailable"
    assert res_disabled.error == ToolError(code="active_diag_disabled", reason="profile_disabled")
    disabled_findings = assess_active_diag([res_disabled], spec=ACTIVE_DIAG_SPECIFICATION)
    assert [f.code for f in disabled_findings] == ["ACTIVE_DIAG_DISABLED"]

    # 2. single_frame_v1 end-to-end: boot counter delta + CAN health + Hall fault
    tx_01 = encode_single_frame_request(SingleFrameDiagItem.IDENTITY_BOOT)
    tx_02 = encode_single_frame_request(SingleFrameDiagItem.CAN_HEALTH)
    tx_03 = encode_single_frame_request(SingleFrameDiagItem.FAN_HW_SELFCHECK)
    sf_transport = LoopbackActiveDiagTransport(
        responses={
            ("0x681", tx_01): TransportExchange(
                status="ok",
                frames=[bytes([0x01, 0x00, 0x05, 0x00, 0x08, 0x21, 0x43, 0x03])],
            ),
            ("0x681", tx_02): TransportExchange(
                status="ok",
                frames=[bytes([0x02, 0x01, 140, 12, 5, 1, 45, 0x00])],
            ),
            ("0x681", tx_03): TransportExchange(
                status="ok",
                frames=[bytes([0x03, 0x01, 60, 0, 0, 0, 0, 1])],
            ),
        }
    )
    sf_client = ActiveDiagClient(spec=_sf8_spec(), transport=sf_transport)
    r_boot = sf_client.query_single_frame(
        "board_b", SingleFrameDiagItem.IDENTITY_BOOT, previous_boot_counter=4
    )
    r_health = sf_client.query_single_frame("board_b", SingleFrameDiagItem.CAN_HEALTH)
    r_fan = sf_client.query_single_frame("board_b", SingleFrameDiagItem.FAN_HW_SELFCHECK)

    for item in (r_boot, r_health, r_fan):
        ToolResult.model_validate(item.model_dump())

    sf_findings = assess_active_diag([r_boot, r_health, r_fan], spec=_sf8_spec())
    assert [f.code for f in sf_findings] == [
        "ACTIVE_DIAG_ECU_REBOOTED",
        "ACTIVE_DIAG_REMOTE_CAN_DEGRADED",
        "ACTIVE_DIAG_HALL_SENSOR_NO_PULSE",
    ]
    assert sf_findings[2].severity == "error"

    # 3. uds_isotp end-to-end: DID read, DTC read, write block, NRC 0x31 & NRC 0x78
    uds_spec = _uds_spec()
    tx_did = encode_isotp_frames(encode_uds_read_did_request(0xF189), padding_byte=0xCC)
    tx_dtc = encode_isotp_frames(encode_uds_read_dtc_request(), padding_byte=0xCC)
    tx_did_unavail = encode_isotp_frames(encode_uds_read_did_request(0x0102), padding_byte=0xCC)
    tx_tp = encode_isotp_frames(encode_uds_tester_present_request(), padding_byte=0xCC)

    rx_did = encode_isotp_frames(bytes.fromhex("62F1890432"), padding_byte=0xCC)
    rx_dtc = encode_isotp_frames(bytes.fromhex("5902FF0102032F"), padding_byte=0xCC)
    rx_nrc_31 = encode_isotp_frames(
        bytes([0x7F, 0x22, int(UdsNrc.REQUEST_OUT_OF_RANGE)]), padding_byte=0xCC
    )
    rx_nrc_78 = encode_isotp_frames(
        bytes([0x7F, 0x3E, int(UdsNrc.RESPONSE_PENDING)]), padding_byte=0xCC
    )

    uds_transport = LoopbackActiveDiagTransport(
        responses={
            ("0x680", tx_did[0]): TransportExchange(status="ok", frames=rx_did),
            ("0x680", tx_dtc[0]): TransportExchange(status="ok", frames=rx_dtc),
            ("0x680", tx_did_unavail[0]): TransportExchange(status="ok", frames=rx_nrc_31),
            ("0x680", tx_tp[0]): TransportExchange(status="ok", frames=rx_nrc_78),
        }
    )
    uds_client = ActiveDiagClient(spec=uds_spec, transport=uds_transport)
    r_did = uds_client.query_uds_did("board_a", 0xF189)
    r_dtc = uds_client.query_uds_dtc("board_a")
    r_nrc_31 = uds_client.query_uds_did("board_a", 0x0102)
    r_nrc_78 = uds_client.query_uds_raw_service("board_a", int(UdsServiceId.TESTER_PRESENT))
    r_write_blocked = uds_client.query_uds_raw_service("board_a", 0x2E, did=0xF190)

    assert r_did.status == "ok" and r_did.data["fw_build_tag"] == 0x0432
    assert r_dtc.status == "ok" and r_dtc.data["primary_dtc_code"] == "0x010203"
    assert r_nrc_31.status == "unsupported"
    assert r_nrc_31.error == ToolError(code="uds_negative_response", service_id=0x22, nrc=0x31)
    assert r_nrc_78.status == "timeout"
    assert r_nrc_78.error is not None and r_nrc_78.error.nrc == 0x78
    assert r_write_blocked.status == "unavailable"
    assert r_write_blocked.error == ToolError(
        code="uds_service_not_allowed", reason="denied", service_id=0x2E
    )

    uds_findings = assess_active_diag([r_did, r_dtc, r_nrc_31, r_nrc_78], spec=uds_spec)
    assert [f.code for f in uds_findings] == [
        "ACTIVE_DIAG_IDENTITY_OK",
        "ACTIVE_DIAG_DTC_PRESENT",
        "ACTIVE_DIAG_UNSUPPORTED",
        "ACTIVE_DIAG_TIMEOUT",
    ]
    assert "0x78" in uds_findings[3].message

    # Verify evidence_summary allowlist retains safe scalar fields for LLM payload
    payload = build_model_payload([r_boot, r_did, r_dtc], sf_findings + uds_findings)
    evidence_map = {item["tool"]: item["data"] for item in payload["evidence"]}
    assert evidence_map["can.read_boot_record"]["boot_counter"] == 5
    assert evidence_map["can.read_boot_record"]["boot_counter_delta"] == 1
    assert evidence_map["can.get_identity"]["fw_build_tag"] == 0x0432
    assert evidence_map["can.check_dtc"]["primary_dtc_code"] == "0x010203"

    # Sanity check direct decode_uds_response helper handles unexpected SID cleanly
    assert decode_uds_response(b"\x50\x01", expected_sid=0x22).status == "invalid"
    assert DisabledActiveDiagTransport().exchange_frames(
        tx_can_id="0x680", rx_can_id="0x600", frames=[b"\x01" * 8], timeout_ms=300
    ).error == ToolError(code="active_diag_disabled", reason="profile_disabled")


def _post_json(url: str, body: dict) -> tuple[int, dict]:
    req = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_collector_diag_query_gate_and_single_frame_exchange() -> None:
    # Default read-only collector rejects POST /diag/query with 405.
    ro_server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=CanCollectorBuffer(),
        uart_buffer=UartCollectorBuffer(discard_initial_partial=False),
        adapter_reader=lambda _iface: {"operstate": "UP", "can_state": "ERROR-ACTIVE"},
        port_probe=lambda: False,
    )
    ro_thread = Thread(target=ro_server.serve_forever, daemon=True)
    ro_thread.start()
    try:
        ro_url = f"http://127.0.0.1:{ro_server.server_port}"
        with urlopen(f"{ro_url}/health", timeout=2.0) as resp:
            ro_health = json.loads(resp.read().decode("utf-8"))
        assert ro_health["read_only"] is True
        assert ro_health["active_diag_enabled"] is False

        status, body = _post_json(f"{ro_url}/diag/query", {"target": "board_b", "diag_item": 1})
        assert status == 405
        assert body == {"error": "read_only_collector"}
    finally:
        ro_server.shutdown()
        ro_server.server_close()
        ro_thread.join(timeout=2)

    # Enabled restricted collector bridge validates inputs and swaps 8B frames.
    captured_calls: list[tuple[str, int, int, bytes, float]] = []

    def fake_exchanger(
        iface: str, *, tx_can_id: int, rx_can_id: int, tx_frame: bytes, timeout_ms: float
    ) -> dict:
        captured_calls.append((iface, tx_can_id, rx_can_id, tx_frame, timeout_ms))
        if tx_can_id == 0x681 and tx_frame[0] == 1:
            return {"status": "ok", "response_hex": "0100070004320403"}
        if tx_can_id == 0x680 and tx_frame[0] == 2:
            return {"status": "timeout", "error": "active_diag_timeout"}
        return {"status": "unavailable", "error": "unexpected_test_call"}

    rw_server = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=CanCollectorBuffer(),
        uart_buffer=UartCollectorBuffer(discard_initial_partial=False),
        adapter_reader=lambda _iface: {"operstate": "UP", "can_state": "ERROR-ACTIVE"},
        port_probe=lambda: False,
        active_diag_spec=CollectorActiveDiagConfig(enabled=True),
        active_diag_exchanger=fake_exchanger,
    )
    rw_thread = Thread(target=rw_server.serve_forever, daemon=True)
    rw_thread.start()
    try:
        rw_url = f"http://127.0.0.1:{rw_server.server_port}"
        with urlopen(f"{rw_url}/health", timeout=2.0) as resp:
            rw_health = json.loads(resp.read().decode("utf-8"))
        assert rw_health["read_only"] is False
        assert rw_health["active_diag_enabled"] is True

        # Reject bad target, bad diag_item, extra keys, and non-matching path.
        st_bad_target, _ = _post_json(f"{rw_url}/diag/query", {"target": "board_c", "diag_item": 1})
        assert st_bad_target == 400
        st_bad_item, _ = _post_json(f"{rw_url}/diag/query", {"target": "board_b", "diag_item": 99})
        assert st_bad_item == 400
        st_extra_key, _ = _post_json(
            f"{rw_url}/diag/query", {"target": "board_b", "diag_item": 1, "raw": "ff"}
        )
        assert st_extra_key == 400
        st_other_path, _ = _post_json(f"{rw_url}/diag/raw", {"target": "board_b", "diag_item": 1})
        assert st_other_path == 405

        st_ok, body_ok = _post_json(f"{rw_url}/diag/query", {"target": "board_b", "diag_item": 1})
        assert st_ok == 200
        assert body_ok["status"] == "ok"
        assert body_ok["tx_can_id"] == "0x681"
        assert body_ok["rx_can_id"] == "0x640"
        assert body_ok["response_hex"] == "0100070004320403"

        st_to, body_to = _post_json(f"{rw_url}/diag/query", {"target": "board_a", "diag_item": 2})
        assert st_to == 200
        assert body_to["status"] == "timeout"
        assert body_to["tx_can_id"] == "0x680"
        assert body_to["rx_can_id"] == "0x600"

        assert captured_calls == [
            ("can0", 0x681, 0x640, encode_single_frame_request(1, padding_byte=0x00), 300.0),
            ("can0", 0x680, 0x600, encode_single_frame_request(2, padding_byte=0x00), 300.0),
        ]
    finally:
        rw_server.shutdown()
        rw_server.server_close()
        rw_thread.join(timeout=2)


def test_api_diag_active_and_capabilities_single_frame_v1() -> None:
    disabled_app = create_app(
        Settings(
            _env_file=None,
            evidence_provider="fixture",
            live_specification="aide_ecu",
            active_diag_enabled=False,
        )
    )
    with TestClient(disabled_app) as client:
        caps = client.get("/capabilities").json()
        assert caps["active_diag_enabled"] is False
        assert caps["active_diag_protocol"] == "single_frame_v1"
        assert caps["active_diag_items"] == ["identity_boot", "can_health", "fan_hw_selfcheck"]
        assert caps["active_diag_can_ids"] == {
            "board_a": {"tx": "0x680", "rx": "0x600"},
            "board_b": {"tx": "0x681", "rx": "0x640"},
        }
        disabled_resp = client.post(
            "/diag/active", json={"target": "board_b", "diag_item": "identity_boot"}
        )
        assert disabled_resp.status_code == 409

    def api_exchanger(
        iface: str, *, tx_can_id: int, rx_can_id: int, tx_frame: bytes, timeout_ms: float
    ) -> dict:
        del iface, rx_can_id, timeout_ms
        item = tx_frame[0]
        if tx_can_id == 0x681 and item == 1:
            # boot_counter=12 (0x000C LE), reset_reason_flags=0x04, build_tag=0x0201 LE, caps=0x07
            return {"status": "ok", "response_hex": "01000C0004010207"}
        if tx_can_id == 0x681 and item == 2:
            # tec=128 (>=96 degraded), rec=4, lec_last=3, tx_err_cnt_sat=0, last_cmd_age=45 (450ms)
            return {"status": "ok", "response_hex": "0200800403002D00"}
        if tx_can_id == 0x681 and item == 3:
            # FAULT, target=70 (0x0046 LE), measured=0, hall_pulse_ok=0, driver_enable=1
            return {"status": "ok", "response_hex": "0301460000000001"}
        return {"status": "timeout", "error": "active_diag_timeout"}

    collector = create_collector_http_server(
        "127.0.0.1",
        0,
        can_buffer=CanCollectorBuffer(),
        uart_buffer=UartCollectorBuffer(discard_initial_partial=False),
        adapter_reader=lambda _iface: {"operstate": "UP", "can_state": "ERROR-ACTIVE"},
        port_probe=lambda: False,
        active_diag_spec=CollectorActiveDiagConfig(enabled=True),
        active_diag_exchanger=api_exchanger,
    )
    collector_thread = Thread(target=collector.serve_forever, daemon=True)
    collector_thread.start()
    try:
        live_app = create_app(
            Settings(
                _env_file=None,
                evidence_provider="http_collector",
                collector_base_url=f"http://127.0.0.1:{collector.server_port}",
                live_specification="aide_ecu",
                active_diag_enabled=True,
                active_diag_protocol="single_frame_v1",
            )
        )
        with TestClient(live_app) as client:
            caps = client.get("/capabilities").json()
            assert caps["active_diag_enabled"] is True

            r_boot = client.post(
                "/diag/active", json={"target": "board_b", "diag_item": "identity_boot"}
            )
            assert r_boot.status_code == 200
            boot_json = r_boot.json()
            assert boot_json["tool_result"]["status"] == "ok"
            assert boot_json["tool_result"]["data"]["boot_counter"] == 12
            assert boot_json["tool_result"]["data"]["reset_reason_flags"] == 4
            assert [f["code"] for f in boot_json["findings"]] == ["ACTIVE_DIAG_BOOT_RECORD_OK"]

            r_can = client.post(
                "/diag/active", json={"target": "board_b", "diag_item": "can_health"}
            )
            assert r_can.status_code == 200
            can_json = r_can.json()
            assert can_json["tool_result"]["data"]["tec"] == 128
            assert can_json["tool_result"]["data"]["last_cmd_age_ms"] == 450
            assert [f["code"] for f in can_json["findings"]] == ["ACTIVE_DIAG_REMOTE_CAN_DEGRADED"]

            r_self = client.post(
                "/diag/active", json={"target": "board_b", "diag_item": "fan_hw_selfcheck"}
            )
            assert r_self.status_code == 200
            self_json = r_self.json()
            assert self_json["tool_result"]["data"]["diag_result"] == "fault"
            assert self_json["tool_result"]["data"]["hall_pulse_ok"] is False
            assert self_json["tool_result"]["data"]["driver_enable"] is True
            assert [f["code"] for f in self_json["findings"]] == [
                "ACTIVE_DIAG_HALL_SENSOR_NO_PULSE"
            ]

            r_timeout = client.post(
                "/diag/active", json={"target": "board_a", "diag_item": "identity_boot"}
            )
            assert r_timeout.status_code == 200
            to_json = r_timeout.json()
            assert to_json["tool_result"]["status"] == "timeout"
            assert [f["code"] for f in to_json["findings"]] == ["ACTIVE_DIAG_TIMEOUT"]
    finally:
        collector.shutdown()
        collector.server_close()
        collector_thread.join(timeout=2)
