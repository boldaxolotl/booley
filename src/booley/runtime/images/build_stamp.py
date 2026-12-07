"""The wheel's baked-in build commit — one implementation, two build paths.

A wheel install has no adjacent ``.git``, so ``booley --version`` inside the
sandbox can only name the commit it was built from if the build bakes the answer
in. It does that by generating ``src/booley/_build_commit.py`` (gitignored,
transient) just before ``python -m build`` runs, which
``booley.harness.booley._baked_identity`` reads back at runtime.

Both wheel builders go through this module — ``src/booley/data/docker/build.sh``
and ``booley init``'s in-process build
(``booley.runtime.images.build_execution._docker_build_wheel``). init used to build unstamped, so
every init-driven image reported a bare ``booley <version>`` and the prescribed
"does the wheel match the commit?" freshness check was unanswerable exactly
where it matters (F-3).

Kept dependency-free (stdlib only, plus stdlib-only ``booley.runtime`` and
``booley.core`` modules, no imports from the rest of the harness) so ``build.sh`` can call it with nothing
but ``PYTHONPATH=src``. Every wheel build renders the packaged docs from their
sources here, so no builder can pack a stale or missing copy.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator
from enum import Enum
from pathlib import Path, PurePosixPath

from booley.core.checkout_role import is_booley_source_checkout
from booley.runtime import platform_paths
from booley.runtime.git_environment import inherited_git_environment
from booley.runtime.images._stamp_primitives import files_fingerprint, stamp_constants
from booley.runtime.images.packaged_docs import (
    CHANGELOG_SOURCE,
    PACKAGED_CHANGELOG_RELATIVE_PATH,
    PACKAGED_DOCS_RELATIVE_DIR,
    SHIPPED_DOCS,
    write_packaged_changelog,
    write_packaged_docs,
)

#: Generated stamp module, relative to the Booley repository root. Gitignored.
STAMP_RELPATH = "src/booley/_build_commit.py"
DEVELOPMENT_CONTEXT_RELPATH = "src/booley/data/development-build-context.tar.gz"

_PAYLOAD_TREES = ("src/booley", "crates/bwave/src")
_PAYLOAD_FILES = (
    ".dockerignore",
    "pyproject.toml",
    "VERSION",
    "crates/bwave/Cargo.toml",
    "crates/bwave/Cargo.lock",
    CHANGELOG_SOURCE,
    *SHIPPED_DOCS,
)
_PAYLOAD_EXCLUDED = frozenset({STAMP_RELPATH, DEVELOPMENT_CONTEXT_RELPATH})
# Rendered doc copies are derived from SHIPPED_DOCS, which the fingerprints hash,
# so hashing them too would let a stale copy change the identity of a build.
_RENDERED_DOCS_PREFIX = f"{PACKAGED_DOCS_RELATIVE_DIR}/"
# The packaged changelog is a copy of CHANGELOG_SOURCE, skipped for the same reason by exact
# path, so a stray sibling file in the package data still enters the fingerprints.

# Inputs which determine the Python wheel.  Native B-Wave sources and image
# recipes deliberately live in substrate fingerprints instead.  The overlay
# compiles B-Wave, but a crate edit still invalidates it through the parent
# substrate's compatibility key; a Python-only change leaves the substrate
# intact, and changing Python must not invalidate the EDA/toolchain substrates
# below it.
_WHEEL_SOURCE_TREES = ("src/booley",)
_WHEEL_SOURCE_FILES = ("pyproject.toml", "VERSION", CHANGELOG_SOURCE, *SHIPPED_DOCS)

# Keep every non-generated tree read by the B-Wave Cargo build. Cargo validates
# declared bench paths while parsing the manifest, and the binary embeds docs
# at compile time. The schema is generated from the output structs; its
# committed copy stays an input because a test compares it with that output.
_DEVELOPMENT_CONTEXT_TREES = (
    "src/booley",
    "crates/bwave/src",
    "crates/bwave/benches",
    "crates/bwave/docs",
    "crates/bwave/schema",
    "crates/bwave/vendor",
)
_DEVELOPMENT_CONTEXT_FILES = (
    ".dockerignore",
    ".github/scripts/validate_installed_artifact.py",
    "LICENSE",
    "README.md",
    "THIRD_PARTY_NOTICES.md",
    "VERSION",
    "crates/bwave/Cargo.lock",
    "crates/bwave/Cargo.toml",
    "pyproject.toml",
    CHANGELOG_SOURCE,
    *SHIPPED_DOCS,
)
_MAX_CONTEXT_MEMBERS = 5_000
_MAX_CONTEXT_BYTES = 64 * 1024 * 1024

_GIT_TIMEOUT_S = 15


class BuildProfile(Enum):
    """Artifact purpose controlling release attestation and embedded inputs."""

    DEVELOPMENT_WHEEL = "development-wheel"
    OFFICIAL_RELEASE = "official-release"
    RUNTIME_IMAGE = "runtime-image"


def stamp_path(booley_root: Path) -> Path:
    """Where :func:`write_build_stamp` writes the generated stamp module."""
    return booley_root / STAMP_RELPATH


def development_context_path(booley_root: Path) -> Path:
    """Return the generated local-build context path for *booley_root*."""
    return booley_root / DEVELOPMENT_CONTEXT_RELPATH


def embedded_development_context_path() -> Path:
    """Return the development context shipped beside this installed module."""
    package_root = Path(__file__).resolve().parents[2]
    return package_root / "data" / Path(DEVELOPMENT_CONTEXT_RELPATH).name


def _git_output(booley_root: Path, *args: str) -> str:
    """``git -C <root> <args>`` stdout, or ``""`` when git can't answer.

    Not a git checkout, no git on PATH, a hung index — all mean the same thing
    to the caller (no commit to stamp), and none of them may abort a build that
    is otherwise fine, so they collapse to the empty string.
    """
    try:
        result = platform_paths.run_captured_bounded(
            ["git", "-C", str(booley_root), *args], timeout=_GIT_TIMEOUT_S, errors="strict"
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def resolve_build_commit(booley_root: Path) -> str:
    """Short HEAD of *booley_root*, ``+dirty`` when the tree has local changes.

    Returns ``""`` when there is no commit to report (not a checkout, no git).
    A dirty tree produces a wheel that matches no commit, so it says so rather
    than claiming the HEAD it almost-but-not-quite is.
    """
    commit = _git_output(booley_root, "rev-parse", "--short", "HEAD").strip()
    if not commit:
        return ""
    if _git_output(booley_root, "status", "--porcelain").strip():
        commit += "+dirty"
    return commit


def resolve_source_updated_at(booley_root: Path) -> str:
    """ISO-8601 commit time of HEAD, or ``""`` when git cannot answer."""
    return _git_output(booley_root, "log", "-1", "--format=%cI", "HEAD").strip()


def _iter_tree_files(
    booley_root: Path, trees: tuple[str, ...], files: tuple[str, ...]
) -> Iterator[Path]:
    """Yield every source file under *trees* plus the listed *files* that exist.

    Bytecode, ``__pycache__`` and the generated stamp/context artefacts are
    skipped so the selection depends only on authored inputs.
    """
    for relative in trees:
        root = booley_root / relative
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            relative_path = path.relative_to(booley_root).as_posix()
            if (
                relative_path in _PAYLOAD_EXCLUDED
                or relative_path == PACKAGED_CHANGELOG_RELATIVE_PATH
                or relative_path.startswith(_RENDERED_DOCS_PREFIX)
            ):
                continue
            yield path
    for relative in files:
        path = booley_root / relative
        if path.is_file():
            yield path


def _tree_fingerprint(
    booley_root: Path, trees: tuple[str, ...], files: tuple[str, ...]
) -> str | None:
    """Fingerprint the sorted selection, or ``None`` when it selects nothing."""
    selected = sorted(set(_iter_tree_files(booley_root, trees, files)))
    return files_fingerprint(booley_root, selected) if selected else None


def iter_payload_files(booley_root: Path) -> Iterator[Path]:
    """Yield the canonical source inputs baked into a Sandbox Image payload."""
    return _iter_tree_files(booley_root, _PAYLOAD_TREES, _PAYLOAD_FILES)


def resolve_payload_fingerprint(booley_root: Path) -> str | None:
    """Return a path-and-content SHA-256 for every Sandbox Image payload input."""
    return _tree_fingerprint(booley_root, _PAYLOAD_TREES, _PAYLOAD_FILES)


def iter_wheel_source_files(booley_root: Path) -> Iterator[Path]:
    """Yield exactly the checkout inputs which determine the Booley wheel."""
    return _iter_tree_files(booley_root, _WHEEL_SOURCE_TREES, _WHEEL_SOURCE_FILES)


def resolve_wheel_source_fingerprint(booley_root: Path) -> str | None:
    """Return the deterministic compatibility identity of a wheel's sources."""
    return _tree_fingerprint(booley_root, _WHEEL_SOURCE_TREES, _WHEEL_SOURCE_FILES)


