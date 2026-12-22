#!/usr/bin/env python3
"""Phase 2 (aide-ecu-v1) vcan0 frame simulator and E2E scenario verifier."""

from __future__ import annotations

import argparse
import json
import socket
import struct
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

CAN_FRAME_FMT = "=IB3x8s"

A_FAN_CMD_ID = 0x100
A_THERMAL_STATUS_ID = 0x300
B_FAN_STATUS_ID = 0x340

TEMP_INVALID_RAW = 0x7FFF


@dataclass(frozen=True)
class Phase2Scenario:
    name: str
    description: str
    duty_target: int
    temp_degc: float | None
    a_state: int
    thermal_state: int
    fault_flags: int
    fan_rpm: int
    duty_actual: int
    fan_state: int
    fault_code: int
    expected_findings: tuple[str, ...]
    freeze_a_thermal_alive: bool = False
    vs_mv: int = 5000


SCENARIOS: dict[str, Phase2Scenario] = {
    "normal": Phase2Scenario(
        name="normal",
        description="정상 기준선 (42.0°C, 듀티 58%, 1,500 RPM, NORMAL/RUN)",
        duty_target=58,
        temp_degc=42.0,
        a_state=1,
        thermal_state=0,
        fault_flags=0x00,
        fan_rpm=1500,
        duty_actual=58,
        fan_state=2,
        fault_code=0x00,
        expected_findings=(
            "LOCAL_ADAPTER_ACTIVE",
            "A_FAN_CMD_FRESH",
            "A_THERMAL_STATUS_FRESH",
            "B_FAN_STATUS_FRESH",
        ),
    ),
    "temp_sensor_fault": Phase2Scenario(
        name="temp_sensor_fault",
        description="보드 A 온도 센서 고장 (0x7FFF 무효 + FAILSAFE 100% + TEMP_SENSOR 0x01)",
        duty_target=100,
        temp_degc=None,
        a_state=2,
        thermal_state=3,
        fault_flags=0x01,
        fan_rpm=2400,
        duty_actual=100,
        fan_state=2,
        fault_code=0x00,
        expected_findings=(
            "A_THERMAL_STATUS_FRESH",
            "BOARD_A_FAILSAFE_ACTIVE",
            "BOARD_A_FAULT_TEMP_SENSOR",
        ),
    ),
    "overtemp_warning": Phase2Scenario(
        name="overtemp_warning",
        description="보드 A 과온 구간 (58.5°C, thermal_state=2 OVER_TEMP, 센서 정상)",
        duty_target=85,
        temp_degc=58.5,
        a_state=1,
        thermal_state=2,
        fault_flags=0x00,
        fan_rpm=2200,
        duty_actual=85,
        fan_state=2,
        fault_code=0x00,
        expected_findings=(
            "A_THERMAL_STATUS_FRESH",
            "THERMAL_STATE_OVER_TEMP",
        ),
    ),
    "fan_no_rotation": Phase2Scenario(
        name="fan_no_rotation",
        description="보드 B 팬 무회전 고장 (RPM=0, FAULT, NO_ROTATION 0x01 + 보드 A FAILSAFE)",
        duty_target=100,
        temp_degc=46.5,
        a_state=2,
        thermal_state=1,
        fault_flags=0x08,
        fan_rpm=0,
        duty_actual=100,
        fan_state=3,
        fault_code=0x01,
        expected_findings=(
            "B_FAN_STATUS_FRESH",
            "BOARD_A_FAILSAFE_ACTIVE",
            "BOARD_A_FAULT_FAN_REPORTED",
            "FAN_FAULT_NO_ROTATION",
        ),
    ),
    "rpm_deviation": Phase2Scenario(
        name="rpm_deviation",
        description="보드 B 회전수 편차 고장 (목표 80%, 실측 450 RPM, RPM_DEVIATION 0x02)",
        duty_target=80,
        temp_degc=48.0,
        a_state=1,
        thermal_state=1,
        fault_flags=0x08,
        fan_rpm=450,
        duty_actual=80,
        fan_state=3,
        fault_code=0x02,
        expected_findings=(
            "B_FAN_STATUS_FRESH",
            "THERMAL_STATE_WARNING",
            "BOARD_A_FAULT_FAN_REPORTED",
            "FAN_FAULT_RPM_DEVIATION",
        ),
    ),
    "duty_mismatch": Phase2Scenario(
        name="duty_mismatch",
        description="목표 듀티(80%) vs 적용 듀티(35%) 불일치 (DUTY_MISMATCH 0x10)",
        duty_target=80,
        temp_degc=47.0,
        a_state=1,
        thermal_state=1,
        fault_flags=0x10,
        fan_rpm=1200,
        duty_actual=35,
        fan_state=2,
        fault_code=0x00,
        expected_findings=(
            "A_THERMAL_STATUS_FRESH",
            "THERMAL_STATE_WARNING",
            "BOARD_A_FAULT_FAN_DUTY_MISMATCH",
        ),
    ),
    "cross_board_b_rx_fault": Phase2Scenario(
        name="cross_board_b_rx_fault",
        description="3-노드 교차 판정: RPi는 A_FAN_CMD 정상 수신이나 보드 B는 CMD_TIMEOUT 보고",
        duty_target=58,
        temp_degc=43.0,
        a_state=1,
        thermal_state=0,
        fault_flags=0x00,
        fan_rpm=0,
        duty_actual=0,
        fan_state=3,
        fault_code=0x03,
        expected_findings=(
            "A_FAN_CMD_FRESH",
            "B_FAN_STATUS_FRESH",
            "FAN_FAULT_CMD_TIMEOUT",
            "CROSS_BOARD_B_RX_PATH_SUSPECTED",
        ),
    ),
    "board_a_alive_frozen": Phase2Scenario(
        name="board_a_alive_frozen",
        description="보드 A A_THERMAL_STATUS alive_cnt 정지 (동일 카운터 반복 -> ALIVE_FROZEN)",
        duty_target=58,
        temp_degc=42.5,
        a_state=1,
        thermal_state=0,
        fault_flags=0x00,
        fan_rpm=1500,
        duty_actual=58,
        fan_state=2,
        fault_code=0x00,
        expected_findings=(
            "A_FAN_CMD_FRESH",
            "B_FAN_STATUS_FRESH",
            "A_THERMAL_STATUS_ALIVE_FROZEN",
        ),
        freeze_a_thermal_alive=True,
    ),
}


