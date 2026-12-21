"""Snapshot source/build provenance before native coverage execution."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from .coverage_invocation import CoverageTargetPlan

from booley.flows.sim.build_session import project_compile_surface
from booley.flows.sim.coverage_json import COVERAGE_RECORD_FINGERPRINT_JSON, content_digest
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetInspection


class CoverageSourceDriftError(ValueError):
    """A coverage Target's compile input changed between Preflight and its build."""

    def __init__(self, what: str, path: str) -> None:
        super().__init__(
            f"Coverage {what} changed after Preflight, before its coverage build compiled: "
            f"{path}. Rerun the coverage run."
        )
        #: The changed path, project-relative POSIX when inside the Project.
        self.path = path


def coverage_digest(value: object) -> str:
    """Fingerprint canonical JSON data independently of mapping order."""
    return content_digest(COVERAGE_RECORD_FINGERPRINT_JSON.encode(value))


def coverage_source_closure(inspection: TargetInspection) -> dict[str, list[dict[str, str]]]:
    root = inspection.handle.project_root.resolve()
    closure: dict[str, list[dict[str, str]]] = {"rtl": [], "testbench": []}
    for item in sorted(inspection.inputs, key=lambda item: item.path):
        path = (root / item.path).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"Coverage source is outside the producing repository: {item.path}")
        category = "testbench" if "tb" in item.tags else "rtl"
        closure[category].append(
            {"path": Path(item.path).as_posix(), "sha256": content_digest(path.read_bytes())}
        )
    return closure


def validate_coverage_sources(plan: CoverageTargetPlan) -> None:
    """Refuse a coverage build whose inputs are not the ones Preflight fingerprinted.

    Called just before and just after the build, so it compares the live tree with
    what the build is about to compile or just compiled: each RTL and testbench
    source, the Target definition, and the whole compile surface (every input and
    the ``.core`` files of the dependency closure).
    """
    for category in ("rtl", "testbench"):
        for record in cast(tuple[Mapping[str, str], ...], plan.source_closure[category]):
            try:
                content = (plan.handle.project_root / record["path"]).read_bytes()
            except OSError as exc:
                raise CoverageSourceDriftError("source", record["path"]) from exc
            if content_digest(content) != record["sha256"]:
                raise CoverageSourceDriftError("source", record["path"])
    core_path = _core_path(plan)
    try:
        current = coverage_digest(
            {"core": plan.handle.core_file.read_text(), "identity": plan.handle.identity}
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise CoverageSourceDriftError("Target definition", core_path) from exc
    if current != plan.target_fingerprint:
        raise CoverageSourceDriftError("Target definition", core_path)
    _validate_compile_surface(plan, core_path)


def _core_path(plan: CoverageTargetPlan) -> str:
    core = plan.handle.core_file
    root = plan.handle.project_root.resolve()
    return core.relative_to(root).as_posix() if core.is_relative_to(root) else str(core)


def _validate_compile_surface(plan: CoverageTargetPlan, core_path: str) -> None:
    try:
        # A fresh catalog: any ``.core`` edit makes the Preflight handle foreign.
        catalog = TargetCatalog.build(plan.handle.project_root)
        handle = catalog.select(plan.handle.identity, for_flow="sim")
        current = project_compile_surface(catalog.compile_inputs(handle))
    except Exception as exc:
        raise CoverageSourceDriftError("Target definition", core_path) from exc
    for name in sorted({*current, *plan.compile_surface}):
        if current.get(name) != plan.compile_surface.get(name):
            path = name.partition(" -> ")[0]
            what = "Target definition" if path.endswith(".core") else "source"
            raise CoverageSourceDriftError(what, path)


def coverage_preflight_digest(plan: CoverageTargetPlan) -> str:
    """Identify what the compile-time check holds a Target's coverage build to."""
    return coverage_digest(
        {
            "source_closure": plan.source_closure,
            "target_definition": plan.target_fingerprint,
            "compile_surface": plan.compile_surface,
        }
    )