def _wheel_stamp_source(wheel: Path) -> str:
    """Read ``booley/_build_commit.py`` from *wheel*; any read fault is a ``ValueError``."""
    try:
        with zipfile.ZipFile(wheel) as archive:
            return archive.read("booley/_build_commit.py").decode("utf-8")
    except (OSError, KeyError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise ValueError(f"could not read wheel build provenance from {wheel}: {exc}") from exc


def _wheel_stamp_constant(wheel: Path, name: str) -> object:
    """Return one literal constant embedded in *wheel*'s stamp, ``None`` when absent."""
    source = _wheel_stamp_source(wheel)
    try:
        return stamp_constants(source, {name}).get(name)
    except ValueError as exc:
        raise ValueError(f"wheel build provenance is invalid in {wheel}") from exc


def wheel_embedded_commit(wheel: Path) -> str:
    """Read the embedded commit from a wheel without executing its contents."""
    value = _wheel_stamp_constant(wheel, "COMMIT")
    if not isinstance(value, str):
        raise ValueError(f"wheel build commit is missing in {wheel}")
    return value


def wheel_embedded_source_fingerprint(wheel: Path) -> str:
    """Read the wheel-source identity from one built wheel without importing it."""
    value = _wheel_stamp_constant(wheel, "WHEEL_SOURCE_FINGERPRINT")
    if not isinstance(value, str) or len(value) != 64:
        raise ValueError(f"wheel build provenance has no valid wheel-source fingerprint: {wheel}")
    return value


def embedded_wheel_source_fingerprint() -> str | None:
    """Return the wheel-source identity embedded in an installed wheel."""
    try:
        from booley._build_commit import WHEEL_SOURCE_FINGERPRINT  # pyright: ignore[reportMissingImports]
    except (ImportError, AttributeError):
        return None
    return WHEEL_SOURCE_FINGERPRINT or None


def embedded_official_release() -> bool:
    """Return whether the installed wheel was built for official publication."""
    try:
        from booley._build_commit import OFFICIAL_RELEASE  # pyright: ignore[reportMissingImports]
    except (ImportError, AttributeError):
        return False
    return OFFICIAL_RELEASE is True


def iter_development_context_files(booley_root: Path) -> Iterator[Path]:
    for relative in _DEVELOPMENT_CONTEXT_TREES:
        root = booley_root / relative
        if not root.is_dir():
            raise FileNotFoundError(f"development build context is missing {relative}")
        for path in root.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            name = path.relative_to(booley_root).as_posix()
            if name in _PAYLOAD_EXCLUDED:
                continue
            if path.is_symlink():
                raise ValueError(f"development build context contains a symlink: {name}")
            yield path
    for relative in _DEVELOPMENT_CONTEXT_FILES:
        path = booley_root / relative
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"development build context is missing {relative}")
        yield path


