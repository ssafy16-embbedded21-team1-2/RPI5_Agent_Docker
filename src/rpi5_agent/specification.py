"""Reviewed assessment limits for the synthetic bench, not a physical CAN specification."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def normalize_standard_can_id(value: str | int) -> str:
    """Validate and normalize an 11-bit standard CAN ID (0x000..0x7FF) to 3-digit hex."""
    if isinstance(value, bool):
        raise ValueError("CAN ID must be an integer or 0x-prefixed hex string")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned.lower().startswith("0x") or len(cleaned) <= 2:
            raise ValueError("CAN ID string must start with 0x (e.g. 0x100)")
        try:
            parsed = int(cleaned, 16)
        except ValueError as exc:
            raise ValueError("CAN ID string must be valid hexadecimal") from exc
    else:
        raise ValueError("CAN ID must be an integer or 0x-prefixed hex string")
    if not 0 <= parsed <= 0x7FF:
        raise ValueError("Standard CAN ID must be between 0x000 and 0x7FF")
    return f"0x{parsed:03X}"


AideCanIdScheme = Literal["pjt20", "board_b", "custom"]

AIDE_CAN_ID_SCHEMES: dict[Literal["pjt20", "board_b"], dict[str, str | float]] = {
    "pjt20": {
        "a_fan_cmd_can_id": "0x100",
        "a_thermal_status_can_id": "0x300",
        "b_fan_status_can_id": "0x340",
        "a_cmd_timeout_ms": 300.0,
    },
    "board_b": {
        "a_fan_cmd_can_id": "0x100",
        "a_thermal_status_can_id": "0x300",
        "b_fan_status_can_id": "0x340",
        "a_cmd_timeout_ms": 500.0,
    },
}


class AssessmentSpecification(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    scope: Literal["fixture"] = "fixture"
    gateway_timeout_ms: float = Field(gt=0, allow_inf_nan=False)
    bms_timeout_ms: float = Field(gt=0, allow_inf_nan=False)
    timeout_boundary: Literal["age_gt_timeout"] = "age_gt_timeout"


# Existing fixture limits, now owned by the assessor rather than collected data.
# These values have NOT been agreed as the team's on-wire ECU protocol.
FIXTURE_SPECIFICATION = AssessmentSpecification(
    id="fixture-bench-v1", gateway_timeout_ms=500, bms_timeout_ms=1000
)


class LiveHwTestSpecification(BaseModel):
    """Reviewed assessment limits for Phase 1 live hw_test F103 CAN/UART pilot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = "hw-test-f103-v1"
    scope: Literal["live_hw_test"] = "live_hw_test"
    can_interface: str = "can0"
    expected_bitrate_bps: int = 500000
    telemetry_can_id: str = "0x100"
    telemetry_dlc: int = 4
    telemetry_timeout_ms: float = Field(default=500, gt=0, allow_inf_nan=False)
    uart_target: str = "hw_test_f103"
    uart_timeout_ms: float = Field(default=2500, gt=0, allow_inf_nan=False)
    timeout_boundary: Literal["age_gt_timeout"] = "age_gt_timeout"


HW_TEST_SPECIFICATION = LiveHwTestSpecification(
    id="hw-test-f103-v1", telemetry_timeout_ms=500, uart_timeout_ms=2500
)


