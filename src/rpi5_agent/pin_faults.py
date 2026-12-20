"""Compare jig measurements with the v6 wiring model without touching hardware."""

from collections import Counter
from itertools import combinations
from typing import NamedTuple

from rpi5_agent.pi.jig_v6 import CONTROL_PATH


def _usable(routes, excluded, skipped):
    return (
        sum(
            1 << i
            for i, (tx, rx, *_) in enumerate(routes)
            if str(tx) not in excluded and str(rx) not in excluded
        )
        & ~skipped
    )


def route_masks(model, data):
    """Keep failed, passed and unmeasured routes distinct in both verdicts."""
    ignored = int(data.get("skipped", "0"), 16) | int(data.get("flaky", "0"), 16)
    tested = _usable(model["routes"], data.get("excluded", {}), ignored)
    failed = int(data["fails_high"], 16) | int(data["fails_low"], 16)
    return tested, failed & tested


class _Reading(NamedTuple):
    en: frozenset[int]
    iso: int
    fails: int


def _pin_side(routes, tested, high, low):
    """Separate consistently one-sided transmitter failures from wiring faults."""
    sent = {}
    for i, (tx, *_) in enumerate(routes):
        sent[tx] = sent.get(tx, 0) | (1 << i)
    notes, drop = {}, 0
    for gpio, mask in sent.items():
        mask &= tested
        only_high, only_low = mask & high & ~low, mask & low & ~high
        if mask & ~(high | low) or bool(only_high) == bool(only_low):
            continue
        # A concurrent wiring fault can still lose both levels on some paths.
        if (only_high | only_low).bit_count() >= 5:
            notes[str(gpio)] = "high" if only_high else "low"
            drop |= mask
    return notes, drop


def _en_fits(expected, predicted, found):
    """Ignore floating inputs, but require every predicted gain and loss."""
    return predicted <= found and not (expected - predicted) & found


def _select_hits(model, select, measured, expected):
    """Group the observed arrivals by the physical wire feeding each switch."""
    direct = {}
    for bit in range(4):
        hits = {m: rows[bit] for m, rows in select.items() if rows[bit][0]}
        for mux, counts in hits.items():
            path = CONTROL_PATH[mux][f"S{bit}"]
            # L2 and R2 share the first segment. R2 alone points to the extension.
            link = path[0] if "L2" in hits else path[-1]
            if mux == "R2" and "L2" not in hits and measured.iso:
                # If the selector operates L2's enable instead, L2 cannot echo
                # the flip. Require the full swap signature, not just a stray EN bit.
                pair = {CONTROL_PATH["L2"]["EN"][0], path[0]}
                if any(
                    set(f["links"]) == pair
                    and _en_fits(expected, set(f["en"]), measured.en)
                    and measured.iso == int(f["iso"], 16)
                    and measured.fails == int(f["fails"], 16)
                    for f in model["faults"]
                    if f["kind"] == "swap"
                ):
                    link = path[0]
            direct.setdefault(link, {})[mux] = counts
    return direct


def _mux_paths(routes, switches):
    return sum(
        1 << i for i, (_, _, m, n, *_) in enumerate(routes) if m in switches or n in switches
    )


def _remaining_branches(model, matches, direct, tested, failed, guidance):
    """Resolve a branch and its common lead that look alike after masking a switch."""
    if len(matches) < 2 or any(len(group) != 1 for group in matches):
        return matches
    links = model["links"]
    wires = {k for group in matches for k in group}
    if (
        any(links[k]["role"] != "branch" for k in wires)
        or len({links[k]["net"] for k in wires}) != 1
    ):
        return matches
    common = {k for k in wires if links[k]["common_gpio"] is not None}
    branches = wires - common
    if not common or not branches:
        return matches
    opened = {
        f["links"][0]: int(f["fails"], 16) & tested
        for f in model["faults"]
        if f["id"].startswith("open:")
    }
    # A pass on the other branch rules out its common lead. Without one,
    # only prefer the independent branch if the two opens fit the full reading.
    if not any(opened[k] & ~failed for k in common):
        if len(direct) != 1 or not any(
            opened[next(iter(direct))] | opened[k] == failed for k in branches
        ):
            return matches
        guidance.append(
            f"공통선 #{', #'.join(sorted(common))}이 빠져도 같은 결과가 나올 수 있습니다. "
            "선택선을 먼저 고친 뒤 다시 점검하세요."
        )
    return {frozenset([k]) for k in branches}


