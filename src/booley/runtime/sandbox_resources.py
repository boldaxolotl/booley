"""Diagnostic owner for the Sandbox's runtime marker, admission store and resource limits.

Takes a typed request and returns a :class:`DiagnosticReport`; the caller (Doctor)
only renders it. The owner knows nothing of Doctor, CLI orchestration or
rendering. It decides five things in one report: whether runtime detection in
the Sandbox is authoritative (``BOOLEY_CONTAINER=1``), whether the Memory
Reservation store accepts claims, whether ``[sandbox].memory`` is set and in
effect, whether ``[sandbox].swap`` is one the Docker host can back, and whether
every licensed EDA tool in use has a Seat Cap.

Permitted effects: reads ``BOOLEY_CONTAINER``, the venue through
``runtime_context``, the cgroup memory limit through ``resource_policy`` and
``/proc/meminfo``; probes the slot store with ``SlotStore.probe_writable``, which
creates the store when it is missing. It never repairs a finding and never
issues a Runtime.
"""

from __future__ import annotations

import mmap
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.audit import resource_policy
from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.config.flow_enablement import flow_enabled_from_config
from booley.config.jobs import SeatCapError, parse_seat_caps, seat_cap_fix
from booley.runtime import runtime_context
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS

__all__ = ["RUNTIME_MARKER_FIX", "SandboxResourcesRequest", "inspect_sandbox_resources"]

# Both runtime-marker failures share one fix: the marker is baked by
# the sandbox image build, and the derived-image drift gotcha means the base
# rebuild alone silently leaves per-project images stale.
RUNTIME_MARKER_FIX = (
    f"the image predates the Sandbox runtime marker; recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}"
)

_HAND_WRITTEN_MARKER_FIX = (
    "set BOOLEY_CONTAINER=1 in this Sandbox's devcontainer spec (containerEnv), "
    "then rebuild the Sandbox"
)
_MEMORY_DRIFT_FIX = f"recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}"
_PROC_MEMINFO = Path("/proc/meminfo")


@dataclass(frozen=True, slots=True)
class SandboxResourcesRequest:
    """Inputs of the Sandbox resource checks of one Doctor run."""

    # The Sandbox Project's parsed booley.toml; None when there is no valid project config.
    booley_toml: Mapping[str, Any] | None
    # Whether the Project asks Doctor to cover the FPGA axis (a Doctor Target or a [flows.fpga] table).
    fpga_covered: bool = False


def inspect_sandbox_resources(request: SandboxResourcesRequest) -> DiagnosticReport:
    """Check the runtime marker, slot store, memory, swap and Seat Caps, in that order."""
    findings = Findings()
    _check_runtime_location(findings)
    _check_slot_store_writable(findings)
    _check_sandbox_memory(request.booley_toml, findings)
    _check_sandbox_swap(request.booley_toml, findings)
    _check_seat_caps(request, findings)
    return findings.report()


def _licensed_tools_in_use(
    request: SandboxResourcesRequest, booley_toml: Mapping[str, Any]
) -> tuple[str, ...]:
    """The licensed EDA tools Booley would run for the Project: Vivado, when it provisions it.

    Booley provisions Vivado when the FPGA Flow is enabled and ``[eda.vivado]``
    is declared; a Project that asks Doctor to cover the FPGA axis also uses it.
    """
    eda = booley_toml.get("eda")
    declared = isinstance(eda, dict) and "vivado" in eda
    if flow_enabled_from_config("fpga", booley_toml) and (declared or request.fpga_covered):
        return ("vivado",)
    return ()


def _check_seat_caps(request: SandboxResourcesRequest, findings: Findings) -> None:
    """ADR 0087: every licensed EDA tool in use needs a Seat Cap.

    Only the user knows how many licence seats they own, so this never writes a
    value: a missing Seat Cap FAILs with the entry to add. A malformed
    ``[jobs.seats]`` is the schema audit's finding, not a second one here.
    """
    booley_toml = request.booley_toml
    if booley_toml is None:
        return
    try:
        caps = parse_seat_caps(booley_toml)
    except SeatCapError:
        return
    for tool in _licensed_tools_in_use(request, booley_toml):
        if tool in caps:
            findings.pass_(f"Seat Cap: {tool} = {caps[tool]}")
        else:
            findings.fail(
                f"{tool} has no Seat Cap: every licensed EDA tool the Project uses needs one",
                f"add {seat_cap_fix(tool)} to booley.toml; only you know how many seats you own",
            )


