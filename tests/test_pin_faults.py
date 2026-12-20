"""Exercise the hardware model, including its unavoidable ambiguities."""

import json
from collections import Counter
from pathlib import Path
from random import Random
from time import perf_counter

import pytest

from rpi5_agent.pin_faults import diagnose

HERE = Path(__file__).parent
MODEL = json.loads(
    (HERE.parent / "src/rpi5_agent/pin_data/jig_model.json").read_text(encoding="utf-8")
)
EXPECTED = json.loads((HERE / "expected_open.json").read_text(encoding="utf-8"))
FAULTS = {f["id"]: f for f in MODEL["faults"]}
FLEX = {k for k, v in MODEL["links"].items() if v["flex"]}


def measurement(key="", **changes):
    pred = FAULTS.get(key, {})
    return {
        "mcp": pred.get("mcp", True),
        "en_found": pred.get("en", [0, 5, 8, 11]),
        "iso": pred.get("iso", "0"),
        "fails_high": pred.get("fails", "0"),
        "fails_low": pred.get("fails", "0"),
        **changes,
    }


def opened(*links):
    failed = iso = 0
    en = set(MODEL["enable_bits"].values())
    for link in links:
        fault = FAULTS["open:" + link]
        failed |= int(fault["fails"], 16)
        iso |= int(fault["iso"], 16)
        en.intersection_update(fault["en"])
    return measurement(
        en_found=sorted(en), iso=f"{iso:x}", fails_high=f"{failed:x}", fails_low=f"{failed:x}"
    )


def check(data):
    start = perf_counter()
    result = diagnose(MODEL, data)
    assert perf_counter() - start < 1
    return result


def ids(result):
    return {x["id"] for x in result["confirmed"] + result["suspect"]}


def select_readings(*hits, count=5, attempts=16):
    return {
        m: [[count if (m, bit) in hits else 0, attempts] for bit in range(4)]
        for m in MODEL["enable_bits"]
    }


def test_real_open_134_with_and_without_select_measurements():
    data = json.loads((HERE / "2026-12-21-pi3-open134-measured.json").read_text(encoding="utf-8"))
    old = check(data)
    assert (old["tested"], old["failed"]) == (986, 230)
    assert ids(old) == {"131", "132", "133", "134"}
    assert not old["confirmed"]
    zero = check(dict(data, select=select_readings(attempts=8)))
    assert not zero["confirmed"] and "비슷한" in zero["summary"]

    data["select"] = select_readings(("L1", 3), count=3, attempts=8)
    result = check(data)
    assert [c["id"] for c in result["confirmed"]] == ["134"] and not result["suspect"]
    assert "8번 중 3번" in result["confirmed"][0]["reason"]
    assert "이 선을 고친 뒤 다시 점검하면 나머지도 확인할 수 있습니다." in result["guidance"]
    l1 = sum(1 << i for i, r in enumerate(MODEL["routes"]) if "L1" in r[2:])
    assert int(result["explained"], 16) == l1


@pytest.mark.parametrize(
    ("muxes", "link"),
    [(("L1",), "133"), (("R1",), "138"), (("L2", "R2"), "123"), (("R2",), "143"), (("L2",), "123")],
)
def test_one_arrival_identifies_the_control_path(muxes, link):
    select = select_readings(*[(m, 2) for m in muxes], count=1)
    # The original failure became flaky. The direct test is still evidence.
    result = check(measurement(fails_high="1", flaky="1", select=select))
    assert result["status"] == "fault" and ids(result) == {link}
    if muxes == ("L2",):
        assert not result["confirmed"] and "L2 쪽 접점" in result["suspect"][0]["reason"]
    else:
        assert not result["suspect"]
        assert f"{16 * len(muxes)}번 중 {len(muxes)}번" in result["confirmed"][0]["reason"]


def test_independent_branch_after_masking_direct_switch():
    data = opened("134", "036")
    data["select"] = select_readings(("L1", 3))
    result = check(data)
    assert {c["id"] for c in result["confirmed"]} == {"134", "036"}
    assert not result["suspect"]
    reasons = {c["id"]: c["reason"] for c in result["confirmed"]}
    assert "16번 중 5번" in reasons["134"] and "남은 길" in reasons["036"]
    assert "공통선 #006" in str(result["guidance"])
    l1 = sum(1 << i for i, r in enumerate(MODEL["routes"]) if "L1" in r[2:])
    assert int(result["explained"], 16) == l1 | int(FAULTS["open:036"]["fails"], 16)


@pytest.mark.parametrize("branch", ["036", "006"])
def test_other_branch_distinguishes_common_lead_when_selector_floats_high(branch):
    failed = int(FAULTS["open-high:134"]["fails"], 16) | int(FAULTS[f"open:{branch}"]["fails"], 16)
    result = check(
        measurement(
            fails_high=f"{failed:x}", fails_low=f"{failed:x}", select=select_readings(("L1", 3))
        )
    )
    if branch == "036":
        assert {c["id"] for c in result["confirmed"]} == {"134", "036"}
        assert "공통선 #006" not in str(result["guidance"])
    else:
        assert [c["id"] for c in result["confirmed"]] == ["134"]
        assert {"006", "GPIO13"} <= ids(result)


