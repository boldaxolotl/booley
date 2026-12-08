"""Durable publication for canonical implementation reports and progress."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from booley.core.atomic_files import Durability, atomic_write_text
from booley.core.boundary import require_dict
from booley.runtime.endpoint_execution import EXIT_ERROR, EndpointOutcome
from booley.runtime.platform_paths import posix_relpath

from .implementation_report import (
    ENVELOPE_KEY,
    IMPLEMENTATION_FLOWS,
    SCHEMA_VERSION,
    ImplementationReport,
    extract_implementation_baseline,
)
from .progress_lifecycle import (
    ProgressLifecycle,
    ProgressPublicationError,
    progress_document,
    write_progress_json,
)


@dataclass(frozen=True)
class PublishedReport:
    """Paths and payload produced by durable target publication."""

    stable_path: Path | None
    invocation_path: Path | None
    payload: dict[str, Any]


@dataclass(frozen=True)
class ImplementationProgress:
    """Common live checkpoint for long implementation matrices."""

    flow: str
    run_id: str
    targets: tuple[str, ...]
    completed_targets: tuple[str, ...] = ()
    baseline_completed_targets: tuple[str, ...] = ()
    phase: str = "running"
    complete: bool = False
    baseline_ref: str | None = None
    reports: Mapping[str, ImplementationReport] = field(default_factory=dict)


class ImplementationProgressRun:
    """Own shared synth/FPGA progress state and terminal error policy."""

    def __init__(
        self,
        flow: str,
        publish: Callable[[dict[str, Any], dict[str, Any], str, str | None, bool], None],
    ) -> None:
        self.flow = flow
        self.current_results: dict[str, Any] = {}
        self.baseline_results: dict[str, Any] = {}
        self.baseline_ref: str | None = None
        self._publish = publish
        self._outcome: EndpointOutcome | None = None
        self._lifecycle = ProgressLifecycle(self._publish_terminal)

    def __enter__(self) -> ImplementationProgressRun:
        self._lifecycle.__enter__()
        self._publish(
            self.current_results, self.baseline_results, "starting", self.baseline_ref, False
        )
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> Literal[False]:
        return self._lifecycle.__exit__(exc_type, exc, traceback)

    def complete(self, outcome: EndpointOutcome) -> EndpointOutcome:
        """Publish normal terminal state while retaining the result on write failure."""
        self._outcome = outcome
        self._lifecycle.complete()
        return outcome

    def publication_failure(self, error: ProgressPublicationError) -> EndpointOutcome:
        """Translate terminal publication failure consistently for implementation Flows."""
        outcome = self._outcome or EndpointOutcome()
        outcome.exit_code = EXIT_ERROR
        outcome.detail["progress_error"] = str(error)
        if not outcome.report_text:
            outcome.report_text = f"{self.flow}: progress publication failed: {error}"
        return outcome

    def _publish_terminal(self, phase: str) -> None:
        self._publish(self.current_results, self.baseline_results, phase, self.baseline_ref, True)


def target_report_slug(target: str) -> str:
    """Return a filesystem-safe, collision-resistant Target selector."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", target).strip(".") or "target"
    if safe == target:
        return safe
    digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:8]
    return f"{safe}-{digest}"


def target_report_path(flow: str, target: str, report_dir: Path) -> Path:
    """Return the stable compatibility path for one implementation target."""
    if flow not in {"synth", "fpga"}:
        raise ValueError(f"unsupported implementation flow: {flow}")
    return report_dir / f"{flow}_{target_report_slug(target)}.json"


def _publish_json(path: Path, payload: Mapping[str, Any]) -> None:
    text = json.dumps(payload, indent=2)
    atomic_write_text(path, text, mode=None, durability=Durability.NONE)


def _published_canonical(
    report: ImplementationReport,
    publisher: ImplementationPublisher,
    invocation_path: Path | None,
    stable_path: Path,
) -> dict[str, Any]:
    canonical = report.canonical
    source_artifacts = canonical.get("artifacts", {})
    published: dict[str, Any] = {
        "report": posix_relpath(invocation_path or stable_path, publisher.work_dir)
    }
    if isinstance(source_artifacts, dict):
        dirs = source_artifacts.get("live_dirs", source_artifacts.get("dirs"))
        if isinstance(dirs, dict) and dirs:
            published["live_dirs"] = copy.deepcopy(dirs)
        log = source_artifacts.get("log")
        if isinstance(log, str) and log:
            published["log"] = log
    canonical["artifacts"] = published
    return canonical


