"""Project line-ending inspection and reconciliation.

Owns Git discovery, container-safety policy, native Git clean-tree LF
renormalization, stale-index refresh, and verification for every repository
supplying Project files. Project Initialization and Doctor are adapters over
this module.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal, NamedTuple

from booley.core.booley_dir import is_leftover_booley_dir_repository
from booley.core.host_shell import quote_arg
from booley.runtime import runtime_context
from booley.runtime.git_environment import inherited_git_environment

LineEndingRole = Literal["project-checkout", "project-data"]


class LineEndingMode(StrEnum):
    """Whether to inspect only or reconcile safe forward changes."""

    INSPECT = "inspect"
    #: Apply only the Git settings pin; report tracked-content actions.
    REPAIR_SETTINGS = "repair-settings"
    REPAIR = "repair"


class LineEndingStatus(StrEnum):
    """Aggregate or per-repository safety verdict."""

    SAFE = "safe"
    UNSAFE = "unsafe"
    NOT_APPLICABLE = "not-applicable"


class LineEndingObservationCode(StrEnum):
    """Stable facts consumed by Project Initialization and Doctor adapters."""

    AUTOCRLF_UNREADABLE = "autocrlf-unreadable"
    LOCAL_AUTOCRLF_UNREADABLE = "local-autocrlf-unreadable"
    EOL_SCAN_UNREADABLE = "eol-scan-unreadable"
    STATUS_UNREADABLE = "status-unreadable"
    AUTOCRLF_EFFECTIVE_TRUE = "autocrlf-effective-true"
    AUTOCRLF_NOT_PINNED = "autocrlf-not-pinned"
    CRLF_MISMATCH = "crlf-mismatch"
    STALE_INDEX = "stale-index"


class LineEndingActionKind(StrEnum):
    """Stable reconciliation actions exposed without implementation state."""

    PIN_AUTOCRLF = "pin-autocrlf"
    NORMALIZE_FILES = "normalize-files"
    REFRESH_INDEX = "refresh-index"


class LineEndingActionState(StrEnum):
    """Outcome of one planned or attempted action."""

    PLANNED = "planned"
    COMPLETED = "completed"
    REFUSED = "refused"
    FAILED = "failed"


class LineEndingRefusalReason(StrEnum):
    """Why an action was refused, so adapters never parse the refusal text."""

    DIRTY_TREE = "dirty-tree"
    STATUS_UNREADABLE = "status-unreadable"
    PROTECTED_PATHS = "protected-paths"
    CUSTOM_FILTER = "custom-filter"


@dataclass(frozen=True)
class AutocrlfSetting:
    """One resolved Git Boolean and whether that scope sets it explicitly."""

    value: bool
    is_set: bool


@dataclass(frozen=True)
class LineEndingRepository:
    """One distinct Git worktree whose files enter the Sandbox."""

    role: LineEndingRole
    root: Path


@dataclass(frozen=True)
class RepositoryDiscoveryFailure:
    """An expected repository candidate whose Git root could not be resolved."""

    role: LineEndingRole
    candidate: Path
    detail: str


@dataclass(frozen=True)
class RepositoryDiscovery:
    """Ordered distinct Git roots plus candidates that could not be inspected."""

    repositories: tuple[LineEndingRepository, ...]
    failures: tuple[RepositoryDiscoveryFailure, ...]


@dataclass(frozen=True)
class LineEndingObservation:
    """One stable repository fact with adapter-safe context."""

    code: LineEndingObservationCode
    count: int | None = None
    detail: str | None = None


@dataclass(frozen=True)
class LineEndingActionResult:
    """One public reconciliation outcome."""

    kind: LineEndingActionKind
    state: LineEndingActionState
    count: int | None = None
    detail: str | None = None
    reason: LineEndingRefusalReason | None = None


@dataclass(frozen=True)
class RepositoryLineEndingReport:
    """Typed result for one inspected RTL or Booley Directory's repository."""

    repository: LineEndingRepository
    status: LineEndingStatus
    observations: tuple[LineEndingObservation, ...]
    actions: tuple[LineEndingActionResult, ...]


@dataclass(frozen=True)
class LineEndingReport:
    """One aggregate inspection or reconciliation result."""

    status: LineEndingStatus
    repositories: tuple[RepositoryLineEndingReport, ...]
    discovery_failures: tuple[RepositoryDiscoveryFailure, ...]