def _write_development_context(booley_root: Path, target: Path) -> str:
    files = sorted(set(iter_development_context_files(booley_root)))
    if len(files) > _MAX_CONTEXT_MEMBERS:
        raise ValueError("development build context has too many files")
    total = sum(path.stat().st_size for path in files)
    if total > _MAX_CONTEXT_BYTES:
        raise ValueError("development build context is too large")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
    ) as handle:
        temporary = Path(handle.name)
    completed = False
    try:
        with (
            temporary.open("wb") as raw,
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w") as archive,
        ):
            for path in files:
                name = path.relative_to(booley_root).as_posix()
                info = tarfile.TarInfo(name)
                info.size = path.stat().st_size
                info.mtime = 0
                info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                with path.open("rb") as source:
                    archive.addfile(info, source)
        temporary.replace(target)
        completed = True
    finally:
        if not completed:
            temporary.unlink(missing_ok=True)
    return hashlib.sha256(target.read_bytes()).hexdigest()


def _render_packaged_copies(booley_root: Path) -> None:
    """Render the packaged user docs and copy the changelog, both Git-ignored build output."""
    write_packaged_docs(booley_root)
    write_packaged_changelog(booley_root)


def write_build_stamp(
    booley_root: Path, *, profile: BuildProfile = BuildProfile.DEVELOPMENT_WHEEL
) -> str:
    """Generate the stamp module for *booley_root*; return the stamped commit.

    An unknown commit is still stamped (as ``COMMIT = ""``) so the runtime
    reader has a module to import either way; likewise an unknown commit
    time. ``COMMIT_TIME`` is the commit's committer date in UTC RFC 3339,
    read by ``booley.harness.booley._baked_identity``.
    """
    if not isinstance(profile, BuildProfile):
        raise TypeError("build profile must be a BuildProfile")
    target = stamp_path(booley_root)
    context = development_context_path(booley_root)
    target.unlink(missing_ok=True)
    context.unlink(missing_ok=True)
    # Stamp the commit (and its +dirty marker) first, then render so no builder packs a
    # stale or missing doc or changelog. The copies are Git-ignored, so this never dirties the tree.
    commit = resolve_build_commit(booley_root)
    _render_packaged_copies(booley_root)
    from booley.core.timefmt import parse_timestamp, rfc3339_from_datetime
    from booley.runtime.images.image_build_contracts import source_image_build_contracts

    try:
        commit_time = rfc3339_from_datetime(
            parse_timestamp(resolve_source_updated_at(booley_root))
        )
    except ValueError:
        commit_time = ""

    image_contracts = source_image_build_contracts(booley_root)
    payload_fingerprint = resolve_payload_fingerprint(booley_root) or ""
    wheel_source_fingerprint = resolve_wheel_source_fingerprint(booley_root) or ""
    completed = False
    try:
        context_sha256 = (
            _write_development_context(booley_root, context)
            if profile is BuildProfile.DEVELOPMENT_WHEEL
            else ""
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            '"""Source commit baked in at wheel-build time (generated — do not edit)."""\n\n'
            f'COMMIT = "{commit}"\n'
            f'COMMIT_TIME = "{commit_time}"\n'
            f'PAYLOAD_FINGERPRINT = "{payload_fingerprint}"\n'
            f'WHEEL_SOURCE_FINGERPRINT = "{wheel_source_fingerprint}"\n'
            f'RUNTIME_BASE_CONTRACT = "{image_contracts.runtime_base}"\n'
            f'STANDARD_SUBSTRATE_CONTRACT = "{image_contracts.standard_substrate}"\n'
            f"OFFICIAL_RELEASE = {profile is BuildProfile.OFFICIAL_RELEASE!r}\n"
            f'DEVELOPMENT_CONTEXT_SHA256 = "{context_sha256}"\n',
            encoding="utf-8",
        )
        completed = True
    finally:
        if not completed:
            target.unlink(missing_ok=True)
            context.unlink(missing_ok=True)
    return commit


