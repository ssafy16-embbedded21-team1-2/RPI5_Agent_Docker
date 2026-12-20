"""Per-GPIO conclusions based on measurements, not on the selected scenario."""

from datetime import datetime

from rpi5_agent.pin_faults import route_masks

LEVEL = {"hi": "HIGH(높음)", "lo": "LOW(낮음)"}


def _verdict(status, reason, *evidence):
    return {"status": status, "reason": reason, "evidence": list(evidence)}


def _stuck(pin):
    level = pin.get("up")
    if level in LEVEL and all(
        row.get("up") == row.get("down") == level for row in [pin, *pin.get("rechecks", [])]
    ):
        return level


def _cli_pin(gpio, pin, empty):
    if pin.get("skip"):
        return _verdict("unknown", pin["skip"])
    reads = [pin, *pin.get("rechecks", [])]
    if gpio in ("2", "3"):
        levels = (
            [row["level"] for row in reads]
            if "level" in pin
            else [row.get(key) for row in reads for key in ("up", "down")]
        )
        idle = all(v == "hi" for v in levels)
        return _verdict(
            "ok" if idle else "suspect",
            "통신선이 쉬는 상태는 정상입니다."
            if idle
            else "쉬는 상태에서 높은 신호가 유지되지 않았습니다.",
            "기판의 저항 때문에 높은 신호가 정상입니다.",
            "읽은 값 " + " · ".join(LEVEL.get(v, "확인 못 함") for v in levels),
        )
    if stuck := _stuck(pin):
        reason = f"신호가 {LEVEL[stuck]}에 고정됐습니다."
        if not empty:
            reason += " 지그 배선의 영향일 수 있습니다."
        return _verdict(
            "fault" if empty else "suspect",
            reason,
            f"약하게 당겨도 {len(reads)}회 모두 {LEVEL[stuck]}입니다. 출력은 건너뛰었습니다.",
        )
    if any(row.get("up") != "hi" or row.get("down") != "lo" for row in reads):
        return _verdict(
            "suspect",
            "약하게 당겼을 때 입력이 일정하게 따라오지 않았습니다.",
            f"입력 확인 {len(reads)}회 중 신호가 예상과 다른 경우가 있습니다.",
        )
    pull = "약하게 당기는 시험(풀 시험)에서 위로 당기면 HIGH, 아래로 당기면 LOW였습니다."
    if gpio in ("0", "1"):
        return _verdict("ok", "핀 안쪽의 풀 시험만 통과했습니다. 출력은 확인하지 않았습니다.", pull)
    for key, want in (("high", "hi"), ("low", "lo")):
        if pin.get(key) is None:
            return _verdict("unknown", "출력 시험 기록이 없습니다.", pull)
        wrong = [r for r in reads if r.get(key) and r[key] != want]
        if wrong:
            value = LEVEL[want]
            details = f"{value} 명령 후 20 ms(밀리초)에 {LEVEL[wrong[0][key]]}였습니다."
            if len(wrong) < len(reads):
                return _verdict(
                    "suspect",
                    "출력 반응이 일정하지 않습니다.",
                    details,
                    f"{len(reads)}회 중 {len(wrong)}회 늦거나 실패했습니다.",
                )
            times = [r.get(key + "_ms") for r in wrong if r.get(key + "_ms") is not None]
            if times:
                return _verdict(
                    "fault",
                    f"반응이 느립니다. {value} 신호가 늦게 나왔습니다.",
                    details,
                    f"{len(wrong)}회 중 {len(times)}회 전환, 최대 {max(times):g} ms입니다.",
                )
            return _verdict(
                "fault",
                f"{value} 신호를 출력하지 못했습니다.",
                details,
                f"{len(wrong)}회 모두 600 ms까지 기다려도 바뀌지 않았습니다.",
            )
    return _verdict(
        "ok",
        "핀 안쪽만 확인했습니다. 입력과 출력이 정상입니다.",
        pull,
        "출력 명령 20 ms(밀리초) 뒤 HIGH와 LOW 모두 명령대로 읽혔습니다.",
    )


def cli_verdict(data: dict) -> dict:
    return {g: _cli_pin(g, pin, data["header"] == "empty") for g, pin in data["pins"].items()}


def _excluded(g, level, baseline, cli):
    if level not in LEVEL:
        return _verdict(
            "suspect",
            "입력이 일정하지 않아 신호를 보내지 않았습니다.",
            "입력을 위아래로 당긴 결과가 서로 달랐습니다.",
        )
    evidence = []
    if baseline:
        when = datetime.fromisoformat(baseline["at"])
        evidence.append(
            f"이 지그는 {baseline['model']}에서 {when:%m-%d %H:%M}에 정상 확인됐습니다."
        )
    if cli and cli["header"] == "empty" and _stuck(cli["pins"].get(g, {})) == level:
        evidence.append(f"아무것도 꽂지 않은 CLI 진단에서도 {LEVEL[level]}에 고정됐습니다.")
    reason = f"신호가 {LEVEL[level]}에 고정됐습니다."
    if not evidence:
        reason += " 지그 배선의 영향일 수 있습니다."
    return _verdict(
        "fault" if evidence else "suspect",
        reason,
        "입력을 위아래로 당겨도 3회 모두 같은 값이어서 출력하지 않았습니다.",
        *evidence,
    )