@dataclass(frozen=True)
class _IndexEntry:
    """One ``git ls-files -z -v --eol`` record."""

    path: str
    tag: str
    index_eol: str
    worktree_eol: str
    eol_crlf_attr: bool

    @property
    def crlf_mismatch(self) -> bool:
        """Checked out with CRLF where the index holds a different ending, by no ``eol=crlf`` rule."""
        return (
            self.worktree_eol in ("w/crlf", "w/mixed")
            and self.index_eol[2:] != self.worktree_eol[2:]
            and not self.eol_crlf_attr
        )

    @property
    def git_protected(self) -> bool:
        """Skip-worktree or assume-unchanged: Git hides local edits of this path."""
        return self.tag == "S" or self.tag.islower()


@dataclass(frozen=True)
class _RepositoryPlan:
    """Private guarded transformation plan for one repository."""

    repository: LineEndingRepository
    effective_autocrlf: AutocrlfSetting
    local_autocrlf: AutocrlfSetting
    local_eol: str
    crlf_entries: tuple[_IndexEntry, ...]
    phantom_paths: tuple[str, ...]
    has_baseline: bool = False
    baseline_clean: bool | None = None

    @property
    def crlf_paths(self) -> tuple[str, ...]:
        return tuple(entry.path for entry in self.crlf_entries)


class _Refusal(NamedTuple):
    """A typed refusal: the machine-readable reason and its user-facing text."""

    reason: LineEndingRefusalReason
    detail: str


def line_ending_repository_display(role: LineEndingRole, root: Path) -> str:
    """Render one repository role and path consistently across init and Doctor."""
    label = "Project Root" if role == "project-checkout" else "Booley Directory"
    return f"{label} ({root})"


def _read_only_git_env() -> dict[str, str]:
    """Keep explicit-checkout observations independent of inherited Git selectors."""
    return {**inherited_git_environment(), "GIT_OPTIONAL_LOCKS": "0"}


def _untranslated_git_env() -> dict[str, str]:
    """Read-only Git environment whose messages are English, whatever the user's locale.

    Discovery recognizes a non-repository by Git's message, which a localized
    Git translates.
    """
    environment = {**_read_only_git_env(), "LC_ALL": "C"}
    environment.pop("LANGUAGE", None)
    return environment


def _output_bytes(output: bytes | str | None) -> bytes:
    if isinstance(output, str):
        return output.encode(errors="surrogateescape")
    return output or b""


def _error_text(output: bytes | str | None) -> str:
    if isinstance(output, bytes):
        return output.decode(errors="replace").strip()
    return (output or "").strip()