def _check_sandbox_memory(booley_toml: Mapping[str, Any] | None, findings: Findings) -> None:
    """ADR 0087: ``[sandbox].memory`` sizes the Memory Budget Jobs are admitted against.

    Unset, the budget falls back to the installed memory, which an agent and the
    Jobs then share. Doctor WARNs when ASIC synthesis or FPGA implementation is
    enabled (Project Setup sizes the value from their peaks) and NOTEs otherwise.
    Set, Doctor compares it with the live limit the Memory Budget reads.
    """
    if booley_toml is None:
        findings.skip("sandbox memory skipped - no valid project config")
        return
    mem_str = resource_policy.configured_sandbox_memory(booley_toml)
    if not mem_str:
        message = "[sandbox].memory is unset: the Memory Budget falls back to installed memory"
        fix = 'set [sandbox] memory = "<size>" (booley resources shows Job peaks)'
        if _implementation_flow_enabled(booley_toml):
            findings.warn(message, fix, check_id="sandbox.memory-unset")
        else:
            findings.note(message, fix)
        return
    limit = resource_policy.parse_memory_limit(mem_str)
    assert limit is not None
    _check_live_sandbox_memory(mem_str, limit, findings)


def _implementation_flow_enabled(booley_toml: Mapping[str, Any]) -> bool:
    """Whether ``booley.toml`` has a ``[flows.synth]`` or ``[flows.fpga]`` table not set ``enabled = false``."""
    from booley.core.boundary import as_dict

    flows = as_dict(booley_toml.get("flows"), default={}) or {}
    return any(
        name in flows and flow_enabled_from_config(name, booley_toml) for name in ("synth", "fpga")
    )


def _check_live_sandbox_memory(mem_str: str, configured: int, findings: Findings) -> None:
    """Compare ``[sandbox].memory`` with the limit the running Sandbox has.

    The kernel stores the limit in whole pages, so the comparison is in pages. A
    Sandbox Booley did not create never gets the setting applied, so there a
    difference is a NOTE with no recreate advice.
    """
    live = resource_policy.cgroup_memory_limit_bytes()
    if live is not None and live // mmap.PAGESIZE == configured // mmap.PAGESIZE:
        findings.pass_(
            f"[sandbox].memory = {resource_policy.format_memory(live)}: "
            "the Sandbox's memory limit, which sizes the Memory Budget"
        )
    elif runtime_context.in_hand_written_sandbox():
        own = (
            "uses installed memory"
            if live is None
            else f"uses this Sandbox's own memory limit of {resource_policy.format_memory(live)}, set by its devcontainer spec"
        )
        findings.note(
            f"[sandbox] memory = {mem_str!r} cannot be applied in this Sandbox, which Booley "
            f"did not create: the Memory Budget {own}"
        )
    elif live is None:
        findings.warn(
            f"[sandbox] memory = {mem_str!r} is not in effect: the Sandbox has no readable "
            "memory limit, so the Memory Budget falls back to installed memory",
            _MEMORY_DRIFT_FIX,
            check_id="sandbox.memory-drift",
        )
    else:
        findings.warn(
            f"[sandbox] memory = {mem_str!r} is not in effect: the Sandbox's memory limit is "
            f"still {resource_policy.format_memory(live)}, and the Memory Budget comes from it",
            _MEMORY_DRIFT_FIX,
            check_id="sandbox.memory-drift",
        )


def _read_host_memory() -> tuple[resource_policy.HostMemory | None, str]:
    """The Docker host's memory and swap, or ``None`` and why it cannot be read.

    Inside the Sandbox ``/proc/meminfo`` is the Docker host's already.
    """
    try:
        text = _PROC_MEMINFO.read_text(encoding="utf-8")
        return resource_policy.parse_meminfo(text), ""
    except (OSError, ValueError) as exc:
        return None, f"cannot read /proc/meminfo: {exc}"


