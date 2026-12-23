"""Diagnostic owner for the Project repository and the Booley Directory inside it.

Takes a typed request and returns a :class:`DiagnosticReport`; the caller (Doctor)
only renders it. The owner knows nothing of Doctor, CLI orchestration or
rendering. It decides six things in one report: whether a classification covers
every Booley Directory path, whether the Job handle map nears its cap, whether
``.booley/.gitignore`` still lists retired Booley patterns, whether Git hides
durable Project inputs, whether the checkout has uncommitted changes or an
unfinished Git operation, and whether Booley scaffolding is committed.

Permitted effects: runs read-only Git queries with a bound, lists the Booley
Directory, stats the Job handle map, reads ``.booley/.gitignore`` and reads the
venue through ``runtime_context``. It never repairs a finding.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePath

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.core import booley_dir_parts
from booley.runtime import handles, platform_paths, project_trackability, runtime_context
from booley.runtime.worktrees import unclassified_paths

__all__ = ["ProjectRepositoryRequest", "inspect_project_repository"]

_GIT_TIMEOUT_S = 10

# Booley-branded scaffolding filenames that must never be committed into a
# target repo. Booley's operational state lives under the gitignored
# `.booley/` dir (minimal-footprint / stealth rule, booley-setup
# SKILL.md); a tracked `*.booley.md` note means a setup agent leaked Booley
# scaffolding into the project's history. Leading `*` makes each git pathspec
# match at any depth (git wildcard pathspecs cross `/`).
_BOOLEY_FOOTPRINT_PATHSPECS = ("*.booley.md", "*.booley.txt", "*.booley.rst")


@dataclass(frozen=True, slots=True)
class ProjectRepositoryRequest:
    """Inputs of the Project repository checks of one Doctor run."""

    project_root: Path
    # The inspected checkout's Booley Directory.
    booley_dir: Path
    # The Main Booley Directory, which holds the Job handle map.
    common_booley_dir: Path


def inspect_project_repository(request: ProjectRepositoryRequest) -> DiagnosticReport:
    """Check the Booley Directory's paths and files, then the repository, in that order."""
    findings = Findings()
    _check_unclassified_paths(request.booley_dir, findings)
    _check_handle_map_size(request.common_booley_dir, findings)
    _note_legacy_project_gitignore(request.booley_dir, findings)
    _check_project_trackability(request.project_root, request.booley_dir, findings)
    _check_git_state(request.project_root, findings)
    _check_repo_footprint(request.project_root, findings)
    return findings.report()


def _printable(text: str) -> str:
    """Escape what a file name that is not UTF-8 would make unprintable."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _check_unclassified_paths(booley_dir: Path, findings: Findings) -> None:
    """Warn about each path of *booley_dir* that no classification row covers."""
    try:
        unclassified = unclassified_paths(booley_dir)
    except OSError as exc:
        findings.skip(f"Booley Directory classification check skipped - {exc}")
        return
    for path in unclassified:
        findings.warn(
            f"{_printable(str(booley_dir / path))} has no Booley Directory classification: "
            "a Snapshot does not copy it, and it is not protected as Common Booley State",
            "move it out of the Booley Directory if you put it there, or commit it if Git "
            "versions the Booley Directory and it belongs there; if Booley wrote it, "
            "report it with the booley-feedback skill",
            check_id="project-data.unclassified-path",
            # A warning subject must not be blank, and a file name can be.
            subject=_printable(path) if path.strip() else repr(path),
        )
    if not unclassified:
        findings.pass_(f"every path in {booley_dir} has a Booley Directory classification")


def _handle_map_restart() -> str:
    """Name the smallest step that restarts the MCP server, which prunes handles at start.

    The server starts from ``postStartCommand``, so stopping and resuming the
    container restarts it without removing the Sandbox container (as
    ``booley session down`` would).
    """
    if runtime_context.in_hand_written_sandbox():
        return "stop this Sandbox, then start it again"
    return (
        "stop the Sandbox container with `docker stop`, then run `booley session up` on the host"
    )


def _check_handle_map_size(common_booley_dir: Path, findings: Findings) -> None:
    """Warn when the Job handle map nears the cap past which allocation fails."""
    path = handles.HandleStore(common_booley_dir).path
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size > handles.MAP_WARN_BYTES:
        findings.warn(
            f"job handle map {path} is {size / 2**20:.1f} MiB of its "
            f"{handles.MAX_MAP_BYTES // 2**20} MiB cap",
            "restart the Sandbox so its MCP server prunes expired handles at start: "
            + _handle_map_restart(),
            check_id="handles.map-size",
            subject="job",
        )


def _is_retired_booley_gitignore_line(line: str) -> bool:
    """Return whether a ``.booley/.gitignore`` line names an unversioned Booley path."""
    pattern = line.strip()
    if not pattern or pattern.startswith(("#", "!")):
        return False
    if any(ch in pattern for ch in "*?["):
        return False
    candidate = pattern.removeprefix("/")
    if not candidate or candidate.startswith("/") or ".." in PurePath(candidate).parts:
        return False
    try:
        return (
            booley_dir_parts.booley_dir_class(candidate)
            is not booley_dir_parts.BooleyDirClass.VERSIONED
        )
    except booley_dir_parts.UnclassifiedBooleyPathError:
        return booley_dir_parts.is_booley_reserved_path(candidate)


def _note_legacy_project_gitignore(booley_dir: Path, findings: Findings) -> None:
    """Note when ``.booley/.gitignore`` still carries retired Booley state patterns."""
    gitignore = booley_dir_parts.GITIGNORE.under(booley_dir)
    if gitignore.is_symlink() or not gitignore.is_file():
        return
    try:
        content = gitignore.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    if any(_is_retired_booley_gitignore_line(line) for line in content.splitlines()):
        config_dir = booley_dir_parts.CONFIG_FOLDER.under(booley_dir)
        findings.note(
            f"{gitignore} still lists Booley state patterns; "
            "common/, build/, and t3-worktrees/ now ignore themselves",
            f"remove any leftover __pycache__/ or *.pyc under {config_dir}, "
            f"then delete Booley's old pattern list from {gitignore} "
            "(or remove the file if it has no project-specific rules)",
        )


def _check_project_trackability(root: Path, booley_dir: Path, findings: Findings) -> None:
    """Inspect durable inputs in their owning repositories, separately from outer history."""
    inspection = project_trackability.inspect_project_trackability(root, booley_dir)
    for group in inspection.ignored:
        findings.warn(
            group.message,
            project_trackability.fix(root),
            check_id="project.inputs-ignored",
            subject=group.subject,
        )
    for error in inspection.errors:
        findings.warn(
            error,
            f"repair repository access and rerun {runtime_context.sandbox_doctor()}",
            check_id="project.trackability-inspection",
            subject="inspection-incomplete",
        )


def _git(project_root: Path, *args: str) -> tuple[int, str]:
    """Git's exit status and output; a path in it keeps bytes that are not valid text."""
    result = platform_paths.run_captured_bounded(
        ["git", *args], timeout=_GIT_TIMEOUT_S, cwd=project_root, text=False
    )
    return result.returncode, os.fsdecode(result.stdout)