def encode_scenario_frames(
    scenario: Phase2Scenario,
    *,
    alive_cmd_fan: int,
    alive_thermal: int,
) -> list[tuple[int, bytes]]:
    """Build (can_id, 8-byte payload) frames for one Phase 2 tick."""
    alive_cf = alive_cmd_fan & 0xFF
    alive_th = alive_thermal & 0xFF

    temp_raw = (
        TEMP_INVALID_RAW if scenario.temp_degc is None else int(round(scenario.temp_degc * 10))
    )
    state_byte = ((scenario.thermal_state & 0x0F) << 4) | (scenario.a_state & 0x0F)

    f_cmd = bytes([scenario.duty_target & 0xFF, 0, 0, 0, 0, 0, 0, alive_cf])
    f_thermal = temp_raw.to_bytes(2, "little", signed=True) + bytes(
        [
            scenario.duty_target & 0xFF,
            0,
            0,
            state_byte,
            scenario.fault_flags & 0xFF,
            alive_th,
        ]
    )
    f_fan = (
        int(scenario.fan_rpm).to_bytes(2, "little", signed=False)
        + bytes(
            [
                scenario.duty_actual & 0xFF,
                scenario.fan_state & 0xFF,
                scenario.fault_code & 0xFF,
            ]
        )
        + int(scenario.vs_mv).to_bytes(2, "little", signed=False)
        + bytes([alive_cf])
    )
    return [
        (A_FAN_CMD_ID, f_cmd),
        (A_THERMAL_STATUS_ID, f_thermal),
        (B_FAN_STATUS_ID, f_fan),
    ]


def _open_can_socket(interface: str) -> socket.socket:
    af_can = getattr(socket, "AF_CAN", None)
    can_raw = getattr(socket, "CAN_RAW", None)
    if af_can is None or can_raw is None:
        raise RuntimeError("SocketCAN (AF_CAN/CAN_RAW) is only available on Linux.")
    sock = socket.socket(af_can, socket.SOCK_RAW, can_raw)
    sock.bind((interface,))
    return sock


def _send_frames(sock: socket.socket, frames: list[tuple[int, bytes]]) -> None:
    for can_id, payload in frames:
        sock.send(struct.pack(CAN_FRAME_FMT, can_id, len(payload), payload))


def _post_diagnose(
    agent_url: str, *, use_llm: bool, llm_target: str, timeout_seconds: float
) -> dict[str, Any]:
    url = f"{agent_url.rstrip('/')}/diagnose"
    payload: dict[str, Any] = {"use_llm": use_llm}
    if use_llm:
        payload["llm_target"] = llm_target
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"POST {url} returned HTTP {exc.code}: {body}") from exc


def cmd_list() -> int:
    for sc in SCENARIOS.values():
        print(f"- {sc.name}: {sc.description}")
        print(f"    expected: {', '.join(sc.expected_findings)}")
    return 0


def cmd_stream(
    *,
    interface: str,
    scenario_name: str,
    interval_ms: float,
    duration_sec: float,
) -> int:
    scenario = SCENARIOS[scenario_name]
    sock = _open_can_socket(interface)
    start = time.monotonic()
    alive_cf = 0
    frozen_th = 0
    interval_s = max(0.01, interval_ms / 1000.0)
    print(f"Streaming '{scenario.name}' on {interface} every {interval_ms:.0f} ms (Ctrl+C to stop)")
    try:
        while True:
            alive_th = frozen_th if scenario.freeze_a_thermal_alive else alive_cf
            frames = encode_scenario_frames(
                scenario, alive_cmd_fan=alive_cf, alive_thermal=alive_th
            )
            _send_frames(sock, frames)
            alive_cf = (alive_cf + 1) & 0xFF
            if duration_sec > 0 and (time.monotonic() - start) >= duration_sec:
                break
            time.sleep(interval_s)
    except KeyboardInterrupt:
        pass
    finally:
        sock.close()
    return 0


