"""Fail-open rotating JSONL audit logger for diagnostic runs and active CAN queries."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal

from rpi5_agent.models import ActiveDiagQueryResponse, Diagnosis, ToolError, ToolResult

DiagLogMode = Literal["all", "changes_and_alerts"]

_module_logger = logging.getLogger(__name__)
_ECU_STATE_KEYS = (
    "can_state",
    "a_state",
    "thermal_state",
    "fan_state",
    "fault_code",
    "fault_flags",
)


class _FailOpenRotatingHandler(RotatingFileHandler):
    """RotatingFileHandler that captures write errors instead of printing tracebacks."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.last_error: str | None = None

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        del record
        _, exc, _ = sys.exc_info()
        self.last_error = type(exc).__name__ if exc is not None else "LoggingError"


def _serialize_evidence(evidence: list[ToolResult]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for item in evidence:
        if isinstance(item.error, ToolError):
            err: Any = item.error.model_dump(mode="json")
        else:
            err = item.error
        serialized.append(
            {
                "tool": item.tool,
                "target": item.target,
                "status": item.status,
                "validity": item.validity,
                "freshness": item.freshness,
                "data": item.data,
                "error": err,
            }
        )
    return serialized


def _diagnosis_signature(diagnosis: Diagnosis) -> tuple[Any, ...]:
    findings_sig = tuple(sorted((item.code, item.severity) for item in diagnosis.findings))
    ecu_states: list[tuple[str, str, Any]] = []
    for item in diagnosis.evidence:
        data = item.data or {}
        for key in _ECU_STATE_KEYS:
            if key in data:
                ecu_states.append((item.target, key, data[key]))
    return (
        diagnosis.mode,
        diagnosis.assessment_specification_id,
        diagnosis.scenario.value if diagnosis.scenario is not None else None,
        findings_sig,
        tuple(ecu_states),
    )


class DiagJsonlLogger:
    """Thread-safe, fail-open rotating JSONL logger for FastAPI diagnostics."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        log_dir: str | Path = "/var/log/rpi5-agent",
        filename: str = "diagnostics.jsonl",
        max_bytes: int = 5 * 1024 * 1024,
        backup_count: int = 5,
        mode: DiagLogMode = "changes_and_alerts",
        repeat_interval_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.enabled = enabled
        self.log_dir = Path(log_dir)
        self.filename = filename
        self.log_path = self.log_dir / filename
        self.max_bytes = max(1024, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self.mode: DiagLogMode = mode
        self.repeat_interval_seconds = max(0.0, float(repeat_interval_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._handler: _FailOpenRotatingHandler | None = None
        self._last_error: str | None = None
        self._warned_unwritable = False
        self._last_signature: tuple[Any, ...] | None = None
        self._last_write_monotonic: float | None = None

    @property
    def writable(self) -> bool:
        """Return whether logging is enabled and the target log file can be written."""
        if not self.enabled or self._last_error is not None:
            return False
        with self._lock:
            return self._probe_writable_locked()

    def _probe_writable_locked(self) -> bool:
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            if not self.log_dir.is_dir():
                self._last_error = "NotADirectoryError"
                return False
            if not os.access(self.log_dir, os.W_OK):
                self._last_error = "PermissionError"
                return False
            if self.log_path.exists() and not os.access(self.log_path, os.W_OK):
                self._last_error = "PermissionError"
                return False
            return True
        except OSError as exc:
            self._last_error = type(exc).__name__
            return False

    def _warn_once(self, detail: str) -> None:
        if not self._warned_unwritable:
            self._warned_unwritable = True
            _module_logger.warning("Diagnostic JSONL logging disabled (fail-open): %s", detail)

    def _ensure_handler_locked(self) -> _FailOpenRotatingHandler | None:
        if self._handler is not None:
            return self._handler
        if not self._probe_writable_locked():
            self._warn_once(self._last_error or "unwritable")
            return None
        try:
            handler = _FailOpenRotatingHandler(
                str(self.log_path),
                maxBytes=self.max_bytes,
                backupCount=self.backup_count,
                encoding="utf-8",
                delay=True,
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._handler = handler
            return handler
        except OSError as exc:
            self._last_error = type(exc).__name__
            self._warn_once(self._last_error)
            return None

    def _write_record_locked(self, payload: dict[str, Any]) -> bool:
        handler = self._ensure_handler_locked()
        if handler is None:
            return False
        try:
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            self._last_error = type(exc).__name__
            self._warn_once(self._last_error)
            return False

        handler.last_error = None
        record = logging.LogRecord(
            name="rpi5_agent.audit",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg=line,
            args=(),
            exc_info=None,
        )
        handler.emit(record)
        if handler.last_error is not None:
            self._last_error = handler.last_error
            self._warn_once(handler.last_error)
            return False
        self._last_error = None
        return True

    def record_diagnosis(self, diagnosis: Diagnosis, *, use_llm: bool = False) -> bool:
        """Persist one /diagnose result according to the configured logging policy."""
        if not self.enabled:
            return False
        signature = _diagnosis_signature(diagnosis)
        has_alert = any(item.severity in {"warning", "error"} for item in diagnosis.findings)
        now = self._clock()

        with self._lock:
            should_write = self.mode == "all" or use_llm or signature != self._last_signature
            if not should_write and has_alert:
                if (
                    self._last_write_monotonic is None
                    or (now - self._last_write_monotonic) >= self.repeat_interval_seconds
                ):
                    should_write = True
            if not should_write:
                return False

            payload = {
                "logged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "event_type": "diagnose",
                "request_id": diagnosis.request_id,
                "timestamp": diagnosis.timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "mode": diagnosis.mode,
                "spec_id": diagnosis.assessment_specification_id,
                "diagnostic_profile": diagnosis.diagnostic_profile.value,
                "scenario": diagnosis.scenario.value if diagnosis.scenario is not None else None,
                "use_llm": use_llm,
                "findings": [item.model_dump(mode="json") for item in diagnosis.findings],
                "summary": diagnosis.summary,
                "llm_status": diagnosis.llm_status,
                "llm_routing": (
                    diagnosis.llm_routing.model_dump(mode="json")
                    if diagnosis.llm_routing is not None
                    else None
                ),
                "llm_metadata": (
                    diagnosis.llm_metadata.model_dump(mode="json")
                    if diagnosis.llm_metadata is not None
                    else None
                ),
                "explanation": (
                    diagnosis.explanation.model_dump(mode="json")
                    if diagnosis.explanation is not None
                    else None
                ),
                "evidence": _serialize_evidence(diagnosis.evidence),
            }
            wrote = self._write_record_locked(payload)
            if wrote:
                self._last_signature = signature
                self._last_write_monotonic = now
            return wrote

    def record_active_diag(self, response: ActiveDiagQueryResponse) -> bool:
        """Persist one on-demand /diag/active exchange (always logged when enabled)."""
        if not self.enabled:
            return False
        payload = {
            "logged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "event_type": "active_diag",
            "request_id": None,
            "timestamp": (
                response.tool_result.timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
            ),
            "mode": "live",
            "spec_id": response.spec_id,
            "diagnostic_profile": None,
            "scenario": None,
            "use_llm": False,
            "target": response.target,
            "diag_item": response.diag_item,
            "protocol": response.protocol,
            "findings": [item.model_dump(mode="json") for item in response.findings],
            "summary": None,
            "llm_status": "disabled",
            "llm_routing": None,
            "llm_metadata": None,
            "explanation": None,
            "evidence": _serialize_evidence([response.tool_result]),
        }
        with self._lock:
            return self._write_record_locked(payload)

    def read_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """Read up to ``limit`` newest JSONL records across active and rotated files."""
        clamped = max(1, min(int(limit), 200))
        candidates = [self.log_path] + [
            self.log_dir / f"{self.filename}.{idx}" for idx in range(1, self.backup_count + 1)
        ]
        records: list[dict[str, Any]] = []
        with self._lock:
            if self._handler is not None:
                try:
                    self._handler.flush()
                except OSError:
                    pass
            for path in candidates:
                if len(records) >= clamped:
                    break
                if not path.is_file():
                    continue
                try:
                    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for raw in reversed(lines):
                    text = raw.strip()
                    if not text:
                        continue
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict):
                        records.append(parsed)
                        if len(records) >= clamped:
                            break
        return records

    def close(self) -> None:
        """Flush and release the underlying rotating file handler."""
        with self._lock:
            if self._handler is not None:
                try:
                    self._handler.flush()
                    self._handler.close()
                except OSError:
                    pass
                self._handler = None
