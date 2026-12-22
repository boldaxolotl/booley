"""Yosys Target diagnostics: the arch rule Doctor renders, owned by the synth Flow.

edalize's Yosys backend requires ``flow_options.arch`` (it selects the
``synth_<arch>`` pass); a ``.core`` that drops it is valid CAPI2 and passes
enumeration, then fails only at ``--deep`` resolution with the opaque
``yosys requires tool option 'arch'``.

The owner takes a typed request and returns a :class:`DiagnosticReport`; the
caller decides how to render it. It reads ``.core`` files and writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.fusesoc import core_discovery
from booley.targets.domain import FuseSocError, TargetHandle


@dataclass(frozen=True)
class YosysTargetArchRequest:
    """Selectable Targets for the Yosys arch rule."""

    #: Each selectable Target once; the owner picks the Yosys ones.
    targets: tuple[TargetHandle, ...]


def inspect_yosys_target_arch(request: YosysTargetArchRequest) -> DiagnosticReport:
    """Warn when a Yosys synth Target omits the mandatory ``flow_options.arch``.

    A warn (not fail): the ``.core`` is structurally sound and Booley's own
    synth script overrides the pass, but the field must be present for edalize
    to configure. Reads flow_options host-side.
    """
    findings = Findings()
    yosys_targets = sorted(
        (target for target in request.targets if (target.eda_tool or "").lower() == "yosys"),
        key=lambda target: target.name,
    )
    for target in yosys_targets:
        try:
            document = core_discovery.read_core(target.core_file)
        except FuseSocError:
            continue
        if core_discovery.core_target_flow_option(document, target.name, "arch"):
            findings.pass_(f"synth Target '{target.name}' (yosys) declares flow_options.arch")
        else:
            findings.warn(
                f"synth Target '{target.name}' (yosys) has no flow_options.arch — "
                "edalize's yosys backend requires it and --deep resolution will "
                "fail with \"yosys requires tool option 'arch'\"; add e.g. "
                "flow_options: {tool: yosys, arch: xilinx}",
                check_id="core.yosys-arch-missing",
                subject=target.name,
            )
    return findings.report()