def _all_pairs_affected(routes, affected, failed):
    # An intermittent shared selector must affect each switch pair it feeds.
    pairs = {}
    for i, (_, _, m, n) in enumerate(routes):
        if affected & (1 << i):
            pair = tuple(sorted((m, n)))
            pairs[pair] = pairs.get(pair, 0) | (1 << i)
    return all((mask & failed).bit_count() * 20 >= mask.bit_count() for mask in pairs.values())


def _combinations(size, partners, expected, measured, slack=0):
    matches = set()
    for group in combinations(partners, size):
        fails = iso = 0
        en = expected
        for _, reading in group:
            fails |= reading.fails
            iso |= reading.iso
            en = en & reading.en
        if (
            not measured.fails & ~fails
            and (fails & ~measured.fails).bit_count() <= slack
            and iso == measured.iso
            and expected & measured.en == en
        ):
            links = frozenset().union(*(links for links, _ in group))
            if len(links) >= size:
                matches.add(links)
    return matches


def _match(model, measured, tested, isolation, expected, direct, allow_floating):
    """Each matching explanation is a set of links, including both ends of a swap."""
    predictions = {
        f["id"]: (
            frozenset(f["links"]),
            _Reading(
                frozenset(f["en"]), int(f["iso"], 16) & isolation, int(f["fails"], 16) & tested
            ),
        )
        for f in model["faults"]
        if f["mcp"]
    }
    exact = {
        links
        for links, p in predictions.values()
        if p.fails == measured.fails
        and p.iso == measured.iso
        and _en_fits(expected, p.en, measured.en)
    }
    if compatible := {links for links in exact if direct.keys() <= links}:
        return "exact", compatible
    if direct:
        return "direct", []

    def partners(slack):
        return {
            (links, p)
            for links, p in predictions.values()
            if (p.fails & ~measured.fails).bit_count() <= slack
            and not p.iso & ~measured.iso
            and not (expected - p.en) & measured.en
            and (p.fails or p.iso or p.en != expected)
        }

    # With two faulty select lines a few paths may still pass by coincidence.
    part = partners(0)
    pairs = _combinations(2, part, expected, measured) or _combinations(
        2, partners(8), expected, measured, 8
    )
    if pairs:
        return "double", pairs
    if len(part) <= 60:
        triples = _combinations(3, part, expected, measured)
        if triples:
            return "triple", triples

    if allow_floating and expected <= measured.en:
        floating = set()
        for key, (links, high) in predictions.items():
            if not key.startswith("open-high:"):
                continue
            low = predictions["open:" + key.split(":")[1]][1]
            either = low.fails ^ high.fails
            if (
                either
                and not low.fails & high.fails & ~measured.fails
                and not measured.fails & ~(low.fails | high.fails)
                and 0.1 <= (measured.fails & either).bit_count() / either.bit_count() <= 0.9
                and _all_pairs_affected(model["routes"], low.fails | high.fails, measured.fails)
            ):
                floating.add(links)
        if floating:
            return "floating", floating

    # Keep the best Jaccard score per wire, including each wire in a swapped pair.
    scores = {}
    for links, prediction in predictions.values():
        union = prediction.fails | measured.fails
        if union:
            score = (prediction.fails & measured.fails).bit_count() / union.bit_count()
            if score >= 0.6:
                for link in sorted(links):
                    scores[link] = max(scores.get(link, 0), score)
    best = sorted(scores, key=scores.get, reverse=True)[:5]
    return "similar", [frozenset([k]) for k in best]


def _port(bit):
    return f"P{'AB'[bit // 8]}{bit % 8}"


