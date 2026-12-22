"""Simulation Target diagnostics: the setup and run directory rules Doctor renders.

A ``sim`` Target needs a tagged testbench fileset that stages at least one
file, and a literal ``[flows.sim].run_cwd`` must exist in every checkout.

The owner takes typed requests and returns :class:`DiagnosticReport` values; the
caller decides how to render them. It reads ``.core`` files and asks Git
read-only questions (``rev-parse``, ``ls-tree``); it writes nothing.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.flows.sim.config import (
    LITERAL_RUN_CWD_REMEDY,
    literal_run_cwd_problem,
    parse_run_cwd_template,
)
from booley.fusesoc import target_sources
from booley.fusesoc.target_sources import CoreSources
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle, flow_can_drive
from booley.targets.flow_names import config_section


@dataclass(frozen=True)
class SimTargetSetupRequest:
    """The Project Root and its selectable Targets for the sim setup rules."""

    project_root: Path
    #: Each selectable Target once; the owner picks the ones a sim Flow can drive.
    targets: tuple[TargetHandle, ...]


@dataclass(frozen=True)
class SimRunCwdRequest:
    """The Project Root and its parsed ``booley.toml`` for the run directory rule."""

    project_root: Path
    booley_toml: Mapping[str, Any]


def inspect_sim_target_setup(request: SimTargetSetupRequest) -> DiagnosticReport:
    """Run source-backed setup checks for every simulation Target."""
    findings = Findings()
    catalog = TargetCatalog.build(request.project_root)
    for handle in sorted(request.targets, key=lambda target: target.name):
        if not flow_can_drive("sim", handle):
            continue
        try:
            inspection = catalog.inspect(handle)
        except FuseSocError:
            continue  # malformed CAPI2 is already reported by the schema audit
        explicit = target_sources.explicit_target_sources(request.project_root, handle)
        inferred = sorted(
            item.path
            for item in inspection.inputs
            if item.file_type.lower() in {"cppsource", "csource"}
            and "tb" in item.tags
            and target_sources.canonical_project_path(request.project_root, item.path)
            not in explicit.tb_files
        )
        if inferred:
            findings.warn(
                f"sim Target '{handle.name}' untagged C/C++ harness files: "
                f"{', '.join(inferred)}; add tags:[tb] to their fileset",
                check_id="sim.harness-untagged",
                subject=handle.name,
            )
        if handle.flow != "sim":
            continue  # preserve legacy setup auditing while still warning on inferred roles
        _inspect_tb_staging(handle.name, explicit, findings)
    return findings.report()


def _inspect_tb_staging(name: str, sources: CoreSources, findings: Findings) -> None:
    """Fail a sim Target whose staged fileset carries no usable testbench.

    Two shapes of the same defect — a sim Target that cannot produce a
    verdict, caught at setup time instead of as a runtime error blamed on
    the design:

    - files staged but none tagged ``tags:[tb]``: Source
      Isolation would mis-classify the TB as RTL (the Mutation Flow would
      mutate it).
    - ZERO files staged at all: the untagged-TB predicate needs RTL files to
      fire, so a sim Target whose filesets list stages nothing (e.g. the tb
      fileset dropped from ``filesets:``) slipped past it and died at run
      time with a toplevel-not-found error pointing at the design.
    """
    if sources.rtl_source_files and not sources.tb_files:
        findings.fail(
            f"sim Target '{name}' has files but none tagged tags:[tb]",
            "tag the testbench fileset tags:[tb] so Source Isolation can partition RTL vs TB",
        )
    elif not sources.tb_files:
        findings.fail(
            f"sim Target '{name}' stages zero files — no testbench "
            "(or design) ever reaches the simulator",
            "list the rtl + tb filesets in the Target's filesets: "
            "entry (the tb fileset tagged tags:[tb])",
        )
    else:
        findings.pass_(f"sim Target '{name}' TB fileset tagged")


def _git_output(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    """Run one read-only git command; None when git is missing or times out."""
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=15, check=False
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return None


def _literal_sim_run_cwd(booley_toml: Mapping[str, Any]) -> str | None:
    """Return the configured literal sim ``run_cwd``; None when unset, ``.``, or templated."""
    flows = booley_toml.get("flows", {})
    sim = config_section(flows, "sim") if isinstance(flows, dict) else {}
    configured = str(sim.get("run_cwd") or ".")
    if configured == ".":
        return None
    try:
        # Templated values are Booley-owned; an invalid template is rejected by planning.
        return None if parse_run_cwd_template(configured) else configured
    except ValueError:
        return None


def inspect_sim_run_cwd(request: SimRunCwdRequest) -> DiagnosticReport:
    """Warn when a literal ``[flows.sim].run_cwd`` will be missing at run time.

    Booley never creates a literal ``run_cwd`` (docs/user/FLOW-SIM.md), so it must
    exist in every checkout and Goal worktree. That means a real directory that
    holds at least one *committed* file: an empty directory, a gitignored one, or
    one whose placeholder is only staged vanishes in a fresh checkout. Unset,
    ``.``, and templated values (Booley-owned) are not checked.
    """
    findings = Findings()
    configured = _literal_sim_run_cwd(request.booley_toml)
    if configured is None:
        return findings.report()
    root = request.project_root
    path = (root / configured).absolute()
    problem = literal_run_cwd_problem(root)
    if problem is not None:
        findings.warn(
            problem, LITERAL_RUN_CWD_REMEDY, check_id="sim.run-cwd-missing", subject=configured
        )
        return findings.report()
    if not path.resolve().is_relative_to(root.resolve()):
        findings.pass_(
            f"sim run_cwd {configured} is outside the checkout (shared by every worktree)"
        )
        return findings.report()
    inside = _git_output(["rev-parse", "--is-inside-work-tree"], path)
    if inside is None or inside.returncode != 0:
        return findings.report()  # not in a repository: tracking is unknowable, stay quiet
    # The committed tree (not the index): a staged-only placeholder does not count.
    # git resolves the innermost repository that owns the directory.
    tree = _git_output(["ls-tree", "-r", "--name-only", "HEAD", "--", "."], path)
    if tree is None or tree.returncode != 0 or not tree.stdout.strip():
        findings.warn(
            f"sim run_cwd {configured} exists but contains no committed file "
            "(gitignored, untracked, or only staged), so it will be missing in a "
            "fresh checkout or worktree",
            LITERAL_RUN_CWD_REMEDY,
            check_id="sim.run-cwd-untracked",
            subject=configured,
        )
        return findings.report()
    findings.pass_(f"sim run_cwd {configured} is committed")
    return findings.report()
