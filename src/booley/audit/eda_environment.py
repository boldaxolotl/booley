"""Typed EDA environment probes of the Sandbox Image this Sandbox runs."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass

from booley.audit.contracts import CommandRunner
from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Severity

RISCV_IMAGE_FIX = "run booley bootstrap --update on the host, then refresh the Project Sandbox"
RISCV_DOC_FILES = (
    "INDEX.md",
    "riscv-abi.pdf",
    "riscv-debug-specification.pdf",
    "riscv-isa-unprivileged.html",
    "riscv-isa-privileged.html",
    "riscv-isa-unprivileged.pdf",
    "riscv-isa-privileged.pdf",
)


@dataclass(frozen=True, slots=True)
class ContainerProbe:
    """One required tool or artifact probe inside an EDA image."""

    description: str
    command: tuple[str, ...]


def riscv_probe_specs() -> tuple[ContainerProbe, ...]:
    """Required tools and offline documents advertised by the RISC-V image."""
    documents = (
        "sh",
        "-c",
        'test -n "$BOOLEY_RISCV_DOCS" || exit 1; '
        'for name in "$@"; do test -s "$BOOLEY_RISCV_DOCS/$name" || exit 1; done',
        "sh",
        *RISCV_DOC_FILES,
    )
    return (
        ContainerProbe("riscv32-unknown-elf-gcc", ("riscv32-unknown-elf-gcc", "--version")),
        ContainerProbe("riscv64-unknown-elf-gcc", ("riscv64-unknown-elf-gcc", "--version")),
        ContainerProbe("srec_cat (srecord)", ("sh", "-c", "command -v srec_cat")),
        ContainerProbe("spike (riscv-isa-sim)", ("sh", "-c", "command -v spike")),
        ContainerProbe("pdftotext (poppler-utils)", ("pdftotext", "-v")),
        ContainerProbe("RISC-V offline specs complete at $BOOLEY_RISCV_DOCS", documents),
    )


def audit_riscv_toolchain_in_place(flavor: str | None, *, run: CommandRunner) -> DiagnosticReport:
    """Probe this Sandbox's own RISC-V promises when its flavor marker opts in."""
    if flavor != "riscv":
        return DiagnosticReport()
    return DiagnosticReport(tuple(_run_probe(probe, run) for probe in riscv_probe_specs()))


def _run_probe(probe: ContainerProbe, run: CommandRunner) -> DiagnosticFinding:
    try:
        result = run(list(probe.command), timeout=30)
    except (subprocess.SubprocessError, OSError):
        return DiagnosticFinding(
            Severity.FAIL, f"{probe.description} (timeout/error)", RISCV_IMAGE_FIX
        )
    if result.returncode == 0:
        return DiagnosticFinding(Severity.PASS, probe.description)
    return DiagnosticFinding(Severity.FAIL, probe.description, RISCV_IMAGE_FIX)