def _validate_context_members(members: list[tarfile.TarInfo]) -> tuple[tarfile.TarInfo, ...]:
    if len(members) > _MAX_CONTEXT_MEMBERS:
        raise ValueError("development build context has too many members")
    validated: list[tarfile.TarInfo] = []
    names: set[str] = set()
    total = 0
    for member in members:
        name = member.name
        pure = PurePosixPath(name)
        canonical = pure.as_posix()
        if (
            not name
            or name in {".", ".."}
            or "\\" in name
            or pure.is_absolute()
            or ".." in pure.parts
            or canonical != name
            or name in names
            or not member.isfile()
            or member.size < 0
        ):
            raise ValueError(f"unsafe development build context member: {name!r}")
        names.add(name)
        total += member.size
        if total > _MAX_CONTEXT_BYTES:
            raise ValueError("development build context is too large")
        validated.append(member)
    if not validated:
        raise ValueError("development build context is empty")
    return tuple(validated)


def _extract_development_context(
    archive_path: Path,
    destination: Path,
    *,
    expected_sha256: str,
    expected_payload_fingerprint: str,
    stamp_source: Path,
) -> None:
    if archive_path.stat().st_size > _MAX_CONTEXT_BYTES:
        raise ValueError("development build context archive is too large")
    actual_sha256 = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if actual_sha256 != expected_sha256:
        raise ValueError("development build context hash does not match the wheel stamp")
    with tarfile.open(archive_path, mode="r:gz") as archive:
        members = _validate_context_members(archive.getmembers())
        for member in members:
            source = archive.extractfile(member)
            if source is None:
                raise ValueError(f"could not read development build context member {member.name}")
            target = destination.joinpath(*PurePosixPath(member.name).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)
    actual_payload = resolve_payload_fingerprint(destination)
    if actual_payload != expected_payload_fingerprint:
        raise ValueError("development build context payload does not match the wheel stamp")
    target_stamp = stamp_path(destination)
    target_stamp.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(stamp_source, target_stamp)
    shutil.copyfile(archive_path, development_context_path(destination))


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


