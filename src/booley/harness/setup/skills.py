"""Host adapter for system-level skill reconciliation during ``booley init``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from booley.runtime.skill_links import (
    MANIFEST_FILENAME,
    QA_MANIFEST_FILENAME,
    SkillLinkReport,
    reconcile_skill_links,
    withheld_skills,
)


@dataclass(frozen=True, slots=True)
class HostSkillReconciliation:
    """One detected host skill target and its reconciliation result."""

    target: Path
    report: SkillLinkReport


def _find_skill_targets() -> list[Path]:
    """Detect system-level skill directories to deploy into."""
    home = Path.home()
    agents_dir = home / ".agents"
    claude_dir = home / ".claude"

    targets = [agents_dir / "skills"]
    if claude_dir.is_dir():
        resolved_claude = claude_dir.resolve()
        resolved_agents = agents_dir.resolve()
        if resolved_claude != resolved_agents:
            targets.append(claude_dir / "skills")
    return targets


def reconcile_host_skills(
    source: Path,
    *,
    dry_run: bool,
    allow_retarget: bool,
    manifest_name: str = MANIFEST_FILENAME,
    desired_names: frozenset[str] | None = None,
    adopt_unrecorded: bool = True,
) -> tuple[HostSkillReconciliation, ...]:
    """Reconcile packaged skills across every detected host agent directory.

    A host skills directory serves no single Project, so every gated skill is left out.
    """
    return tuple(
        HostSkillReconciliation(
            target,
            reconcile_skill_links(
                target,
                source,
                dry_run=dry_run,
                allow_retarget=allow_retarget,
                manifest_name=manifest_name,
                desired_names=desired_names,
                adopt_unrecorded=adopt_unrecorded,
                withheld=withheld_skills(frozenset()),
            ),
        )
        for target in _find_skill_targets()
    )


def reconcile_host_qa_skills(
    source: Path, *, names: frozenset[str], dry_run: bool, allow_retarget: bool
) -> tuple[HostSkillReconciliation, ...]:
    """Reconcile the independent repository-owned QA skill namespace."""
    return reconcile_host_skills(
        source,
        dry_run=dry_run,
        allow_retarget=allow_retarget,
        manifest_name=QA_MANIFEST_FILENAME,
        desired_names=names,
        adopt_unrecorded=False,
    )
