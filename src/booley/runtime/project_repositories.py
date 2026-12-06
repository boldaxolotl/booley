"""Repository discovery, path coordinates and bounded Git inspection for checkouts at their Project Roots."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from booley.core.booley_dir import BOOLEY_DIR_NAME, resolve_checkout_booley_dir
from booley.runtime import platform_paths
from booley.runtime.git_environment import inherited_git_environment
from booley.runtime.git_facts import run_remembered


@dataclass(frozen=True)
class RepositoryCheckout:
    """One repository and its prefix within a composite checkout."""

    worktree: Path
    path_prefix: str = ""

    def local_path(self, checkout_path: str) -> str:
        """Translate a composite-root-relative path into this repository."""
        if not self.path_prefix:
            return checkout_path
        prefix = f"{self.path_prefix}/"
        if not checkout_path.startswith(prefix):
            raise ValueError(f"path {checkout_path!r} is outside {self.path_prefix!r}")
        return checkout_path.removeprefix(prefix)

    def prefixed_path(self, local_path: str) -> str:
        """Translate a repository-relative path into the composite checkout."""
        return f"{self.path_prefix}/{local_path}" if self.path_prefix else local_path


@dataclass(frozen=True)
class ProjectRepositoryChange:
    """One uncommitted repository-relative path."""

    path: str
    status: str


class RepositoryCheckoutError(RuntimeError):
    """A repository checkout could not preserve its identity."""


@dataclass(frozen=True)
class SymbolicBranchInspection:
    """The attached branch, or Git's explanation when it cannot be read."""

    branch: str | None
    result: subprocess.CompletedProcess[str]

    @property
    def detail(self) -> str:
        """Return Git's bounded failure output, if any."""
        return (self.result.stderr or self.result.stdout).strip()


def is_git_worktree_root(path: Path) -> bool:
    """Return whether ``path`` is a healthy Git worktree rooted at itself."""
    if not (path / ".git").exists():
        return False
    result = run_git(path, "rev-parse", "--show-toplevel")
    if result.returncode != 0 or not result.stdout.strip():
        return False
    try:
        return Path(result.stdout.strip()).samefile(path)
    except OSError:
        return False


def is_standalone_git_repository(path: Path) -> bool:
    """Return whether ``path`` owns its healthy Git metadata directory."""
    return (path / ".git").is_dir() and is_git_worktree_root(path)


@dataclass(frozen=True)
class ProjectTopology:
    """Independent checkout-local linked and configured standalone selections."""

    paired: RepositoryCheckout | None = None
    standalone: Path | None = None


def project_topology(
    checkout_root: Path, *, discover_paired: bool = True, discover_standalone: bool = True
) -> ProjectTopology:
    """Inspect requested RTL repositories and Booley Directories without changing selection policy."""
    paired = _inspect_paired_project_repository(checkout_root) if discover_paired else None
    standalone = None
    if discover_standalone:
        try:
            booley_dir = resolve_checkout_booley_dir(checkout_root).resolve()
        except FileNotFoundError:
            pass
        else:
            if is_standalone_git_repository(booley_dir):
                standalone = booley_dir
    return ProjectTopology(paired, standalone)


def resolve_inner_project_repo(project_root: Path) -> Path | None:
    """Return this checkout's configured Versioned Booley Directory."""
    return project_topology(project_root, discover_paired=False).standalone


def paired_project_repository(checkout_root: Path) -> RepositoryCheckout | None:
    """Return the checkout's own linked Project, read from its root ``booley.toml`` alone."""
    return project_topology(checkout_root, discover_standalone=False).paired


def _paired_checkout_location(checkout_root: Path) -> tuple[Path, str] | None:
    """Locate the checkout's linked Booley Directory and its prefix in the composite."""
    nested = Path(os.path.normpath(checkout_root.absolute())) / BOOLEY_DIR_NAME
    if (nested / ".git").is_file():
        return nested, BOOLEY_DIR_NAME
    return None


