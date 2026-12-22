import json
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from rpi5_agent.audit_log import DiagLogMode
from rpi5_agent.hw_collector import (
    CD74HC4067_PROBE_SLOTS,
    GpioProbeBackend,
    valid_gpio_probe_slots,
)
from rpi5_agent.models import DiagnosticProfile
from rpi5_agent.specification import (
    ACTIVE_DIAG_SPECIFICATION,
    AIDE_CAN_ID_SCHEMES,
    ActiveDiagProtocol,
    ActiveDiagSpecification,
    AideCanIdScheme,
    LiveAideEcuSpecification,
    LiveHwTestSpecification,
    normalize_standard_can_id,
)


class PinTarget(BaseModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    label: str = Field(min_length=1, max_length=80)
    ssh: str = Field(repr=False)
    key: str = Field(default="", repr=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    diagnostic_profile: DiagnosticProfile = DiagnosticProfile.PRODUCT
    evidence_provider: Literal["fixture", "http_collector"] = "fixture"
    live_specification: Literal["hw_test_f103", "aide_ecu"] = "hw_test_f103"
    aide_can_id_scheme: Literal["pjt20", "board_b"] = "pjt20"
    aide_a_fan_cmd_can_id: str | None = None
    aide_a_thermal_status_can_id: str | None = None
    aide_b_fan_status_can_id: str | None = None
    aide_a_cmd_timeout_ms: float | None = Field(default=None, gt=0, le=60000)
    aide_status_timeout_ms: float | None = Field(default=None, gt=0, le=60000)
    aide_temp_initial_stuck_timeout_ms: float | None = Field(default=None, gt=0, le=3600000)
    aide_temp_runtime_stuck_timeout_ms: float | None = Field(default=None, gt=0, le=3600000)
    aide_temp_test_stuck_timeout_ms: float | None = Field(default=None, gt=0, le=3600000)
    aide_fan_vs_power_loss_mv: int | None = Field(default=None, ge=0, le=6600)
    aide_fan_vs_min_mv: int | None = Field(default=None, ge=0, le=6600)
    aide_b_fault_encoding: Literal["code", "bitmask"] = "code"
    aide_include_uart: bool = False
    active_diag_enabled: bool = False
    active_diag_protocol: ActiveDiagProtocol = "single_frame_v1"
    active_diag_board_a_tx_can_id: str | None = None
    active_diag_board_a_rx_can_id: str | None = None
    active_diag_board_b_tx_can_id: str | None = None
    active_diag_board_b_rx_can_id: str | None = None
    active_diag_padding_byte: Literal[0, 0xCC] = 0x00
    active_diag_endianness: Literal["little", "big"] = "little"
    active_diag_timeout_ms: float = Field(default=300.0, gt=0, le=10000)
    collector_base_url: str = "http://127.0.0.1:8090"
    collector_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    collector_can_interface: str = Field(default="can0", pattern=r"^[a-zA-Z0-9_.-]{1,16}$")
    collector_uart_target: str = Field(default="hw_test_f103", pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    bench_gpio_backend: GpioProbeBackend = "direct"
    bench_gpio_slots: Annotated[tuple[str, ...], NoDecode] = ()
    bench_gpio_window_ms: int = Field(default=1000, ge=100, le=2000)

    diag_log_enabled: bool = False
    diag_log_dir: str = "/var/log/rpi5-agent"
    diag_log_filename: str = Field(default="diagnostics.jsonl", pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    diag_log_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    diag_log_backup_count: int = Field(default=5, ge=0, le=50)
    diag_log_mode: DiagLogMode = "changes_and_alerts"
    diag_log_repeat_interval_seconds: float = Field(default=60.0, ge=0.0, le=3600.0)

    llm_enabled: bool = False
    llm_base_url: str = "http://127.0.0.1:8080/v1"
    llm_model: str = "local-qwen"
    llm_api_key: SecretStr = SecretStr("not-required")
    llm_timeout_seconds: float = Field(default=120, gt=0, le=300)
    llm_max_tokens: int = Field(default=256, ge=1, le=512)

    external_llm_enabled: bool = False
    external_llm_base_url: str = "https://llm.pamout.com/v1"
    external_llm_model: str = "glm-5.3"
    external_llm_api_key: SecretStr = SecretStr("")
    external_llm_user_agent: str = "rpi5-diagnostic-agent/0.1.0"
    external_llm_timeout_seconds: float = Field(default=120, gt=0, le=300)
    external_llm_max_tokens: int = Field(default=4096, ge=1, le=8192)
    external_llm_send_temperature: bool = True
    external_llm_response_format: Literal["prompt", "json_object", "json_schema"] = "prompt"
    external_llm_fallback_on_local_failure: bool = True
    auto_prefer_external_for_warnings: bool = True

    pin_diag_runner: Literal["fake", "ssh", "local"] = "fake"
    pin_diag_ssh_target: str = ""
    pin_diag_ssh_key: str = ""
    pin_diag_ssh_connect_timeout: int = Field(default=10, gt=0)
    pin_diag_targets: Annotated[list[PinTarget], NoDecode] = Field(default_factory=list)
    pin_diag_state_dir: str = Field(default="data/pin-diag", min_length=1)
    pin_diag_run_timeout_seconds: float = Field(default=300, gt=0, allow_inf_nan=False)
    pin_chat_model: str = ""
    pin_chat_max_tokens: int = Field(default=5000, gt=0)
    pin_chat_timeout_seconds: float = Field(default=90, gt=0, allow_inf_nan=False)

    @field_validator("pin_diag_targets", mode="before")
    @classmethod
    def parse_pin_targets(cls, value: object) -> object:
        if isinstance(value, str):
            return json.loads(value) if value.strip() else []
        return value

    @field_validator("bench_gpio_slots", mode="before")
    @classmethod
    def parse_bench_gpio_slots(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            raw_items = value.split(",")
        elif isinstance(value, list | tuple | set):
            raw_items = [str(item) for item in value]
        else:
            raise ValueError("bench_gpio_slots must be a comma-separated string or sequence")
        deduped: list[str] = []
        for raw in raw_items:
            slot = raw.strip()
            if not slot:
                continue
            if slot not in CD74HC4067_PROBE_SLOTS:
                raise ValueError(f"Unknown bench GPIO slot: {slot}")
            if slot not in deduped:
                deduped.append(slot)
        return tuple(deduped)

    @field_validator(
        "aide_a_fan_cmd_can_id",
        "aide_a_thermal_status_can_id",
        "aide_b_fan_status_can_id",
        "aide_a_cmd_timeout_ms",
        "aide_status_timeout_ms",
        "aide_temp_initial_stuck_timeout_ms",
        "aide_temp_runtime_stuck_timeout_ms",
        "aide_temp_test_stuck_timeout_ms",
        "aide_fan_vs_power_loss_mv",
        "aide_fan_vs_min_mv",
        "active_diag_board_a_tx_can_id",
        "active_diag_board_a_rx_can_id",
        "active_diag_board_b_tx_can_id",
        "active_diag_board_b_rx_can_id",
        mode="before",
    )
    @classmethod
    def blank_optional_aide_setting_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("active_diag_padding_byte", mode="before")
    @classmethod
    def parse_active_diag_padding(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return 0x00
            return int(text, 0)
        return value

    @field_validator(
        "aide_a_fan_cmd_can_id",
        "aide_a_thermal_status_can_id",
        "aide_b_fan_status_can_id",
        "active_diag_board_a_tx_can_id",
        "active_diag_board_a_rx_can_id",
        "active_diag_board_b_tx_can_id",
        "active_diag_board_b_rx_can_id",
    )
    @classmethod
    def validate_aide_can_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_standard_can_id(value)

    @field_validator("llm_base_url", "external_llm_base_url", "collector_base_url")
    @classmethod
    def validate_base_url(cls, value: str, info: ValidationInfo) -> str:
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("LLM base URL must be an HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Use the API key setting for credentials; omit URL query and fragment")
        if (
            info.field_name == "external_llm_base_url"
            and parsed.scheme != "https"
            and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("External LLM requires HTTPS (HTTP loopback is allowed for tests)")
        return value.rstrip("/")

    @field_validator("llm_model", "external_llm_model")
    @classmethod
    def validate_model(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Model ID must not be empty")
        return value.strip()

    @field_validator("external_llm_user_agent")
    @classmethod
    def validate_user_agent(cls, value: str) -> str:
        if not value.strip() or any(ord(char) < 32 or ord(char) > 126 for char in value):
            raise ValueError("External LLM User-Agent must be nonempty printable ASCII")
        return value.strip()

    @model_validator(mode="after")
    def require_external_key(self) -> "Settings":
        if self.external_llm_enabled:
            key = self.external_llm_api_key.get_secret_value()
            if not key.strip() or key == "not-required":
                raise ValueError("EXTERNAL_LLM_API_KEY is required when EXTERNAL_LLM_ENABLED=true")
            if any(ord(char) < 33 or ord(char) > 126 for char in key):
                raise ValueError(
                    "EXTERNAL_LLM_API_KEY must not contain whitespace/control characters"
                )
        supported_slots = valid_gpio_probe_slots(self.bench_gpio_backend)
        for slot in self.bench_gpio_slots:
            if slot not in supported_slots:
                raise ValueError(
                    f"Bench GPIO slot {slot!r} requires bench_gpio_backend='cd74hc4067'"
                )
        return self


def build_live_specification(
    settings: Settings,
) -> LiveHwTestSpecification | LiveAideEcuSpecification:
    """Build the configured Phase 1 or Phase 2 live assessment specification."""
    if settings.live_specification == "aide_ecu":
        preset = AIDE_CAN_ID_SCHEMES[settings.aide_can_id_scheme]
        a_cmd_id = settings.aide_a_fan_cmd_can_id or str(preset["a_fan_cmd_can_id"])
        a_thermal_id = settings.aide_a_thermal_status_can_id or str(
            preset["a_thermal_status_can_id"]
        )
        b_fan_id = settings.aide_b_fan_status_can_id or str(preset["b_fan_status_can_id"])
        a_cmd_timeout_ms = (
            settings.aide_a_cmd_timeout_ms
            if settings.aide_a_cmd_timeout_ms is not None
            else float(preset["a_cmd_timeout_ms"])
        )
        status_timeout_ms = (
            settings.aide_status_timeout_ms
            if settings.aide_status_timeout_ms is not None
            else 500.0
        )
        temp_initial_stuck_timeout_ms = (
            settings.aide_temp_initial_stuck_timeout_ms
            if settings.aide_temp_initial_stuck_timeout_ms is not None
            else 30000.0
        )
        temp_runtime_stuck_timeout_ms = (
            settings.aide_temp_runtime_stuck_timeout_ms
            if settings.aide_temp_runtime_stuck_timeout_ms is not None
            else 60000.0
        )
        temp_test_stuck_timeout_ms = (
            settings.aide_temp_test_stuck_timeout_ms
            if settings.aide_temp_test_stuck_timeout_ms is not None
            else 8000.0
        )
        fan_vs_power_loss_mv = (
            settings.aide_fan_vs_power_loss_mv
            if settings.aide_fan_vs_power_loss_mv is not None
            else 500
        )
        fan_vs_min_mv = (
            settings.aide_fan_vs_min_mv if settings.aide_fan_vs_min_mv is not None else 3000
        )
        effective_scheme: AideCanIdScheme = (
            "custom"
            if (
                a_cmd_id != preset["a_fan_cmd_can_id"]
                or a_thermal_id != preset["a_thermal_status_can_id"]
                or b_fan_id != preset["b_fan_status_can_id"]
            )
            else settings.aide_can_id_scheme
        )
        return LiveAideEcuSpecification(
            can_id_scheme=effective_scheme,
            can_interface=settings.collector_can_interface,
            a_fan_cmd_can_id=a_cmd_id,
            a_thermal_status_can_id=a_thermal_id,
            b_fan_status_can_id=b_fan_id,
            a_cmd_timeout_ms=a_cmd_timeout_ms,
            status_timeout_ms=status_timeout_ms,
            temp_initial_stuck_timeout_ms=temp_initial_stuck_timeout_ms,
            temp_runtime_stuck_timeout_ms=temp_runtime_stuck_timeout_ms,
            temp_test_stuck_timeout_ms=temp_test_stuck_timeout_ms,
            fan_vs_power_loss_mv=fan_vs_power_loss_mv,
            fan_vs_min_mv=fan_vs_min_mv,
            b_fault_encoding=settings.aide_b_fault_encoding,
            uart_target=settings.collector_uart_target if settings.aide_include_uart else None,
        )
    return LiveHwTestSpecification(
        can_interface=settings.collector_can_interface,
        uart_target=settings.collector_uart_target,
    )


def build_active_diag_specification(settings: Settings) -> ActiveDiagSpecification:
    """Build the opt-in active CAN diagnostics specification from runtime settings."""
    if not settings.active_diag_enabled:
        return ACTIVE_DIAG_SPECIFICATION
    spec = ActiveDiagSpecification(
        enabled=True,
        protocol=settings.active_diag_protocol,
        can_interface=settings.collector_can_interface,
        board_a_tx_can_id=(
            settings.active_diag_board_a_tx_can_id or ACTIVE_DIAG_SPECIFICATION.board_a_tx_can_id
        ),
        board_a_rx_can_id=(
            settings.active_diag_board_a_rx_can_id or ACTIVE_DIAG_SPECIFICATION.board_a_rx_can_id
        ),
        board_b_tx_can_id=(
            settings.active_diag_board_b_tx_can_id or ACTIVE_DIAG_SPECIFICATION.board_b_tx_can_id
        ),
        board_b_rx_can_id=(
            settings.active_diag_board_b_rx_can_id or ACTIVE_DIAG_SPECIFICATION.board_b_rx_can_id
        ),
        padding_byte=settings.active_diag_padding_byte,
        data_endianness=settings.active_diag_endianness,
        timeout_ms=settings.active_diag_timeout_ms,
    )
    live_spec = build_live_specification(settings)
    if isinstance(live_spec, LiveAideEcuSpecification):
        spec.validate_against_aide_spec(live_spec)
    return spec