def test_direct_measurement_overrides_an_incompatible_exact_match():
    result = check(measurement("open:132", select=select_readings(("L1", 3))))
    assert [c["id"] for c in result["confirmed"]] == ["134"]
    assert not result["suspect"]


@pytest.mark.parametrize(
    ("key", "mux", "bit"), [("swap:130+134", "L1", 3), ("swap:120+121", "R2", 0)]
)
def test_selector_and_enable_swap_uses_both_measurements(key, mux, bit):
    result = check(measurement(key, select=select_readings((mux, bit))))
    assert sorted(c["id"] for c in result["confirmed"]) == sorted(FAULTS[key]["links"])
    assert not result["suspect"] and "뒤바뀜" in result["summary"]


def test_all_single_opens():
    totals, flexible = Counter(), Counter()
    assert set(MODEL["links"]) == set(EXPECTED)
    for k, truth in EXPECTED.items():
        kind = truth["result"]
        common = MODEL["links"][k]["common_gpio"]
        expected = {n for c in truth["candidates"] for n in c.split(":")[1].split("+")}
        if common is not None:
            kind = "suspect"
            expected.add(f"GPIO{common}")
        result = check(measurement("open:" + k))
        assert ids(result) == expected, k
        assert [x["id"] for x in result["blind"]] == MODEL["blind"]
        if kind == "blind":
            assert k in MODEL["blind"] and result["status"] == "ok"
        else:
            assert k in {item["id"] for item in result[kind]}, k
            assert result["status"] in ("fault", "control")
        totals[kind] += 1
        if k in FLEX:
            flexible[kind] += 1
    assert totals == {"confirmed": 42, "suspect": 89, "blind": 13}
    assert flexible == {"confirmed": 28, "suspect": 9}


def test_high_swaps_and_floating_select_lines():
    rng = Random(47)
    counts = Counter()
    for key, fault in FAULTS.items():
        kind, links = key.split(":")
        if kind == "open":
            continue
        counts[kind] += 1
        assert set(fault["links"]) <= ids(check(measurement(key))), key
        if kind == "open-high":
            low = int(FAULTS["open:" + links]["fails"], 16)
            high = int(fault["fails"], 16)
            for _ in range(20):
                pattern = (low & high) | ((low ^ high) & rng.getrandbits(len(MODEL["routes"])))
                data = measurement(key, fails_high=f"{pattern:x}", fails_low=f"{pattern:x}")
                assert links in ids(check(data))
    assert counts == {"open-high": 16, "swap": 150}


def test_every_flexible_lead_with_each_pin_excluded():
    for pin in MODEL["pins"]:
        for k in FLEX:
            result = check(measurement(f"open:{k}", excluded={str(pin): "hi"}))
            if result["status"] == "ok":
                branch = MODEL["links"][k]
                assert branch["role"] == "branch" and branch["net"] == f"GPIO{pin}"
                assert any(f"GPIO{pin} 경로" in line for line in result["evidence"])
            else:
                assert k in ids(result), (pin, k)


def test_readings_and_priority():
    result = check(measurement("open:031"))
    assert result["tested"] == 1104 and result["failed"] == 46
    details = " ".join(result["evidence"])
    assert all(text in details for text in ("GPIO17", "L2", "L1", "46개"))
    result = check(measurement("open:130"))
    assert [x["id"] for x in result["suspect"]] == ["130", "087"]
    result = check(measurement("open:119"))
    assert [x["id"] for x in result["suspect"]] == ["119", "103", "084", "098"]


def test_control_failure_and_enable_mapping():
    control = {"2": {"level": "hi"}, "3": {"level": "hi"}}
    result = check(measurement(mcp=False, control=control, errno=121))
    assert len(result["suspect"]) == 8 and result["status"] == "control"
    assert "지그 쪽" in " ".join(result["evidence"]) and "121" in str(result["evidence"])
    control["3"]["level"] = "lo"
    result = check(measurement(mcp=False, control=control))
    assert "GPIO3 선이 LOW" in str(result["evidence"])
    assert check(measurement(registers=False))["status"] == "control"
    result = check(measurement("swap:130+134"))
    assert "L1 EN 선이 PA4" in str(result["guidance"])
    result = check(measurement(en_found=[3, 4, 8, 11]))
    assert all(k in str(result["guidance"]) for k in ("#130", "#134", "#135", "#139", "인쇄"))


def test_masks_and_polarities():
    pattern = int(FAULTS["open:031"]["fails"], 16)
    result = check(
        measurement(
            fails_low=f"{pattern | 3:x}",
            fails_high="3",
            skipped="1",
            flaky="2",
            iso="7",
            iso_skipped="7",
        )
    )
    assert result["tested"] == 1102 and ids(result) == {"031"}
    assert check(measurement(skipped=f"{(1 << 1104) - 1:x}"))["status"] == "unknown"


