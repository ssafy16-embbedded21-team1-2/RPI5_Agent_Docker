"""Pin verdicts distinguish failing a test from being unable to test."""

import json
from pathlib import Path

import pytest

from rpi5_agent.pin_faults import diagnose
from rpi5_agent.pin_verdict import cli_verdict, pins_verdict

MODEL = json.loads(
    (Path(__file__).parents[1] / "src/rpi5_agent/pin_data/jig_model.json").read_text(
        encoding="utf-8"
    )
)
NORMAL = dict(
    mcp=True, registers=True, en_found=[0, 5, 8, 11], iso="0", fails_high="0", fails_low="0"
)
PULL = {"up": "hi", "down": "lo"}
BASELINE = {"model": "다른 보드", "at": "2026-12-20T22:11:00+09:00"}


def test_cli_scopes_and_idle():
    pins = {
        "0": PULL,
        "1": PULL,
        "2": {"mode": "a0", "level": "hi"},
        "3": {"up": "hi", "down": "hi"},
        "4": dict(PULL, high="hi", low="lo"),
        "5": {"skip": "사용 중"},
    }
    result = cli_verdict({"header": "empty", "pins": pins})
    assert all(result[g]["status"] == "ok" for g in ("0", "1", "2", "3", "4"))
    assert all("풀 시험만" in result[g]["reason"] for g in ("0", "1"))
    assert all("쉬는 상태" in result[g]["reason"] for g in ("2", "3"))
    assert "안쪽만" in result["4"]["reason"]
    assert result["5"]["status"] == "unknown" and result["5"]["reason"] == "사용 중"
    pins["2"]["level"] = "lo"
    assert cli_verdict({"header": "empty", "pins": pins})["2"]["status"] == "suspect"


@pytest.mark.parametrize("level", ["hi", "lo"])
def test_cli_held_and_rechecks(level):
    read = {"up": level, "down": level}
    pins = {"10": dict(read, rechecks=[read] * 5)}
    assert cli_verdict(dict(header="empty", pins=pins))["10"]["status"] == "fault"
    assert cli_verdict(dict(header="jig", pins=pins))["10"]["status"] == "suspect"
    pins["10"]["rechecks"][1] = PULL
    assert cli_verdict(dict(header="empty", pins=pins))["10"]["status"] == "suspect"


@pytest.mark.parametrize(("ms", "word"), [(500, "느립니다"), (None, "출력하지 못했습니다")])
def test_cli_late_and_absent_transition(ms, word):
    read = dict(PULL, high="hi", low="hi", low_ms=ms)
    data = dict(header="empty", pins={"12": dict(read, rechecks=[read] * 5)})
    result = cli_verdict(data)["12"]
    assert result["status"] == "fault" and word in result["reason"]
    assert "20 ms" in str(result["evidence"]) and f"{ms or 600} ms" in str(result["evidence"])


def test_jig_complete_and_control():
    verdicts = pins_verdict(MODEL, NORMAL)
    assert len(verdicts) == 26
    for g in MODEL["pins"]:
        result = verdicts[str(g)]
        assert result["status"] == "ok"
        assert "23개" in result["reason"] and "92개" in str(result["evidence"])
    no_mcp = pins_verdict(MODEL, {"mcp": False})
    for g in ("2", "3"):
        assert "데이터" in verdicts[g]["reason"] and verdicts[g]["status"] == "ok"
        assert no_mcp[g]["status"] == "suspect"


def test_single_good_path_requires_jig_evidence():
    fails = next(f["fails"] for f in MODEL["faults"] if f["id"] == "open:031")
    data = dict(NORMAL, fails_low=fails)
    assert pins_verdict(MODEL, data)["17"]["status"] == "suspect"
    result = pins_verdict(MODEL, data, jig=diagnose(MODEL, data))
    assert all(v["status"] == "ok" for v in result.values())
    assert "#031" in str(result["17"]["evidence"])
    assert "한쪽 길" in str(result["17"]["evidence"])


