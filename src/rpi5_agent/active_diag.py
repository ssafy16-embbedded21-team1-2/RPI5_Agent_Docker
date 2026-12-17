"""Phase 2-B active CAN diagnostic codecs, ISO-TP framing, read-only policy, and skeleton.

This module intentionally performs zero live SocketCAN TX/write I/O. While team
wire definitions are TBD, ``ACTIVE_DIAG_SPECIFICATION.enabled`` defaults to ``False``
and ``DisabledActiveDiagTransport`` fails closed without touching any hardware.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from enum import IntEnum
from typing import Any, Literal, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field

from rpi5_agent.models import Finding, ToolError, ToolResult
from rpi5_agent.specification import ACTIVE_DIAG_SPECIFICATION, ActiveDiagSpecification

ActiveDiagTarget = Literal["board_a", "board_b"]
_VALID_PADDING_BYTES: frozenset[int] = frozenset({0x00, 0xCC})


class ActiveDiagPolicyError(ValueError):
    """Raised when a read-only UDS or fault-injection safety invariant is violated."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        service_id: int | None = None,
        did: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.service_id = service_id
        self.did = did


class SingleFrameDiagItem(IntEnum):
    """8-byte DIAG_REQ items proposed in PJT-16 / Section 5-1."""

    IDENTITY_BOOT = 0x01
    CAN_HEALTH = 0x02
    FAN_HW_SELFCHECK = 0x03


class SingleFrameResult(IntEnum):
    """Result codes carried in byte 1 of A_DIAG_RESP / B_DIAG_RESP."""

    OK = 0x00
    FAULT = 0x01
    UNSUPPORTED = 0x02


class UdsServiceId(IntEnum):
    """Read-only UDS Service IDs reserved for Phase 2-B diagnostics."""

    READ_DTC_INFORMATION = 0x19
    READ_DATA_BY_IDENTIFIER = 0x22
    TESTER_PRESENT = 0x3E
    NEGATIVE_RESPONSE = 0x7F


READ_ONLY_UDS_SERVICES: frozenset[int] = frozenset(
    {
        int(UdsServiceId.READ_DTC_INFORMATION),
        int(UdsServiceId.READ_DATA_BY_IDENTIFIER),
        int(UdsServiceId.TESTER_PRESENT),
    }
)
FORBIDDEN_UDS_SERVICES: frozenset[int] = frozenset({0x10, 0x11, 0x14, 0x27, 0x2E, 0x31})


class UdsNrc(IntEnum):
    """Standard UDS Negative Response Codes handled by the decoder."""

    SERVICE_NOT_SUPPORTED = 0x11
    SUBFUNCTION_NOT_SUPPORTED = 0x12
    INCORRECT_MESSAGE_LENGTH = 0x13
    CONDITIONS_NOT_CORRECT = 0x22
    REQUEST_OUT_OF_RANGE = 0x31
    SECURITY_ACCESS_DENIED = 0x33
    RESPONSE_PENDING = 0x78
    SERVICE_NOT_SUPPORTED_IN_ACTIVE_SESSION = 0x7F


UDS_NRC_NAMES: dict[int, str] = {
    int(UdsNrc.SERVICE_NOT_SUPPORTED): "service_not_supported",
    int(UdsNrc.SUBFUNCTION_NOT_SUPPORTED): "subfunction_not_supported",
    int(UdsNrc.INCORRECT_MESSAGE_LENGTH): "incorrect_message_length",
    int(UdsNrc.CONDITIONS_NOT_CORRECT): "conditions_not_correct",
    int(UdsNrc.REQUEST_OUT_OF_RANGE): "request_out_of_range",
    int(UdsNrc.SECURITY_ACCESS_DENIED): "security_access_denied",
    int(UdsNrc.RESPONSE_PENDING): "response_pending",
    int(UdsNrc.SERVICE_NOT_SUPPORTED_IN_ACTIVE_SESSION): "service_not_supported_in_active_session",
}

_NRC_UNSUPPORTED: frozenset[int] = frozenset(
    {
        int(UdsNrc.SERVICE_NOT_SUPPORTED),
        int(UdsNrc.SUBFUNCTION_NOT_SUPPORTED),
        int(UdsNrc.REQUEST_OUT_OF_RANGE),
        int(UdsNrc.SERVICE_NOT_SUPPORTED_IN_ACTIVE_SESSION),
    }
)


def _validate_padding_byte(padding_byte: int) -> None:
    if padding_byte not in _VALID_PADDING_BYTES:
        raise ValueError("padding_byte must be 0x00 or 0xCC")


def ensure_read_only_uds_request(
    service_id: int,
    *,
    spec: ActiveDiagSpecification = ACTIVE_DIAG_SPECIFICATION,
    did: int | None = None,
) -> None:
    """Reject non-read-only UDS services and unlisted DIDs before any TX encoding."""
    if service_id not in READ_ONLY_UDS_SERVICES:
        raise ActiveDiagPolicyError(
            f"UDS service 0x{service_id:02X} is not permitted in read-only active diagnostics",
            code="uds_service_not_allowed",
            service_id=service_id,
        )
    if service_id == int(UdsServiceId.READ_DATA_BY_IDENTIFIER):
        if did is None or did not in spec.allowed_dids:
            raise ActiveDiagPolicyError(
                "Requested DID is not in ActiveDiagSpecification.allowed_dids",
                code="uds_did_not_allowed",
                service_id=service_id,
                did=did,
            )


