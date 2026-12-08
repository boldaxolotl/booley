"""Git facts for a diff-scoped Reviewer run (``reviewer --base``).

Given a base commit and the declared review scope, answer which scope files
changed since the merge-base of the base and HEAD (uncommitted changes
included), which unchanged scope files use them, and what the Reviewer is told
about the change: its diff and the commit messages of the range.
:func:`committed_review_change` answers the same for a commit that is already
known to have changed some files, as ``booley review`` reviews it. Everything
here is Git and lexical text; nothing elaborates HDL.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from booley.core.hdl import declared_module_names, strip_comments
from booley.fusesoc.fusesoc_registry import canonical_project_path
from booley.runtime.platform_paths import run_captured_bounded

from .review_contract import normalize_scope_path

_GIT_TIMEOUT_S = 30
MAX_DIFF_CHARS = 60_000
MAX_COMMITS_CHARS = 10_000
_TRUNCATED = "\n[{what} TRUNCATED]\n"
_HDL_SUFFIXES = frozenset({".v", ".vh", ".sv", ".svh"})
_COMMENTED_SUFFIXES = _HDL_SUFFIXES | frozenset(
    {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}
)
_PACKAGE_OR_INTERFACE = re.compile(
    r"^\s*(?:package|interface)\s+(?:automatic\s+|static\s+)?([A-Za-z_]\w*)", re.MULTILINE
)


class ReviewChangeError(ValueError):
    """The base commit or the checkout cannot answer a change query."""


@dataclass(frozen=True)
class ReviewChange:
    """What changed in the review scope since the merge-base of a base and HEAD."""

    base: str
    merge_base: str
    changed: tuple[str, ...] = ()
    context: tuple[str, ...] = ()
    diff: str = ""
    commits: str = ""
    source_root: Path | None = None


def _git(work_dir: Path, *args: str) -> str:
    """Run Git in *work_dir*; any failure becomes a ``ReviewChangeError``."""
    argv = ["git", "-C", str(work_dir), *args]
    command = " ".join(["git", *args])
    try:
        proc = run_captured_bounded(argv, timeout=_GIT_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise ReviewChangeError(f"`{command}` timed out after {_GIT_TIMEOUT_S}s") from exc
    except OSError as exc:
        raise ReviewChangeError(f"`{command}` could not run: {exc}") from exc
    if proc.returncode != 0:
        raise ReviewChangeError(f"`{command}` failed: {proc.stderr.strip()}")
    return proc.stdout


def _merge_base(work_dir: Path, base: str) -> str:
    """Resolve *base* to a commit, then to its merge-base with HEAD."""
    try:
        commit = _git(work_dir, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
        return _git(work_dir, "merge-base", commit.strip(), "HEAD").strip()
    except ReviewChangeError as exc:
        raise ReviewChangeError(
            f"--base {base}: not a commit with a merge-base with HEAD in this checkout: {exc}"
        ) from exc


def _nul_paths(output: str) -> set[str]:
    return {normalize_scope_path(name) for name in output.split("\0") if name}


def _changed_paths(work_dir: Path, merge_base: str) -> tuple[set[str], set[str]]:
    """Return (every changed path, untracked subset), existing files only.

    The merge-base is diffed against the live working tree, so committed,
    staged and unstaged edits count and commits that reached the base branch
    afterwards do not. Deleted files are dropped: they cannot be reviewed.
    """
    tracked = _nul_paths(
        _git(
            work_dir,
            "diff",
            "-z",
            "--name-only",
            "--relative",
            "--no-renames",
            "--diff-filter=d",
            merge_base,
        )
    )
    untracked = _nul_paths(_git(work_dir, "ls-files", "-z", "--others", "--exclude-standard"))
    return tracked | untracked, untracked


def _rename_sources(work_dir: Path, merge_base: str) -> dict[str, str]:
    """Map each renamed path to its name at the merge-base (``-z`` name-status)."""
    fields = _git(
        work_dir, "diff", "-z", "--name-status", "--relative", "-M", "--diff-filter=R", merge_base
    ).split("\0")
    # Each rename is three NUL-separated fields: ``R<score>``, old path, new path.
    return {
        normalize_scope_path(new): normalize_scope_path(old)
        for old, new in zip(fields[1::3], fields[2::3], strict=False)
    }


def _provided_names(path: str, text: str) -> set[str]:
    """Names other files use to refer to *path*: file name, stem, declared units."""
    posix = PurePosixPath(path)
    names = {posix.name, posix.stem}
    if posix.suffix.lower() in _HDL_SUFFIXES:
        code = strip_comments(text)
        names.update(declared_module_names(text))
        names.update(_PACKAGE_OR_INTERFACE.findall(code))
    return {name for name in names if name}


def _read_scope_text(work_dir: Path, path: str) -> str:
    """Read one scope file for lexical matching; unreadable files match nothing."""
    try:
        text = (work_dir / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if PurePosixPath(path).suffix.lower() in _COMMENTED_SUFFIXES:
        return strip_comments(text)
    return text


def _users_of(work_dir: Path, changed: Sequence[str], unchanged: Sequence[str]) -> tuple[str, ...]:
    """Unchanged scope files whose text mentions a name a changed file provides."""
    names: set[str] = set()
    for path in changed:
        names |= _provided_names(path, _read_scope_text(work_dir, path))
    pattern = re.compile(
        "|".join(rf"(?<![\w$]){re.escape(name)}(?![\w$])" for name in sorted(names))
    )
    return tuple(path for path in unchanged if pattern.search(_read_scope_text(work_dir, path)))


def _cap(text: str, limit: int, what: str) -> str:
    """Bound *text* to *limit* characters, marking the cut."""
    if len(text) <= limit:
        return text
    return text[:limit] + _TRUNCATED.format(what=what)


def _cap_per_file(diff: str, limit: int) -> str:
    """Bound a unified diff to *limit* characters, giving every file an equal share.

    One large new file must not push the later files' changes out of the
    prompt: the Reviewer could not tell what they changed.
    """
    if len(diff) <= limit:
        return diff
    chunks = [chunk for chunk in re.split(r"(?m)^(?=diff --git )", diff) if chunk]
    share = limit // len(chunks)
    return "".join(_cap(chunk, share, "DIFF OF THIS FILE") for chunk in chunks)


def _diff_text(
    work_dir: Path, merge_base: str, changed: Sequence[str], untracked: set[str]
) -> str:
    """Unified diff of the tracked changed files plus a note per new untracked file."""
    tracked = [path for path in changed if path not in untracked]
    # A renamed file diffs against its old name, so the Reviewer sees what moved.
    renames = _rename_sources(work_dir, merge_base)
    sources = [renames[path] for path in tracked if path in renames]
    parts: list[str] = []
    if tracked:
        parts.append(
            _git(
                work_dir,
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--relative",
                "-M",
                merge_base,
                "--",
                *tracked,
                *sources,
            )
        )
    parts.extend(
        f"new untracked file: {path} (read it in full)\n" for path in changed if path in untracked
    )
    return _cap_per_file("".join(parts), MAX_DIFF_CHARS)


def resolve_review_change(work_dir: Path, base: str, scope: Sequence[str]) -> ReviewChange:
    """Describe the change under review, or raise ``ReviewChangeError``.

    ``changed`` and ``context`` hold normalized scope entries only; with no
    changed scope file the result carries no diff and no commit messages.
    """
    merge_base = _merge_base(work_dir, base)
    every_change, untracked = _changed_paths(work_dir, merge_base)
    # Same spelling as Git's file list: ``..``, absolute paths and links resolved.
    entries = sorted(
        {canonical_project_path(work_dir, normalize_scope_path(entry)) for entry in scope}
    )
    changed = tuple(entry for entry in entries if entry in every_change)
    if not changed:
        return ReviewChange(base=base, merge_base=merge_base, source_root=work_dir.resolve())
    unchanged = [entry for entry in entries if entry not in every_change]
    commits = _git(work_dir, "log", "--reverse", "--format=commit %h%n%B", f"{merge_base}..HEAD")
    return ReviewChange(
        base=base,
        merge_base=merge_base,
        changed=changed,
        context=_users_of(work_dir, changed, unchanged),
        diff=_diff_text(work_dir, merge_base, changed, untracked),
        commits=_cap(commits.strip(), MAX_COMMITS_CHARS, "COMMITS"),
        source_root=work_dir.resolve(),
    )


def under_folder(path: str, folder: str) -> bool:
    return path == folder or path.startswith(f"{folder}/")


def committed_review_change(
    repository: Path,
    checkout: Path,
    base: str,
    commit: str,
    scope: Sequence[str],
    changed: Collection[str],
    submodules: Collection[str] = (),
) -> ReviewChange:
    """Describe what *commit* changed in *scope* since *base* (already a merge-base).

    *changed* holds the paths the commit changed; *submodules* the paths of the
    submodules whose pin moved. The diff and the commit messages come from the Git
    objects of *repository*; the unchanged files that use a changed one are read from
    *checkout*, the exported tree the Reviewer reads. A changed file inside a moved
    submodule has no diff in the superproject, so it gets a note instead.
    """
    entries = sorted({normalize_scope_path(entry) for entry in scope})
    touched = [entry for entry in entries if entry in changed]
    unchanged = [entry for entry in entries if entry not in changed]
    parts: list[str] = []
    plain: list[str] = []
    for path in touched:
        inside = next(
            (folder for folder in sorted(submodules) if under_folder(path, folder)), None
        )
        if inside is None:
            plain.append(path)
        else:
            parts.append(f"{path}: changed inside submodule {inside} (no diff; read it in full)\n")
    if plain:
        diff = _git(
            repository,
            "--literal-pathspecs",
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            base,
            commit,
            "--",
            *plain,
        )
        parts.insert(0, diff)
    commits = _git(repository, "log", "--reverse", "--format=commit %h%n%B", f"{base}..{commit}")
    return ReviewChange(
        base=base,
        merge_base=base,
        changed=tuple(touched),
        context=_users_of(checkout, touched, unchanged),
        diff=_cap_per_file("".join(parts), MAX_DIFF_CHARS),
        commits=_cap(commits.strip(), MAX_COMMITS_CHARS, "COMMITS"),
        source_root=repository.resolve(),
    )
