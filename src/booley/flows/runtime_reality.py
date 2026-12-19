"""Flow runtime-reality inspection: is each Flow's EDA binary in the Sandbox?

Takes a frozen :class:`FlowRuntimeInspectionRequest` and returns a
:class:`DiagnosticReport`; the caller (Doctor) only renders it. The owner
knows nothing of Doctor, CLI orchestration or rendering. The FPGA
Implementation Flow's Vivado startup probe is owned by
``booley.flows.fpga.vivado_startup``; the caller routes that Flow there.

Permitted effects: builds a :class:`TargetCatalog` (reads the Project's
``.core`` files) and calls ``shutil.which`` once per distinct binary, in place
in the current Sandbox. Runs no process and writes nothing.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.runtime.sandbox_apply import in_sandbox_steps
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import LINT_EDA_TOOL_FAMILIES, FuseSocError

__all__ = ["FlowRuntimeInspectionRequest", "inspect_flow_runtime_reality"]

# EDA tool family (after LINT_EDA_TOOL_FAMILIES) -> executable probed in the Sandbox.
_EDA_TOOL_BINARIES = {
    "verilator": "verilator",
    "icarus": "iverilog",
    "yosys": "yosys",
    "vivado": "vivado",
    "verible": "verible-verilog-lint",
}


@dataclass(frozen=True, slots=True)
class FlowRuntimeInspectionRequest:
    """Inputs of one Flow's runtime probes, shared with the FPGA Vivado owner."""

    flow_name: str
    targets: tuple[str, ...]
    project_root: Path


def inspect_flow_runtime_reality(request: FlowRuntimeInspectionRequest) -> DiagnosticReport:
    """Probe every selected Target's EDA binary in the Sandbox."""
    findings = Findings()
    for binary in _runtime_probe_binaries(request):
        _check_session_binary(request, binary, findings)
    return findings.report()


def _runtime_probe_binaries(request: FlowRuntimeInspectionRequest) -> list[str]:
    """Return the distinct runtime executables required by selected Targets."""
    binaries: list[str] = []
    try:
        catalog = TargetCatalog.build(request.project_root)
    except FuseSocError:
        return binaries
    for target in request.targets:
        try:
            handle = catalog.select(target)
        except FuseSocError:
            continue
        eda_tool = handle.eda_tool or ""
        family = LINT_EDA_TOOL_FAMILIES.get(eda_tool, eda_tool)
        binary = _EDA_TOOL_BINARIES.get(family.lower())
        if binary and binary not in binaries:
            binaries.append(binary)
    return binaries


def _check_session_binary(
    request: FlowRuntimeInspectionRequest, binary: str, findings: Findings
) -> None:
    """PASS/FAIL on *binary* being on the Sandbox PATH."""
    flow_name = request.flow_name
    if shutil.which(binary):
        findings.pass_(f"{flow_name}: '{binary}' on the Sandbox PATH")
    else:
        findings.fail(
            f"{flow_name}: '{binary}' is not on this container's PATH", _bake_fix(binary)
        )


def _bake_fix(binary: str) -> str:
    """Name how to bake *binary* into the Sandbox Image and recreate the Sandbox.

    Plain ``booley init`` rebuilds an image whose build inputs changed, which
    baking a binary does, so no ``--force`` is needed.
    """
    return f"bake {binary} into the Sandbox Image, then recreate the Sandbox: {in_sandbox_steps()}"