def _check_sandbox_swap(booley_toml: Mapping[str, Any] | None, findings: Findings) -> None:
    """ADR 0087: warn when ``[sandbox].swap`` asks for swap the Docker host cannot back.

    Checks the allowance issuance writes (``memory_swap_limit``), so a current
    Sandbox specification and this check agree; a stale one is the drift WARN.
    """
    check_id = "sandbox.swap-unbacked"
    if booley_toml is None:
        findings.skip("sandbox swap skipped - no valid project config")
        return
    mem_str = resource_policy.configured_sandbox_memory(booley_toml)
    if not mem_str:
        findings.skip("sandbox swap skipped - no swap limit without a parseable [sandbox].memory")
        return
    memory = resource_policy.parse_memory_limit(mem_str)
    assert memory is not None
    if runtime_context.in_hand_written_sandbox():
        findings.skip(
            "sandbox swap skipped - Booley did not create this Sandbox, so [sandbox].swap is not applied here"
        )
        return
    swap_str = resource_policy.configured_sandbox_swap(booley_toml)
    host, why = _read_host_memory()
    if host is None:
        findings.skip(f"sandbox swap skipped - the Docker host's swap is unknown: {why}")
        return
    swap = resource_policy.sandbox_swap_bytes(mem_str, swap_str, host.swap_bytes)
    assert swap is not None
    fmt = resource_policy.format_memory
    if swap > host.swap_bytes:
        findings.warn(
            f"[sandbox].swap = {fmt(swap)} is more than the {fmt(host.swap_bytes)} of swap "
            "the Docker host has",
            'lower [sandbox].swap ("0" disables swap) or add host swap, '
            "then run `booley session refresh`",
            check_id=check_id,
        )
    elif memory + swap > host.memory_bytes + host.swap_bytes:
        findings.warn(
            f"[sandbox].memory + swap = {fmt(memory + swap)} is more than the "
            f"{fmt(host.memory_bytes + host.swap_bytes)} of memory plus swap the Docker host has",
            "lower [sandbox].memory or [sandbox].swap, then run `booley session refresh`",
            check_id=check_id,
        )
    else:
        findings.pass_(f"[sandbox].swap: the Sandbox may swap up to {fmt(swap)} beyond its memory")


def _check_runtime_location(findings: Findings) -> None:
    """Runtime detection inside the Sandbox must be authoritative."""
    if os.environ.get("BOOLEY_CONTAINER") == "1":
        findings.pass_("BOOLEY_CONTAINER=1 set (authoritative runtime detection)")
    else:
        fix = (
            _HAND_WRITTEN_MARKER_FIX
            if runtime_context.in_hand_written_sandbox()
            else RUNTIME_MARKER_FIX
        )
        findings.warn(
            f"container detected only via the /.dockerenv fallback — "
            f"BOOLEY_CONTAINER=1 is missing; {fix}",
            check_id="sandbox.runtime-marker",
        )


def _check_slot_store_writable(findings: Findings) -> None:
    """The shared admission store must accept claims."""
    from booley.runtime import job_slots

    root = job_slots.slots_dir()
    if root is None:
        findings.fail(
            "Memory Reservation store root unresolvable (no Booley Directory) — Job admission cannot arbitrate",
            "run doctor from the project workspace or set BOOLEY_DIR",
        )
        return
    try:
        job_slots.SlotStore(root).probe_writable()
    except ValueError as exc:
        findings.fail(
            f"Memory Reservation store database invalid: {root} ({exc})",
            f"inspect or remove the corrupt admission database under {root} once no Jobs are running",
        )
        return
    except OSError as exc:
        findings.fail(
            f"Memory Reservation store root not writable: {root} ({exc})",
            f"fix ownership/permissions on {root}",
        )
        return
    findings.pass_(f"Memory Reservation store root writable: {root}")