def cmd_verify(
    *,
    interface: str,
    agent_url: str,
    scenario_names: list[str],
    frames_per_scenario: int,
    interval_ms: float,
    use_llm: bool,
    llm_target: str,
    timeout_seconds: float,
    json_out: str | None,
) -> int:
    ordered_names = [n for n in scenario_names if n != "board_a_alive_frozen"]
    if "board_a_alive_frozen" in scenario_names:
        ordered_names.append("board_a_alive_frozen")

    sock = _open_can_socket(interface)
    alive_cf = 1
    results: list[dict[str, Any]] = []
    all_passed = True

    try:
        for name in ordered_names:
            sc = SCENARIOS[name]
            frozen_th = alive_cf
            for _ in range(frames_per_scenario):
                alive_th = frozen_th if sc.freeze_a_thermal_alive else alive_cf
                _send_frames(
                    sock,
                    encode_scenario_frames(sc, alive_cmd_fan=alive_cf, alive_thermal=alive_th),
                )
                alive_cf = (alive_cf + 1) & 0xFF
                time.sleep(max(0.01, interval_ms / 1000.0))

            t0 = time.perf_counter()
            diag = _post_diagnose(
                agent_url, use_llm=use_llm, llm_target=llm_target, timeout_seconds=timeout_seconds
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

            actual_codes = [item["code"] for item in diag.get("findings", [])]
            missing = [code for code in sc.expected_findings if code not in actual_codes]
            passed = diag.get("mode") == "live" and not missing
            if not passed:
                all_passed = False

            record = {
                "scenario": name,
                "passed": passed,
                "elapsed_ms": elapsed_ms,
                "expected": list(sc.expected_findings),
                "missing": missing,
                "actual_findings": actual_codes,
                "llm_status": diag.get("llm_status"),
                "llm_error": diag.get("llm_error"),
                "llm_routing": diag.get("llm_routing"),
                "llm_metadata": diag.get("llm_metadata"),
                "explanation": diag.get("explanation"),
            }
            results.append(record)
            status_label = "PASS" if passed else "FAIL"
            llm_info = (
                f" | llm={diag.get('llm_status')}"
                if not use_llm
                else f" | llm={diag.get('llm_status')} ({elapsed_ms}ms)"
            )
            print(f"[{status_label}] {name}{llm_info} -> {', '.join(actual_codes)}")
            if missing:
                print(f"       missing expected findings: {', '.join(missing)}")
    finally:
        sock.close()

    if json_out:
        with open(json_out, "w", encoding="utf-8") as handle:
            json.dump(results, handle, ensure_ascii=False, indent=2)

    passed_count = sum(1 for item in results if item["passed"])
    print(f"Summary: {passed_count}/{len(results)} Phase 2 vcan0 scenarios passed.")
    return 0 if all_passed else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List available Phase 2 simulation scenarios.")

    p_stream = sub.add_parser("stream", help="Stream one scenario continuously over SocketCAN.")
    p_stream.add_argument("--interface", default="vcan0")
    p_stream.add_argument("--scenario", choices=tuple(SCENARIOS), default="normal")
    p_stream.add_argument("--interval-ms", type=float, default=100.0)
    p_stream.add_argument("--duration-sec", type=float, default=0.0)

    p_verify = sub.add_parser("verify", help="Run E2E verification against live Agent API.")
    p_verify.add_argument("--interface", default="vcan0")
    p_verify.add_argument("--agent-url", default="http://127.0.0.1:8000")
    p_verify.add_argument(
        "--scenarios", nargs="+", choices=tuple(SCENARIOS), default=list(SCENARIOS)
    )
    p_verify.add_argument("--frames", type=int, default=5)
    p_verify.add_argument("--interval-ms", type=float, default=40.0)
    p_verify.add_argument("--use-llm", action="store_true")
    p_verify.add_argument("--llm-target", choices=("auto", "local", "external"), default="auto")
    p_verify.add_argument("--timeout-seconds", type=float, default=135.0)
    p_verify.add_argument("--json-out", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "list":
        return cmd_list()
    if args.command == "stream":
        return cmd_stream(
            interface=args.interface,
            scenario_name=args.scenario,
            interval_ms=args.interval_ms,
            duration_sec=args.duration_sec,
        )
    return cmd_verify(
        interface=args.interface,
        agent_url=args.agent_url,
        scenario_names=args.scenarios,
        frames_per_scenario=args.frames,
        interval_ms=args.interval_ms,
        use_llm=args.use_llm,
        llm_target=args.llm_target,
        timeout_seconds=args.timeout_seconds,
        json_out=args.json_out,
    )


if __name__ == "__main__":
    raise SystemExit(main())