def ensure_no_fault_injection(*, allow_fault_injection: bool = False) -> None:
    """Enforce permanent block on autonomous F-10 fault injection."""
    if allow_fault_injection:
        raise ActiveDiagPolicyError(
            "Autonomous F-10 fault injection is permanently forbidden",
            code="fault_injection_forbidden",
        )


class DecodedActiveDiag(BaseModel):
    """Normalized decode outcome returned by single_frame_v1 and uds_isotp codecs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok", "unavailable", "error", "unsupported", "timeout", "invalid"]
    validity: Literal["valid", "invalid", "unknown"]
    data: dict[str, Any] = Field(default_factory=dict)
    error: ToolError | None = None


def encode_single_frame_request(
    diag_item: SingleFrameDiagItem,
    *,
    padding_byte: Literal[0, 0xCC] = 0x00,
) -> bytes:
    """Encode Candidate 1 8-byte DIAG_REQ: Byte 0=diag_item, Bytes 1..7=padding."""
    _validate_padding_byte(padding_byte)
    return bytes([int(diag_item)] + [padding_byte] * 7)


def _decode_sf_identity_boot(
    payload: bytes, *, endianness: Literal["little", "big"]
) -> dict[str, Any]:
    return {
        "boot_counter": int.from_bytes(payload[2:4], endianness),
        "reset_reason_flags": payload[4],
        "fw_build_tag": int.from_bytes(payload[5:7], endianness),
        "capabilities": payload[7],
    }


def _decode_sf_can_health(
    payload: bytes, *, endianness: Literal["little", "big"]
) -> dict[str, Any]:
    last_cmd_age_10ms = int.from_bytes(payload[6:8], endianness)
    return {
        "tec": payload[2],
        "rec": payload[3],
        "lec_last": payload[4],
        "tx_err_cnt_sat": payload[5],
        "last_cmd_age_10ms": last_cmd_age_10ms,
        "last_cmd_age_ms": last_cmd_age_10ms * 10,
    }


def _decode_sf_fan_selfcheck(
    payload: bytes, *, endianness: Literal["little", "big"]
) -> dict[str, Any] | None:
    if payload[6] not in {0, 1} or payload[7] not in {0, 1}:
        return None
    return {
        "target_rpm_or_duty": int.from_bytes(payload[2:4], endianness),
        "measured_rpm": int.from_bytes(payload[4:6], endianness),
        "hall_pulse_ok": bool(payload[6]),
        "driver_enable": bool(payload[7]),
    }


_SF_ITEM_DECODERS = {
    SingleFrameDiagItem.IDENTITY_BOOT: _decode_sf_identity_boot,
    SingleFrameDiagItem.CAN_HEALTH: _decode_sf_can_health,
    SingleFrameDiagItem.FAN_HW_SELFCHECK: _decode_sf_fan_selfcheck,
}


def decode_single_frame_response(
    payload: bytes,
    *,
    expected_item: SingleFrameDiagItem | None = None,
    endianness: Literal["little", "big"] = "little",
) -> DecodedActiveDiag:
    """Decode Candidate 1 8-byte A_DIAG_RESP / B_DIAG_RESP response payload."""
    if len(payload) != 8:
        return DecodedActiveDiag(
            status="invalid",
            validity="invalid",
            error=ToolError(code="invalid_frame_length"),
        )
    try:
        item = SingleFrameDiagItem(payload[0])
    except ValueError:
        return DecodedActiveDiag(
            status="invalid",
            validity="invalid",
            error=ToolError(code="unknown_diag_item"),
        )
    if expected_item is not None and item != expected_item:
        return DecodedActiveDiag(
            status="invalid",
            validity="invalid",
            error=ToolError(code="diag_item_mismatch"),
        )

    result_code = payload[1]
    item_name = item.name.lower()
    if result_code == int(SingleFrameResult.UNSUPPORTED):
        return DecodedActiveDiag(
            status="unsupported",
            validity="valid",
            data={
                "protocol": "single_frame_v1",
                "diag_item": item_name,
                "diag_result": "unsupported",
            },
            error=ToolError(code="diag_item_unsupported"),
        )
    if result_code not in {int(SingleFrameResult.OK), int(SingleFrameResult.FAULT)}:
        return DecodedActiveDiag(
            status="invalid",
            validity="invalid",
            error=ToolError(code="invalid_diag_result_code"),
        )

    decoded = _SF_ITEM_DECODERS[item](payload, endianness=endianness)
    if decoded is None:
        return DecodedActiveDiag(
            status="invalid",
            validity="invalid",
            error=ToolError(code="invalid_selfcheck_flags"),
        )

    result_label = "ok" if result_code == int(SingleFrameResult.OK) else "fault"
    return DecodedActiveDiag(
        status="ok",
        validity="valid",
        data={
            "protocol": "single_frame_v1",
            "diag_item": item_name,
            "diag_result": result_label,
            **decoded,
        },
    )


def encode_isotp_frames(
    payload: bytes,
    *,
    padding_byte: Literal[0, 0xCC] = 0x00,
    max_payload_bytes: int = 128,
) -> list[bytes]:
    """Segment an upper-layer UDS PDU into 8-byte ISO 15765-2 CAN frames (SF or FF+CF)."""
    _validate_padding_byte(padding_byte)
    total_len = len(payload)
    if total_len == 0 or total_len > max_payload_bytes or total_len > 0xFFF:
        raise ValueError(f"ISO-TP payload length must be 1..{min(max_payload_bytes, 0xFFF)}")

    if total_len <= 7:
        frame = bytes([total_len]) + payload + bytes([padding_byte] * (7 - total_len))
        return [frame]

    frames: list[bytes] = [
        bytes([0x10 | ((total_len >> 8) & 0x0F), total_len & 0xFF]) + payload[:6]
    ]
    offset = 6
    seq = 1
    while offset < total_len:
        chunk = payload[offset : offset + 7]
        pad_len = 7 - len(chunk)
        frames.append(bytes([0x20 | seq]) + chunk + bytes([padding_byte] * pad_len))
        offset += 7
        seq = (seq + 1) & 0x0F
    return frames


def encode_isotp_flow_control(
    *,
    flow_status: int = 0x00,
    block_size: int = 0,
    st_min_ms: int = 10,
    padding_byte: Literal[0, 0xCC] = 0x00,
) -> bytes:
    """Encode an 8-byte ISO 15765-2 Flow Control (FC) frame."""
    _validate_padding_byte(padding_byte)
    if not 0 <= flow_status <= 2:
        raise ValueError("flow_status must be 0 (CTS), 1 (WAIT), or 2 (OVFLW)")
    if not 0 <= block_size <= 255 or not 0 <= st_min_ms <= 255:
        raise ValueError("block_size and st_min_ms must fit in uint8")
    return bytes([0x30 | flow_status, block_size, st_min_ms] + [padding_byte] * 5)


class IsotpReassembler:
    """Stateful ISO 15765-2 Classic CAN frame reassembler with strict sequence validation."""

    def __init__(self, *, max_payload_bytes: int = 128) -> None:
        self.max_payload_bytes = max_payload_bytes
        self.reset()

    def reset(self) -> None:
        self._buffer = bytearray()
        self._expected_len = 0
        self._next_sn = 1
        self._in_progress = False

    @property
    def needs_flow_control(self) -> bool:
        """True while awaiting Consecutive Frames after receiving a First Frame."""
        return self._in_progress

    def feed(self, frame: bytes) -> bytes | None:
        """Consume one 8-byte CAN frame and return complete payload once assembled."""
        if len(frame) != 8:
            raise ValueError("ISO-TP CAN frame must be exactly 8 bytes")
        pci_type = (frame[0] >> 4) & 0x0F

        if pci_type == 0x0:
            if self._in_progress:
                raise ValueError("Unexpected Single Frame during active multi-frame transfer")
            sf_len = frame[0] & 0x0F
            if sf_len == 0 or sf_len > 7:
                raise ValueError("Invalid ISO-TP Single Frame length")
            return bytes(frame[1 : 1 + sf_len])

        if pci_type == 0x1:
            if self._in_progress:
                raise ValueError("Unexpected First Frame during active multi-frame transfer")
            total_len = ((frame[0] & 0x0F) << 8) | frame[1]
            if total_len <= 7 or total_len > self.max_payload_bytes:
                raise ValueError("Invalid ISO-TP First Frame total length")
            self._buffer = bytearray(frame[2:8])
            self._expected_len = total_len
            self._next_sn = 1
            self._in_progress = True
            return None

        if pci_type == 0x2:
            if not self._in_progress:
                raise ValueError("Unexpected Consecutive Frame without active First Frame")
            sn = frame[0] & 0x0F
            if sn != self._next_sn:
                raise ValueError(
                    f"ISO-TP sequence number mismatch: expected {self._next_sn}, got {sn}"
                )
            remaining = self._expected_len - len(self._buffer)
            take = min(7, remaining)
            self._buffer.extend(frame[1 : 1 + take])
            self._next_sn = (self._next_sn + 1) & 0x0F
            if len(self._buffer) == self._expected_len:
                completed = bytes(self._buffer)
                self.reset()
                return completed
            return None

        raise ValueError(f"Unsupported ISO-TP PCI type: 0x{pci_type:X}")


def encode_uds_read_did_request(did: int) -> bytes:
    """Encode UDS ReadDataByIdentifier (0x22) PDU."""
    if not 0 <= did <= 0xFFFF:
        raise ValueError("DID must fit in uint16")
    return bytes([int(UdsServiceId.READ_DATA_BY_IDENTIFIER), (did >> 8) & 0xFF, did & 0xFF])


def encode_uds_read_dtc_request(subfunction: int = 0x02, status_mask: int = 0xFF) -> bytes:
    """Encode UDS ReadDTCInformation (0x19) PDU."""
    if not 0 <= subfunction <= 0xFF or not 0 <= status_mask <= 0xFF:
        raise ValueError("subfunction and status_mask must fit in uint8")
    return bytes([int(UdsServiceId.READ_DTC_INFORMATION), subfunction, status_mask])


def encode_uds_tester_present_request(*, suppress_pos_resp: bool = False) -> bytes:
    """Encode UDS TesterPresent (0x3E) PDU."""
    return bytes([int(UdsServiceId.TESTER_PRESENT), 0x80 if suppress_pos_resp else 0x00])


def _decode_uds_negative_response(expected_sid: int, pdu: bytes) -> DecodedActiveDiag:
    if len(pdu) < 3 or pdu[1] != expected_sid:
        return DecodedActiveDiag(
            status="invalid",
            validity="invalid",
            error=ToolError(code="invalid_uds_negative_response", service_id=expected_sid),
        )
    nrc = pdu[2]
    data = {
        "protocol": "uds_isotp",
        "service_id": expected_sid,
        "nrc": nrc,
        "nrc_name": UDS_NRC_NAMES.get(nrc, "unknown_nrc"),
    }
    if nrc in _NRC_UNSUPPORTED:
        return DecodedActiveDiag(
            status="unsupported",
            validity="valid",
            data=data,
            error=ToolError(code="uds_negative_response", service_id=expected_sid, nrc=nrc),
        )
    if nrc == int(UdsNrc.SECURITY_ACCESS_DENIED):
        return DecodedActiveDiag(
            status="unavailable",
            validity="valid",
            data=data,
            error=ToolError(
                code="uds_security_denied",
                reason="denied",
                service_id=expected_sid,
                nrc=nrc,
            ),
        )
    if nrc == int(UdsNrc.RESPONSE_PENDING):
        return DecodedActiveDiag(
            status="timeout",
            validity="valid",
            data=data,
            error=ToolError(
                code="uds_response_pending_timeout",
                service_id=expected_sid,
                nrc=nrc,
            ),
        )
    return DecodedActiveDiag(
        status="error",
        validity="valid",
        data=data,
        error=ToolError(code="uds_negative_response", service_id=expected_sid, nrc=nrc),
    )


def decode_uds_response(
    pdu: bytes,
    *,
    expected_sid: int,
    expected_did: int | None = None,
    endianness: Literal["little", "big"] = "little",
) -> DecodedActiveDiag:
    """Decode a reassembled UDS PDU (positive 0x62/0x59/0x7E or negative 0x7F)."""
    if not pdu:
        return DecodedActiveDiag(
            status="invalid",
            validity="invalid",
            error=ToolError(code="empty_uds_pdu", service_id=expected_sid),
        )
    if pdu[0] == int(UdsServiceId.NEGATIVE_RESPONSE):
        return _decode_uds_negative_response(expected_sid, pdu)
    if pdu[0] != expected_sid + 0x40:
        return DecodedActiveDiag(
            status="invalid",
            validity="invalid",
            error=ToolError(code="uds_unexpected_sid", service_id=expected_sid),
        )

    if expected_sid == int(UdsServiceId.READ_DATA_BY_IDENTIFIER):
        if len(pdu) < 4:
            return DecodedActiveDiag(
                status="invalid",
                validity="invalid",
                error=ToolError(code="invalid_uds_positive_response", service_id=expected_sid),
            )
        echo_did = (pdu[1] << 8) | pdu[2]
        if expected_did is not None and echo_did != expected_did:
            return DecodedActiveDiag(
                status="invalid",
                validity="invalid",
                error=ToolError(code="uds_did_mismatch", service_id=expected_sid),
            )
        did_data = pdu[3:]
        data: dict[str, Any] = {
            "protocol": "uds_isotp",
            "did": f"0x{echo_did:04X}",
            "payload_length": len(did_data),
        }
        if len(did_data) <= 32:
            data["payload_hex"] = did_data.hex().upper()
        if len(did_data) in {1, 2, 4}:
            scalar = int.from_bytes(did_data, endianness)
            data["scalar_uint"] = scalar
            if echo_did == 0xF189 and len(did_data) == 2:
                data["fw_build_tag"] = scalar
        return DecodedActiveDiag(status="ok", validity="valid", data=data)

    if expected_sid == int(UdsServiceId.READ_DTC_INFORMATION):
        if len(pdu) < 3:
            return DecodedActiveDiag(
                status="invalid",
                validity="invalid",
                error=ToolError(code="invalid_uds_positive_response", service_id=expected_sid),
            )
        dtc_bytes = pdu[3:]
        if len(dtc_bytes) % 4 != 0:
            return DecodedActiveDiag(
                status="invalid",
                validity="invalid",
                error=ToolError(code="invalid_uds_dtc_payload", service_id=expected_sid),
            )
        dtc_count = len(dtc_bytes) // 4
        data = {
            "protocol": "uds_isotp",
            "subfunction": pdu[1],
            "status_availability_mask": pdu[2],
            "dtc_count": dtc_count,
        }
        if dtc_count >= 1:
            data["primary_dtc_code"] = f"0x{int.from_bytes(dtc_bytes[0:3], 'big'):06X}"
            data["primary_dtc_status"] = dtc_bytes[3]
        return DecodedActiveDiag(status="ok", validity="valid", data=data)

    if expected_sid == int(UdsServiceId.TESTER_PRESENT):
        return DecodedActiveDiag(
            status="ok",
            validity="valid",
            data={"protocol": "uds_isotp", "service_id": expected_sid},
        )

    return DecodedActiveDiag(
        status="unsupported",
        validity="unknown",
        error=ToolError(code="uds_service_not_implemented", service_id=expected_sid),
    )


class TransportExchange(BaseModel):
    """Frame exchange response produced by an ActiveDiagTransport."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok", "timeout", "unavailable", "error"]
    frames: list[bytes] = Field(default_factory=list)
    error: ToolError | None = None