@pytest.mark.parametrize("stuck", [False, True])
def test_slow_pin_is_not_a_jig_failure(stuck):
    sent = sum(1 << i for i, route in enumerate(MODEL["routes"]) if route[0] == 12)
    result = check(measurement(fails_low=f"{sent:x}", excluded={"10": "hi"} if stuck else {}))
    assert result["status"] == "ok" and result["summary"] == "지그 회로 정상"
    assert result["pin_notes"] == {"12": "low"} and not ids(result)
    assert not result["failed"] and result["explained"] == "0"
    assert any("GPIO12가 보낸 LOW" in s and "③에서 확인합니다" in s for s in result["evidence"])
    if stuck:
        assert any("GPIO10 경로" in s and "③에서 확인합니다" in s for s in result["evidence"])


def test_slow_pin_and_wiring_failure_are_separate():
    sent = sum(1 << i for i, route in enumerate(MODEL["routes"]) if route[0] == 12)
    failed = int(FAULTS["open:031"]["fails"], 16)
    result = check(measurement("open:031", fails_low=f"{sent | failed:x}"))
    assert result["pin_notes"] == {"12": "low"}
    assert [x["id"] for x in result["confirmed"]] == ["031"]
    assert int(result["explained"], 16) == failed


def test_pin_side_requires_five_consistent_single_level_failures_and_no_pass():
    paths = [1 << i for i, route in enumerate(MODEL["routes"]) if route[0] == 12]
    sent = sum(paths)
    for n in (4, 5):
        data = measurement(fails_high=f"{sent:x}", fails_low=f"{sum(paths[n:]):x}")
        assert check(data)["pin_notes"] == ({"12": "high"} if n == 5 else {})
    data["fails_high"] = f"{sent ^ paths[0]:x}"
    assert not check(data)["pin_notes"]  # One path passed.
    data["fails_low"] = f"{paths[0]:x}"
    assert not check(data)["pin_notes"]  # Failures on opposite levels.


@pytest.mark.parametrize("links", [("031", "069"), ("131", "068"), ("131", "068", "031")])
def test_multiple_opens_before_floating_line(links):
    result = check(opened(*links))
    assert {c["id"] for c in result["confirmed"]} == set(links)
    assert not result["suspect"]
    assert ("두 곳" if len(links) == 2 else "세 곳") in result["summary"]
    assert {c["reason"] for c in result["confirmed"]} == {
        "이 선들이 함께 빠진 경우만 측정 결과와 일치합니다."
    }


def test_pair_allows_at_most_eight_unexpected_passes():
    data = opened("031", "069")
    failed = int(data["fails_low"], 16)
    for count in range(1, 10):
        failed &= failed - 1
        if count >= 8:
            data.update(fails_high=f"{failed:x}", fails_low=f"{failed:x}")
            assert bool(check(data)["confirmed"]) == (count == 8)


def test_floating_enable_input_does_not_displace_a_match():
    extra = [*MODEL["enable_bits"].values(), 4]
    assert check(measurement(en_found=extra))["status"] == "ok"
    result = check(measurement("open:031", en_found=extra))
    assert [x["id"] for x in result["confirmed"]] == ["031"]
    assert not result["guidance"]
    missing = opened("130")
    missing["en_found"].append(4)
    result = check(missing)
    assert ids(result) == {"130", "087"} and not result["guidance"]


def test_enable_evidence_ignores_floating_select_inputs():
    found = [*MODEL["enable_bits"].values(), 6]
    normal = check(measurement(en_found=found, en_noise=[7, 9]))
    assert normal["status"] == "ok"
    assert normal["evidence"] == check(measurement())["evidence"]

    swapped = check(measurement("swap:130+134", en_noise=[0, 6, 7, 9]))
    assert "확인된 켜기 선(EN) 위치는 PA5, PB0, PB3입니다." in swapped["evidence"]
    assert "PA0에서 켜기 신호가 간헐적으로만 보였습니다." in swapped["evidence"]
    assert "L1 EN 선이 PA4" in str(swapped["guidance"])


def test_double_similar_and_unidentified():
    pair = check(opened("078", "031"))
    assert [x["id"] for x in pair["confirmed"]] == ["031"]
    assert {x["id"] for x in pair["suspect"]} == {"078", "080", "082"}
    assert "두 곳" in pair["summary"]
    # Mismatched EN prevents the perfect floating-select matches for the same routes.
    similar = check(measurement("open:031", en_found=[0, 5, 8]))
    assert ids(similar) == {"031"} and not similar["confirmed"]
    assert similar["explained"] == FAULTS["open:031"]["fails"]
    unknown = check(measurement(fails_low="1", en_found=[]))
    assert unknown["status"] == "unknown" and "리본" in str(unknown["guidance"])
