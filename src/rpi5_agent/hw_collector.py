"""Host-side CAN/UART collector engine and read-only HTTP bridge (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    from rpi5_agent.specification import ActiveDiagSpecification

ACTIVE_DIAG_ITEMS: dict[int, str] = {
    0x01: "identity_boot",
    0x02: "can_health",
    0x03: "fan_hw_selfcheck",
}
_CAN_FRAME_FMT = "=IB3x8s"
_CAN_FRAME_SIZE = struct.calcsize(_CAN_FRAME_FMT)
_CAN_SFF_MASK = 0x000007FF
_CAN_EFF_FLAG = 0x80000000
_CAN_RTR_FLAG = 0x40000000
_CAN_ERR_FLAG = 0x20000000


@dataclass(frozen=True)
class CollectorActiveDiagConfig:
    """Stdlib-only active diagnostic config mirroring ActiveDiagSpecification."""

    enabled: bool = False
    protocol: Literal["single_frame_v1", "uds_isotp"] = "single_frame_v1"
    board_a_tx_can_id: str = "0x680"
    board_a_rx_can_id: str = "0x600"
    board_b_tx_can_id: str = "0x681"
    board_b_rx_can_id: str = "0x640"
    padding_byte: Literal[0, 0xCC] = 0x00
    timeout_ms: float = 300.0


def exchange_single_frame_socketcan(
    interface: str,
    *,
    tx_can_id: int,
    rx_can_id: int,
    tx_frame: bytes,
    timeout_ms: float = 300.0,
) -> dict[str, Any]:
    """Send one validated 8B DIAG_REQ frame and wait for the matching 8B DIAG_RESP."""
    if len(tx_frame) != 8 or not (0 <= tx_can_id <= 0x7FF) or not (0 <= rx_can_id <= 0x7FF):
        return {"status": "unavailable", "error": "invalid_diag_frame"}
    af_can = getattr(socket, "AF_CAN", None)
    can_raw = getattr(socket, "CAN_RAW", None)
    if af_can is None or can_raw is None:
        return {"status": "unavailable", "error": "socketcan_unavailable"}

    sock = None
    try:
        sock = socket.socket(af_can, socket.SOCK_RAW, can_raw)
        sock.bind((interface,))
        can_raw_filter = getattr(socket, "CAN_RAW_FILTER", None)
        sol_can_raw = getattr(socket, "SOL_CAN_RAW", None)
        if can_raw_filter is not None and sol_can_raw is not None:
            can_filter = struct.pack(
                "=II",
                rx_can_id & _CAN_SFF_MASK,
                _CAN_SFF_MASK | _CAN_EFF_FLAG | _CAN_RTR_FLAG,
            )
            sock.setsockopt(sol_can_raw, can_raw_filter, can_filter)
        tx_packet = struct.pack(_CAN_FRAME_FMT, tx_can_id & _CAN_SFF_MASK, 8, tx_frame)
        sock.send(tx_packet)

        deadline = time.monotonic() + max(0.05, float(timeout_ms) / 1000.0)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"status": "timeout", "error": "active_diag_timeout"}
            sock.settimeout(remaining)
            try:
                raw = sock.recv(_CAN_FRAME_SIZE)
            except TimeoutError:
                return {"status": "timeout", "error": "active_diag_timeout"}
            if len(raw) != _CAN_FRAME_SIZE:
                continue
            raw_id, dlc, data = struct.unpack(_CAN_FRAME_FMT, raw)
            if raw_id & (_CAN_EFF_FLAG | _CAN_RTR_FLAG | _CAN_ERR_FLAG):
                continue
            if (raw_id & _CAN_SFF_MASK) != rx_can_id or dlc != 8:
                continue
            return {"status": "ok", "response_hex": data.hex()}
    except OSError:
        return {"status": "unavailable", "error": "socketcan_io_error"}
    finally:
        if sock is not None:
            sock.close()


DEFAULT_UART_DEVICE_BY_ID = (
    "/dev/serial/by-id/usb-STMicroelectronics_STM32_STLink_066CFF535551836687112626-if02"
)
HW_TEST_CAN_ID = 0x100
HW_TEST_MAGIC = b"\xa5\x5a\x00"

A_FAN_CMD_CAN_ID = 0x100
A_THERMAL_STATUS_CAN_ID = 0x300
B_FAN_STATUS_CAN_ID = 0x340
BOARD_B_A_FAN_CMD_CAN_ID = 0x100
BOARD_B_A_THERMAL_STATUS_CAN_ID = 0x300
BOARD_B_FAN_STATUS_CAN_ID = 0x340
TEMP_AMBIENT_INVALID_RAW = 0x7FFF
VS_MV_INVALID_RAW = 0xFFFF

GPIO_PROBE_SLOTS: dict[str, dict[str, Any]] = {
    "hall_pulse": {
        "bcm_pin": 5,
        "physical_pin": 29,
        "gnd_pin": 30,
        "requires_divider": False,
    },
    "board_a_heartbeat": {
        "bcm_pin": 6,
        "physical_pin": 31,
        "gnd_pin": 30,
        "requires_divider": False,
    },
    "i2c_sda": {
        "bcm_pin": 12,
        "physical_pin": 32,
        "gnd_pin": 34,
        "requires_divider": False,
    },
    "i2c_scl": {
        "bcm_pin": 13,
        "physical_pin": 33,
        "gnd_pin": 34,
        "requires_divider": False,
    },
    "pwm_activity": {
        "bcm_pin": 26,
        "physical_pin": 37,
        "gnd_pin": 39,
        "requires_divider": True,
    },
}

GpioProbeBackend = Literal["direct", "cd74hc4067"]

CD74HC4067_DEFAULT_PINS: dict[str, int] = {
    "s0": 5,
    "s1": 6,
    "s2": 12,
    "s3": 13,
    "en": 26,
    "sig": 22,
}

_CD74HC4067_CHANNEL_ORDER: tuple[str, ...] = (
    "hall_pulse",
    "board_a_heartbeat",
    "i2c_sda",
    "i2c_scl",
    "pwm_activity",
    "board_b_heartbeat",
    "board_a_nrst",
    "board_b_nrst",
    "can_tx_a",
    "can_rx_a",
    "can_tx_b",
    "can_rx_b",
    "pwr_3v3_a_good",
    "pwr_3v3_b_good",
    "aux_0",
    "aux_1",
)

CD74HC4067_PROBE_SLOTS: dict[str, dict[str, Any]] = {
    name: {
        "mux_channel": ch,
        "bcm_pin": CD74HC4067_DEFAULT_PINS["sig"],
        "physical_pin": 15,
        "gnd_pin": 30,
        "requires_divider": ch == 4,
    }
    for ch, name in enumerate(_CD74HC4067_CHANNEL_ORDER)
}

_CD74HC4067_LOCK = threading.Lock()


def valid_gpio_probe_slots(backend: GpioProbeBackend = "direct") -> dict[str, dict[str, Any]]:
    """Return the slot mapping supported by the selected GPIO probe backend."""
    if backend == "cd74hc4067":
        return CD74HC4067_PROBE_SLOTS
    return GPIO_PROBE_SLOTS


UART_LINE_PATTERN = re.compile(
    r"^t=(\d+) ms TEC=(\d+) REC=(\d+) LEC=(\d+) EWG=(\d+) EPV=(\d+) BOFF=(\d+) "
    r"\| txreq=(\d+) txok=(\d+) txabort=(\d+) txbusy=(\d+) errcb=(\d+) "
    r"errcode=(0x[0-9A-Fa-f]+) \| rx=(\d+) last=(0x[0-9A-Fa-f]+) dlc=(\d+)$"
)

_MONOTONIC_COUNTER_KEYS = ("txreq", "txok", "txabort", "txbusy", "errcb", "rx")


def format_can_id(can_id: int) -> str:
    """Format an 11-bit standard CAN ID as 3-digit uppercase hex (e.g., 0x080)."""
    return f"0x{can_id:03X}"


def parse_hw_test_can_frame(
    can_id: int, data: bytes | bytearray | list[int], *, dlc: int | None = None
) -> dict[str, Any]:
    """Decode and validate a Phase 1 hw_test 0x100 classic CAN frame."""
    raw = bytes(data)
    actual_dlc = dlc if dlc is not None else len(raw)
    if can_id == HW_TEST_CAN_ID and actual_dlc == 4 and len(raw) == 4 and raw[:3] == HW_TEST_MAGIC:
        return {
            "valid": True,
            "magic_ok": True,
            "alive_counter": raw[3],
            "dlc": 4,
        }
    return {
        "valid": False,
        "magic_ok": False,
        "alive_counter": None,
        "dlc": actual_dlc,
    }


def parse_a_fan_cmd_frame(
    can_id: int,
    data: bytes | bytearray | list[int],
    *,
    dlc: int | None = None,
    expected_can_id: int = A_FAN_CMD_CAN_ID,
) -> dict[str, Any]:
    """Decode and validate a Phase 2 A_FAN_CMD (0x100) classic CAN frame."""
    raw = bytes(data)
    actual_dlc = dlc if dlc is not None else len(raw)
    if can_id == expected_can_id and actual_dlc == 8 and len(raw) == 8 and 0 <= raw[0] <= 100:
        return {
            "valid": True,
            "dlc": 8,
            "duty_target": raw[0],
            "alive_counter": raw[7],
        }
    return {
        "valid": False,
        "dlc": actual_dlc,
        "duty_target": None,
        "alive_counter": None,
    }


def parse_a_thermal_status_frame(
    can_id: int,
    data: bytes | bytearray | list[int],
    *,
    dlc: int | None = None,
    expected_can_id: int = A_THERMAL_STATUS_CAN_ID,
) -> dict[str, Any]:
    """Decode and validate a Phase 2 A_THERMAL_STATUS (0x300) classic CAN frame."""
    raw = bytes(data)
    actual_dlc = dlc if dlc is not None else len(raw)
    if can_id == expected_can_id and actual_dlc == 8 and len(raw) == 8:
        temp_raw = int.from_bytes(raw[0:2], "little", signed=True)
        duty_target = raw[2]
        # Bytes 3..4 are reserved (0x0000); vibration RMS measurement is disabled.
        a_state = raw[5] & 0x0F
        thermal_state = (raw[5] >> 4) & 0x0F
        fault_flags = raw[6]
        alive_counter = raw[7]
        if 0 <= duty_target <= 100 and a_state <= 3 and thermal_state <= 3:
            temp_valid = temp_raw != TEMP_AMBIENT_INVALID_RAW
            return {
                "valid": True,
                "dlc": 8,
                "temp_degc": round(temp_raw * 0.1, 1) if temp_valid else None,
                "temp_valid": temp_valid,
                "duty_target": duty_target,
                "a_state": a_state,
                "thermal_state": thermal_state,
                "fault_flags": fault_flags,
                "alive_counter": alive_counter,
            }
    return {
        "valid": False,
        "dlc": actual_dlc,
        "temp_degc": None,
        "temp_valid": None,
        "duty_target": None,
        "a_state": None,
        "thermal_state": None,
        "fault_flags": None,
        "alive_counter": None,
    }


def parse_b_fan_status_frame(
    can_id: int,
    data: bytes | bytearray | list[int],
    *,
    dlc: int | None = None,
    expected_can_id: int = B_FAN_STATUS_CAN_ID,
) -> dict[str, Any]:
    """Decode and validate a Phase 2 B_FAN_STATUS (0x340) classic CAN frame."""
    raw = bytes(data)
    actual_dlc = dlc if dlc is not None else len(raw)
    if can_id == expected_can_id and actual_dlc == 8 and len(raw) == 8:
        fan_rpm = int.from_bytes(raw[0:2], "little", signed=False)
        duty_actual = raw[2]
        fan_state = raw[3]
        fault_code = raw[4]
        vs_raw = int.from_bytes(raw[5:7], "little", signed=False)
        vs_valid = vs_raw != VS_MV_INVALID_RAW
        vs_mv = vs_raw if vs_valid else None
        alive_counter = raw[7]
        if 0 <= duty_actual <= 100 and fan_state <= 5:
            return {
                "valid": True,
                "dlc": 8,
                "fan_rpm": fan_rpm,
                "duty_actual": duty_actual,
                "fan_state": fan_state,
                "fault_code": fault_code,
                "vs_mv": vs_mv,
                "vs_valid": vs_valid,
                "alive_counter": alive_counter,
            }
    return {
        "valid": False,
        "dlc": actual_dlc,
        "fan_rpm": None,
        "duty_actual": None,
        "fan_state": None,
        "fault_code": None,
        "vs_mv": None,
        "vs_valid": False,
        "alive_counter": None,
    }


def compute_alive_counter_gap(prev_counter: int | None, curr_counter: int) -> int:
    """Return missed uint8 sequence steps between two distinct valid alive_counter values."""
    if prev_counter is None or curr_counter == prev_counter:
        return 0
    expected = (prev_counter + 1) & 0xFF
    if curr_counter == expected:
        return 0
    return (curr_counter - prev_counter - 1) & 0xFF


def is_alive_counter_frozen(prev_counter: int | None, curr_counter: int) -> bool:
    """Return True when a consecutive valid frame repeats the exact same alive_counter."""
    return prev_counter is not None and curr_counter == prev_counter


DEFAULT_CAN_CODECS: dict[int, Callable[..., dict[str, Any]]] = {
    HW_TEST_CAN_ID: parse_hw_test_can_frame,
    A_THERMAL_STATUS_CAN_ID: parse_a_thermal_status_frame,
    B_FAN_STATUS_CAN_ID: parse_b_fan_status_frame,
}


@dataclass(frozen=True, slots=True)
class _CanFrameEvent:
    rx_utc: datetime
    dlc: int
    valid: bool
    decoded: dict[str, Any]
    alive_counter: int | None
    gap: int
    consecutive_frozen: int


class _CanStreamState:
    def __init__(self, max_events: int) -> None:
        self.events: deque[_CanFrameEvent] = deque(maxlen=max_events)
        self.last_valid_counter: int | None = None
        self.consecutive_frozen: int = 0
        self.last_event: _CanFrameEvent | None = None
        self.temp_initial_degc: float | None = None
        self.temp_last_degc: float | None = None
        self.temp_unchanged_since_utc: datetime | None = None
        self.temp_unchanged_alive_frames: int = 0
        self.temp_ever_changed: bool = False


class CanCollectorBuffer:
    """Thread-safe sliding-window accumulator for configured Classic CAN frames."""

    def __init__(
        self,
        *,
        max_events: int = 5000,
        codecs: dict[int, Callable[..., dict[str, Any]]] | None = None,
        can_id_scheme: Literal["auto", "pjt20", "board_b"] = "auto",
        a_fan_cmd_id: int | None = None,
        a_thermal_status_id: int | None = None,
        b_fan_status_id: int | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._max_events = max_events
        self.can_id_scheme = can_id_scheme
        self._custom_codecs = dict(codecs) if codecs is not None else None
        self._id_routes, self._dlc8_shared_route = self._build_routes(
            can_id_scheme,
            a_fan_cmd_id=a_fan_cmd_id,
            a_thermal_status_id=a_thermal_status_id,
            b_fan_status_id=b_fan_status_id,
        )
        self._streams: dict[str, _CanStreamState] = {}

    @staticmethod
    def _build_routes(
        can_id_scheme: Literal["auto", "pjt20", "board_b"],
        *,
        a_fan_cmd_id: int | None,
        a_thermal_status_id: int | None,
        b_fan_status_id: int | None,
    ) -> tuple[
        dict[int, tuple[str, Callable[..., dict[str, Any]]]],
        tuple[str, Callable[..., dict[str, Any]]] | None,
    ]:
        routes: dict[int, tuple[str, Callable[..., dict[str, Any]]]] = {}
        dlc8_shared: tuple[str, Callable[..., dict[str, Any]]] | None = None

        if can_id_scheme == "auto":
            routes[HW_TEST_CAN_ID] = (format_can_id(HW_TEST_CAN_ID), parse_hw_test_can_frame)
            for cid, parser in (
                (A_THERMAL_STATUS_CAN_ID, parse_a_thermal_status_frame),
                (B_FAN_STATUS_CAN_ID, parse_b_fan_status_frame),
            ):
                routes[cid] = (format_can_id(cid), partial(parser, expected_can_id=cid))
            dlc8_shared = (
                f"{format_can_id(A_FAN_CMD_CAN_ID)}:dlc8",
                partial(parse_a_fan_cmd_frame, expected_can_id=A_FAN_CMD_CAN_ID),
            )
        else:  # pjt20 / board_b (both use 0x100/0x300/0x340 per PJT-20 x256 fix)
            routes[A_FAN_CMD_CAN_ID] = (
                f"{format_can_id(A_FAN_CMD_CAN_ID)}:dlc8",
                partial(parse_a_fan_cmd_frame, expected_can_id=A_FAN_CMD_CAN_ID),
            )
            routes[A_THERMAL_STATUS_CAN_ID] = (
                format_can_id(A_THERMAL_STATUS_CAN_ID),
                partial(parse_a_thermal_status_frame, expected_can_id=A_THERMAL_STATUS_CAN_ID),
            )
            routes[B_FAN_STATUS_CAN_ID] = (
                format_can_id(B_FAN_STATUS_CAN_ID),
                partial(parse_b_fan_status_frame, expected_can_id=B_FAN_STATUS_CAN_ID),
            )

        for cid, parser in (
            (a_fan_cmd_id, parse_a_fan_cmd_frame),
            (a_thermal_status_id, parse_a_thermal_status_frame),
            (b_fan_status_id, parse_b_fan_status_frame),
        ):
            if cid is None:
                continue
            bound = partial(parser, expected_can_id=cid)
            if cid == HW_TEST_CAN_ID:
                if can_id_scheme == "auto":
                    dlc8_shared = (f"{format_can_id(cid)}:dlc8", bound)
                else:
                    routes[cid] = (f"{format_can_id(cid)}:dlc8", bound)
            else:
                routes[cid] = (format_can_id(cid), bound)
        return routes, dlc8_shared

    def _resolve_route(
        self, can_id: int, actual_dlc: int
    ) -> tuple[str, Callable[..., dict[str, Any]]] | None:
        if self._custom_codecs is not None:
            codec = self._custom_codecs.get(can_id)
            if codec is None:
                return None
            return (format_can_id(can_id), codec)
        if can_id == HW_TEST_CAN_ID and actual_dlc == 8 and self._dlc8_shared_route is not None:
            return self._dlc8_shared_route
        return self._id_routes.get(can_id)

    def record_frame(
        self,
        can_id: int,
        data: bytes | bytearray | list[int],
        *,
        dlc: int | None = None,
        rx_utc: datetime | None = None,
    ) -> dict[str, Any]:
        ts = rx_utc if rx_utc is not None else datetime.now(UTC)
        actual_dlc = dlc if dlc is not None else len(bytes(data))
        route = self._resolve_route(can_id, actual_dlc)
        if route is None:
            return {"valid": False, "alive_counter": None, "dlc": actual_dlc}
        stream_key, codec = route
        parsed = codec(can_id, data, dlc=dlc)
        with self._lock:
            stream = self._streams.get(stream_key)
            if stream is None:
                stream = _CanStreamState(self._max_events)
                self._streams[stream_key] = stream
            gap = 0
            if parsed["valid"] and parsed.get("alive_counter") is not None:
                counter = int(parsed["alive_counter"])
                if is_alive_counter_frozen(stream.last_valid_counter, counter):
                    stream.consecutive_frozen += 1
                else:
                    gap = compute_alive_counter_gap(stream.last_valid_counter, counter)
                    stream.consecutive_frozen = 0
                    stream.last_valid_counter = counter
            else:
                stream.consecutive_frozen = 0
            if parsed["valid"]:
                temp_valid = parsed.get("temp_valid")
                temp_degc = parsed.get("temp_degc")
                if temp_valid is True and isinstance(temp_degc, int | float):
                    temp_val = float(temp_degc)
                    if stream.temp_last_degc is None or stream.temp_unchanged_since_utc is None:
                        if stream.temp_initial_degc is None:
                            stream.temp_initial_degc = temp_val
                        elif temp_val != stream.temp_initial_degc:
                            stream.temp_ever_changed = True
                        stream.temp_last_degc = temp_val
                        stream.temp_unchanged_since_utc = ts
                        stream.temp_unchanged_alive_frames = 1
                    elif temp_val != stream.temp_last_degc:
                        stream.temp_last_degc = temp_val
                        stream.temp_unchanged_since_utc = ts
                        stream.temp_unchanged_alive_frames = 1
                        stream.temp_ever_changed = True
                    elif stream.consecutive_frozen == 0:
                        stream.temp_unchanged_alive_frames += 1
                elif temp_valid is False:
                    stream.temp_last_degc = None
                    stream.temp_unchanged_since_utc = None
                    stream.temp_unchanged_alive_frames = 0
            event = _CanFrameEvent(
                rx_utc=ts,
                dlc=int(parsed["dlc"]),
                valid=bool(parsed["valid"]),
                decoded=dict(parsed),
                alive_counter=parsed.get("alive_counter"),
                gap=gap,
                consecutive_frozen=stream.consecutive_frozen,
            )
            stream.events.append(event)
            stream.last_event = event
        return parsed

    def snapshot(
        self,
        *,
        interface: str,
        adapter: dict[str, Any],
        window_ms: int = 5000,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ref_now = now if now is not None else datetime.now(UTC)
        with self._lock:
            stream_items = [
                (
                    stream_key,
                    list(stream.events),
                    stream.last_event,
                    stream.temp_last_degc,
                    stream.temp_unchanged_since_utc,
                    stream.temp_unchanged_alive_frames,
                    stream.temp_ever_changed,
                )
                for stream_key, stream in self._streams.items()
            ]

        streams: dict[str, Any] = {}
        for (
            stream_key,
            events,
            last_event,
            temp_last,
            temp_since,
            temp_frames,
            temp_ever_changed,
        ) in stream_items:
            in_window = [
                ev for ev in events if (ref_now - ev.rx_utc).total_seconds() * 1000.0 <= window_ms
            ]
            if in_window:
                latest = in_window[-1]
                age_ms = max(0.0, (ref_now - latest.rx_utc).total_seconds() * 1000.0)
                valid_count = sum(1 for ev in in_window if ev.valid)
                invalid_count = len(in_window) - valid_count
                stream_entry: dict[str, Any] = {
                    "dlc": latest.dlc,
                    "frame_count_in_window": len(in_window),
                    "valid_frame_count_in_window": valid_count,
                    "invalid_frame_count_in_window": invalid_count,
                    "last_rx_utc": latest.rx_utc.isoformat(),
                    "age_ms": round(age_ms, 2),
                    "last_alive_counter": latest.alive_counter,
                    "sequence_gap_count": sum(ev.gap for ev in in_window),
                    "consecutive_frozen_count": latest.consecutive_frozen,
                    "decoded": dict(latest.decoded),
                }
                if temp_last is not None and temp_since is not None:
                    unchanged_ms = max(0.0, (latest.rx_utc - temp_since).total_seconds() * 1000.0)
                    stream_entry["temp_unchanged_ms"] = round(unchanged_ms, 2)
                    stream_entry["temp_unchanged_frame_count"] = temp_frames
                    stream_entry["temp_ever_changed"] = temp_ever_changed
                streams[stream_key] = stream_entry
            elif last_event is not None:
                age_ms = max(0.0, (ref_now - last_event.rx_utc).total_seconds() * 1000.0)
                streams[stream_key] = {
                    "dlc": last_event.dlc,
                    "frame_count_in_window": 0,
                    "valid_frame_count_in_window": 0,
                    "invalid_frame_count_in_window": 0,
                    "last_rx_utc": last_event.rx_utc.isoformat(),
                    "age_ms": round(age_ms, 2),
                    "last_alive_counter": last_event.alive_counter,
                    "sequence_gap_count": 0,
                    "consecutive_frozen_count": 0,
                    "decoded": dict(last_event.decoded),
                }

        return {
            "collected_at": ref_now.isoformat(),
            "interface": interface,
            "adapter": adapter,
            "window_ms": window_ms,
            "streams": streams,
        }


def parse_hw_test_uart_line(line: str) -> dict[str, Any] | None:
    """Parse one complete ASCII line from hw_test CAN normal v1 firmware."""
    cleaned = line.rstrip("\r\n")
    if not cleaned or any(ord(ch) < 32 or ord(ch) > 126 for ch in cleaned):
        return None
    match = UART_LINE_PATTERN.match(cleaned)
    if match is None:
        return None
    return {
        "t_ms": int(match.group(1)),
        "tec": int(match.group(2)),
        "rec": int(match.group(3)),
        "lec": int(match.group(4)),
        "ewg": int(match.group(5)),
        "epv": int(match.group(6)),
        "boff": int(match.group(7)),
        "txreq": int(match.group(8)),
        "txok": int(match.group(9)),
        "txabort": int(match.group(10)),
        "txbusy": int(match.group(11)),
        "errcb": int(match.group(12)),
        "errcode": match.group(13),
        "rx": int(match.group(14)),
        "last_rx_id": match.group(15),
        "last_rx_dlc": int(match.group(16)),
    }


def compute_uart_delta(prev: dict[str, Any] | None, curr: dict[str, Any]) -> dict[str, Any] | None:
    """Compute counter deltas when prev and curr belong to the same monotonic boot epoch."""
    if prev is None:
        return None
    interval_ms = int(curr["t_ms"]) - int(prev["t_ms"])
    monotonic = interval_ms > 0 and all(
        int(curr[key]) >= int(prev[key]) for key in _MONOTONIC_COUNTER_KEYS
    )
    if not monotonic:
        return {
            "interval_ms": None,
            "epoch_continuous": False,
            "txreq_delta": None,
            "txok_delta": None,
            "txabort_delta": None,
            "txbusy_delta": None,
            "errcb_delta": None,
            "rx_delta": None,
        }
    return {
        "interval_ms": interval_ms,
        "epoch_continuous": True,
        "txreq_delta": int(curr["txreq"]) - int(prev["txreq"]),
        "txok_delta": int(curr["txok"]) - int(prev["txok"]),
        "txabort_delta": int(curr["txabort"]) - int(prev["txabort"]),
        "txbusy_delta": int(curr["txbusy"]) - int(prev["txbusy"]),
        "errcb_delta": int(curr["errcb"]) - int(prev["errcb"]),
        "rx_delta": int(curr["rx"]) - int(prev["rx"]),
    }


class UartCollectorBuffer:
    """Thread-safe UART stream buffer discarding startup bytes and tracking 2-sample deltas."""

    def __init__(self, *, discard_initial_partial: bool = True) -> None:
        self._lock = threading.Lock()
        self._discard_initial_partial = discard_initial_partial
        self._awaiting_sync = discard_initial_partial
        self._rx_buf = bytearray()
        self._prev: dict[str, Any] | None = None
        self._latest: dict[str, Any] | None = None
        self._latest_rx_utc: datetime | None = None
        self._delta: dict[str, Any] | None = None
        self._boot_epoch: int = 1
        self._parsed_lines: int = 0
        self._rejected_lines: int = 0

    def reset_stream(self) -> None:
        with self._lock:
            self._rx_buf.clear()
            self._awaiting_sync = self._discard_initial_partial

    def feed_bytes(self, chunk: bytes, *, now: datetime | None = None) -> int:
        """Ingest raw serial bytes and parse complete newline-delimited frames."""
        if not chunk:
            return 0
        ref_now = now if now is not None else datetime.now(UTC)
        accepted = 0
        with self._lock:
            self._rx_buf.extend(chunk)
            if len(self._rx_buf) > 16384 and b"\n" not in self._rx_buf:
                # Guard memory and resync cleanly if a noisy port never sends LF.
                self._rx_buf.clear()
                self._awaiting_sync = True
                return 0
            while b"\n" in self._rx_buf:
                raw_line, rest = self._rx_buf.split(b"\n", 1)
                self._rx_buf = bytearray(rest)
                if self._awaiting_sync:
                    # Drop the initial partial line / buffered ST-LINK VCP noise after open.
                    self._awaiting_sync = False
                    continue
                stripped = bytes(raw_line).rstrip(b"\r")
                if not stripped or any(byte < 32 or byte > 126 for byte in stripped):
                    self._rejected_lines += 1
                    continue
                parsed = parse_hw_test_uart_line(stripped.decode("ascii"))
                if parsed is None:
                    self._rejected_lines += 1
                    continue
                prev = self._latest
                delta = compute_uart_delta(prev, parsed)
                if delta is not None and not delta["epoch_continuous"]:
                    self._boot_epoch += 1
                self._prev = prev
                self._latest = parsed
                self._latest_rx_utc = ref_now
                self._delta = delta
                self._parsed_lines += 1
                accepted += 1
        return accepted

    def snapshot(
        self,
        *,
        target: str,
        device_by_id: str,
        port_available: bool,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ref_now = now if now is not None else datetime.now(UTC)
        with self._lock:
            latest = dict(self._latest) if self._latest is not None else None
            delta = dict(self._delta) if self._delta is not None else None
            latest_utc = self._latest_rx_utc
            boot_epoch = self._boot_epoch
            parsed_lines = self._parsed_lines
            rejected_lines = self._rejected_lines

        if latest is None or latest_utc is None:
            status = "timeout" if port_available else "unavailable"
            sample_age_ms = None
        else:
            sample_age_ms = round(max(0.0, (ref_now - latest_utc).total_seconds() * 1000.0), 2)
            status = "ok" if port_available else "unavailable"

        return {
            "collected_at": ref_now.isoformat(),
            "target": target,
            "device_by_id": device_by_id,
            "status": status,
            "port_available": port_available,
            "sample_age_ms": sample_age_ms,
            "boot_epoch": boot_epoch,
            "parsed_lines": parsed_lines,
            "rejected_lines": rejected_lines,
            "latest": latest,
            "delta": delta,
        }


def parse_ip_link_can_json(raw_json: str, interface: str = "can0") -> dict[str, Any]:
    """Extract normalized adapter telemetry from `ip -j -details -statistics link show`."""
    payload = json.loads(raw_json)
    if not isinstance(payload, list) or not payload:
        raise ValueError(f"Interface {interface} not found in ip link JSON")
    entry = next(
        (item for item in payload if isinstance(item, dict) and item.get("ifname") == interface),
        payload[0],
    )
    if not isinstance(entry, dict):
        raise ValueError("Invalid ip link entry")
    flags = entry.get("flags") or []
    linkinfo = entry.get("linkinfo") or {}
    info_kind = str(linkinfo.get("info_kind") or "")
    info_data = linkinfo.get("info_data") or {}
    info_xstats = linkinfo.get("info_xstats") or {}
    bittiming = info_data.get("bittiming") or {}
    stats64 = entry.get("stats64") or {}
    rx_stats = stats64.get("rx") or {}
    tx_stats = stats64.get("tx") or {}

    raw_can_state = info_data.get("state")
    if not raw_can_state and info_kind == "vcan":
        can_state = "ERROR-ACTIVE" if "UP" in flags else "STOPPED"
    else:
        can_state = str(raw_can_state or "UNKNOWN")
    raw_operstate = str(entry.get("operstate") or "UNKNOWN")
    is_up = raw_operstate == "UP" or ("UP" in flags and can_state != "STOPPED")
    operstate = "UP" if is_up else raw_operstate

    return {
        "operstate": operstate,
        "can_state": can_state,
        "bitrate_bps": int(bittiming["bitrate"]) if "bitrate" in bittiming else None,
        "rx_packets": int(rx_stats.get("packets", 0)),
        "tx_packets": int(tx_stats.get("packets", 0)),
        "rx_errors": int(rx_stats.get("errors", 0)),
        "tx_errors": int(tx_stats.get("errors", 0)),
        "bus_errors": int(info_xstats.get("bus_error", 0)),
        "rx_dropped": int(rx_stats.get("dropped", 0)),
        "rx_missed": int(rx_stats.get("missed_errors", rx_stats.get("over_errors", 0))),
    }


def read_ip_link_can_state(interface: str = "can0") -> dict[str, Any]:
    """Query local Linux SocketCAN interface status via iproute2."""
    proc = subprocess.run(
        ["ip", "-j", "-details", "-statistics", "link", "show", interface],
        capture_output=True,
        text=True,
        timeout=2.0,
        check=True,
    )
    return parse_ip_link_can_json(proc.stdout, interface=interface)


def read_gpio_probe_slots(
    slots: tuple[str, ...],
    window_ms: int = 1000,
    *,
    chip_path: str = "/dev/gpiochip0",
) -> dict[str, Any]:
    """Sample selected bench GPIO slots strictly as bias-disabled Hi-Z inputs via libgpiod."""
    for slot in slots:
        if slot not in GPIO_PROBE_SLOTS:
            raise ValueError(f"Unknown GPIO probe slot: {slot}")
    clamped_window = max(100, min(window_ms, 2000))
    if not slots:
        return {"status": "ok", "backend": "gpiod", "window_ms": clamped_window, "slots": {}}

    try:
        import gpiod
    except ImportError:
        return {
            "status": "unavailable",
            "backend": "gpiod",
            "window_ms": clamped_window,
            "slots": {},
            "error": "gpiod_unavailable",
        }

    try:
        settings = gpiod.LineSettings(
            direction=gpiod.line.Direction.INPUT,
            bias=gpiod.line.Bias.DISABLED,
            edge_detection=gpiod.line.Edge.BOTH,
        )
        pin_by_slot = {slot: int(GPIO_PROBE_SLOTS[slot]["bcm_pin"]) for slot in slots}
        config = {pin: settings for pin in pin_by_slot.values()}
        edge_counts = {pin: 0 for pin in pin_by_slot.values()}

        with gpiod.request_lines(chip_path, consumer="rpi5-hw-collector", config=config) as request:
            deadline = time.monotonic() + (clamped_window / 1000.0)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if request.wait_edge_events(timeout=timedelta(seconds=remaining)):
                    for event in request.read_edge_events():
                        offset = getattr(event, "line_offset", None)
                        if offset in edge_counts:
                            edge_counts[offset] += 1

            slot_results: dict[str, dict[str, Any]] = {}
            for slot in slots:
                meta = GPIO_PROBE_SLOTS[slot]
                pin = pin_by_slot[slot]
                val = request.get_value(pin)
                level = 1 if val == gpiod.line.Value.ACTIVE else 0
                edges = edge_counts[pin]
                freq_hz = round(edges / (2.0 * (clamped_window / 1000.0)), 2)
                slot_results[slot] = {
                    "bcm_pin": pin,
                    "physical_pin": meta["physical_pin"],
                    "level": level,
                    "edge_count": edges,
                    "freq_hz": freq_hz,
                    "stuck_low": edges == 0 and level == 0,
                    "stuck_high": edges == 0 and level == 1,
                }
        return {
            "status": "ok",
            "backend": "gpiod",
            "window_ms": clamped_window,
            "slots": slot_results,
        }
    except (AttributeError, OSError):
        return {
            "status": "unavailable",
            "backend": "gpiod",
            "window_ms": clamped_window,
            "slots": {},
            "error": "gpiod_unavailable",
        }


def read_gpio_probe_slots_cd74hc4067(
    slots: tuple[str, ...],
    window_ms: int = 1000,
    *,
    chip_path: str = "/dev/gpiochip0",
    pins: dict[str, int] | None = None,
    settle_ms: float = 3.0,
    gpiod_module: Any | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Sample selected channels through a CD74HC4067 16:1 MUX using break-before-make."""
    for slot in slots:
        if slot not in CD74HC4067_PROBE_SLOTS:
            raise ValueError(f"Unknown GPIO probe slot: {slot}")
    clamped_window = max(100, min(window_ms, 2000))
    if not slots:
        return {
            "status": "ok",
            "backend": "gpiod_cd74hc4067",
            "window_ms": clamped_window,
            "slots": {},
        }

    pin_map = dict(CD74HC4067_DEFAULT_PINS)
    if pins is not None:
        pin_map.update(pins)
    addr_pins = (pin_map["s0"], pin_map["s1"], pin_map["s2"], pin_map["s3"])
    en_pin = pin_map["en"]
    sig_pin = pin_map["sig"]
    per_slot_ms = max(50, clamped_window // len(slots))

    with _CD74HC4067_LOCK:
        if gpiod_module is None:
            try:
                import gpiod as runtime_gpiod
            except ImportError:
                return {
                    "status": "unavailable",
                    "backend": "gpiod_cd74hc4067",
                    "window_ms": clamped_window,
                    "slots": {},
                    "error": "gpiod_unavailable",
                }
        else:
            runtime_gpiod = gpiod_module

        try:
            active_val = runtime_gpiod.line.Value.ACTIVE
            inactive_val = runtime_gpiod.line.Value.INACTIVE
            en_settings = runtime_gpiod.LineSettings(
                direction=runtime_gpiod.line.Direction.OUTPUT,
                output_value=active_val,  # EN is active-LOW; start disconnected (Hi-Z).
            )
            addr_settings = runtime_gpiod.LineSettings(
                direction=runtime_gpiod.line.Direction.OUTPUT,
                output_value=inactive_val,
            )
            sig_settings = runtime_gpiod.LineSettings(
                direction=runtime_gpiod.line.Direction.INPUT,
                bias=runtime_gpiod.line.Bias.DISABLED,
                edge_detection=runtime_gpiod.line.Edge.BOTH,
            )
            config: dict[int, Any] = {
                en_pin: en_settings,
                sig_pin: sig_settings,
            }
            for apin in addr_pins:
                config[apin] = addr_settings

            slot_results: dict[str, dict[str, Any]] = {}
            with runtime_gpiod.request_lines(
                chip_path, consumer="rpi5-hw-collector", config=config
            ) as request:
                try:
                    for slot in slots:
                        meta = CD74HC4067_PROBE_SLOTS[slot]
                        channel = int(meta["mux_channel"])

                        # Break before make: isolate MUX, switch S0..S3, then enable target channel.
                        request.set_value(en_pin, active_val)
                        for bit, apin in enumerate(addr_pins):
                            request.set_value(
                                apin, active_val if ((channel >> bit) & 1) else inactive_val
                            )
                        request.set_value(en_pin, inactive_val)

                        if settle_ms > 0:
                            sleep_fn(settle_ms / 1000.0)

                        # Drain switching transients once before counting real signal edges.
                        if request.wait_edge_events(timeout=timedelta(0)):
                            request.read_edge_events()

                        edges = 0
                        deadline = monotonic_fn() + (per_slot_ms / 1000.0)
                        while True:
                            remaining = deadline - monotonic_fn()
                            if remaining <= 0:
                                break
                            if request.wait_edge_events(timeout=timedelta(seconds=remaining)):
                                for event in request.read_edge_events():
                                    offset = getattr(event, "line_offset", sig_pin)
                                    if offset == sig_pin:
                                        edges += 1

                        val = request.get_value(sig_pin)
                        level = 1 if val == active_val else 0
                        request.set_value(en_pin, active_val)

                        freq_hz = round(edges / (2.0 * (per_slot_ms / 1000.0)), 2)
                        slot_results[slot] = {
                            "mux_channel": channel,
                            "bcm_pin": sig_pin,
                            "physical_pin": meta["physical_pin"],
                            "level": level,
                            "edge_count": edges,
                            "freq_hz": freq_hz,
                            "stuck_low": edges == 0 and level == 0,
                            "stuck_high": edges == 0 and level == 1,
                        }
                finally:
                    # Always leave all 16 channels disconnected (EN=HIGH) on exit or error.
                    try:
                        request.set_value(en_pin, active_val)
                    except OSError:
                        pass

            return {
                "status": "ok",
                "backend": "gpiod_cd74hc4067",
                "window_ms": clamped_window,
                "per_slot_window_ms": per_slot_ms,
                "slots": slot_results,
            }
        except (AttributeError, OSError):
            return {
                "status": "unavailable",
                "backend": "gpiod_cd74hc4067",
                "window_ms": clamped_window,
                "slots": {},
                "error": "gpiod_unavailable",
            }


def create_collector_http_server(
    host: str,
    port: int,
    *,
    can_buffer: CanCollectorBuffer,
    uart_buffer: UartCollectorBuffer,
    can_interface: str = "can0",
    uart_target: str = "hw_test_f103",
    uart_device_path: str = DEFAULT_UART_DEVICE_BY_ID,
    adapter_reader: Callable[[str], dict[str, Any]] | None = None,
    port_probe: Callable[[], bool] | None = None,
    gpio_reader: Callable[[tuple[str, ...], int], dict[str, Any]] | None = None,
    gpio_backend: GpioProbeBackend = "direct",
    active_diag_spec: ActiveDiagSpecification | CollectorActiveDiagConfig | None = None,
    active_diag_exchanger: Callable[..., dict[str, Any]] | None = None,
) -> ThreadingHTTPServer:
    """Create the host HTTP snapshot server (with optional gated active CAN query)."""
    read_adapter = adapter_reader if adapter_reader is not None else read_ip_link_can_state
    check_port = (
        port_probe if port_probe is not None else (lambda: os.path.exists(uart_device_path))
    )
    allowed_gpio_slots = valid_gpio_probe_slots(gpio_backend)
    default_gpio_backend_tag = "gpiod_cd74hc4067" if gpio_backend == "cd74hc4067" else "gpiod"
    if gpio_reader is not None:
        read_gpio = gpio_reader
    elif gpio_backend == "cd74hc4067":
        read_gpio = read_gpio_probe_slots_cd74hc4067
    else:
        read_gpio = read_gpio_probe_slots
    active_diag_enabled = bool(active_diag_spec is not None and active_diag_spec.enabled)
    exchange_diag = (
        active_diag_exchanger
        if active_diag_exchanger is not None
        else exchange_single_frame_socketcan
    )

    class CollectorHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            if parsed.path == "/health":
                try:
                    adapter = read_adapter(can_interface)
                    can_present = True
                except Exception:
                    adapter = None
                    can_present = False
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "read_only": not active_diag_enabled,
                        "active_diag_enabled": active_diag_enabled,
                        "can_interface": can_interface,
                        "can_present": can_present,
                        "can_state": adapter.get("can_state") if adapter else None,
                        "can_id_scheme": getattr(can_buffer, "can_id_scheme", "auto"),
                        "uart_target": uart_target,
                        "uart_device_by_id": uart_device_path,
                        "uart_port_present": check_port(),
                        "gpio_backend": gpio_backend,
                    },
                )
                return

            if parsed.path == "/snapshot/can":
                req_if = query.get("interface", [can_interface])[0]
                if req_if != can_interface:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "unknown_can_interface", "interface": req_if},
                    )
                    return
                try:
                    raw_win = int(query.get("window_ms", ["5000"])[0])
                    window_ms = max(100, min(raw_win, 60000))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_window_ms"})
                    return
                try:
                    adapter = read_adapter(can_interface)
                except Exception as exc:
                    adapter = {
                        "operstate": "UNKNOWN",
                        "can_state": "UNAVAILABLE",
                        "bitrate_bps": None,
                        "rx_packets": 0,
                        "tx_packets": 0,
                        "rx_errors": 0,
                        "tx_errors": 0,
                        "bus_errors": 0,
                        "rx_dropped": 0,
                        "rx_missed": 0,
                        "probe_error": type(exc).__name__,
                    }
                self._send_json(
                    HTTPStatus.OK,
                    can_buffer.snapshot(
                        interface=can_interface, adapter=adapter, window_ms=window_ms
                    ),
                )
                return

            if parsed.path == "/snapshot/uart":
                req_target = query.get("target", [uart_target])[0]
                if req_target != uart_target:
                    self._send_json(
                        HTTPStatus.NOT_FOUND, {"error": "unknown_uart_target", "target": req_target}
                    )
                    return
                self._send_json(
                    HTTPStatus.OK,
                    uart_buffer.snapshot(
                        target=uart_target,
                        device_by_id=uart_device_path,
                        port_available=check_port(),
                    ),
                )
                return

            if parsed.path == "/snapshot/gpio":
                try:
                    raw_win = int(query.get("window_ms", ["1000"])[0])
                    window_ms = max(100, min(raw_win, 2000))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_window_ms"})
                    return
                raw_slots = ",".join(query.get("slots", []))
                parsed_slots: list[str] = []
                for item in raw_slots.split(","):
                    slot = item.strip()
                    if not slot:
                        continue
                    if slot not in allowed_gpio_slots:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "unknown_gpio_slot", "slot": slot},
                        )
                        return
                    if slot not in parsed_slots:
                        parsed_slots.append(slot)
                slots_tuple = tuple(parsed_slots)
                if not slots_tuple:
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "status": "ok",
                            "backend": default_gpio_backend_tag,
                            "window_ms": window_ms,
                            "slots": {},
                        },
                    )
                    return
                try:
                    gpio_payload = read_gpio(slots_tuple, window_ms)
                except Exception as exc:
                    gpio_payload = {
                        "status": "unavailable",
                        "backend": default_gpio_backend_tag,
                        "window_ms": window_ms,
                        "slots": {},
                        "error": type(exc).__name__,
                    }
                self._send_json(HTTPStatus.OK, gpio_payload)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            if not active_diag_enabled or parsed.path != "/diag/query":
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read_only_collector"})
                return
            assert active_diag_spec is not None
            if active_diag_spec.protocol != "single_frame_v1":
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": "unsupported_active_diag_protocol"}
                )
                return

            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_content_length"})
                return
            if content_len <= 0 or content_len > 4096:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_content_length"})
                return
            try:
                payload = json.loads(self.rfile.read(content_len).decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
                return
            if not isinstance(payload, dict) or set(payload.keys()) != {"target", "diag_item"}:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_diag_query_payload"})
                return

            target = payload.get("target")
            diag_item = payload.get("diag_item")
            if target not in {"board_a", "board_b"}:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "unknown_diag_target"})
                return
            if (
                not isinstance(diag_item, int)
                or isinstance(diag_item, bool)
                or diag_item not in ACTIVE_DIAG_ITEMS
            ):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "unknown_diag_item"})
                return

            if target == "board_a":
                tx_id = int(active_diag_spec.board_a_tx_can_id, 16)
                rx_id = int(active_diag_spec.board_a_rx_can_id, 16)
            else:
                tx_id = int(active_diag_spec.board_b_tx_can_id, 16)
                rx_id = int(active_diag_spec.board_b_rx_can_id, 16)

            pad = int(active_diag_spec.padding_byte)
            tx_frame = bytes([diag_item] + [pad] * 7)
            result = exchange_diag(
                can_interface,
                tx_can_id=tx_id,
                rx_can_id=rx_id,
                tx_frame=tx_frame,
                timeout_ms=float(active_diag_spec.timeout_ms),
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": result.get("status", "unavailable"),
                    "target": target,
                    "diag_item": diag_item,
                    "tx_can_id": f"0x{tx_id:03X}",
                    "rx_can_id": f"0x{rx_id:03X}",
                    "response_hex": result.get("response_hex"),
                    "error": result.get("error"),
                },
            )

        def do_PUT(self) -> None:
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read_only_collector"})

        def do_DELETE(self) -> None:
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read_only_collector"})

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), CollectorHandler)