def _delay(routes, data, gpio, failed):
    # The probe samples at 5 ms, then every 10 ms. Require the same late edge
    # on two distinct switches, not two repeats through the same switch.
    timing = data.get("timing", {}).get(str(gpio), [])
    for key in ("high", "low"):
        paths = {}
        for row in timing:
            i = row["route"]
            tx, rx, mux, _ = routes[i]
            if tx != gpio or not (failed & int(data["fails_" + key], 16) & (1 << i)):
                continue
            values = row[key + "_ms"]
            if any(t is not None and t >= 15 for t in values):
                readings = ", ".join(f"{t:g}" if t is not None else "미도달" for t in values)
                paths[mux] = f"{mux} 길에서 GPIO{rx}까지 걸린 시간(ms) · {readings}"
        if len(paths) >= 2:
            return _verdict(
                "fault",
                f"반응이 느립니다. 두 길 모두 {key.upper()} 전환이 늦었습니다.",
                *paths.values(),
            )


def pins_verdict(model: dict, data: dict, jig=None, baseline=None, cli=None) -> dict:
    """Check send and receive independently before attributing failures to a pin."""
    result = {}
    for g in ("2", "3"):
        result[g] = (
            _verdict("ok", "지그와 실제로 데이터를 주고받았습니다.", "제어 칩이 응답했습니다.")
            if data["mcp"]
            else _verdict("suspect", "지그가 응답하지 않아 통신선을 확인하지 못했습니다.")
        )
    if not data["mcp"] or data.get("registers") is False:
        return result

    routes = model["routes"]
    tested, failed = route_masks(model, data)
    usable = set(model["pins"]) - set(map(int, data.get("excluded", {})))
    for g, level in data.get("excluded", {}).items():
        result[g] = _excluded(g, level, baseline, cli)
    sent = {g: 0 for g in usable}
    received = {g: 0 for g in usable}
    targets = {g: set() for g in usable}
    sources = {g: set() for g in usable}
    for i, (tx, rx, _, _) in enumerate(routes):
        if tested & (1 << i):
            sent[tx] |= 1 << i
            received[rx] |= 1 << i
            if not failed & (1 << i):
                targets[tx].add(rx)
                sources[rx].add(tx)

    # A confirmed bad transmitter cannot serve as evidence against every receiver.
    slow = set()
    for gpio in usable:
        bad_tx = failed & sent[gpio]
        if bad_tx and received[gpio] and not failed & received[gpio]:
            if delay := _delay(routes, data, gpio, bad_tx):
                slow.add(gpio)
                delay["evidence"].append(f"보내기 {bad_tx.bit_count()}개 경로 실패, 받기 모두 통과")
                result[str(gpio)] = delay

    explained = int(jig["explained"], 16) if jig else 0
    excluded_tx = sum(sent[g] for g in slow)
    common = {
        link["common_gpio"]: k
        for k, link in model["links"].items()
        if link["common_gpio"] is not None
    }
    for gpio in usable - slow:
        g = str(gpio)
        tx = sent[gpio]
        rx = received[gpio] & ~excluded_tx
        bad = failed & (tx | rx)
        evidence = [
            f"보내기 {tx.bit_count()}개 중 {(tx & ~bad).bit_count()}개 통과",
            f"받기 {rx.bit_count()}개 중 {(rx & ~bad).bit_count()}개 통과",
        ]
        if slow:
            evidence.append("반응이 느린 핀이 보낸 신호는 받기 판정에서 뺐습니다.")
        if not tx or not rx:
            result[g] = _verdict("unknown", "양방향으로 확인할 경로가 부족합니다.", *evidence)
            continue
        if bad == tx | rx and tx.bit_count() == rx.bit_count() == 2 * (len(usable) - 1):
            wire = f"공통선 #{common[gpio]}" if gpio in common else "지그 배선"
            result[g] = _verdict(
                "suspect",
                f"Pi 핀이 끊겼거나 {wire}에 문제가 있을 수 있습니다.",
                *evidence,
                "두 길 모두 보내기와 받기에 실패해 원인을 구분할 수 없습니다.",
            )
            continue
        send_to = targets[gpio]
        from_pins = sources[gpio] - slow
        if bad & ~explained:
            result[g] = _verdict(
                "suspect", "지그 점검으로 설명되지 않는 실패가 있습니다.", *evidence
            )
        elif send_to != usable - {gpio} or from_pins != usable - {gpio} - slow:
            result[g] = _verdict(
                "unknown", "일부 상대와 양방향 통신을 확인하지 못했습니다.", *evidence
            )
        elif (tx | rx).bit_count() == 92 and not bad:
            result[g] = _verdict(
                "ok",
                "다른 23개 핀 모두와 두 길로 신호를 주고받았습니다.",
                "92개 경로 모두 통과",
                *evidence,
            )
        else:
            if bad:
                links = jig["confirmed"] or jig["suspect"]
                where = (
                    f"지그 선 #{links[0]['id']}" if len(links) == 1 else "지그에서 이상이 확인된 길"
                )
                evidence.append(f"{where} 때문에 일부 상대는 한쪽 길만 사용했습니다.")
            result[g] = _verdict(
                "ok",
                f"보내기 {len(send_to)}개 핀, 받기 {len(from_pins)}개 핀과 통신을 확인했습니다.",
                *evidence,
            )
    return result
