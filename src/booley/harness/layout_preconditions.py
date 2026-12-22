"""What must be gone before Doctor's `project.layout` steps move state: Jobs and worktrees.

ADR 0111 moves the Booley Directory's state. A Job of an earlier Booley that
still runs keeps writing to the old paths, and a Git worktree registered under
a moving path points at a folder the move changes. This module finds both, so
Doctor names them instead of printing a generic warning.

Released Booley (v0.5) keeps one JSON claim file per Job admission in
``runtime/jobs/slots/<class>/``; the current store writes none, so a claim file
is always an earlier Booley's.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from booley.core import booley_dir_parts
from booley.core.booley_dir import resolve_main_checkout_root
from booley.core.boundary import as_dict
from booley.core.host_shell import quote_arg
from booley.core.process_identity import ProcessIdentity
from booley.runtime import runtime_context, session
from booley.runtime.job_slots import JobLabel, job_name
from booley.runtime.pid import (
    DEAD_PROCESS_STATES,
    capture_process_identity,
    is_pid_alive,
    observe_process,
)
from booley.runtime.platform_paths import same_host_path
from booley.runtime.worktrees import WorktreeEntry, list_worktrees

_CLAIM_NAME = re.compile(r"[hw]-p\d+-s\d+-(\d+)-\d+\.json")
_DOCKER_STOP = "`docker stop <container>` (`docker ps` on the host lists it)"


@dataclass(frozen=True)
class RunningJobs:
    """The Jobs that may still run, and the sentence that says how to end them."""

    names: tuple[str, ...]
    stop: str


class _Claim(NamedTuple):
    """A released-format claim file: its owner's PID, the Job label and the owner identity."""

    path: Path
    pid: int
    label: JobLabel | None
    identity: ProcessIdentity | None


def _claims(slots: Path) -> Iterable[_Claim]:
    """Each released-format claim file under *slots*."""
    for path in sorted(slots.glob("*/*.json")):
        if (named := _CLAIM_NAME.fullmatch(path.name)) is None:
            continue
        payload: object = None
        with suppress(OSError, ValueError):
            payload = json.loads(path.read_text(encoding="utf-8"))
        fields = as_dict(payload) or {}
        yield _Claim(
            path,
            int(named.group(1)),
            JobLabel.from_payload(fields.get("job")),
            ProcessIdentity.from_payload(fields.get("owner_identity")),
        )


def _owner_runs(pid: int, identity: ProcessIdentity | None) -> bool:
    """Whether a claim's owner may still run, as seen from inside the Sandbox."""
    if identity is None:
        return is_pid_alive(pid)
    if observe_process(identity).state in DEAD_PROCESS_STATES:
        return False
    own = capture_process_identity(os.getpid())
    # Another PID namespace is an earlier Sandbox's: the Project's Jobs run in one Sandbox.
    return own is None or identity.identity_scope == own.identity_scope


def _sandbox_stop(project_root: Path, claims_exist: bool) -> tuple[bool, str]:
    """Whether the host's Docker may run the claims' owners, and how to end them."""
    if not claims_exist:
        return False, ""
    main = str(resolve_main_checkout_root(project_root))
    try:
        sandboxes = session.running_sandboxes()
    except session.AdmissionError as exc:
        return (
            True,
            f"Doctor could not ask Docker which Sandbox runs them ({exc}); stop it with {_DOCKER_STOP}.",
        )
    names = [item.name for item in sandboxes if same_host_path(item.project_root, main)]
    stop = (
        f"The host cannot tell whether they still run; `docker stop {' '.join(names)}` "
        "stops the Sandbox and ends them."
    )
    return bool(names), stop


def running_jobs(slot_roots: Sequence[Path], project_root: Path) -> RunningJobs:
    """The released-version Jobs with a claim under any of *slot_roots* that may still run."""
    claims = [claim for root in slot_roots for claim in _claims(root)]
    if runtime_context.inside_session_runtime():
        live = [claim for claim in claims if _owner_runs(claim.pid, claim.identity)]
        stop = f"Wait for them to finish, or stop the Project's Sandbox on the host with {_DOCKER_STOP}."
    else:
        any_live, stop = _sandbox_stop(project_root, bool(claims))
        live = claims if any_live else []
        if live:
            # Booley no longer writes these files, so nothing else removes them.
            files = ", ".join(f"`{claim.path}`" for claim in claims)
            stop += f" Then delete {files}, or Doctor fails again whenever the Sandbox runs."
    # A Job's own claim names it; its work items' claims collapse into that entry.
    ordered = sorted(live, key=lambda claim: claim.label is not None and claim.label.work_item)
    names: dict[str, str] = {}
    for claim in ordered:
        label = claim.label
        key = label.run_id if label is not None and label.run_id else f"pid {claim.pid}"
        names.setdefault(key, job_name(label, claim.pid))
    return RunningJobs(tuple(names.values()), stop)


def moving_worktrees(booley_dir: Path, olds: Iterable[str]) -> tuple[WorktreeEntry, ...]:
    """The worktrees registered under *booley_dir*'s *olds* paths.

    A worktree folder reached through a link is registered at its real path, which a
    move of the link leaves as it is, so it is not one. A failing or unrunnable Git
    raises ``subprocess.SubprocessError`` or ``OSError``.
    """
    inside = [booley_dir.resolve() / old for old in olds]
    entries = list_worktrees(booley_dir)[1:]
    return tuple(
        entry
        for entry in entries
        if any(entry.path.resolve().is_relative_to(folder) for folder in inside)
    )


def writable_first(target: str) -> str:
    """The `chmod` to run before removing worktree *target* on POSIX, or "" on Windows.

    A build a Simulation Record kept is read-only, its folders too on POSIX
    (``build_session._seal_generation``), so ``git worktree remove`` stops there with
    "Permission denied". *target* is already quoted, or a placeholder.
    """
    if os.name == "nt":
        return ""
    return (
        f"`chmod -R u+w {target}` (if it holds a read-only build a Simulation Record kept), then "
    )


def worktree_steps(
    entries: Iterable[WorktreeEntry], booley_dir: Path, *, moved: bool
) -> list[str]:
    """One step per registered worktree, with the Git command that fixes its registration.

    *moved* is for a layout already current: a registration whose folder was moved
    without Git is repaired when the folder is at its new place, else removed.
    """
    steps: list[str] = []
    root = booley_dir.resolve()
    for entry in entries:
        path = entry.path
        quoted = quote_arg(str(path))
        unlock = f"`git worktree unlock {quoted}`, then " if entry.locked is not None else ""
        new = root / booley_dir_parts.current_relative_path(path.resolve().relative_to(root))
        if moved and new.exists():
            steps.append(
                f"`{path}` is registered but its folder moved to `{new}`: "
                f"run `git worktree repair {quote_arg(str(new))}`."
            )
        elif not path.exists():
            steps.append(
                f"`{path}` is a registered Git worktree whose folder is gone: {unlock}"
                f"`git worktree remove {quoted}` (do not prune: that drops every missing registration)."
            )
        else:
            steps.append(
                f"`{path}` is a Git worktree inside a path a step below moves: {unlock}remove it "
                f"with {writable_first(quoted)}`git worktree remove {quoted}`, or move it out of that path with "
                f"`git worktree move {quoted} <new path>`."
            )
    return steps