class ActiveDiagTransport(Protocol):
    """Transport boundary for future host-gated active CAN queries."""

    def exchange_frames(
        self,
        *,
        tx_can_id: str,
        rx_can_id: str,
        frames: list[bytes],
        timeout_ms: float,
    ) -> TransportExchange: ...


class DisabledActiveDiagTransport:
    """Default safe stub that never touches CAN sockets and always fails closed."""

    def exchange_frames(
        self,
        *,
        tx_can_id: str,
        rx_can_id: str,
        frames: list[bytes],
        timeout_ms: float,
    ) -> TransportExchange:
        del tx_can_id, rx_can_id, frames, timeout_ms
        return TransportExchange(
            status="unavailable",
            error=ToolError(code="active_diag_disabled", reason="profile_disabled"),
        )


class LoopbackActiveDiagTransport:
    """Deterministic in-memory loopback transport for unit tests and dry runs."""

    def __init__(
        self,
        *,
        handler: Callable[[str, str, list[bytes], float], TransportExchange] | None = None,
        responses: dict[tuple[str, bytes], TransportExchange] | None = None,
    ) -> None:
        if handler is None and responses is None:
            raise ValueError("Provide either handler or responses")
        self._handler = handler
        self._responses = responses or {}
        self.sent_exchanges: list[tuple[str, str, list[bytes], float]] = []

    def exchange_frames(
        self,
        *,
        tx_can_id: str,
        rx_can_id: str,
        frames: list[bytes],
        timeout_ms: float,
    ) -> TransportExchange:
        self.sent_exchanges.append((tx_can_id, rx_can_id, frames, timeout_ms))
        if self._handler is not None:
            return self._handler(tx_can_id, rx_can_id, frames, timeout_ms)
        if not frames:
            return TransportExchange(
                status="error",
                error=ToolError(code="empty_tx_frames"),
            )
        return self._responses.get(
            (tx_can_id, frames[0]),
            TransportExchange(status="timeout", error=ToolError(code="active_diag_timeout")),
        )


