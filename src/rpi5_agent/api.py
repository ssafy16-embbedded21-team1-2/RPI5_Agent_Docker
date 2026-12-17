from contextlib import asynccontextmanager
from pathlib import Path
from threading import BoundedSemaphore

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from rpi5_agent.config import Settings, build_live_specification
from rpi5_agent.hw_collector import valid_gpio_probe_slots
from rpi5_agent.llm import RoutedSummarizer
from rpi5_agent.models import (
    DiagnoseRequest,
    Diagnosis,
    DiagnosticProfile,
    LLMTarget,
    Scenario,
)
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
        app.state.provider = effective_provider
        app.state.mode = getattr(effective_provider, "mode", "fixture")
        app.state.workflow = build_workflow(
            model, provider=effective_provider, profile=config.diagnostic_profile
        )
        app.state.diagnosis_slot = BoundedSemaphore(1)
        yield

    app = FastAPI(title="RPi 5 Diagnostic Agent", version="0.1.0", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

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
            "bench_gpio_available": profile == DiagnosticProfile.BENCH and is_live,
            "bench_gpio_backend": app.state.settings.bench_gpio_backend,
            "bench_gpio_supported_slots": list(
                valid_gpio_probe_slots(app.state.settings.bench_gpio_backend)
            ),
            "bench_gpio_slots_default": list(app.state.settings.bench_gpio_slots),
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
            return app.state.workflow.invoke({"request": request})["result"]
        finally:
            app.state.diagnosis_slot.release()

    @app.post("/diagnose", response_model=Diagnosis)
    def diagnose(request: DiagnoseRequest) -> Diagnosis:
        return run_diagnosis(request)

    @app.post("/verify", response_model=FixtureVerification)
    def verify(request: DiagnoseRequest) -> FixtureVerification:
        # A custom provider has no reviewed acceptance suite. Never silently grade it
        # as the built-in fixture, even if it implements the same Python protocol.
        if app.state.provider is not None:
            raise HTTPException(status_code=409, detail="No acceptance suite for this provider")
        return verify_fixture(run_diagnosis(request))

    return app


app = create_app()
