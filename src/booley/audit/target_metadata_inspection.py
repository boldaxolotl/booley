"""Target metadata diagnostics: the rules Doctor renders, owned next to the .core audit.

A Doctor-selected Target is checked for a Flow it cannot drive, a retired synth
recipe option and a ``flow_options.defines`` key no Flow applies. The module is
Target-context code: the dependency contract lets it import no Flow or Runtime.

The owner takes a typed request and returns a :class:`DiagnosticReport`; the
caller decides how to render it. It reads ``.core`` files and writes nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.core.boundary import as_dict
from booley.fusesoc import core_discovery
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle, flow_can_drive
from booley.targets.recipe_migrations import retired_option_message


@dataclass(frozen=True)
class TargetMetadataInspectionRequest:
    """The Project Root and its selectable Targets for the metadata rules."""

    project_root: Path
    #: Each selectable Target once (the first handle per name).
    targets: tuple[TargetHandle, ...]


def doctor_target_incompatibility(
    target: str, flow_name: str, handle: TargetHandle
) -> tuple[str, str] | None:
    """Return the diagnostic for an invalid Doctor Target/Flow pairing."""
    if flow_name in handle.drivable_by:
        return None
    return (
        f"Target {target!r} selects incompatible Doctor Flow {flow_name!r} "
        f"(CAPI2 flow={handle.flow or '?'}, EDA tool={handle.eda_tool or '?'})",
        f"remove {flow_name!r} from flow_options.booley.doctor or fix the "
        "Target's `flow` and `flow_options.tool` fields",
    )


def inspect_target_metadata(request: TargetMetadataInspectionRequest) -> DiagnosticReport:
    """Check Target declarations that do not need source partitions."""
    findings = Findings()
    handles = TargetCatalog.build(request.project_root).list(include_rejected=True)
    _inspect_doctor_compatibility(handles, findings)
    _inspect_synth_recipe_migrations(request.targets, findings)
    _inspect_flow_option_defines(handles, findings)
    return findings.report()


def _flow_options(handle: TargetHandle) -> dict[str, object] | None:
    """The Target's ``flow_options`` mapping; None when its ``.core`` is unreadable.

    The owning core audit reports unreadable declarations.
    """
    try:
        document = core_discovery.read_core(handle.core_file)
    except FuseSocError:
        return None
    targets = as_dict(document.get("targets"), default={}) or {}
    target = as_dict(targets.get(handle.name), default={}) or {}
    return as_dict(target.get("flow_options"), default={}) or {}


def _inspect_doctor_compatibility(handles: Sequence[TargetHandle], findings: Findings) -> None:
    """Validate every explicit Doctor Target/Flow pairing."""
    selected = 0
    for handle in handles:
        for flow_name in handle.doctor_flows:
            selected += 1
            failure = doctor_target_incompatibility(handle.name, flow_name, handle)
            if failure:
                findings.fail(*failure)
    if selected:
        findings.pass_(f"Doctor Target matrix valid: {selected} Target/Flow pair(s)")
    else:
        findings.pass_("Doctor Target matrix is empty")


def _inspect_synth_recipe_migrations(
    targets: tuple[TargetHandle, ...], findings: Findings
) -> None:
    """Surface recipe fixes even when Sandbox resolution cannot reach the Flow.

    These advisories leave the Flow's existing rejection and exit code intact.
    """
    for handle in sorted(targets, key=lambda target: target.name):
        if not flow_can_drive("synth", handle):
            continue
        options = _flow_options(handle)
        if options is None:
            continue
        for key in ("timing_engine", "yosys", "openroad"):
            if key in options:
                findings.warn(
                    retired_option_message(key, f"Target {handle.name!r} flow_options"),
                    check_id="core.synth-recipe-migration",
                    subject=f"{handle.name}:{key}",
                )


def _inspect_flow_option_defines(handles: Sequence[TargetHandle], findings: Findings) -> None:
    """FAIL a Doctor-selected Target whose `flow_options` sets `defines`.

    No Flow applies the key, so it would be silently ignored. Presence is
    tested rather than truthiness so an empty value is caught too.
    """
    for handle in handles:
        if not handle.doctor_flows:
            continue
        options = _flow_options(handle)
        if options is not None and "defines" in options:
            findings.fail(
                f"Target {handle.identity!r} sets flow_options.defines, which no Flow applies "
                f"({handle.core_file.name})",
                "delete flow_options.defines and declare each define as a vlogdefine "
                "parameter on the Target",
            )