class HttpCollectorActiveDiagTransport:
    """HTTP client transport calling the host collector's gated POST /diag/query endpoint."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:8090",
        spec: ActiveDiagSpecification = ACTIVE_DIAG_SPECIFICATION,
        timeout_seconds: float = 3.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.spec = spec
        self.timeout_seconds = timeout_seconds

    def _resolve_target(self, tx_can_id: str, rx_can_id: str) -> str | None:
        if (tx_can_id, rx_can_id) == (self.spec.board_a_tx_can_id, self.spec.board_a_rx_can_id):
            return "board_a"
        if (tx_can_id, rx_can_id) == (self.spec.board_b_tx_can_id, self.spec.board_b_rx_can_id):
            return "board_b"
        return None

    def exchange_frames(
        self,
        *,
        tx_can_id: str,
        rx_can_id: str,
        frames: list[bytes],
        timeout_ms: float,
    ) -> TransportExchange:
        del timeout_ms  # Host collector enforces spec.timeout_ms directly.
        if len(frames) != 1 or len(frames[0]) != 8:
            return TransportExchange(
                status="error",
                error=ToolError(code="invalid_single_frame_tx"),
            )
        target = self._resolve_target(tx_can_id, rx_can_id)
        if target is None:
            return TransportExchange(
                status="error",
                error=ToolError(code="unknown_diag_target", reason="denied"),
            )
        body = json.dumps({"target": target, "diag_item": int(frames[0][0])}).encode("utf-8")
        req = Request(
            f"{self.base_url}/diag/query",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.timeout_seconds) as response:
                raw = response.read().decode("utf-8")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Collector response must be a JSON object")
        except TimeoutError:
            return TransportExchange(status="timeout", error=ToolError(code="active_diag_timeout"))
        except (HTTPError, URLError, OSError, UnicodeDecodeError, ValueError) as exc:
            if isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError):
                return TransportExchange(
                    status="timeout",
                    error=ToolError(code="active_diag_timeout"),
                )
            return TransportExchange(
                status="unavailable",
                error=ToolError(code="collector_unreachable"),
            )

        status = payload.get("status")
        if status == "ok":
            response_hex = payload.get("response_hex")
            if not isinstance(response_hex, str):
                return TransportExchange(
                    status="error",
                    error=ToolError(code="invalid_diag_response_hex"),
                )
            try:
                rx_bytes = bytes.fromhex(response_hex)
            except ValueError:
                return TransportExchange(
                    status="error",
                    error=ToolError(code="invalid_diag_response_hex"),
                )
            if len(rx_bytes) != 8:
                return TransportExchange(
                    status="error",
                    error=ToolError(code="invalid_diag_response_length"),
                )
            return TransportExchange(status="ok", frames=[rx_bytes])
        if status == "timeout":
            return TransportExchange(status="timeout", error=ToolError(code="active_diag_timeout"))
        return TransportExchange(
            status="unavailable",
            error=ToolError(code="active_diag_transport_error"),
        )


class ActiveDiagClient:
    """Read-only active diagnostic client producing schema-valid ToolResult objects."""

    def __init__(
        self,
        *,
        spec: ActiveDiagSpecification = ACTIVE_DIAG_SPECIFICATION,
        transport: ActiveDiagTransport | None = None,
    ) -> None:
        self.spec = spec
        self.transport: ActiveDiagTransport = transport or DisabledActiveDiagTransport()

    def _resolve_can_pair(self, target: str) -> tuple[str, str] | None:
        if target == "board_a":
            return (self.spec.board_a_tx_can_id, self.spec.board_a_rx_can_id)
        if target == "board_b":
            return (self.spec.board_b_tx_can_id, self.spec.board_b_rx_can_id)
        return None

    def _result(
        self,
        *,
        tool: str,
        target: str,
        status: Literal["ok", "unavailable", "error", "unsupported", "timeout", "invalid"],
        validity: Literal["valid", "invalid", "unknown"] = "unknown",
        freshness: Literal["fresh", "stale", "unknown"] = "unknown",
        data: dict[str, Any] | None = None,
        error: ToolError | None = None,
    ) -> ToolResult:
        return ToolResult(
            tool=tool,
            target=target,
            status=status,
            source="live_can",
            origin_ecu=target,
            transport="socketcan",
            schema_version=self.spec.id,
            validity=validity,
            freshness=freshness,
            data=data or {},
            error=error,
        )

    def _preflight_exchange(
        self,
        *,
        tool: str,
        target: str,
        frames: list[bytes],
    ) -> tuple[TransportExchange | None, ToolResult | None]:
        can_pair = self._resolve_can_pair(target)
        if can_pair is None:
            return None, self._result(
                tool=tool,
                target=target,
                status="unsupported",
                error=ToolError(code="unknown_diag_target", reason="denied"),
            )
        if not self.spec.enabled:
            return None, self._result(
                tool=tool,
                target=target,
                status="unavailable",
                error=ToolError(code="active_diag_disabled", reason="profile_disabled"),
            )
        tx_can_id, rx_can_id = can_pair
        exchange = self.transport.exchange_frames(
            tx_can_id=tx_can_id,
            rx_can_id=rx_can_id,
            frames=frames,
            timeout_ms=self.spec.timeout_ms,
        )
        if exchange.status != "ok" or not exchange.frames:
            return None, self._result(
                tool=tool,
                target=target,
                status=exchange.status,
                error=exchange.error or ToolError(code="active_diag_transport_error"),
            )
        return exchange, None

    def query_single_frame(
        self,
        target: ActiveDiagTarget,
        diag_item: SingleFrameDiagItem,
        *,
        previous_boot_counter: int | None = None,
    ) -> ToolResult:
        """Query an ECU using Candidate 1 8-byte single_frame_v1 DIAG_REQ/RESP."""
        tool = (
            "can.read_boot_record"
            if diag_item == SingleFrameDiagItem.IDENTITY_BOOT
            else "can.check_dtc"
        )
        if self.spec.protocol != "single_frame_v1":
            return self._result(
                tool=tool,
                target=target,
                status="unsupported",
                error=ToolError(code="protocol_mode_mismatch"),
            )
        tx_frame = encode_single_frame_request(diag_item, padding_byte=self.spec.padding_byte)
        exchange, failure = self._preflight_exchange(tool=tool, target=target, frames=[tx_frame])
        if failure is not None or exchange is None:
            assert failure is not None
            return failure

        decoded = decode_single_frame_response(
            exchange.frames[0],
            expected_item=diag_item,
            endianness=self.spec.data_endianness,
        )
        data = dict(decoded.data)
        if (
            diag_item == SingleFrameDiagItem.IDENTITY_BOOT
            and decoded.status == "ok"
            and "boot_counter" in data
        ):
            boot_counter = int(data["boot_counter"])
            data["current_boot_id"] = f"boot-{boot_counter}"
            if previous_boot_counter is not None:
                data["previous_boot_id"] = f"boot-{previous_boot_counter}"
                data["boot_counter_delta"] = boot_counter - previous_boot_counter

        return self._result(
            tool=tool,
            target=target,
            status=decoded.status,
            validity=decoded.validity,
            freshness="fresh" if decoded.status == "ok" else "unknown",
            data=data,
            error=decoded.error,
        )

    def _execute_uds_pdu(
        self,
        *,
        tool: str,
        target: str,
        service_id: int,
        pdu: bytes,
        expected_did: int | None = None,
    ) -> ToolResult:
        if self.spec.protocol != "uds_isotp":
            return self._result(
                tool=tool,
                target=target,
                status="unsupported",
                error=ToolError(code="protocol_mode_mismatch", service_id=service_id),
            )
        try:
            ensure_read_only_uds_request(service_id, spec=self.spec, did=expected_did)
        except ActiveDiagPolicyError as exc:
            return self._result(
                tool=tool,
                target=target,
                status="unavailable",
                error=ToolError(code=exc.code, reason="denied", service_id=exc.service_id),
            )

        tx_frames = encode_isotp_frames(
            pdu,
            padding_byte=self.spec.padding_byte,
            max_payload_bytes=self.spec.max_isotp_payload_bytes,
        )
        exchange, failure = self._preflight_exchange(tool=tool, target=target, frames=tx_frames)
        if failure is not None or exchange is None:
            assert failure is not None
            return failure

        reassembler = IsotpReassembler(max_payload_bytes=self.spec.max_isotp_payload_bytes)
        rx_pdu: bytes | None = None
        try:
            for rx_frame in exchange.frames:
                rx_pdu = reassembler.feed(rx_frame)
                if rx_pdu is not None:
                    break
        except ValueError:
            return self._result(
                tool=tool,
                target=target,
                status="invalid",
                validity="invalid",
                error=ToolError(code="isotp_reassembly_failed", service_id=service_id),
            )
        if rx_pdu is None:
            return self._result(
                tool=tool,
                target=target,
                status="invalid",
                validity="invalid",
                error=ToolError(code="isotp_incomplete_response", service_id=service_id),
            )

        decoded = decode_uds_response(
            rx_pdu,
            expected_sid=service_id,
            expected_did=expected_did,
            endianness=self.spec.data_endianness,
        )
        return self._result(
            tool=tool,
            target=target,
            status=decoded.status,
            validity=decoded.validity,
            freshness="fresh" if decoded.status == "ok" else "unknown",
            data=decoded.data,
            error=decoded.error,
        )

    def query_uds_did(self, target: ActiveDiagTarget, did: int) -> ToolResult:
        """Query a read-only UDS DID (0x22) over ISO-TP."""
        tool = "can.get_identity" if did in {0xF189, 0xF190} else "can.check_dtc"
        return self._execute_uds_pdu(
            tool=tool,
            target=target,
            service_id=int(UdsServiceId.READ_DATA_BY_IDENTIFIER),
            pdu=encode_uds_read_did_request(did),
            expected_did=did,
        )

    def query_uds_dtc(
        self,
        target: ActiveDiagTarget,
        *,
        subfunction: int = 0x02,
        status_mask: int = 0xFF,
    ) -> ToolResult:
        """Query UDS ReadDTCInformation (0x19) over ISO-TP."""
        return self._execute_uds_pdu(
            tool="can.check_dtc",
            target=target,
            service_id=int(UdsServiceId.READ_DTC_INFORMATION),
            pdu=encode_uds_read_dtc_request(subfunction=subfunction, status_mask=status_mask),
        )

    def query_uds_raw_service(
        self,
        target: ActiveDiagTarget,
        service_id: int,
        *,
        did: int | None = None,
    ) -> ToolResult:
        """Policy-checked dispatcher for read-only UDS services (0x19, 0x22, 0x3E)."""
        tool = (
            "can.get_identity"
            if service_id == int(UdsServiceId.READ_DATA_BY_IDENTIFIER) and did in {0xF189, 0xF190}
            else "can.check_dtc"
        )
        if service_id == int(UdsServiceId.READ_DATA_BY_IDENTIFIER):
            if did is None:
                return self._result(
                    tool=tool,
                    target=target,
                    status="unavailable",
                    error=ToolError(code="uds_did_not_allowed", reason="denied", service_id=0x22),
                )
            pdu = encode_uds_read_did_request(did)
        elif service_id == int(UdsServiceId.READ_DTC_INFORMATION):
            pdu = encode_uds_read_dtc_request()
        elif service_id == int(UdsServiceId.TESTER_PRESENT):
            pdu = encode_uds_tester_present_request()
        else:
            pdu = bytes([service_id & 0xFF])
        return self._execute_uds_pdu(
            tool=tool,
            target=target,
            service_id=service_id,
            pdu=pdu,
            expected_did=did,
        )


def _assess_ok_item(item: ToolResult) -> Finding:
    data = item.data
    target = item.target
    if item.tool == "can.read_boot_record":
        delta = data.get("boot_counter_delta")
        if isinstance(delta, int) and delta > 0:
            return Finding(
                code="ACTIVE_DIAG_ECU_REBOOTED",
                severity="warning",
                message=f"{target} 부팅 카운터가 {delta} 증가해 재부팅이 관측되었습니다.",
            )
        return Finding(
            code="ACTIVE_DIAG_BOOT_RECORD_OK",
            severity="info",
            message=f"{target} 부팅 식별 정보가 정상 조회되었습니다.",
        )

    if item.tool == "can.get_identity":
        return Finding(
            code="ACTIVE_DIAG_IDENTITY_OK",
            severity="info",
            message=f"{target} 식별 정보({data.get('did', 'DID')})가 조회되었습니다.",
        )

    diag_item = data.get("diag_item")
    diag_result = data.get("diag_result")
    if diag_item == "fan_hw_selfcheck":
        driver_enable = data.get("driver_enable")
        hall_pulse_ok = data.get("hall_pulse_ok")
        if diag_result == "fault" and driver_enable is False:
            return Finding(
                code="ACTIVE_DIAG_FAN_DRIVER_DISABLED",
                severity="error",
                message=f"{target} 팬 드라이버 출력이 비활성 상태입니다.",
            )
        if driver_enable is True and hall_pulse_ok is False:
            return Finding(
                code="ACTIVE_DIAG_HALL_SENSOR_NO_PULSE",
                severity="error",
                message=f"{target} 구동 출력 대비 홀센서 펄스가 미검출되었습니다.",
            )
        if diag_result == "fault":
            return Finding(
                code="ACTIVE_DIAG_FAN_SELFCHECK_FAULT",
                severity="error",
                message=f"{target} 팬 하드웨어 자체 점검에서 이상이 보고되었습니다.",
            )
        return Finding(
            code="ACTIVE_DIAG_FAN_SELFCHECK_OK",
            severity="info",
            message=f"{target} 팬 하드웨어 자체 점검이 정상입니다.",
        )

    if diag_item == "can_health":
        tec = int(data.get("tec", 0) or 0)
        rec = int(data.get("rec", 0) or 0)
        if diag_result == "fault" or tec >= 128 or rec >= 128:
            return Finding(
                code="ACTIVE_DIAG_REMOTE_CAN_DEGRADED",
                severity="warning",
                message=f"{target} 원격 CAN 오류 카운터 이상(TEC={tec}, REC={rec})입니다.",
            )
        return Finding(
            code="ACTIVE_DIAG_REMOTE_CAN_OK",
            severity="info",
            message=f"{target} 원격 CAN 상태가 정상(TEC={tec}, REC={rec})입니다.",
        )

    dtc_count = data.get("dtc_count")
    if isinstance(dtc_count, int):
        if dtc_count > 0:
            code_str = data.get("primary_dtc_code", "unknown")
            return Finding(
                code="ACTIVE_DIAG_DTC_PRESENT",
                severity="error",
                message=f"{target} DTC {dtc_count}건 확인(대표={code_str}).",
            )
        return Finding(
            code="ACTIVE_DIAG_DTC_CLEAR",
            severity="info",
            message=f"{target} 저장된 활성 DTC가 없습니다.",
        )

    return Finding(
        code="ACTIVE_DIAG_OK",
        severity="info",
        message=f"{target} 능동 진단 응답({item.tool})이 정상입니다.",
    )


def assess_active_diag(
    evidence: list[ToolResult],
    *,
    spec: ActiveDiagSpecification = ACTIVE_DIAG_SPECIFICATION,
) -> list[Finding]:
    """Deterministically evaluate active CAN diagnostic ToolResult entries."""
    disabled_hit = any(
        isinstance(item.error, ToolError) and item.error.code == "active_diag_disabled"
        for item in evidence
    )
    if not spec.enabled:
        return [
            Finding(
                code="ACTIVE_DIAG_DISABLED",
                severity="info",
                message="능동 CAN 진단이 비활성 상태입니다(ACTIVE_DIAG_ENABLED=false).",
            )
        ]

    findings: list[Finding] = []
    if disabled_hit:
        findings.append(
            Finding(
                code="ACTIVE_DIAG_DISABLED",
                severity="info",
                message="능동 CAN 진단 전송이 비활성화되어 요청을 생략했습니다.",
            )
        )
    for item in evidence:
        if isinstance(item.error, ToolError) and item.error.code == "active_diag_disabled":
            continue
        if item.status == "timeout":
            nrc_note = (
                " (NRC 0x78 ResponsePending 초과)"
                if isinstance(item.error, ToolError) and item.error.nrc == 0x78
                else ""
            )
            findings.append(
                Finding(
                    code="ACTIVE_DIAG_TIMEOUT",
                    severity="warning",
                    message=f"{item.target} 능동 진단 응답 시간이 초과되었습니다{nrc_note}.",
                )
            )
        elif item.status == "unsupported":
            findings.append(
                Finding(
                    code="ACTIVE_DIAG_UNSUPPORTED",
                    severity="info",
                    message=f"{item.target}가 요청한 능동 진단 항목을 지원하지 않습니다.",
                )
            )
        elif item.status == "invalid":
            findings.append(
                Finding(
                    code="ACTIVE_DIAG_INVALID_RESPONSE",
                    severity="warning",
                    message=f"{item.target} 능동 진단 응답 형식이 유효하지 않습니다.",
                )
            )
        elif item.status in {"unavailable", "error"}:
            findings.append(
                Finding(
                    code="ACTIVE_DIAG_ERROR",
                    severity="warning",
                    message=f"{item.target} 능동 진단 조회 중 오류가 발생했습니다.",
                )
            )
        else:
            findings.append(_assess_ok_item(item))
    return findings