def _swap_advice(bits, found):
    expected = set(bits.values())
    extra = sorted(found - expected)
    if not extra or expected <= found:
        return []
    missing = [mux for mux, bit in bits.items() if bit not in found]
    if len(missing) == len(extra) == 1:
        mux = missing[0]
        hint = (
            f"{mux} EN 선이 {_port(extra[0])}에 닿아 있습니다. "
            f"원래 위치는 {_port(bits[mux])}입니다. 두 선이 뒤바뀌었는지 확인하세요."
        )
    else:
        bundles = {"L1": "#130–#134", "R1": "#135–#139", "L2": "#120–#124", "R2": "#140"}
        names = ", ".join(f"{mux} {bundles[mux]}" for mux in missing or bits)
        ports = ", ".join(map(_port, extra))
        hint = f"{ports}에서 예상 밖의 켜기 신호가 나왔습니다. {names}의 순서를 확인하세요."
    return [hint, "제어 칩(MCP)에 인쇄된 핀 이름을 기준으로 확인하세요."]


def _candidate(model, link, reason):
    return {"id": link, **model["links"][link], "reason": reason}


def _candidates(model, result, method, matches, direct=None):
    counts = Counter(k for match in matches for k in match)
    certain = set()
    if method not in ("control", "similar"):
        certain = frozenset.intersection(*matches)

    def priority(k):
        link = model["links"][k]
        part = "Ω" in link["mat"] or "nF" in link["mat"]
        rank = 0 if link["flex"] else 1 if part else 2
        return (-counts[k], rank, k)

    order = counts if method == "similar" else sorted(counts, key=priority)
    for k in order:
        if direct and k in direct:
            continue
        gpio = model["links"][k]["common_gpio"]
        if method == "control":
            reason = "이 선이 빠지면 제어 칩이 응답하지 않습니다."
        elif gpio is not None:
            reason = (
                f"공통선 #{k}이 빠진 경우와 Pi의 GPIO{gpio} 핀이 끊긴 경우를 구분할 수 없습니다."
            )
        elif method in ("double", "triple"):
            if k in certain and len(certain) > 1:
                reason = "이 선들이 함께 빠진 경우만 측정 결과와 일치합니다."
            else:
                reason = f"일치한 조합 {len(matches)}가지 중 {counts[k]}가지에 이 선이 들어갑니다."
        elif method == "similar":
            reason = "실패한 경로가 예상과 60% 이상 겹치지만 정확히 일치하지 않습니다."
        elif method == "floating":
            reason = "선택선이 빠져 신호가 수시로 바뀔 때 나올 수 있는 결과입니다."
        elif peers := sorted({p for match in matches if k in match for p in match if p != k}):
            reason = f"#{', #'.join(peers)} 선과 뒤바뀌었을 때의 결과와 같습니다."
        elif direct and k in certain:
            reason = (
                "이상이 확인된 스위치를 빼고 남은 길에서 이 선을 지나는 신호가 모두 끊겼습니다."
            )
        elif k in certain:
            reason = "한 곳만 고장이라면 이 선이 빠졌거나 양 끝 접촉이 끊긴 경우만 일치합니다."
        else:
            reason = "이 선이 빠졌을 때도 같은 결과가 나와 측정만으로 더 좁힐 수 없습니다."
        key = "confirmed" if k in certain and gpio is None else "suspect"
        result[key].append(_candidate(model, k, reason))
        if gpio is not None:
            result["suspect"].append(
                {
                    "id": f"GPIO{gpio}",
                    "name": f"Pi의 GPIO{gpio} 핀",
                    "a": f"GPIO{gpio}",
                    "b": f"공통선 #{k}",
                    "reason": reason,
                }
            )


def _direct_candidates(model, result, direct):
    for link, readings in direct.items():
        hits = sum(row[0] for row in readings.values())
        attempts = sum(row[1] for row in readings.values())
        reason = (
            f"이 선을 일부러 반대로 바꿔도 신호가 {attempts}번 중 {hits}번 그대로 도착했습니다. "
        )
        if readings.keys() == {"L2"}:
            reason += "L2 쪽 접점이 의심됩니다."
            result["suspect"].append(_candidate(model, link, reason))
        else:
            reason += "선이 빠졌거나 다른 선과 뒤바뀌어 길을 고르지 못합니다."
            result["confirmed"].append(_candidate(model, link, reason))


def _explained(model, method, matches, direct_paths):
    # Include unmeasured and flaky paths too. A later pin run can fail on a
    # different subset of the paths predicted for the same wiring fault.
    links = {link for match in matches for link in match}
    mask = direct_paths
    for fault in model["faults"]:
        if method == "exact":
            applies = frozenset(fault["links"]) in matches
        else:
            applies = fault["kind"] == "open" and fault["links"][0] in links
        if applies:
            mask |= int(fault["fails"], 16)
    return f"{mask:x}"


