import logging
from typing import Protocol, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph

from rpi5_agent.assessment import evaluate as evaluate
from rpi5_agent.errors import SummaryError
from rpi5_agent.manual_kb import lookup_manual_references
from rpi5_agent.models import (
    DiagnoseRequest,
    Diagnosis,
    DiagnosticProfile,
    Finding,
    LLMTarget,
    SummaryResult,
    ToolError,
    ToolResult,
)
from rpi5_agent.specification import FIXTURE_SPECIFICATION, HW_TEST_SPECIFICATION
from rpi5_agent.tools.collection import EvidenceProvider, collect_evidence
from rpi5_agent.tools.fixtures import FixtureProvider

logger = logging.getLogger(__name__)


class Summarizer(Protocol):
    def summarize(
        self,
        evidence: list[ToolResult],
        findings: list[Finding],
        *,
        target: LLMTarget = LLMTarget.AUTO,
    ) -> SummaryResult: ...


class DiagnosticState(TypedDict, total=False):
    request: DiagnoseRequest
    evidence: list[ToolResult]
    findings: list[Finding]
    result: Diagnosis


def build_workflow(
    summarizer: Summarizer | None = None,
    *,
    provider: EvidenceProvider | None = None,
    profile: DiagnosticProfile = DiagnosticProfile.PRODUCT,
):
    collector = provider if provider is not None else FixtureProvider()

    def collect(state: DiagnosticState) -> dict:
        effective_collector = collector
        req_gpio_slots = state["request"].gpio_slots
        if req_gpio_slots is not None and hasattr(collector, "with_gpio_slots"):
            effective_collector = collector.with_gpio_slots(tuple(req_gpio_slots))
        try:
            evidence = collect_evidence(effective_collector, state["request"].scenario, profile)
        except Exception:
            evidence = [
                ToolResult(
                    tool="evidence.collect",
                    target="diagnosis",
                    status="error",
                    error=ToolError(code="collection_plan_failed"),
                )
            ]
        return {"evidence": evidence}

    def assess(state: DiagnosticState) -> dict:
        live_spec = getattr(collector, "specification", None)
        return {"findings": evaluate(state["evidence"], spec=live_spec)}

    def report(state: DiagnosticState) -> dict:
        is_live = getattr(collector, "mode", "fixture") == "live"
        live_spec = getattr(collector, "specification", HW_TEST_SPECIFICATION)
        prefix = "[실측 데이터]" if is_live else "[가상 데이터]"
        result = Diagnosis(
            request_id=str(uuid4()),
            mode="live" if is_live else "fixture",
            assessment_specification_id=(live_spec.id if is_live else FIXTURE_SPECIFICATION.id),
            diagnostic_profile=profile,
            scenario=None if is_live else state["request"].scenario,
            evidence=state["evidence"],
            findings=state["findings"],
            manual_references=lookup_manual_references(state["findings"]),
            summary=f"{prefix}\n관측: " + " ".join(item.message for item in state["findings"]),
        )
        if state["request"].use_llm:
            if summarizer is None:
                raise RuntimeError("LLM was requested but no summarizer is configured")
            try:
                model_result = summarizer.summarize(
                    state["evidence"], state["findings"], target=state["request"].llm_target
                )
                result.explanation = model_result.explanation
                result.llm_metadata = model_result.metadata
                result.llm_routing = model_result.routing
                result.summary += (
                    f"\n원인 후보: {model_result.explanation.hypothesis}"
                    f"\n추가 확인: {model_result.explanation.next_check}"
                )
                result.llm_status = "generated"
            except Exception as exc:
                # Keep deterministic findings available; do not report model failure as success.
                result.llm_status = "unavailable"
                if isinstance(exc, SummaryError):
                    result.llm_error = exc.code
                    result.llm_error_detail = exc.error_detail
                    result.llm_metadata = exc.metadata
                    result.llm_routing = exc.routing
                else:
                    result.llm_error = type(exc).__name__
                logger.warning("LLM summary unavailable: %s", result.llm_error)
        return {"result": result}

    graph = StateGraph(DiagnosticState)
    graph.add_node("collect", collect)
    graph.add_node("assess", assess)
    graph.add_node("report", report)
    graph.add_edge(START, "collect")
    graph.add_edge("collect", "assess")
    graph.add_edge("assess", "report")
    graph.add_edge("report", END)
    return graph.compile()
