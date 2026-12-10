"""core_security.py — structural ``.core`` security validation (ADR 0022 dec 21).

Enforces two deterministic structural rules on authored ``.core`` files:

- **Reject ``fpga`` implementation hooks** (decision 21): implementation Targets
  may use a privileged commercial-tool policy, so per-Target ``hooks:`` blocks
  are rejected at the design-description boundary.
- **Reject expr-params** (decision 8): an SV expression cannot be a faithful
  ``-G`` vlogparam, and Booley ships no expression evaluator.

The validator builds on the cheap, subprocess-free ``.core`` reader in
:mod:`booley.fusesoc.core_discovery` (``discover_cores`` / ``read_core``): it
parses the YAML to *validate* (reject implementation hooks and expr-params),
never to silently strip.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.fusesoc.core_discovery import core_target_eda_tool, discover_cores, read_core
from booley.targets import target_naming
from booley.targets.domain import FuseSocError

logger = logging.getLogger(__name__)

# CAPI2 per-target hook phases. A ``hooks:`` block maps any of these to a list of
# top-level ``scripts:`` names that run at that phase of the flow.
_HOOK_PHASES: tuple[str, ...] = ("pre_build", "post_build", "pre_run", "post_run")

# CAPI2's literal parameter datatypes. A ``parameters:`` entry declaring any *other*
# datatype (e.g. the migration artifact ``datatype: expr``) is an expr-param: it
# cannot become a faithful ``-G`` vlogparam, and Booley has no evaluator for it
# (decision 8). The legacy configs.toml ``{kind: expr}`` marker is rejected the same
# way, in case a hand-migration transcribed it verbatim into the ``.core``.
_CAPI2_PARAM_DATATYPES: frozenset[str] = frozenset({"bool", "file", "int", "real", "str"})


# ---------------------------------------------------------------------------
# Violations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CoreViolation:
    """One structural ``.core`` security-validation failure."""

    kind: str
    """Machine-readable category: ``fpga_hook`` | ``expr_param``."""

    core_file: Path
    """The ``.core`` that carries the offending section."""

    message: str
    """Human-facing explanation of the rule the ``.core`` breaks."""

    fix: str
    """The concrete ``.core`` change that clears the violation."""

    target: str | None = None
    """The Target the violation belongs to, when target-scoped (hooks); ``None``
    for core-level findings (expr-params)."""


# ---------------------------------------------------------------------------
# Per-check helpers
# ---------------------------------------------------------------------------


def _check_fpga_hooks(core_doc: Mapping[str, Any], core_file: Path) -> list[CoreViolation]:
    """Reject every hook declared on an FPGA implementation Target (decision 21).

    Sandboxes execute inside the container, never through a host-command
    broker.  The narrower rule remains because implementation hooks add
    uncontrolled side effects around a privileged commercial-tool policy. The
    same axis-first classification as ``flow_can_drive`` prevents a different
    resolution tool from bypassing this boundary.
    """
    targets = core_doc.get("targets")
    if not isinstance(targets, Mapping):
        return []
    violations: list[CoreViolation] = []
    for name, target in targets.items():
        if not isinstance(target, Mapping):
            continue
        eda_tool = core_target_eda_tool(core_doc, name)
        if not target_naming.fpga_intent(str(name), eda_tool):
            continue
        hooks = target.get("hooks")
        declared = _declared_hook_phases(hooks)
        if not declared:
            continue
        violations.append(
            CoreViolation(
                kind="fpga_hook",
                core_file=core_file,
                target=name,
                message=(
                    f"fpga Target (resolution tool '{eda_tool}') declares hooks "
                    f"({', '.join(declared)}); implementation hooks are rejected "
                    "at the design-description boundary."
                ),
                fix=(
                    f"delete `hooks:` from Target '{name}'; run that step from a "
                    "`generators:` entry or outside the .core"
                ),
            )
        )
    return violations


def _declared_hook_phases(hooks: Any) -> list[str]:
    """Return the hook phases a ``hooks:`` block actually populates."""
    if not isinstance(hooks, Mapping):
        return []
    return [
        phase
        for phase in _HOOK_PHASES
        if hooks.get(phase)  # truthy: a non-empty list of script names
    ]


def _check_expr_params(core_doc: Mapping[str, Any], core_file: Path) -> list[CoreViolation]:
    """Reject parameters that are not faithful literal vlogparams (decision 8)."""
    parameters = core_doc.get("parameters")
    if not isinstance(parameters, Mapping):
        return []
    violations: list[CoreViolation] = []
    for name, spec in parameters.items():
        datatype = _param_datatype(spec)
        if datatype is None or datatype in _CAPI2_PARAM_DATATYPES:
            continue
        violations.append(
            CoreViolation(
                kind="expr_param",
                core_file=core_file,
                message=(
                    f"parameter '{name}' declares datatype '{datatype}', which is "
                    "not a CAPI2 literal (bool/file/int/real/str). An HDL "
                    "expression cannot be a faithful -G vlogparam and Booley ships "
                    "no evaluator."
                ),
                fix=(
                    f"give parameter '{name}' a literal datatype (bool, file, int, "
                    "real or str) and the literal value as its default"
                ),
            )
        )
    return violations


def _param_datatype(spec: Any) -> str | None:
    """Return a parameter's declared datatype, or its legacy ``kind`` marker.

    A CAPI2 parameter is a ``{datatype, paramtype, default}`` mapping. A
    hand-migration of the legacy configs.toml ``{kind: expr}`` form is also
    caught: its ``kind`` is surfaced as the datatype so the expr-param check
    rejects it.
    """
    if not isinstance(spec, Mapping):
        return None
    datatype = spec.get("datatype")
    if isinstance(datatype, str) and datatype:
        return datatype
    kind = spec.get("kind")
    return str(kind) if kind else None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def validate_core(
    core_doc: Mapping[str, Any], *, core_file: Path | str | None = None
) -> list[CoreViolation]:
    """Validate one parsed ``.core`` against structural security rules (decision 21).

    Runs the two deterministic structural checks: reject ``fpga`` implementation
    hooks and reject expr-params. Returns the list of violations — empty means
    the ``.core`` passed.
    """
    cf = Path(core_file) if core_file is not None else Path("<unknown.core>")
    violations = _check_fpga_hooks(core_doc, cf)
    violations += _check_expr_params(core_doc, cf)
    return violations


def validate_project_cores(
    project_root: Path | str, *, audit_scope: Collection[Path] | None = None
) -> list[CoreViolation]:
    """Validate the authored ``.core`` files under *project_root* (decision 21).

    Discovers cores via :func:`core_discovery.discover_cores` (generated build
    trees skipped) and aggregates structural violations (``fpga_hook`` and
    ``expr_param``) across them.

    When *audit_scope* contains the catalog-computed dependency closure, the
    audit is restricted to those cores — on a multi-core repository an
    unreachable core's structural violation must not FAIL doctor (SETUP-19).
    With no seed Targets the closure is ``None`` and every discovered core is
    audited.
    """
    root = Path(project_root)
    selected = frozenset(audit_scope) if audit_scope is not None else None
    violations: list[CoreViolation] = []
    for core_file in discover_cores(root):
        if selected is not None and core_file not in selected:
            continue  # not reachable from any selectable Target — out of audit scope
        try:
            doc = read_core(core_file)
        except FuseSocError as exc:
            logger.debug("skipping unreadable .core %s: %s", core_file, exc)
            continue
        violations += validate_core(doc, core_file=core_file)
    return violations
