import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from rpi5_agent.api import create_app
from rpi5_agent.config import Settings
from rpi5_agent.evidence_summary import build_model_payload
from rpi5_agent.manual_kb import build_manual_hints, load_manual_cards, lookup_manual_references
from rpi5_agent.models import Finding, ModelExplanation, ToolResult


def test_manual_kb_loads_and_ignores_info_only_findings():
    cards = load_manual_cards()
    assert len(cards) >= 7
    info_findings = [
        Finding(code="A_FAN_CMD_FRESH", severity="info", message="정상"),
        Finding(code="BOARD_A_INIT_STATE", severity="info", message="초기화"),
    ]
    assert lookup_manual_references(info_findings) == []
    assert build_manual_hints(info_findings) == []


def test_manual_kb_matches_expected_pins_sources_and_deduplicates():
    findings = [
        Finding(code="BOARD_B_VS_INVALID", severity="warning", message="전압 무효"),
        Finding(code="BOARD_B_VS_POWER_LOSS", severity="error", message="전원 차단"),
        Finding(code="BOARD_B_VS_UNDERVOLTAGE", severity="warning", message="저전압"),
        Finding(
            code="FAN_NO_ROTATION_POWER_LOSS_CONFIRMED",
            severity="error",
            message="전원 미공급 무회전",
        ),
        Finding(code="BOARD_A_FAULT_TEMP_SENSOR", severity="error", message="센서 고장"),
        Finding(code="BOARD_A_TEMP_INVALID", severity="error", message="온도 무효"),
        Finding(code="BOARD_A_TEMP_STUCK", severity="warning", message="온도 고착"),
        Finding(code="FAN_FAULT_NO_ROTATION", severity="error", message="무회전"),
        Finding(code="CROSS_BOARD_B_RX_PATH_SUSPECTED", severity="error", message="수신 경로"),
    ]
    refs = lookup_manual_references(findings, max_items=6)
    by_id = {ref.card_id: ref for ref in refs}

    assert set(by_id) == {
        "board_b_supply_adc",
        "board_a_bmp280_sensor",
        "board_a_bmp280_stuck",
        "board_b_fan_pwm_hall",
        "classic_can_path",
    }
    assert by_id["board_a_bmp280_sensor"].matched_codes == [
        "BOARD_A_FAULT_TEMP_SENSOR",
        "BOARD_A_TEMP_INVALID",
    ]
    assert any("PA0" in pin for pin in by_id["board_b_supply_adc"].pins)
    assert "UM1724" in by_id["board_b_supply_adc"].source
    assert any("PB8" in pin for pin in by_id["board_a_bmp280_sensor"].pins)
    assert any("PB9" in pin for pin in by_id["board_a_bmp280_sensor"].pins)
    assert any("PA8" in pin for pin in by_id["board_b_fan_pwm_hall"].pins)
    assert any("PB6" in pin for pin in by_id["board_b_fan_pwm_hall"].pins)
    assert any("PA11" in pin for pin in by_id["classic_can_path"].pins)
    assert any("PA12" in pin for pin in by_id["classic_can_path"].pins)


def test_build_model_payload_attaches_manual_hints_within_budget():
    evidence = [
        ToolResult(
            tool="can.capture",
            target="b_fan_status",
            status="ok",
            source="live_can",
            freshness="fresh",
            validity="valid",
            data={"can_id": "0x340", "dlc": 8, "vs_mv": None, "vs_valid": False},
        )
    ]
    findings = [Finding(code="BOARD_B_VS_INVALID", severity="warning", message="전압 무효")]
    payload = build_model_payload(evidence, findings)
    assert "manual_hints" in payload
    assert len(payload["manual_hints"]) == 1
    assert any("PA0" in pin for pin in payload["manual_hints"][0]["pins"])
    assert len(json.dumps(payload, ensure_ascii=False).encode()) <= 6000

    # When base payload is already close to 6000B, manual_hints is omitted rather than failing.
    many_evidence = [
        ToolResult(
            tool="can.capture",
            target=f"stream_{idx}",
            status="ok",
            source="live_can",
            freshness="fresh",
            validity="valid",
            boot_id="b" * 64,
            running_build_id="r" * 64,
            data={"can_id": "0x340", "dlc": 8, "age_ms": idx, "frame_count_in_window": 10},
        )
        for idx in range(13)
    ]
    tight_payload = build_model_payload(many_evidence, findings)
    assert len(json.dumps(tight_payload, ensure_ascii=False).encode()) <= 6000
    assert "manual_hints" not in tight_payload


def test_model_explanation_next_check_extended_and_hypothesis_kept():
    ok = ModelExplanation(hypothesis="가" * 50, next_check="나" * 180)
    assert len(ok.hypothesis) == 50
    assert len(ok.next_check) == 180

    with pytest.raises(ValidationError):
        ModelExplanation(hypothesis="가" * 51, next_check="점검하세요.")
    with pytest.raises(ValidationError):
        ModelExplanation(hypothesis="원인 후보", next_check="나" * 181)


def test_diagnose_returns_manual_references_without_llm():
    app = create_app(Settings(_env_file=None, evidence_provider="fixture", llm_enabled=False))
    with TestClient(app) as client:
        healthy = client.post("/diagnose", json={"scenario": "healthy"}).json()
        assert healthy["manual_references"] == []

        bus_off = client.post("/diagnose", json={"scenario": "bus_off"}).json()
        assert bus_off["llm_status"] == "disabled"
        refs = bus_off["manual_references"]
        assert len(refs) >= 1
        assert refs[0]["card_id"] == "classic_can_bus_off"
        assert "LOCAL_ADAPTER_BUS_OFF" in refs[0]["matched_codes"]
        assert "RM0008" in refs[0]["source"]