@contextlib.contextmanager
def extracted_development_context() -> Iterator[Path]:
    """Yield a verified repository-shaped build context from an installed wheel."""
    try:
        from booley._build_commit import DEVELOPMENT_CONTEXT_SHA256, PAYLOAD_FINGERPRINT  # pyright: ignore[reportMissingImports]
    except (ImportError, AttributeError) as exc:
        raise ValueError("development wheel has no embedded Sandbox Image build context") from exc
    if DEVELOPMENT_CONTEXT_SHA256 == "" and not embedded_official_release():
        raise ValueError(
            "wheel has a runtime-image-style stamp without development context. "
            "Pass --source-checkout <path> to `booley bootstrap` or set "
            "BOOLEY_SOURCE_CHECKOUT=<path> to a clean matching Booley checkout. "
            "Alternatively, from a complete source checkout, run "
            "python3 -P .github/scripts/build_development_wheel.py. The script uses "
            "write_build_stamp(root, profile=BuildProfile.DEVELOPMENT_WHEEL), then "
            "python3 -P -m build --wheel with fresh output staging, and removes "
            "src/booley/_build_commit.py and "
            "src/booley/data/development-build-context.tar.gz even on failure. See "
            "docs/internals/CONTRIBUTING.md#building-a-development-wheel for the safe recipe."
        )
    if not _is_sha256(DEVELOPMENT_CONTEXT_SHA256) or not _is_sha256(PAYLOAD_FINGERPRINT):
        raise ValueError("development wheel has invalid build-context provenance")
    package_root = Path(__file__).resolve().parents[2]
    archive_path = embedded_development_context_path()
    stamp_source = package_root / "_build_commit.py"
    with tempfile.TemporaryDirectory(prefix="booley-image-source-") as temporary:
        root = Path(temporary)
        _extract_development_context(
            archive_path,
            root,
            expected_sha256=DEVELOPMENT_CONTEXT_SHA256,
            expected_payload_fingerprint=PAYLOAD_FINGERPRINT,
            stamp_source=stamp_source,
        )
        yield root