def _run_git_worktree_probe(
    candidate: Path,
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    try:
        probe = subprocess.run(
            [
                "git",
                "-C",
                str(candidate),
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
            ],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            check=False,
            timeout=10,
            env=_untranslated_git_env(),
        )
    except FileNotFoundError:
        return None, "git unavailable"
    except (subprocess.SubprocessError, OSError) as exc:
        return None, f"Git probe failed: {exc}"
    return probe, None


def _probe_git_worktree(
    role: LineEndingRole, candidate: Path
) -> tuple[LineEndingRepository | None, RepositoryDiscoveryFailure | None]:
    if not candidate.is_dir():
        return None, RepositoryDiscoveryFailure(role, candidate, "directory does not exist")
    probe, error = _run_git_worktree_probe(candidate)
    if error is not None:
        return None, RepositoryDiscoveryFailure(role, candidate, error)
    assert probe is not None
    return _parse_git_worktree_probe(role, candidate, probe)


def _parse_git_worktree_probe(
    role: LineEndingRole, candidate: Path, probe: subprocess.CompletedProcess[str]
) -> tuple[LineEndingRepository | None, RepositoryDiscoveryFailure | None]:
    if probe.returncode != 0:
        detail = probe.stderr.strip() or "not a Git repository"
        if "not a git repository" in detail.casefold():
            return None, None
        return None, RepositoryDiscoveryFailure(role, candidate, detail)
    rendered = probe.stdout.rstrip("\r\n")
    if not rendered:
        return None, RepositoryDiscoveryFailure(role, candidate, "Git returned an empty top-level")
    root = Path(rendered)
    if not root.is_absolute():
        detail = f"Git returned a non-absolute top-level: {rendered!r}"
        return None, RepositoryDiscoveryFailure(role, candidate, detail)
    return LineEndingRepository(role, root.resolve()), None


def discover_line_ending_repositories(
    project_root: Path, booley_dir: Path | None = None
) -> RepositoryDiscovery:
    """Resolve the distinct Git worktrees that supply one Project's files.

    The Project's own Booley Directory belongs to the Project repository: a
    ``.git`` left inside it is not inspected (ADR 0108). The ``project-data``
    role is an external Booley Directory's own repository.
    """
    candidates: list[tuple[LineEndingRole, Path]] = [("project-checkout", project_root)]
    if booley_dir is not None and not is_leftover_booley_dir_repository(project_root, booley_dir):
        candidates.append(("project-data", booley_dir))
    repositories: list[LineEndingRepository] = []
    failures: list[RepositoryDiscoveryFailure] = []
    seen: set[str] = set()
    for role, candidate in candidates:
        repository, failure = _probe_git_worktree(role, candidate)
        if failure is not None:
            failures.append(failure)
            continue
        if repository is None:
            continue
        key = os.path.normcase(str(repository.root))
        if key in seen:
            continue
        seen.add(key)
        repositories.append(repository)
    return RepositoryDiscovery(tuple(repositories), tuple(failures))


def _git_output(
    root: Path, args: tuple[str, ...], *, stdin: bytes | None = None, timeout: int = 60
) -> tuple[bytes | None, str | None]:
    """Run one Git command under the read-only selector environment: its stdout, or None on failure."""
    command = f"git -C {root} {' '.join(args)}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            input=stdin,
            capture_output=True,
            check=False,
            timeout=timeout,
            env=_read_only_git_env(),
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return None, f"`{command}` failed: {exc}"
    if proc.returncode != 0:
        detail = _error_text(proc.stderr) or "no stderr"
        return None, f"`{command}` exited {proc.returncode}: {detail}"
    return _output_bytes(proc.stdout), None


def _parse_index_record(record: str) -> _IndexEntry | None:
    """Parse ``<tag> <i/..> <w/..> <attr/...>\\t<path>`` splitting on the first tab only."""
    parts = record.split("\t", 1)
    if len(parts) != 2 or not parts[1]:
        return None
    fields = parts[0].split()
    if len(fields) < 3 or not fields[1].startswith("i/") or not fields[2].startswith("w/"):
        return None
    return _IndexEntry(
        path=parts[1],
        tag=fields[0],
        index_eol=fields[1],
        worktree_eol=fields[2],
        eol_crlf_attr=any(
            field.removeprefix("attr/").lower() == "eol=crlf" for field in fields[3:]
        ),
    )


def _scan_index(root: Path) -> tuple[tuple[_IndexEntry, ...] | None, str | None]:
    """Every index entry with its flag tag and line-ending state, in one Git process."""
    output, error = _git_output(root, ("ls-files", "-z", "-v", "--eol"))
    if output is None:
        return None, error
    by_path: dict[str, _IndexEntry] = {}
    for record in output.split(b"\0"):
        entry = _parse_index_record(os.fsdecode(record))
        if entry is None:
            continue
        existing = by_path.get(entry.path)
        if existing is None or (entry.git_protected and not existing.git_protected):
            by_path[entry.path] = entry
    return tuple(by_path.values()), None


def read_autocrlf_setting(project_root: Path, *, local: bool = False) -> AutocrlfSetting | None:
    """Read effective or repo-local ``core.autocrlf`` and its presence."""
    command = ["git", "-C", str(project_root), "config"]
    if local:
        command.append("--local")
    command.extend(["--bool", "--get", "core.autocrlf"])
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env=_read_only_git_env(),
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode == 1 and not proc.stdout.strip():
        return AutocrlfSetting(False, is_set=False)
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip().lower()
    if value not in {"true", "false"}:
        return None
    return AutocrlfSetting(value == "true", is_set=True)


def read_local_eol(project_root: Path) -> str | None:
    """Repo-local ``core.eol`` (empty string when unset); None when Git could not read it."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "config", "--local", "--get", "core.eol"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env=_read_only_git_env(),
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode == 1 and not proc.stdout.strip():
        return ""
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _worktree_is_clean(project_root: Path) -> bool | None:
    """Is the host-side working tree free of tracked uncommitted changes?"""
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            env=_read_only_git_env(),
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    return not proc.stdout.strip()


def _name_set(root: Path, *args: str) -> tuple[set[bytes] | None, str | None]:
    output, error = _git_output(
        root, ("diff", "--name-only", "-z", "--ignore-submodules=none", *args)
    )
    if output is None:
        return None, error
    return set(output.split(b"\0")), None


def _tracked_phantom_paths(project_root: Path) -> tuple[list[str] | None, str | None]:
    """Tracked status entries that have neither staged nor unstaged content diffs."""
    status, error = _git_output(
        project_root, ("status", "--porcelain", "-z", "--untracked-files=no")
    )
    if status is None:
        return None, error
    modified = [record[3:] for record in status.split(b"\0") if record[:3] in (b" M ", b"M  ")]
    if not modified:
        return [], None
    unstaged, error = _name_set(project_root)
    if unstaged is None:
        return None, error
    staged, error = _name_set(project_root, "--cached")
    if staged is None:
        return None, error
    return [os.fsdecode(name) for name in modified if name not in unstaged | staged], None


def _nul_joined(names: Sequence[str]) -> bytes:
    return b"".join(os.fsencode(name) + b"\0" for name in names)


def _converted_attributes(
    root: Path, names: Sequence[str]
) -> tuple[dict[str, set[str]] | None, str | None]:
    """Per path, which of ``filter``/``ident``/``working-tree-encoding`` Git applies on checkout."""
    attributes = ("filter", "ident", "working-tree-encoding")
    output, error = _git_output(
        root, ("check-attr", "-z", "--stdin", *attributes), stdin=_nul_joined(names)
    )
    if output is None:
        return None, error
    fields = output.split(b"\0")
    converted: dict[str, set[str]] = {}
    for index in range(0, len(fields) - 2, 3):
        path, attribute, value = fields[index : index + 3]
        if value not in (b"unspecified", b"unset"):
            converted.setdefault(os.fsdecode(path), set()).add(attribute.decode("ascii"))
    return converted, None


def _dirty_tracked_paths(root: Path) -> tuple[set[str] | None, str | None]:
    """Tracked paths with staged or unstaged changes, or None when status fails."""
    output, error = _git_output(
        root, ("-c", "core.fsmonitor=false", "status", "--porcelain", "-z", "--untracked-files=no")
    )
    if output is None:
        return None, error
    tokens = output.split(b"\0")
    dirty: set[str] = set()
    index = 0
    while index < len(tokens):
        record = tokens[index]
        index += 1
        if len(record) < 4:
            continue
        dirty.add(os.fsdecode(record[3:]))
        if record[0:1] in (b"R", b"C") or record[1:2] in (b"R", b"C"):
            if index < len(tokens) and tokens[index]:
                dirty.add(os.fsdecode(tokens[index]))
            index += 1
    return dirty, None


def _git_protected_refusal(entries: tuple[_IndexEntry, ...]) -> _Refusal | None:
    protected = [entry.path for entry in entries if entry.git_protected]
    if not protected:
        return None
    names = ", ".join(repr(name) for name in protected[:3])
    suffix = " …" if len(protected) > 3 else ""
    return _Refusal(
        LineEndingRefusalReason.PROTECTED_PATHS,
        f"refusing to normalize Git-protected path(s): {names}{suffix} "
        "(skip-worktree or assume-unchanged may hide local edits)",
    )


def _dirty_tree_refusal(root: Path) -> _Refusal:
    quoted_root = quote_arg(str(root))
    return _Refusal(
        LineEndingRefusalReason.DIRTY_TREE,
        "working tree has uncommitted changes — refusing to normalize tracked files. "
        f"Inspect with `git -C {quoted_root} status`, commit or stash your changes "
        f"(for example, `git -C {quoted_root} stash push`), then re-run "
        f"{runtime_context.booley_init_hint(code=True)}.",
    )


def _path_args(names: Sequence[str], *, limit: int = 10) -> str:
    return " ".join(quote_arg(name) for name in names) if len(names) <= limit else "<path>..."


def _custom_filter_refusal(
    root: Path, paths: list[str], *, status_error: str | None = None
) -> _Refusal:
    quoted_root = quote_arg(str(root))
    shown = ", ".join(repr(name) for name in paths[:3])
    suffix = f", and {len(paths) - 3} more" if len(paths) > 3 else ""
    path_args = _path_args(paths)
    status_warning = (
        f"\nWarning: `git status` failed ({status_error}); "
        "do not run checkout until `git status` succeeds and confirms a clean working tree."
        if status_error
        else ""
    )
    list_hint = (
        f"\n  git -C {quoted_root} ls-files --eol  # list all affected paths"
        if len(paths) > 10
        else ""
    )
    detail = (
        "refusing to normalize tracked file(s) with custom Git filters or conversion attributes "
        f"({shown}{suffix});{status_warning} once the working tree is clean and the filter "
        "outputs LF, run:\n"
        f"  git -C {quoted_root} --literal-pathspecs rm --cached -q -- {path_args}\n"
        f"  git -C {quoted_root} -c core.autocrlf=false -c core.eol=lf "
        f"--literal-pathspecs checkout HEAD -- {path_args}{list_hint}\n"
        "If checkout fails, restore the index with:\n"
        f"  git -C {quoted_root} --literal-pathspecs reset HEAD -- {path_args}\n"
        f"Then re-run {runtime_context.booley_init_hint(code=True)}."
    )
    return _Refusal(LineEndingRefusalReason.CUSTOM_FILTER, detail)


def _status_unreadable_refusal(detail: str | None = None) -> _Refusal:
    suffix = f": {detail}" if detail else ""
    return _Refusal(
        LineEndingRefusalReason.STATUS_UNREADABLE,
        f"could not read `git status` — refusing to normalize tracked files{suffix}",
    )


def _has_dirty_conflict(plan: _RepositoryPlan, dirty: set[str]) -> bool:
    if plan.has_baseline and plan.baseline_clean is True:
        return bool(dirty & set(plan.crlf_paths))
    return bool(dirty)


def _live_dirty_refusal(plan: _RepositoryPlan) -> _Refusal | None:
    if plan.has_baseline and plan.baseline_clean is None:
        return _status_unreadable_refusal()
    dirty, status_error = _dirty_tracked_paths(plan.repository.root)
    if dirty is None:
        return _status_unreadable_refusal(status_error)
    if _has_dirty_conflict(plan, dirty):
        return _dirty_tree_refusal(plan.repository.root)
    return None


def _filter_refusal(plan: _RepositoryPlan) -> _Refusal | None:
    root = plan.repository.root
    attributes, attr_error = _converted_attributes(root, plan.crlf_paths)
    if attributes is None:
        return _Refusal(
            LineEndingRefusalReason.STATUS_UNREADABLE,
            f"could not inspect Git attributes — refusing to normalize tracked files: {attr_error}",
        )
    if not attributes:
        return None
    dirty, status_error = _dirty_tracked_paths(root)
    if dirty is not None and _has_dirty_conflict(plan, dirty):
        return _dirty_tree_refusal(root)
    unreadable = (
        status_error
        if dirty is None
        else (
            "pre-init `git status` failed"
            if plan.has_baseline and plan.baseline_clean is None
            else None
        )
    )
    return _custom_filter_refusal(root, sorted(attributes), status_error=unreadable)


def _check_normalization_refusal(plan: _RepositoryPlan) -> _Refusal | None:
    """Evaluate all fail-closed refusal gates before any Git write."""
    if protected := _git_protected_refusal(plan.crlf_entries):
        return protected
    if plan.has_baseline and plan.baseline_clean is False:
        return _dirty_tree_refusal(plan.repository.root)
    if filtered := _filter_refusal(plan):
        return filtered
    return _live_dirty_refusal(plan)


def _index_lock_hint(root: Path) -> str:
    output, _error = _git_output(
        root, ("rev-parse", "--path-format=absolute", "--git-path", "index.lock"), timeout=10
    )
    if not output:
        return ""
    lock_path = Path(os.fsdecode(output).strip())
    if not lock_path.exists():
        return ""
    return f"; stale lock file present at {lock_path} — remove it if no Git process is running"


def _clear_index_stat_cache(root: Path, names: tuple[str, ...], *, refresh: bool) -> str | None:
    """Clear index stat metadata for *names* and immediately restore their entries from HEAD."""
    payload = _nul_joined(names)
    rm_args = (
        "-c",
        "core.fsmonitor=false",
        "--literal-pathspecs",
        "rm",
        "--cached",
        "-q",
        "--pathspec-from-file=-",
        "--pathspec-file-nul",
    )
    reset_args = (
        "-c",
        "core.fsmonitor=false",
        "--literal-pathspecs",
        "reset",
        "-q",
        *([] if refresh else ["--no-refresh"]),
        "HEAD",
        "--pathspec-from-file=-",
        "--pathspec-file-nul",
    )
    _output, rm_error = _git_output(root, rm_args, stdin=payload, timeout=300)
    if rm_error is not None:
        return f"{rm_error}{_index_lock_hint(root)}"
    _output, reset_error = _git_output(root, reset_args, stdin=payload, timeout=300)
    if reset_error is not None:
        quoted_root = quote_arg(str(root))
        return (
            f"{reset_error}{_index_lock_hint(root)}; "
            f"restore index entries with `git -C {quoted_root} "
            f"--literal-pathspecs reset HEAD -- {_path_args(names)}`"
        )
    return None


def _checkout_index(root: Path, names: tuple[str, ...]) -> str | None:
    """Re-check the listed paths out of the index as LF without running hooks."""
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.eol=lf",
                "-c",
                "core.fsmonitor=false",
                "checkout-index",
                "-f",
                "-u",
                "-z",
                "--stdin",
            ],
            input=_nul_joined(names),
            capture_output=True,
            check=False,
            timeout=300,
            env=_read_only_git_env(),
        )
    except (subprocess.SubprocessError, OSError) as exc:
        detail = str(exc)
    else:
        if proc.returncode == 0:
            return None
        detail = _error_text(proc.stderr) or "git checkout-index failed"
    quoted_root = quote_arg(str(root))
    return (
        f"could not re-check out line-ending-only files: {detail}{_index_lock_hint(root)}; "
        f"a file Git removed and could not write is restored by `git -C {quoted_root} "
        f"checkout -- <path>`, otherwise re-run {runtime_context.booley_init_hint(code=True)}"
    )


def _observation(
    code: LineEndingObservationCode, *, count: int | None = None, detail: str | None = None
) -> LineEndingObservation:
    return LineEndingObservation(code, count=count, detail=detail)


def _action(
    kind: LineEndingActionKind,
    state: LineEndingActionState,
    *,
    count: int | None = None,
    detail: str | None = None,
    reason: LineEndingRefusalReason | None = None,
) -> LineEndingActionResult:
    return LineEndingActionResult(kind, state, count=count, detail=detail, reason=reason)


def _read_required_policy(
    repository: LineEndingRepository,
) -> tuple[
    AutocrlfSetting | None, AutocrlfSetting | None, str | None, list[LineEndingObservation]
]:
    """Effective and repo-local ``core.autocrlf``, repo-local ``core.eol``, and what they imply."""
    observations: list[LineEndingObservation] = []
    effective = read_autocrlf_setting(repository.root)
    if effective is None:
        observations.append(_observation(LineEndingObservationCode.AUTOCRLF_UNREADABLE))
        return None, None, None, observations
    local = read_autocrlf_setting(repository.root, local=True)
    if local is None:
        observations.append(_observation(LineEndingObservationCode.LOCAL_AUTOCRLF_UNREADABLE))
        return effective, None, None, observations
    local_eol = read_local_eol(repository.root)
    if local_eol is None:
        observations.append(
            _observation(LineEndingObservationCode.LOCAL_AUTOCRLF_UNREADABLE, detail="core.eol")
        )
        return effective, local, None, observations
    if effective.value:
        observations.append(_observation(LineEndingObservationCode.AUTOCRLF_EFFECTIVE_TRUE))
    elif not local.is_set:
        observations.append(_observation(LineEndingObservationCode.AUTOCRLF_NOT_PINNED))
    return effective, local, local_eol, observations


def _read_worktree_observations(
    repository: LineEndingRepository,
) -> tuple[tuple[_IndexEntry, ...] | None, list[str] | None, list[LineEndingObservation]]:
    observations: list[LineEndingObservation] = []
    entries, _scan_error = _scan_index(repository.root)
    crlf_entries: tuple[_IndexEntry, ...] | None = None
    if entries is None:
        observations.append(_observation(LineEndingObservationCode.EOL_SCAN_UNREADABLE))
    else:
        crlf_entries = tuple(entry for entry in entries if entry.crlf_mismatch)
        if crlf_entries:
            observations.append(
                _observation(LineEndingObservationCode.CRLF_MISMATCH, count=len(crlf_entries))
            )
    phantom_paths, error = _tracked_phantom_paths(repository.root)
    if phantom_paths is None:
        observations.append(
            _observation(LineEndingObservationCode.STATUS_UNREADABLE, detail=error)
        )
    elif phantom_paths:
        observations.append(
            _observation(LineEndingObservationCode.STALE_INDEX, count=len(phantom_paths))
        )
    return crlf_entries, phantom_paths, observations


def _plan_repository(
    repository: LineEndingRepository,
    *,
    has_baseline: bool = False,
    baseline_clean: bool | None = None,
) -> tuple[_RepositoryPlan | None, tuple[LineEndingObservation, ...]]:
    effective, local, local_eol, observations = _read_required_policy(repository)
    crlf_entries, phantom_paths, worktree_observations = _read_worktree_observations(repository)
    observations.extend(worktree_observations)
    if (
        effective is None
        or local is None
        or local_eol is None
        or crlf_entries is None
        or phantom_paths is None
    ):
        return None, tuple(observations)
    return (
        _RepositoryPlan(
            repository=repository,
            effective_autocrlf=effective,
            local_autocrlf=local,
            local_eol=local_eol,
            crlf_entries=crlf_entries,
            phantom_paths=tuple(phantom_paths),
            has_baseline=has_baseline,
            baseline_clean=baseline_clean,
        ),
        tuple(observations),
    )


def _pin_needed(plan: _RepositoryPlan) -> bool:
    """Whether the repo-local line-ending pin must be written."""
    autocrlf_needed = not plan.local_autocrlf.is_set or plan.local_autocrlf.value
    return autocrlf_needed or plan.local_eol.casefold() != "lf"


def _planned_actions(plan: _RepositoryPlan) -> tuple[LineEndingActionResult, ...]:
    actions: list[LineEndingActionResult] = []
    if _pin_needed(plan):
        actions.append(_action(LineEndingActionKind.PIN_AUTOCRLF, LineEndingActionState.PLANNED))
    if plan.crlf_entries:
        refusal = _check_normalization_refusal(plan)
        state = LineEndingActionState.REFUSED if refusal else LineEndingActionState.PLANNED
        actions.append(
            _action(
                LineEndingActionKind.NORMALIZE_FILES,
                state,
                count=len(plan.crlf_entries),
                detail=refusal.detail if refusal else None,
                reason=refusal.reason if refusal else None,
            )
        )
    elif plan.phantom_paths:
        actions.append(
            _action(
                LineEndingActionKind.REFRESH_INDEX,
                LineEndingActionState.PLANNED,
                count=len(plan.phantom_paths),
            )
        )
    return tuple(actions)


def _inspection_report(repository: LineEndingRepository) -> RepositoryLineEndingReport:
    plan, observations = _plan_repository(repository)
    actions = () if plan is None else _planned_actions(plan)
    status = LineEndingStatus.UNSAFE if observations else LineEndingStatus.SAFE
    return RepositoryLineEndingReport(repository, status, observations, actions)


def _set_local_config(root: Path, key: str, value: str) -> str | None:
    """Write one repo-local Git setting; the failure text, or None."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "config", "--local", key, value],
            capture_output=True,
            check=False,
            timeout=10,
            env=_read_only_git_env(),
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return f"could not set {key}: {exc}"
    if proc.returncode != 0:
        return f"could not set {key}: {_error_text(proc.stderr) or 'git config failed'}"
    return None


def _pin_line_ending_config(plan: _RepositoryPlan) -> LineEndingActionResult:
    """Pin ``core.autocrlf=false`` and ``core.eol=lf`` repo-locally, writing only what is needed."""
    kind = LineEndingActionKind.PIN_AUTOCRLF
    root = plan.repository.root
    writes: list[tuple[str, str]] = []
    if not plan.local_autocrlf.is_set or plan.local_autocrlf.value:
        writes.append(("core.autocrlf", "false"))
    if plan.local_eol.casefold() != "lf":
        writes.append(("core.eol", "lf"))
    for key, value in writes:
        if error := _set_local_config(root, key, value):
            return _action(kind, LineEndingActionState.FAILED, detail=error)
    reason = "effective true" if plan.effective_autocrlf.value else "not pinned"
    return _action(kind, LineEndingActionState.COMPLETED, detail=reason)


def _normalize_action(plan: _RepositoryPlan) -> LineEndingActionResult:
    kind = LineEndingActionKind.NORMALIZE_FILES
    total = len(plan.crlf_entries)
    refusal = _check_normalization_refusal(plan)
    if refusal is not None:
        return _action(
            kind,
            LineEndingActionState.REFUSED,
            count=total,
            detail=refusal.detail,
            reason=refusal.reason,
        )
    root = plan.repository.root
    error = _clear_index_stat_cache(root, plan.crlf_paths, refresh=False)
    if error is None:
        error = _checkout_index(root, plan.crlf_paths)
    if error is not None:
        return _action(kind, LineEndingActionState.FAILED, count=total, detail=error)
    return _action(kind, LineEndingActionState.COMPLETED, count=total)


def _refresh_action(plan: _RepositoryPlan) -> LineEndingActionResult:
    """Refresh stale stat data of paths that show as modified with no content change."""
    error = _clear_index_stat_cache(plan.repository.root, plan.phantom_paths, refresh=True)
    state = LineEndingActionState.COMPLETED if error is None else LineEndingActionState.FAILED
    return _action(
        LineEndingActionKind.REFRESH_INDEX, state, count=len(plan.phantom_paths), detail=error
    )


def _repair_settings_actions(plan: _RepositoryPlan) -> tuple[LineEndingActionResult, ...]:
    """Apply the settings-only subset of a repair and leave the rest planned."""
    crlf_present = bool(plan.crlf_entries)
    actions: list[LineEndingActionResult] = []
    for planned in _planned_actions(plan):
        if planned.kind is LineEndingActionKind.PIN_AUTOCRLF and not crlf_present:
            actions.append(_pin_line_ending_config(plan))
        else:
            actions.append(planned)
    return tuple(actions)


def _repair_actions(plan: _RepositoryPlan) -> tuple[LineEndingActionResult, ...]:
    """Normalize CRLF checkouts first; flip ``core.autocrlf`` only once none are left."""
    actions: list[LineEndingActionResult] = []
    normalized: LineEndingActionResult | None = None
    if plan.crlf_entries:
        normalized = _normalize_action(plan)
        actions.append(normalized)
    if _pin_needed(plan):
        flips_autocrlf = not plan.local_autocrlf.is_set or plan.local_autocrlf.value
        withheld = (
            normalized is not None
            and normalized.state is not LineEndingActionState.COMPLETED
            and flips_autocrlf
        )
        actions.append(
            _action(LineEndingActionKind.PIN_AUTOCRLF, LineEndingActionState.PLANNED)
            if withheld
            else _pin_line_ending_config(plan)
        )
    if not plan.crlf_entries and plan.phantom_paths:
        actions.append(_refresh_action(plan))
    return tuple(actions)


def _repair_repository(
    repository: LineEndingRepository,
    *,
    has_baseline: bool = False,
    baseline_clean: bool | None = None,
    settings_only: bool = False,
) -> RepositoryLineEndingReport:
    plan, initial_observations = _plan_repository(
        repository, has_baseline=has_baseline, baseline_clean=baseline_clean
    )
    if plan is None:
        return RepositoryLineEndingReport(
            repository, LineEndingStatus.UNSAFE, initial_observations, ()
        )
    actions = _repair_settings_actions(plan) if settings_only else _repair_actions(plan)
    final = _inspection_report(repository)
    incomplete = any(
        action.state in (LineEndingActionState.REFUSED, LineEndingActionState.FAILED)
        for action in actions
    )
    status = LineEndingStatus.UNSAFE if incomplete else final.status
    return RepositoryLineEndingReport(repository, status, final.observations, actions)


def sample_worktree_cleanliness(
    project_root: Path, booley_dir: Path | None = None
) -> dict[Path, bool | None]:
    """Record whether each RTL or Booley Directory's repository is clean before init writes anything."""
    discovery = discover_line_ending_repositories(project_root, booley_dir)
    return {
        repository.root: _worktree_is_clean(repository.root)
        for repository in discovery.repositories
    }


def reconcile_project_line_endings(
    project_root: Path,
    booley_dir: Path | None = None,
    *,
    mode: LineEndingMode,
    clean_baseline: Mapping[Path, bool | None] | None = None,
) -> LineEndingReport:
    """Inspect or reconcile every distinct repository supplying Project files."""
    discovery = discover_line_ending_repositories(project_root, booley_dir)
    if not discovery.repositories and not discovery.failures:
        return LineEndingReport(LineEndingStatus.NOT_APPLICABLE, (), ())
    baseline = clean_baseline or {}
    reports = tuple(
        _inspection_report(repository)
        if mode is LineEndingMode.INSPECT
        else _repair_repository(
            repository,
            has_baseline=repository.root in baseline,
            baseline_clean=baseline.get(repository.root),
            settings_only=mode is LineEndingMode.REPAIR_SETTINGS,
        )
        for repository in discovery.repositories
    )
    unsafe = bool(discovery.failures) or any(
        report.status is not LineEndingStatus.SAFE for report in reports
    )
    status = LineEndingStatus.UNSAFE if unsafe else LineEndingStatus.SAFE
    return LineEndingReport(status, reports, discovery.failures)
