"""Diagnostic owner for the Sandbox's own uid, EDA tools and Booley runtime payload.

Takes a typed request and returns a :class:`DiagnosticReport`; the caller (Doctor)
only renders it. The owner knows nothing of Doctor, CLI orchestration or
rendering. :func:`inspect_sandbox_payload` decides whether this Sandbox's user
owns the Booley Directory (or the host remaps ownership), whether each EDA tool
and the Booley runtime payload baked into the image runs, and whether the
checkout's lint Targets need the Verible binary too.
:func:`inspect_sandbox_cocotb` decides the same for cocotb; the caller says
whether a Cocotb Target exists.

Permitted effects: runs the image's tool commands with a 30 s bound, stats the
Booley Directory, reads the mount table through ``runtime_context`` and reads
the checkout's ``.core`` files through ``TargetCatalog``. It never repairs a
finding and never issues a Runtime.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.runtime import runtime_context
from booley.runtime.platform_paths import run_captured_bounded
from booley.targets.domain import LINT_EDA_TOOL_FAMILIES

__all__ = [
    "SandboxCocotbRequest",
    "SandboxPayloadRequest",
    "inspect_sandbox_cocotb",
    "inspect_sandbox_payload",
]

_COMMAND_TIMEOUT_S = 30
_REBUILD = "rebuild sandbox image"


@dataclass(frozen=True, slots=True)
class SandboxPayloadRequest:
    """Inputs of the Sandbox payload checks of one Doctor run."""

    # The Sandbox Project's Booley Directory; None when its project config is invalid.
    booley_dir: Path | None
    # The Sandbox Image name, the subject of the ``sandbox.uid-probe`` warning.
    image: str
    # The checkout whose Targets run in this Sandbox; None when its config is invalid.
    checkout: Path | None


@dataclass(frozen=True, slots=True)
class SandboxCocotbRequest:
    """Whether the checkout has a Cocotb Target, so the image needs cocotb."""

    cocotb_target: bool


def inspect_sandbox_payload(request: SandboxPayloadRequest) -> DiagnosticReport:
    """Check the uid, the EDA tools and the runtime payload, in that order."""
    findings = Findings()
    _check_sandbox_uid(request, findings)
    _check_command(findings, "verilator", ["verilator", "--version"], _REBUILD)
    _check_command(findings, "yosys", ["yosys", "-V"], _REBUILD)
    _check_command(findings, "iverilog", ["iverilog", "-V"], _REBUILD)
    _check_command(findings, "sv2v", ["sv2v", "--version"], _REBUILD)
    # Only a checkout whose .core files declare a Verible lint Target needs the binary:
    # an unconditional check would nag every project that does not use it.
    if _declares_verible_lint(request.checkout):
        _check_command(
            findings,
            "verible-verilog-lint (a .core lint Target selects verible)",
            ["verible-verilog-lint", "--version"],
            "rebuild the sandbox image — it predates Verible support",
        )
    _check_command(findings, "ripgrep", ["rg", "--version"], _REBUILD)
    _check_command(findings, "pdftotext", ["pdftotext", "-v"], _REBUILD)
    _check_command(findings, "pdftoppm", ["pdftoppm", "-v"], _REBUILD)
    # Two checks: the lookup callers use finds the native binary, and the `bwave` on
    # PATH, which a human types, answers `gui`. An image built before the binary
    # gained `gui` fails the second while the first passes.
    _check_command(
        findings,
        "bwave binary (native)",
        [
            "python3",
            "-c",
            "from booley.runtime.paths import native_bwave_binary as n; raise SystemExit(0 if n() else 1)",
        ],
        _REBUILD,
    )
    _check_command(
        findings,
        "`bwave gui` runs from PATH",
        ["bwave", "gui", "--help"],
        "rebuild the sandbox image — its bwave on PATH has no `gui` command",
    )
    _check_command(
        findings, "booley package in container", ["python3", "-c", "import booley"], _REBUILD
    )
    return findings.report()


def inspect_sandbox_cocotb(request: SandboxCocotbRequest) -> DiagnosticReport:
    """Check cocotb in the image, only for a checkout with a Cocotb Target."""
    findings = Findings()
    # Only a project with a Cocotb Target needs cocotb in the image: the vanilla
    # SV project is never faulted for it.
    if request.cocotb_target:
        _check_command(
            findings,
            "cocotb in container (a Cocotb Target exists)",
            ["cocotb-config", "--version"],
            "sandbox image predates cocotb support — rebuild the sandbox image",
        )
    return findings.report()


def _check_sandbox_uid(request: SandboxPayloadRequest, findings: Findings) -> None:
    """Compare this Sandbox user's uid with the .booley owner, in place.

    A VM-backed host (Docker Desktop, Podman machine) shares the Booley Directory
    through a filesystem that remaps ownership, so a mismatch there means nothing
    and adds no row. On a native bind mount every mismatch FAILs. The fix names
    the owner's uid: here ``os.getuid()`` is the container user, not the host user.
    """
    booley_dir = request.booley_dir
    if booley_dir is None or not hasattr(os, "getuid"):
        return

    def warn(message: str) -> None:
        findings.warn(message, check_id="sandbox.uid-probe", subject=request.image)

    uid = os.getuid()
    try:
        owner_uid = booley_dir.stat().st_uid
    except OSError as exc:
        warn(f"could not stat {booley_dir}: {exc}")
        return
    if uid == owner_uid:
        findings.pass_(f"container agent uid {uid} matches .booley owner")
        return
    remapped = runtime_context.remaps_ownership(booley_dir)
    if remapped is None:
        warn(
            "could not read this Sandbox's mount table to tell whether the host remaps "
            "bind-mount ownership"
        )
        return
    if remapped:
        return
    findings.fail(
        f"container agent uid {uid} != .booley owner uid "
        f"{owner_uid}; bind-mounted files are unwritable in the sandbox",
        f"rebuild the sandbox image with the agent user pinned to host uid {owner_uid}",
    )


def _declares_verible_lint(checkout: Path | None) -> bool:
    """True when some ``.core`` lint Target of *checkout* selects the Verible EDA tool.

    A cheap ``.core`` YAML read (no subprocess), the same enumeration the Booley
    Flows' ``--target`` validation drives off.
    """
    if checkout is None:
        return False
    try:
        # Lazy: the catalog pulls in fusesoc and PyYAML, which the bare-host CI runners
        # (requirements-runners.txt) do not install but import this package without.
        from booley.targets.catalog import TargetCatalog

        handles = TargetCatalog.build(checkout).list(include_rejected=True)
    except Exception:  # noqa: BLE001 — unreadable .core files are their own doctor findings
        return False
    return any(
        "lint" in handle.drivable_by
        and LINT_EDA_TOOL_FAMILIES.get(handle.eda_tool or "") == "verible"
        for handle in handles
    )


def _check_command(findings: Findings, description: str, cmd: list[str], fix: str) -> None:
    """PASS when *cmd* exits zero, else FAIL with *fix*; verbose output adds its first line."""
    try:
        result = run_captured_bounded(cmd, timeout=_COMMAND_TIMEOUT_S)
        if result.returncode == 0:
            findings.pass_(description)
            if result.stdout.strip():
                findings.detail(f"    {result.stdout.strip().splitlines()[0]}")
        else:
            findings.fail(description, fix)
    except (subprocess.SubprocessError, OSError):
        findings.fail(f"{description} (timeout/error)", fix)