def _inspect_paired_project_repository(checkout_root: Path) -> RepositoryCheckout | None:
    """Return the checkout's linked inner worktree, when one is installed."""
    location = _paired_checkout_location(checkout_root)
    if location is None:
        return None
    nested, prefix = location
    result = run_identity_query(nested, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RepositoryCheckoutError(f"Paired Checkout is unavailable at {nested}: {detail}")
    try:
        top = Path(result.stdout.strip()).resolve()
        expected = nested.resolve()
        same_root = top.samefile(expected)
    except OSError as exc:
        raise RepositoryCheckoutError(
            f"Paired Checkout cannot be resolved at {nested}: {exc}"
        ) from exc
    if not same_root:
        raise RepositoryCheckoutError(
            f"Paired Checkout has unexpected root {top}; expected {expected}"
        )
    return RepositoryCheckout(nested, prefix)


def is_paired_root_change(
    change: ProjectRepositoryChange, paired: RepositoryCheckout | None
) -> bool:
    """Only an untracked authenticated Paired Checkout root belongs to its own repository."""
    return paired is not None and change.status == "??" and change.path == f"{paired.path_prefix}/"


def common_git_dir(worktree: Path) -> Path | None:
    result = run_identity_query(worktree, "rev-parse", "--git-common-dir")
    if result.returncode != 0 or not result.stdout.strip():
        return None
    path = Path(result.stdout.strip())
    if not path.is_absolute():
        path = worktree / path
    try:
        return path.resolve()
    except OSError:
        return None


class GitDirectoryInspectionError(RuntimeError):
    """Git could not name the metadata directories of a path."""


@dataclass(frozen=True)
class GitDirectories:
    """A checkout's own Git directory and the repository's shared one, resolved."""

    git_dir: Path
    common_dir: Path


def git_directories(path: Path) -> GitDirectories:
    """Return the Git directory and common directory of the checkout containing *path*.

    Both come from one bounded ``git rev-parse`` with absolute path output, so
    every spelling of one checkout yields the same resolved pair. Raises
    :class:`GitDirectoryInspectionError` when *path* is not inside a checkout.
    """
    result = run_identity_query(
        path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"
    )
    detail = result.stderr.strip() or result.stdout.strip()
    if result.returncode != 0:
        raise GitDirectoryInspectionError(f"{path} is not a Git checkout: {detail}")
    try:
        git_dir, common_dir = result.stdout.splitlines()
    except ValueError:
        raise GitDirectoryInspectionError(
            f"unexpected rev-parse output for {path}: {detail}"
        ) from None
    return GitDirectories(Path(git_dir).resolve(), Path(common_dir).resolve())


def ref_sha(source: Path, ref: str) -> str:
    result = run_git(source, "rev-parse", "--verify", ref)
    return result.stdout.strip() if result.returncode == 0 else ""


def inspect_symbolic_branch(worktree: Path) -> SymbolicBranchInspection:
    """Inspect the worktree's attached branch with bounded Git execution."""
    result = run_git(worktree, "symbolic-ref", "--quiet", "HEAD")
    ref = result.stdout.strip()
    if result.returncode == 0 and ref.startswith("refs/heads/"):
        return SymbolicBranchInspection(ref.removeprefix("refs/heads/"), result)
    return SymbolicBranchInspection(None, result)


def parse_porcelain_z(stdout: str) -> tuple[ProjectRepositoryChange, ...]:
    """Parse NUL-delimited porcelain output, consuming rename origins."""
    fields = [field for field in stdout.split("\0") if field]
    changes: list[ProjectRepositoryChange] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        status, path = record[:2], record[3:]
        if "R" in status or "C" in status:
            index += 1
        if path:
            changes.append(ProjectRepositoryChange(path, status))
    return tuple(changes)


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return platform_paths.run_captured_bounded(
            ["git", *args], timeout=30, cwd=cwd, env=inherited_git_environment(), errors="strict"
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(["git", *args], 1, "", str(exc))


def git_ls_files(source: Path, flags: list[str], paths: list[str]) -> list[str] | None:
    """Return what ``git ls-files`` with *flags* lists of *paths*, run in *source*.

    Git answers from the repository holding *source*: a Versioned Booley
    Directory's own, or the RTL repository that tracks or ignores it. A nested
    repository is listed as its directory. ``None`` means Git cannot answer.
    """
    argv = ["git", "--literal-pathspecs", "ls-files", "-z", *flags, "--", *paths]
    try:
        result = platform_paths.run_captured_bounded(
            argv, timeout=30, cwd=source, env=inherited_git_environment(), text=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    # A nested repository is listed as ``dir/``.
    return [os.fsdecode(name).rstrip("/") for name in result.stdout.split(b"\0") if name]


def run_identity_query(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """:func:`run_git` for a checkout identity query a ``repository_facts`` scope remembers."""
    return run_remembered(
        ["git", *args],
        cwd,
        inherited_git_environment(),
        text=True,
        run=lambda: run_git(cwd, *args),
    )
