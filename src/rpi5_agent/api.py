from contextlib import asynccontextmanager
from pathlib import Path
from threading import BoundedSemaphore

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from rpi5_agent.active_diag import (
    ActiveDiagClient,
    HttpCollectorActiveDiagTransport,
    SingleFrameDiagItem,
    assess_active_diag,
)
from rpi5_agent.audit_log import DiagJsonlLogger
from rpi5_agent.config import Settings, build_active_diag_specification, build_live_specification
from rpi5_agent.hw_collector import valid_gpio_probe_slots
from rpi5_agent.llm import RoutedSummarizer
from rpi5_agent.models import (
    ActiveDiagQueryRequest,
    ActiveDiagQueryResponse,
    DiagnoseRequest,
    Diagnosis,
    DiagnosticProfile,
    LLMTarget,
    Scenario,
)
from rpi5_agent.pin_chat import router as pin_chat_router
from rpi5_agent.pin_diag import PinRunner
from rpi5_agent.pin_diag import router as pin_diag_router
from rpi5_agent.specification import FIXTURE_SPECIFICATION, HW_TEST_SPECIFICATION
from rpi5_agent.tools.collection import EvidenceProvider, allowed_tools
from rpi5_agent.tools.live_provider import HttpHardwareProvider
from rpi5_agent.verification import (
    CASE_CATALOG_ID,
    EXPECTED_CODES,
    FixtureVerification,
    verify_fixture,
)
from rpi5_agent.workflow import Summarizer, build_workflow

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    settings: Settings | None = None,
    summarizer: Summarizer | None = None,
    *,
    provider: EvidenceProvider | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings if settings is not None else Settings()
        effective_provider = provider
        if effective_provider is None and config.evidence_provider == "http_collector":
            effective_provider = HttpHardwareProvider(
                base_url=config.collector_base_url,
                timeout_seconds=config.collector_timeout_seconds,
                can_interface=config.collector_can_interface,
                uart_target=config.collector_uart_target,
                specification=build_live_specification(config),
                gpio_slots=config.bench_gpio_slots,
                gpio_window_ms=config.bench_gpio_window_ms,
            )
        model = summarizer
        if config.llm_enabled and model is None:
            model = RoutedSummarizer(config)
        app.state.settings = config
        app.state.pin_runner = PinRunner(config)
        app.state.provider = effective_provider
        app.state.active_diag_spec = build_active_diag_specification(config)
        app.state.mode = getattr(effective_provider, "mode", "fixture")
        app.state.workflow = build_workflow(
            model, provider=effective_provider, profile=config.diagnostic_profile
        )
        app.state.diagnosis_slot = BoundedSemaphore(1)
        app.state.diag_logger = DiagJsonlLogger(
            enabled=config.diag_log_enabled,
            log_dir=config.diag_log_dir,
            filename=config.diag_log_filename,
            max_bytes=config.diag_log_max_bytes,
            backup_count=config.diag_log_backup_count,
            mode=config.diag_log_mode,
            repeat_interval_seconds=config.diag_log_repeat_interval_seconds,
        )
        try:
            yield
        finally:
            app.state.pin_runner.close()
            app.state.diag_logger.close()

    app = FastAPI(title="RPi 5 Diagnostic Agent", version="0.1.0", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(pin_diag_router)
    app.include_router(pin_chat_router)

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/health")
    def health() -> dict:
        # Liveness only: this does not probe the model or any physical hardware.
        return {
            "status": "ok",
            "mode": app.state.mode,
            "llm_enabled": app.state.settings.llm_enabled,
        }

    @app.get("/scenarios")
    def scenarios() -> dict:
        return {"mode": app.state.mode, "scenarios": [item.value for item in Scenario]}

    @app.get("/capabilities")
    def capabilities() -> dict:
        profile = app.state.settings.diagnostic_profile
        is_live = app.state.mode == "live"
        live_spec = getattr(app.state.provider, "specification", HW_TEST_SPECIFICATION)
        active_spec = app.state.active_diag_spec
        return {
            "mode": app.state.mode,
            "diagnostic_profile": profile,
            "allowed_read_tools": sorted(allowed_tools(profile)),
            "physical_collection": is_live,
            "control_tools": False,
            "project_focus": "known_equipment_verification",
            "assessment_specification_id": (live_spec.id if is_live else FIXTURE_SPECIFICATION.id),
            "fixture_verification": app.state.provider is None,
            "aide_b_fault_encoding": app.state.settings.aide_b_fault_encoding,
            "active_diag_enabled": active_spec.enabled,
            "active_diag_protocol": active_spec.protocol,
            "active_diag_items": ["identity_boot", "can_health", "fan_hw_selfcheck"],
            "active_diag_can_ids": {
                "board_a": {
                    "tx": active_spec.board_a_tx_can_id,
                    "rx": active_spec.board_a_rx_can_id,
                },
                "board_b": {
                    "tx": active_spec.board_b_tx_can_id,
                    "rx": active_spec.board_b_rx_can_id,
                },
            },
            "bench_gpio_available": profile == DiagnosticProfile.BENCH and is_live,
            "bench_gpio_backend": app.state.settings.bench_gpio_backend,
            "bench_gpio_supported_slots": list(
                valid_gpio_probe_slots(app.state.settings.bench_gpio_backend)
            ),
            "bench_gpio_slots_default": list(app.state.settings.bench_gpio_slots),
            "diag_log_enabled": app.state.diag_logger.enabled,
            "diag_log_mode": app.state.diag_logger.mode,
            "diag_log_max_bytes": app.state.diag_logger.max_bytes,
            "diag_log_backup_count": app.state.diag_logger.backup_count,
            "diag_log_writable": app.state.diag_logger.writable,
        }

    @app.get("/bench/gpio/preview")
    def bench_gpio_preview(
        slots: str = Query(default=""),
        window_ms: int = Query(default=500, ge=100, le=2000),
    ) -> dict:
        if app.state.settings.diagnostic_profile != DiagnosticProfile.BENCH or not isinstance(
            app.state.provider, HttpHardwareProvider
        ):
            raise HTTPException(
                status_code=409,
                detail="Bench GPIO preview requires DIAGNOSTIC_PROFILE=bench and live collector",
            )
        supported_slots = valid_gpio_probe_slots(app.state.settings.bench_gpio_backend)
        parsed_slots: list[str] = []
        for raw in slots.split(","):
            name = raw.strip()
            if not name:
                continue
            if name not in supported_slots:
                raise HTTPException(status_code=400, detail=f"Unknown GPIO probe slot: {name}")
            if name not in parsed_slots:
                parsed_slots.append(name)
        status, body = app.state.provider.preview_gpio(tuple(parsed_slots), window_ms=window_ms)
        if status != "ok" or not isinstance(body, dict):
            code = getattr(body, "code", "collector_unreachable")
            raise HTTPException(
                status_code=504 if status == "timeout" else 502,
                detail=f"GPIO preview failed: {code}",
            )
        return body

    @app.get("/verification/specification")
    def verification_specification() -> dict:
        return {
            "available": app.state.provider is None,
            "specification": FIXTURE_SPECIFICATION.model_dump(mode="json"),
            "case_catalog_id": CASE_CATALOG_ID,
            "physical_validation": False,
            "cases": [
                {"case_id": case, "expected_finding_codes": sorted(expected)}
                for case, expected in EXPECTED_CODES.items()
            ],
        }

    def run_diagnosis(request: DiagnoseRequest) -> Diagnosis:
        if request.use_llm and not app.state.settings.llm_enabled:
            raise HTTPException(
                status_code=409, detail="Set LLM_ENABLED=true to request a model summary"
            )
        if request.llm_target == LLMTarget.EXTERNAL and not app.state.settings.external_llm_enabled:
            raise HTTPException(status_code=409, detail="Set EXTERNAL_LLM_ENABLED=true first")
        if request.gpio_slots and app.state.settings.diagnostic_profile != DiagnosticProfile.BENCH:
            raise HTTPException(
                status_code=409,
                detail="Set DIAGNOSTIC_PROFILE=bench to use bench GPIO probes",
            )
        if request.gpio_slots:
            supported_slots = valid_gpio_probe_slots(app.state.settings.bench_gpio_backend)
            for slot in request.gpio_slots:
                if slot not in supported_slots:
                    raise HTTPException(
                        status_code=422,
                        detail=f"GPIO probe slot {slot!r} requires BENCH_GPIO_BACKEND=cd74hc4067",
                    )
        # One diagnostic run at a time; do not queue unbounded model requests on the Pi.
        if not app.state.diagnosis_slot.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="A diagnosis is already running")
        try:
            result = app.state.workflow.invoke({"request": request})["result"]
        finally:
            app.state.diagnosis_slot.release()
        app.state.diag_logger.record_diagnosis(result, use_llm=request.use_llm)
        return result

    @app.post("/diagnose", response_model=Diagnosis)
    def diagnose(request: DiagnoseRequest) -> Diagnosis:
        return run_diagnosis(request)

    @app.post("/diag/active", response_model=ActiveDiagQueryResponse)
    def diag_active(request: ActiveDiagQueryRequest) -> ActiveDiagQueryResponse:
        active_spec = app.state.active_diag_spec
        if not active_spec.enabled:
            raise HTTPException(
                status_code=409,
                detail="Set ACTIVE_DIAG_ENABLED=true to enable active CAN queries",
            )
        if app.state.mode != "live":
            raise HTTPException(
                status_code=409,
                detail="Set EVIDENCE_PROVIDER=http_collector for active CAN queries",
            )
        if active_spec.protocol != "single_frame_v1":
            raise HTTPException(
                status_code=409,
                detail="POST /diag/active currently requires ACTIVE_DIAG_PROTOCOL=single_frame_v1",
            )
        item_map: dict[str | int, SingleFrameDiagItem] = {
            "identity_boot": SingleFrameDiagItem.IDENTITY_BOOT,
            1: SingleFrameDiagItem.IDENTITY_BOOT,
            "can_health": SingleFrameDiagItem.CAN_HEALTH,
            2: SingleFrameDiagItem.CAN_HEALTH,
            "fan_hw_selfcheck": SingleFrameDiagItem.FAN_HW_SELFCHECK,
            3: SingleFrameDiagItem.FAN_HW_SELFCHECK,
        }
        item = item_map[request.diag_item]
        if not app.state.diagnosis_slot.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="A diagnosis is already running")
        try:
            transport = HttpCollectorActiveDiagTransport(
                base_url=app.state.settings.collector_base_url,
                spec=active_spec,
                timeout_seconds=max(
                    app.state.settings.collector_timeout_seconds,
                    (active_spec.timeout_ms / 1000.0) + 1.0,
                ),
            )
            client = ActiveDiagClient(spec=active_spec, transport=transport)
            tool_result = client.query_single_frame(request.target, item)
            findings = assess_active_diag([tool_result], spec=active_spec)
            response = ActiveDiagQueryResponse(
                spec_id=active_spec.id,
                protocol=active_spec.protocol,
                target=request.target,
                diag_item=item.name.lower(),
                tool_result=tool_result,
                findings=findings,
            )
        finally:
            app.state.diagnosis_slot.release()
        app.state.diag_logger.record_active_diag(response)
        return response

    @app.get("/logs/recent")
    def recent_logs(limit: int = Query(default=50, ge=1, le=200)) -> dict:
        records = app.state.diag_logger.read_recent(limit=limit)
        return {
            "enabled": app.state.diag_logger.enabled,
            "mode": app.state.diag_logger.mode,
            "writable": app.state.diag_logger.writable,
            "count": len(records),
            "records": records,
        }

    @app.post("/verify", response_model=FixtureVerification)
    def verify(request: DiagnoseRequest) -> FixtureVerification:
        # A custom provider has no reviewed acceptance suite. Never silently grade it
        # as the built-in fixture, even if it implements the same Python protocol.
        if app.state.provider is not None:
            raise HTTPException(status_code=409, detail="No acceptance suite for this provider")
        return verify_fixture(run_diagnosis(request))

    return app


app = create_app()