class LiveAideEcuSpecification(BaseModel):
    """Phase 2 specification for Board A & B periodic CAN monitoring (PJT-19/PJT-20)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = "aide-ecu-v1"
    scope: Literal["live_aide_ecu"] = "live_aide_ecu"
    can_id_scheme: AideCanIdScheme = "pjt20"
    can_interface: str = "can0"
    expected_bitrate_bps: int = 500000
    a_fan_cmd_can_id: str = "0x100"
    a_thermal_status_can_id: str = "0x300"
    b_fan_status_can_id: str = "0x340"
    periodic_dlc: int = 8
    periodic_interval_ms: float = Field(default=100, gt=0, allow_inf_nan=False)
    a_cmd_timeout_ms: float = Field(default=300, gt=0, allow_inf_nan=False)
    status_timeout_ms: float = Field(default=500, gt=0, allow_inf_nan=False)
    temp_initial_stuck_timeout_ms: float = Field(default=30000, gt=0, allow_inf_nan=False)
    temp_runtime_stuck_timeout_ms: float = Field(default=60000, gt=0, allow_inf_nan=False)
    temp_test_stuck_timeout_ms: float = Field(default=8000, gt=0, allow_inf_nan=False)
    fan_vs_power_loss_mv: int = Field(default=500, ge=0, le=6600)
    fan_vs_min_mv: int = Field(default=3000, ge=0, le=6600)
    alive_freeze_threshold: int = Field(default=3, ge=1, le=50)
    b_fault_encoding: Literal["code", "bitmask"] = "code"
    uart_target: str | None = None
    uart_timeout_ms: float = Field(default=2500, gt=0, allow_inf_nan=False)
    timeout_boundary: Literal["age_gt_timeout"] = "age_gt_timeout"

    @field_validator("a_fan_cmd_can_id", "a_thermal_status_can_id", "b_fan_status_can_id")
    @classmethod
    def validate_periodic_can_id(cls, value: str) -> str:
        return normalize_standard_can_id(value)

    @model_validator(mode="after")
    def validate_distinct_can_ids(self) -> "LiveAideEcuSpecification":
        ids = {self.a_fan_cmd_can_id, self.a_thermal_status_can_id, self.b_fan_status_can_id}
        if len(ids) != 3:
            raise ValueError(
                "A_FAN_CMD, A_THERMAL_STATUS, and B_FAN_STATUS CAN IDs must be distinct"
            )
        return self

    @model_validator(mode="after")
    def validate_voltage_thresholds(self) -> "LiveAideEcuSpecification":
        if self.fan_vs_power_loss_mv > self.fan_vs_min_mv:
            raise ValueError("fan_vs_power_loss_mv must be <= fan_vs_min_mv")
        return self


AIDE_ECU_SPECIFICATION = LiveAideEcuSpecification()


ActiveDiagProtocol = Literal["single_frame_v1", "uds_isotp"]


class ActiveDiagSpecification(BaseModel):
    """Disabled-by-default Phase 2 active CAN diagnostics specification (TBD sign-off gated)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = "active-diag-v1"
    scope: Literal["active_diag"] = "active_diag"
    enabled: bool = False
    protocol: ActiveDiagProtocol = "single_frame_v1"
    can_interface: str = "can0"
    board_a_tx_can_id: str = "0x680"
    board_a_rx_can_id: str = "0x600"
    board_b_tx_can_id: str = "0x681"
    board_b_rx_can_id: str = "0x640"
    padding_byte: Literal[0, 0xCC] = 0x00
    data_endianness: Literal["little", "big"] = "little"
    timeout_ms: float = Field(default=300, gt=0, le=10000, allow_inf_nan=False)
    isotp_block_size: int = Field(default=0, ge=0, le=255)
    isotp_st_min_ms: int = Field(default=10, ge=0, le=127)
    max_isotp_payload_bytes: int = Field(default=128, ge=8, le=4096)
    allowed_dids: tuple[int, ...] = (0xF189, 0xF190, 0x0100, 0x0101, 0x0102)
    allow_fault_injection: bool = False

    @field_validator(
        "board_a_tx_can_id",
        "board_a_rx_can_id",
        "board_b_tx_can_id",
        "board_b_rx_can_id",
    )
    @classmethod
    def validate_active_can_id(cls, value: str) -> str:
        return normalize_standard_can_id(value)

    @field_validator("allowed_dids")
    @classmethod
    def validate_allowed_dids(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        for did in value:
            if not 0 <= did <= 0xFFFF:
                raise ValueError(f"DID must be a 16-bit unsigned integer: {did!r}")
        return value

    @model_validator(mode="after")
    def validate_active_diag_invariants(self) -> "ActiveDiagSpecification":
        ids = {
            self.board_a_tx_can_id,
            self.board_a_rx_can_id,
            self.board_b_tx_can_id,
            self.board_b_rx_can_id,
        }
        if len(ids) != 4:
            raise ValueError(
                "Active diagnostic TX/RX CAN IDs for Board A and Board B must be distinct"
            )
        if self.allow_fault_injection:
            raise ValueError(
                "Autonomous fault injection (F-10) cannot be enabled in ActiveDiagSpecification"
            )
        return self

    def validate_against_aide_spec(self, aide_spec: LiveAideEcuSpecification) -> None:
        """Ensure active diagnostic CAN IDs do not collide with periodic telemetry CAN IDs."""
        periodic_ids = {
            aide_spec.a_fan_cmd_can_id,
            aide_spec.a_thermal_status_can_id,
            aide_spec.b_fan_status_can_id,
        }
        active_ids = {
            self.board_a_tx_can_id,
            self.board_a_rx_can_id,
            self.board_b_tx_can_id,
            self.board_b_rx_can_id,
        }
        overlap = sorted(periodic_ids & active_ids)
        if overlap:
            raise ValueError(
                f"Active CAN IDs collide with periodic telemetry CAN IDs: {', '.join(overlap)}"
            )


ACTIVE_DIAG_SPECIFICATION = ActiveDiagSpecification()