def _validate_numbered_log(artifacts: dict[str, Any], publisher: ImplementationPublisher) -> None:
    log = artifacts.get("log")
    if not isinstance(log, str) or not log:
        return
    source = publisher.work_dir / log
    invocation_dir = publisher.invocation_dir
    if invocation_dir is None:
        return
    try:
        source.resolve().relative_to(invocation_dir.resolve())
    except ValueError:
        artifacts.pop("log", None)
        return
    if not source.is_file() or source.is_symlink():
        artifacts.pop("log", None)


def _validate_numbered_logs(
    payload: dict[str, Any], publisher: ImplementationPublisher, invocation_path: Path | None
) -> None:
    if invocation_path is None:
        return
    implementation = payload[ENVELOPE_KEY]
    artifacts = implementation.get("artifacts", {})
    if isinstance(artifacts, dict):
        _validate_numbered_log(artifacts, publisher)
    comparison = implementation.get("comparison")
    baseline = comparison.get("baseline") if isinstance(comparison, dict) else None
    baseline_artifacts = baseline.get("artifacts") if isinstance(baseline, dict) else None
    if isinstance(baseline_artifacts, dict):
        _validate_numbered_log(baseline_artifacts, publisher)


@dataclass(frozen=True)
class ImplementationPublisher:
    """Publish target evidence and progress behind one filesystem interface."""

    work_dir: Path
    report_dir: Path | None
    invocation_dir: Path | None

    def publish_report(
        self, report: ImplementationReport, legacy_payload: Mapping[str, Any]
    ) -> PublishedReport:
        """Atomically publish immutable evidence, then its stable alias."""
        if self.report_dir is None:
            return PublishedReport(None, None, report.envelope(legacy_payload))
        flow = str(report.canonical["identity"]["flow"])
        stable = target_report_path(flow, report.target, self.report_dir)
        invocation = self._invocation_path(report.target)
        canonical = _published_canonical(report, self, invocation, stable)
        payload = copy.deepcopy(dict(legacy_payload))
        legacy_artifacts = payload.get("artifacts")
        if isinstance(legacy_artifacts, dict):
            legacy_artifacts["report"] = posix_relpath(invocation or stable, self.work_dir)
            if "dirs" in legacy_artifacts:
                legacy_artifacts["live_dirs"] = legacy_artifacts.pop("dirs")
        payload[ENVELOPE_KEY] = canonical
        _validate_numbered_logs(payload, self, invocation)
        if invocation is not None:
            _publish_json(invocation, payload)
        _publish_json(stable, payload)
        return PublishedReport(stable, invocation, payload)

    def publish_progress(self, progress: ImplementationProgress) -> Path | None:
        """Atomically checkpoint the common live implementation-matrix shape."""
        if self.invocation_dir is None:
            return None
        payload = self._progress_payload(progress)
        path = self.invocation_dir / "progress.json"
        write_progress_json(path, payload)
        return path

    def _invocation_path(self, target: str) -> Path | None:
        if self.invocation_dir is None:
            return None
        return self.invocation_dir / "targets" / f"{target_report_slug(target)}.json"

    @staticmethod
    def _progress_payload(progress: ImplementationProgress) -> dict[str, Any]:
        if progress.complete != (progress.phase in {"complete", "aborted", "superseded"}):
            raise ValueError("implementation progress complete and phase disagree")
        payload = progress_document(
            flow=progress.flow,
            run_id=progress.run_id,
            phase=progress.phase,
            targets=progress.targets,
            completed_targets=progress.completed_targets,
            detail={},
            extra={
                "baseline_completed_targets": list(progress.baseline_completed_targets),
                ENVELOPE_KEY: {
                    "schema_version": SCHEMA_VERSION,
                    "results": {
                        target: report.mcp_entry() for target, report in progress.reports.items()
                    },
                },
            },
        )
        if progress.baseline_ref:
            payload["baseline_ref"] = progress.baseline_ref
        return payload


def read_implementation_baseline(
    invocation_dir: Path, *, flow: str, target: str, run_id: str
) -> dict[str, Any] | None:
    """Read and validate the published per-target baseline payload, or ``None`` if absent/invalid."""
    if flow not in IMPLEMENTATION_FLOWS:
        return None
    path = invocation_dir / "targets" / f"{target_report_slug(target)}.json"
    try:
        document = require_dict(json.loads(path.read_text(encoding="utf-8")), field="report")
        canonical = require_dict(document.get(ENVELOPE_KEY), field=ENVELOPE_KEY)
        return extract_implementation_baseline(
            canonical, expected_flow=flow, expected_target=target, expected_run_id=run_id
        )
    except (OSError, ValueError):
        return None