def _route_detail(routes, tested, failed):
    if not failed:
        return []
    branches = Counter()
    failures = Counter()
    for i, (tx, rx, m, n) in enumerate(routes):
        if (1 << i) & tested:
            branches.update(((tx, m), (rx, n)))
            if (1 << i) & failed:
                failures.update(((tx, m), (rx, n)))
    for (gpio, mux), count in failures.items():
        if count == failed.bit_count():
            detail = [f"실패한 경로는 모두 GPIO{gpio}이 {mux} 스위치를 지납니다."]
            for (other, side), total in branches.items():
                if other == gpio and side != mux and not failures[other, side]:
                    detail.append(f"같은 핀의 {side} 쪽 경로 {total}개는 모두 통과했습니다.")
            return detail
    return []


def diagnose(model: dict, data: dict) -> dict:
    """Explain wiring faults using only evidence observed on this run."""
    evidence, passed = [], []
    result = {
        "status": "control",
        "confirmed": [],
        "pin_notes": {},
        "suspect": [],
        "evidence": evidence,
        "passed": passed,
        "guidance": [],
        "tested": 0,
        "failed": 0,
        "explained": "0",
        "blind": [
            _candidate(model, k, "이 검사로 빠짐을 확인할 수 없습니다.") for k in model["blind"]
        ],
    }
    levels = {g: data.get("control", {}).get(g, {}).get("level") for g in ("2", "3")}
    low = [f"GPIO{g}" for g, v in levels.items() if v == "lo"]
    idle = all(v == "hi" for v in levels.values())
    if idle:
        passed.append("통신선 GPIO2와 GPIO3 모두 쉬는 상태에서 HIGH(높은 신호)입니다.")
    elif low:
        evidence.append(f"{', '.join(low)} 선이 LOW(낮은 신호)로 눌려 있습니다.")

    if not data["mcp"]:
        result["summary"] = "제어 이상 · 지그 제어 칩(MCP)이 응답하지 않습니다."
        if idle:
            evidence.append("두 통신선 모두 쉬는 상태는 정상입니다. 지그 쪽 연결이 의심됩니다.")
        if data.get("errno") is not None:
            evidence.append(f"통신 오류 번호 {data['errno']}")
        _candidates(
            model,
            result,
            "control",
            [frozenset(f["links"]) for f in model["faults"] if not f["mcp"]],
        )
        return result
    passed.append("지그 제어 칩(MCP)이 응답했습니다.")
    if data.get("registers") is False:
        result["summary"] = "제어 이상 · 제어 칩에 쓴 값과 읽은 값이 다릅니다."
        result["guidance"].append("제어 칩의 전원과 통신선을 확인하세요.")
        return result
    if data.get("registers"):
        passed.append("제어 칩 쓰기와 읽기를 확인했습니다.")

    tested, failed = route_masks(model, data)
    notes, drop = _pin_side(
        model["routes"], tested, int(data["fails_high"], 16), int(data["fails_low"], 16)
    )
    result["pin_notes"] = notes
    tested &= ~drop
    failed &= ~drop
    isolation = _usable(
        model["isolation"], data.get("excluded", {}), int(data.get("iso_skipped", "0"), 16)
    )
    measured = _Reading(frozenset(data["en_found"]), int(data["iso"], 16) & isolation, failed)
    result.update(tested=tested.bit_count(), failed=failed.bit_count())
    expected = frozenset(model["enable_bits"].values())
    if expected <= measured.en:
        passed.append("스위치를 켜는 선(EN) 4개가 모두 제 위치에 있습니다.")
    else:
        evidence.append(
            "확인된 켜기 선(EN) 위치는 "
            + (", ".join(_port(x) for x in sorted(expected & measured.en)) or "없음")
            + "입니다."
        )
    if intermittent := expected.intersection(data.get("en_noise") or ()):
        noise = ", ".join(map(_port, sorted(intermittent)))
        evidence.append(f"{noise}에서 켜기 신호가 간헐적으로만 보였습니다.")
    if isolation:
        if measured.iso:
            evidence.append(
                f"신호 차단 시험 {isolation.bit_count()}개 중 {measured.iso.bit_count()}개 실패"
            )
        else:
            passed.append(f"신호 차단 시험 {isolation.bit_count()}개 통과")
    for g in data.get("excluded", {}):
        evidence.append(
            f"GPIO{g} 경로는 입력이 일정하게 따라오지 않아 확인하지 못했습니다. ③에서 확인합니다."
        )
    for g, level in notes.items():
        evidence.append(
            f"GPIO{g}가 보낸 {level.upper()}가 제때 도착하지 않았습니다. "
            "배선이 아니라 핀 쪽 현상이라 ③에서 확인합니다."
        )
    if flaky := int(data.get("flaky", "0"), 16):
        evidence.append(f"다시 잰 결과가 달라진 {flaky.bit_count()}개 경로는 판정에서 뺐습니다.")
    evidence.append(f"{tested.bit_count():,}개 경로 중 {failed.bit_count():,}개 실패")
    if tested & ~failed:
        passed.append(f"{(tested & ~failed).bit_count():,}개 경로에서 두 신호 모두 통과")
    select = data.get("select") or {}
    direct = _select_hits(model, select, measured, expected)
    if (
        not direct
        and expected <= measured.en
        and not measured.iso
        and not failed
        and (tested or notes)
    ):
        result.update(status="ok", summary="지그 회로 정상")
        return result
    evidence.extend(_route_detail(model["routes"], tested, failed))
    method, matches = (
        _match(model, measured, tested, isolation, expected, direct, not select)
        if tested
        else ("direct", [])
    )
    direct_paths = 0
    separate = method == "direct"
    if direct:
        _direct_candidates(model, result, direct)
        switches = {m for readings in direct.values() for m in readings}
        direct_paths = _mux_paths(model["routes"], switches)
        if separate and failed & ~direct_paths:
            # Check independent failures only on routes that bypass the faulty switch.
            remaining = tested & ~direct_paths
            isolation &= ~_mux_paths(model["isolation"], switches)
            other = _Reading(measured.en, measured.iso & isolation, failed & remaining)
            method, matches = _match(model, other, remaining, isolation, expected, {}, False)
            if method == "exact":
                matches = _remaining_branches(
                    model, matches, direct, tested, failed, result["guidance"]
                )
            if not matches:
                evidence.append("다른 길에도 원인을 찾지 못한 실패가 있습니다.")
    # An extra input beside a missing EN does not imply a swap if only opens match.
    if method != "exact" or any(len(links) > 1 for links in matches):
        result["guidance"].extend(_swap_advice(model["enable_bits"], measured.en))
    if direct and direct_paths.bit_count() * 2 >= len(model["routes"]):
        result["guidance"].append("이 선을 고친 뒤 다시 점검하면 나머지도 확인할 수 있습니다.")
    if not matches and not direct:
        result.update(
            status="unknown", summary="예상표에 없는 결과" if tested else "확인한 경로가 없습니다."
        )
        result["guidance"].append("전원을 끄고 전원선과 리본 케이블부터 확인하세요.")
        return result
    result["status"] = "fault"
    if matches:
        _candidates(model, result, method, matches, direct)
    result["explained"] = _explained(model, method, matches, direct_paths)
    confirmed = ", ".join(f"#{item['id']}" for item in result["confirmed"])
    if direct and confirmed and (separate or len(result["confirmed"]) == 1):
        result["summary"] = f"{confirmed} 배선 이상 확정"
    elif method in ("double", "triple"):
        places = "두 곳" if method == "double" else "세 곳"
        detail = f"{confirmed} 확정" if confirmed else "원인 확인 필요"
        result["summary"] = f"{places} 배선 이상 · {detail}"
    elif result["confirmed"]:
        result["summary"] = (
            "선 뒤바뀜 확정"
            if method == "exact" and len(result["confirmed"]) > 1
            else f"{confirmed} 선 접촉 이상 확정"
        )
    elif method == "similar":
        result["summary"] = "예상과 비슷한 배선 이상이 의심됩니다."
    else:
        result["summary"] = "지그 배선 이상 의심 · 측정만으로 원인을 하나로 좁힐 수 없습니다."
    return result