@contextlib.contextmanager
def runtime_image_build_stamp(booley_root: Path) -> Iterator[str]:
    """Stamp a wheel intended inside a Sandbox Image, without development context.

    The stamp only has to survive until the wheel is built. Leaving it behind
    makes the checkout report a baked commit it does not have (and fails
    ``test_absent_stamp_module_yields_none``), so removal is unconditional.
    """
    commit = write_build_stamp(booley_root, profile=BuildProfile.RUNTIME_IMAGE)
    try:
        yield commit
    finally:
        stamp_path(booley_root).unlink(missing_ok=True)
        development_context_path(booley_root).unlink(missing_ok=True)


def validate_development_wheel_inputs(checkout: Path) -> None:
    """Validate development-wheel source inputs and image build contracts for *checkout*."""
    from booley.runtime.images.image_build_contracts import source_image_build_contracts

    for source in iter_development_context_files(checkout):
        for parent in source.parents:
            if parent == checkout:
                break
            if parent.is_symlink():
                raise ValueError(f"checkout source directory is a symlink: {parent}")
    source_image_build_contracts(checkout)


@contextlib.contextmanager
def development_wheel_build_stamp(checkout: Path) -> Iterator[str]:
    """Stamp *checkout* for a development wheel and unconditionally clean up generated files."""
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(stamp_path(checkout).unlink, missing_ok=True)
        cleanup.callback(development_context_path(checkout).unlink, missing_ok=True)
        commit = write_build_stamp(checkout, profile=BuildProfile.DEVELOPMENT_WHEEL)
        if not commit:
            raise ValueError("cannot resolve source revision/commit while stamping")
        yield commit


def _embedded_stamp_identity() -> tuple[Path, str, str]:
    """Read and validate COMMIT and PAYLOAD_FINGERPRINT from the installed stamp."""
    stamp_source = Path(__file__).resolve().parents[2] / "_build_commit.py"
    try:
        source = stamp_source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"installed wheel has no readable build stamp: {exc}") from exc
    try:
        values = stamp_constants(source, {"COMMIT", "PAYLOAD_FINGERPRINT"})
    except ValueError as exc:
        raise ValueError("installed wheel has an invalid build stamp") from exc
    commit = values.get("COMMIT")
    payload = values.get("PAYLOAD_FINGERPRINT")
    if not isinstance(commit, str) or not commit:
        raise ValueError("installed wheel build stamp is missing COMMIT")
    if commit.endswith("+dirty"):
        raise ValueError(f"installed wheel build stamp is dirty: {commit}")
    if not _is_sha256(payload) or not isinstance(payload, str):
        raise ValueError("installed wheel build stamp has an invalid PAYLOAD_FINGERPRINT")
    return stamp_source, commit, payload