def test_floating_selector_can_fail_on_different_paths_during_pin_check():
    select = {m: [[0, 16]] * 4 for m in MODEL["enable_bits"]}
    select["L1"][3] = [5, 16]
    paths = [1 << i for i, r in enumerate(MODEL["routes"]) if "L1" in r[2:]]
    jig = diagnose(MODEL, dict(NORMAL, fails_low=f"{paths[0]:x}", select=select))
    result = pins_verdict(MODEL, dict(NORMAL, fails_high=f"{paths[-1]:x}"), jig=jig)
    assert all(v["status"] == "ok" for v in result.values())
    i, (tx, rx, *_) = next((i, r) for i, r in enumerate(MODEL["routes"]) if "L1" not in r[2:])
    result = pins_verdict(MODEL, dict(NORMAL, fails_high=f"{1 << i:x}"), jig=jig)
    assert {g for g, v in result.items() if v["status"] == "suspect"} == {str(tx), str(rx)}


def test_excluded_requires_independent_confirmation():
    data = dict(NORMAL, excluded={"10": "hi", "11": "unstable"})
    result = pins_verdict(MODEL, data)
    assert result["10"]["status"] == "suspect"
    assert "23개" not in result["4"]["reason"]
    result = pins_verdict(MODEL, data, baseline=BASELINE)
    assert result["10"]["status"] == "fault" and result["11"]["status"] == "suspect"
    assert "다른 보드에서 12-20 22:11" in str(result["10"]["evidence"])
    cli = {"header": "empty", "pins": {"10": {"up": "hi", "down": "hi"}}}
    result = pins_verdict(MODEL, data, cli=cli)
    assert result["10"]["status"] == "fault" and "CLI" in str(result["10"]["evidence"])
    cli["header"] = "jig"
    assert pins_verdict(MODEL, data, cli=cli)["10"]["status"] == "suspect"
    cli["header"] = "empty"
    cli["pins"]["10"] = {"up": "lo", "down": "lo"}
    assert pins_verdict(MODEL, data, cli=cli)["10"]["status"] == "suspect"


def test_delay_is_directional_and_must_be_observed_on_both_paths():
    paths = {}
    fails = 0
    for i, (tx, _, mux, _) in enumerate(MODEL["routes"]):
        if tx == 12:
            paths.setdefault(mux, dict(route=i, high_ms=[5] * 3, low_ms=[490, 500, 510]))
            fails |= 1 << i
    data = dict(NORMAL, fails_low=f"{fails:x}", timing={"12": list(paths.values())})
    result = pins_verdict(MODEL, data, jig=diagnose(MODEL, data))
    assert result["12"]["status"] == "fault" and "느립니다" in result["12"]["reason"]
    assert "500" in str(result["12"]["evidence"])
    assert all(v["status"] == "ok" for g, v in result.items() if g != "12")
    data["timing"]["12"][1]["low_ms"] = [None] * 3
    assert pins_verdict(MODEL, data)["12"]["status"] == "suspect"
    data["timing"]["12"][1] = data["timing"]["12"][0]
    assert pins_verdict(MODEL, data)["12"]["status"] == "suspect"


def test_common_branch_can_be_a_disconnected_pi_pin():
    data = dict(NORMAL, fails_low=MODEL["faults"][0]["fails"])
    jig = diagnose(MODEL, data)
    result = pins_verdict(MODEL, data, jig=jig)
    assert result["17"]["status"] == "suspect" and "#001" in result["17"]["reason"]
    assert {c["id"] for c in jig["suspect"]} == {"001", "GPIO17"} and not jig["confirmed"]


def test_missing_peer_never_counts_as_two_passes():
    gap = sum(1 << i for i, r in enumerate(MODEL["routes"]) if r[:2] == [4, 5])
    for key in ("skipped", "flaky"):
        result = pins_verdict(MODEL, {**NORMAL, key: f"{gap:x}"})
        assert result["4"]["status"] == "unknown"
        assert result["5"]["status"] == "unknown"
        assert result["6"]["status"] == "ok"