def _check_git_state(project_root: Path, findings: Findings) -> None:
    try:
        returncode, _output = _git(project_root, "rev-parse", "--is-inside-work-tree")
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        findings.fail(f"git probe failed: {exc}", "install git and check repository state")
        return
    if returncode != 0:
        findings.fail("not inside a git work tree", "run doctor from the RTL repository")
        return

    findings.pass_("git repository detected")
    _note_if_dirty(project_root, findings)
    _check_git_conflicts(project_root, findings)


def _note_if_dirty(project_root: Path, findings: Findings) -> None:
    try:
        returncode, output = _git(project_root, "status", "--porcelain", "--ignore-submodules")
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return
    if returncode != 0:
        return
    dirty = [line.strip() for line in output.splitlines() if line.strip()]
    if dirty:
        findings.note(f"git working tree has {len(dirty)} modified file(s)")


def _check_git_conflicts(project_root: Path, findings: Findings) -> None:
    try:
        returncode, output = _git(project_root, "rev-parse", "--git-dir")
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return
    if returncode != 0:
        return
    git_dir = Path(output.strip())
    if not git_dir.is_absolute():
        git_dir = project_root / git_dir
    conflict_markers = {
        "merge": git_dir / "MERGE_HEAD",
        "rebase": git_dir / "rebase-merge",
        "rebase-apply": git_dir / "rebase-apply",
        "cherry-pick": git_dir / "CHERRY_PICK_HEAD",
    }
    active = [name for name, path in conflict_markers.items() if path.exists()]
    if active:
        findings.fail(f"git operation in progress: {', '.join(active)}", "resolve git state")
    else:
        findings.pass_("no git merge/rebase/cherry-pick in progress")


def _check_repo_footprint(project_root: Path, findings: Findings) -> None:
    """Warn when Booley-branded scaffolding is committed into the target repo.

    Booley keeps all operational state under the gitignored `.booley/`
    dir, so a tracked `README.booley.md` / integration note means the setup
    agent broke the minimal-footprint rule and littered the project's history
    with Booley scaffolding. Warn (the repo still builds) with a `git rm
    --cached` remedy; notes belong under `.booley/`.
    """
    try:
        returncode, output = _git(project_root, "ls-files", "--", *_BOOLEY_FOOTPRINT_PATHSPECS)
    except (FileNotFoundError, subprocess.SubprocessError):
        return  # not a git repo / git missing — footprint is unknowable, stay quiet
    if returncode != 0:
        return
    stray = [line.strip() for line in output.splitlines() if line.strip()]
    if stray:
        shown = ", ".join(stray[:5]) + (", …" if len(stray) > 5 else "")
        findings.warn(
            f"{len(stray)} Booley scaffolding file(s) committed into the repo "
            f"({shown}) — Booley state belongs under the gitignored "
            ".booley/; move any notes there and `git rm --cached` the "
            "strays (booley-setup SKILL.md: minimal-footprint rule)",
            check_id="project.scaffolding-tracked",
        )
    else:
        findings.pass_("no Booley scaffolding files tracked in the repo")