def _strict_git_output(root: Path, *args: str, timeout: int = _GIT_TIMEOUT_S) -> str:
    """Run ``git -C <root> <args>`` with a clean Git environment, failing closed."""
    try:
        result = platform_paths.run_captured_bounded(
            ["git", "-C", str(root), *args],
            timeout=timeout,
            env=inherited_git_environment(),
            errors="strict",
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise ValueError(f"git command failed for {root}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise ValueError(f"git {' '.join(args)} failed for {root}: {detail}")
    return result.stdout


def _is_commit_prefix(value: str) -> bool:
    return 7 <= len(value) <= 40 and all(ch in "0123456789abcdef" for ch in value)


def _verify_clean_checkout_commit(checkout: Path, expected_commit: str) -> tuple[Path, str]:
    """Verify *checkout* is a clean Booley Git root matching *expected_commit*."""
    if not checkout.is_dir():
        raise ValueError(f"source checkout is not a directory: {checkout}")
    resolved = checkout.resolve(strict=True)
    if not is_booley_source_checkout(resolved):
        raise ValueError(f"path is not a Booley source checkout: {resolved}")
    git_marker = resolved / ".git"
    if not git_marker.exists():
        raise ValueError(f"source checkout is not a git repository root: {resolved}")
    rev_lines = _strict_git_output(
        resolved, "rev-parse", "--show-toplevel", "--absolute-git-dir"
    ).splitlines()
    if len(rev_lines) != 2:
        raise ValueError(f"unexpected git rev-parse output for {resolved}")
    toplevel, abs_git_dir = rev_lines[0].strip(), rev_lines[1].strip()
    resolved_git_dir = _strict_git_output(
        resolved, "rev-parse", "--resolve-git-dir", str(git_marker)
    ).strip()
    if not platform_paths.same_host_path(toplevel, resolved) or not platform_paths.same_host_path(
        abs_git_dir, resolved_git_dir
    ):
        raise ValueError(f"source checkout is not a top-level git checkout root: {resolved}")
    if _strict_git_output(resolved, "status", "--porcelain", "--untracked-files=all").strip():
        raise ValueError(
            f"source checkout is dirty (uncommitted or untracked changes): {resolved}"
        )
    full_head = _strict_git_output(resolved, "rev-parse", "--verify", "HEAD").strip()
    short_head = _strict_git_output(resolved, "rev-parse", "--short", "HEAD").strip()
    if not (
        short_head == expected_commit
        or (_is_commit_prefix(expected_commit) and full_head.startswith(expected_commit))
    ):
        raise ValueError(
            f"source checkout commit {short_head} ({full_head[:12]}) does not match "
            f"installed wheel commit {expected_commit}"
        )
    return resolved, full_head


def _extract_snapshot_archive(archive_path: Path, destination: Path) -> None:
    """Safely extract regular files and directories from a ``git archive`` tar."""
    with tarfile.open(archive_path, mode="r") as archive:
        for member in archive.getmembers():
            name = member.name.rstrip("/")
            pure = PurePosixPath(name)
            if (
                not name
                or name in {".", ".."}
                or "\\" in name
                or pure.is_absolute()
                or ".." in pure.parts
                or pure.as_posix() != name
            ):
                raise ValueError(f"unsafe snapshot archive member: {member.name!r}")
            target = destination.joinpath(*pure.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ValueError(f"unsafe non-regular snapshot archive member: {member.name!r}")
            source = archive.extractfile(member)
            if source is None:
                raise ValueError(f"could not read snapshot archive member: {member.name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with source, target.open("wb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)


def _export_commit_snapshot(checkout: Path, commit: str, destination: Path) -> None:
    """Export *commit* from *checkout* into *destination* without mutating *checkout*."""
    archive_path = destination.parent / "snapshot.tar"
    destination.mkdir(parents=True, exist_ok=True)
    try:
        _strict_git_output(
            checkout, "archive", "--format=tar", "--output", str(archive_path), commit, timeout=60
        )
        _extract_snapshot_archive(archive_path, destination)
    finally:
        archive_path.unlink(missing_ok=True)


@contextlib.contextmanager
def verified_source_checkout_context(checkout: Path) -> Iterator[Path]:
    """Yield a clean verified snapshot of *checkout* matching the installed wheel stamp."""
    stamp_source, expected_commit, expected_payload = _embedded_stamp_identity()
    resolved, full_head = _verify_clean_checkout_commit(checkout, expected_commit)
    with tempfile.TemporaryDirectory(prefix="booley-image-source-") as temporary:
        snapshot = Path(temporary) / "source"
        _export_commit_snapshot(resolved, full_head, snapshot)
        actual_payload = resolve_payload_fingerprint(snapshot)
        if actual_payload != expected_payload:
            raise ValueError(
                f"source checkout payload fingerprint {actual_payload or 'missing'} does not match "
                f"installed wheel {expected_payload}"
            )
        _render_packaged_copies(snapshot)
        target_stamp = stamp_path(snapshot)
        target_stamp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(stamp_source, target_stamp)
        yield snapshot
