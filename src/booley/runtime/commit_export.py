"""Export a pinned Git commit as a clean checkout: its tracked files and nothing else.

The export holds the commit's tracked files (and its pinned submodules), never the
live working tree, untracked or ignored files, or ``.git``. A checkout whose
``.booley`` has its own ``.git`` is refused. Git's built-in checkout machinery
writes each blob straight to its final path, so no file is held in memory and none
is written twice. Git LFS and other external filters are refused rather than
approximated.

The byte-projection pieces (:func:`shadow_repository`, :func:`pinned_attributes`, :func:`materialize_tree`,
:func:`configured_submodule_paths`) back :func:`export_commit`, the entry
point for the measurement environment.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import stat
import tempfile
import tomllib
import unicodedata
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.booley_layout import configured_project_data_waiver_dirs, old_layout_error
from booley.core.boundary import is_str_list, require_dict
from booley.core.config_paths import resolve_toml
from booley.core.directories import safe_rmtree
from booley.runtime.pinned_history import FileCommitError, raw_git, tree_rows, validate_pin

logger = logging.getLogger(__name__)

CHECKOUT_ATTRIBUTES = ("text", "eol", "filter", "working-tree-encoding", "ident", "crlf")

# Blob modes that become regular files; ``120000`` is a symlink, ``160000`` a gitlink.
_REGULAR_MODES = {b"100644", b"100755"}

_FILE_TRANSFORM_ATTRIBUTES = ("filter", "working-tree-encoding")

_LEGACY_CORES_NAMES: tuple[str, ...] = tuple(
    old.rstrip("/")
    for old, row in booley_dir_parts.MOVED_BOOLEY_DIR_PATHS.items()
    if row == booley_dir_parts.CORES
)

_CONFIG_TOML_ROWS: tuple[booley_dir_parts.BooleyDirPath, ...] = (
    booley_dir_parts.BOOLEY_TOML,
    booley_dir_parts.PIPELINE_TOML,
)

_LEGACY_CONFIG_TOML_NAMES: tuple[str, ...] = tuple(
    old.rstrip("/")
    for old, row in booley_dir_parts.MOVED_BOOLEY_DIR_PATHS.items()
    if row in _CONFIG_TOML_ROWS
)

_MoveRule = tuple[PurePosixPath, PurePosixPath, bool]

_COMMIT_EXPORT_MARKER = PurePosixPath(booley_dir_parts.COMMIT_EXPORT_MARKER.pattern).name
_PRE_SIM_GIT_REFUSAL_MARKER = "pre-sim-git-refusal"
_GIT_REFUSAL_DETAIL_CHARS = 500
_GIT_REFUSAL_MESSAGE = "booley: git %s: the measurement checkout is not a git repository\\n"


def write_git_refusal(directory: Path, *, log_file: Path | None = None) -> None:
    """Create the executable ``git`` that refuses every call in *directory*.

    When *log_file* is given, each refused call also appends its refusal line to
    that path (baked into the script so it survives ``env -i PATH="$PATH"`` and
    stderr redirection) without suppressing stderr or exit 128.
    """
    lines = ["#!/bin/sh", f"printf '{_GIT_REFUSAL_MESSAGE}' \"$*\" >&2"]
    if log_file is not None:
        quoted = shlex.quote(str(log_file))
        lines.append(
            f"{{ printf '{_GIT_REFUSAL_MESSAGE}' \"$*\" >> {quoted}; }} 2>/dev/null || true"
        )
    lines.append("exit 128")
    script = directory / "git"
    script.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def measurement_git_refusal_marker(env: Mapping[str, str] | None = None) -> Path | None:
    """Return the child runtime marker path when running in a measurement checkout."""
    source = os.environ if env is None else env
    runtime_dir = source.get("BOOLEY_RUNTIME_DIR", "").strip()
    if not runtime_dir:
        return None
    runtime = Path(runtime_dir)
    if not (runtime / _COMMIT_EXPORT_MARKER).is_file():
        return None
    return runtime / _PRE_SIM_GIT_REFUSAL_MARKER


def read_measurement_git_refusal(runtime_dir: Path) -> str | None:
    """Return the recorded measurement ``git``-shim Pre-Sim refusal summary, or None."""
    marker = runtime_dir / _PRE_SIM_GIT_REFUSAL_MARKER
    try:
        raw = marker.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    lines = list(dict.fromkeys(line.strip() for line in raw.splitlines() if line.strip()))
    if not lines:
        return None
    summary = lines[0]
    if len(lines) > 1:
        summary = f"{summary} (+{len(lines) - 1} more)"
    return summary[:_GIT_REFUSAL_DETAIL_CHARS]


class CommitExportError(ValueError):
    """The commit cannot be exported as a clean checkout."""


@dataclass(frozen=True)
class SubmoduleDrift:
    """A live submodule checkout that differs from the gitlink the export used."""

    path: PurePosixPath
    pinned: str
    head: str
    dirty: bool


@dataclass(frozen=True)
class CommitExport:
    """The exported checkout and its drifted submodules."""

    root: Path
    drift: tuple[SubmoduleDrift, ...]


@contextmanager
def shadow_repository(repository: Path) -> Generator[tuple[Path, dict[str, str]]]:
    """Object-only scratch repository with no local configuration or attributes.

    The export depends only on the commit: committed ``.gitattributes`` and Git
    built-ins, never repository-local ``core.autocrlf``/``core.eol``/``info/attributes``.
    """
    with tempfile.TemporaryDirectory(prefix="booley-pinned-bytes-") as scratch:
        shadow, template = Path(scratch) / "repository", Path(scratch) / "template"
        template.mkdir()
        identity = raw_git(repository, "rev-parse", "--show-object-format", "--git-common-dir")
        algorithm, common_text = os.fsdecode(identity).split("\n")[:2]
        raw_git(
            repository,
            "init",
            "-q",
            "--template=" + str(template),
            "--object-format=" + algorithm,
            str(shadow),
        )
        common = Path(common_text)
        common = common if common.is_absolute() else repository / common
        env = {
            "GIT_OBJECT_DIRECTORY": str(common.resolve() / "objects"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "0",
            "GIT_CONFIG_PARAMETERS": "",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ATTR_NOSYSTEM": "1",
        }
        yield shadow, env


def pinned_attributes(
    repository: Path, commit: str, names: list[bytes]
) -> dict[bytes, dict[str, str]]:
    """Checkout attributes of *names* from the commit's own committed ``.gitattributes``."""
    with shadow_repository(repository) as (shadow, env):
        raw_git(shadow, "read-tree", commit, env=env)
        result = raw_git(
            shadow,
            "-c",
            "core.attributesFile=" + os.devnull,
            "check-attr",
            "-z",
            "--stdin",
            *CHECKOUT_ATTRIBUTES,
            "--cached",
            env=env,
            input_bytes=b"".join(name + b"\0" for name in names),
        )
    return parse_attributes(result)


def parse_attributes(result: bytes) -> dict[bytes, dict[str, str]]:
    """Decode ``check-attr -z`` output into ``{path: {attribute: value}}``."""
    fields = result.rstrip(b"\0").split(b"\0") if result else []
    values: dict[bytes, dict[str, str]] = {}
    for i in range(0, len(fields), 3):
        name, key, value = fields[i : i + 3]
        values.setdefault(name, {})[key.decode("ascii")] = value.decode("utf-8")
    return values


def transformed_path(attrs: Mapping[bytes, Mapping[str, str]]) -> bytes | None:
    """First path whose ``filter`` or ``working-tree-encoding`` transforms its bytes."""
    for name, values in attrs.items():
        if any(values[key] not in {"unspecified", "unset"} for key in _FILE_TRANSFORM_ATTRIBUTES):
            return name
    return None


def materialize_tree(
    repository: Path, commit: str, destination: Path, rows: Mapping[bytes, bytes]
) -> None:
    """Write the commit's blobs under *destination* with Git's built-in conversion.

    Callers refuse transformations first, so nothing is written before a refusal. One
    ``checkout-index`` streams every regular blob to its final path; nothing is read
    back, and gitlinks are left to the caller.
    """
    destination.mkdir(parents=True, exist_ok=True)
    with shadow_repository(repository) as (shadow, env):
        raw_git(shadow, "read-tree", commit, env=env)
        regular = b"".join(
            name + b"\0"
            for name, metadata in rows.items()
            if metadata.split()[0] in _REGULAR_MODES
        )
        if regular:
            raw_git(
                shadow,
                "-c",
                "core.attributesFile=" + os.devnull,
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.eol=lf",
                "--work-tree=" + str(destination),
                "checkout-index",
                "--force",
                "-z",
                "--stdin",
                env=env,
                input_bytes=regular,
            )
    for name, metadata in rows.items():
        mode, _kind, oid = metadata.split()
        path = destination / os.fsdecode(name)
        if mode == b"120000":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(os.fsdecode(raw_git(repository, "cat-file", "blob", oid.decode())))
        elif mode in _REGULAR_MODES:
            path.chmod(0o755 if mode == b"100755" else 0o644)


def configured_submodule_paths(config: Path) -> tuple[str, ...] | None:
    """``[submodules].paths`` of an already exported Project config, never live policy."""
    if not config.exists():
        return None
    raw = require_dict(
        tomllib.loads(config.read_text(encoding="utf-8")), field="pinned Project config"
    )
    section = require_dict(raw.get("submodules", {}), field="[submodules]")
    if "paths" not in section:
        return None
    paths = section["paths"]
    if not is_str_list(paths):
        raise CommitExportError("[submodules].paths must be an array of strings")
    for value in paths:
        if (
            not value
            or value != value.strip()
            or not value.isprintable()
            or value.startswith(("-", "/"))
            or "\\" in value
            or PureWindowsPath(value).drive
            or any(part in {"", ".", ".."} for part in PurePosixPath(value).parts)
        ):
            raise CommitExportError("unsafe pinned submodule selection path: " + value)
    return tuple(paths)


@contextmanager
def export_scratch(prefix: str) -> Generator[Path]:
    """A scratch directory in system temp for one commit export; it goes on exit."""
    scratch = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield scratch
    finally:
        try:
            safe_rmtree(scratch, protect_git_root=False)
        except OSError as exc:
            logger.warning("commit export cleanup failed for %s: %s", scratch, exc)


def _symlinks_under(root: Path) -> list[Path]:
    """Every symlink in *root*'s tree, links to directories included; none is followed."""
    return [
        entry
        for dirpath, dirnames, filenames in os.walk(root)
        for name in (*dirnames, *filenames)
        if (entry := Path(dirpath) / name).is_symlink()
    ]


def _replace_symlink(link: Path, text: str, *, target_is_directory: bool) -> None:
    link.unlink()
    link.symlink_to(text, target_is_directory=target_is_directory)


def retarget_symlinks(
    root: Path, retarget: Callable[[Path, Path], tuple[str, bool] | None]
) -> None:
    """Rewrite each symlink in *root*'s tree as *retarget* says.

    ``retarget(link, target)`` returns the link's new text and whether it names a
    directory, or None to leave the link alone.
    """
    for link in _symlinks_under(root):
        replacement = retarget(link, link.readlink())
        if replacement is not None:
            _replace_symlink(link, replacement[0], target_is_directory=replacement[1])


def export_commit(repository: Path, commit: str, destination: Path) -> CommitExport:
    """Export *commit* of *repository* to a new *destination* directory, atomically.

    The destination is staged beside itself and renamed into place on success, so a
    failed or killed export never leaves a directory that looks complete.

    Raises:
        CommitExportError: the commit cannot be exported as a clean checkout, or the
            checkout's ``.booley`` has its own ``.git``.
    """
    try:
        return _export_commit(repository, commit, destination.absolute())
    except FileCommitError as exc:
        raise CommitExportError(str(exc) or "Git could not read the commit") from exc
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CommitExportError(f"export could not be written or read: {exc}") from exc


def _export_commit(repository: Path, commit: str, destination: Path) -> CommitExport:
    validate_pin(repository, commit)
    refuse_booley_dir_repository(repository)
    _require_new_destination(repository, destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=destination.parent, prefix=f".{destination.name}.export-"))
    try:
        drift = _populate(repository, commit, staging)
        staging.chmod(0o755)
        staging.rename(destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return CommitExport(destination, drift)


def refuse_booley_dir_repository(repository: Path) -> None:
    """Refuse a checkout whose own ``.booley`` has a ``.git`` entry, without reading it.

    Its files could differ from what the commit tracks, so a result keyed to the
    commit would not describe the rules in use.
    """
    metadata = booley_dir_parts.LEFTOVER_GIT.under(
        Path(os.path.normpath(repository.absolute())) / BOOLEY_DIR_NAME
    )
    if os.path.lexists(metadata):
        raise CommitExportError(
            f"{metadata} makes the Booley Directory its own Git repository, which Booley "
            "does not read; run booley doctor for the steps to commit .booley/ in "
            "the Project repository"
        )


def _require_new_destination(repository: Path, destination: Path) -> None:
    if os.path.lexists(destination):
        raise CommitExportError(f"export destination already exists: {destination}")
    target = destination.parent.resolve() / destination.name
    for path in (repository, Path(os.path.normpath(repository.absolute())) / BOOLEY_DIR_NAME):
        resolved = path.resolve()
        if target == resolved or target.is_relative_to(resolved):
            raise CommitExportError(
                f"export destination {destination} lies inside the live checkout path {path}"
            )


def _populate(repository: Path, commit: str, root: Path) -> tuple[SubmoduleDrift, ...]:
    rows = _export_repository(repository, commit, root, is_project_root=True)
    _normalize_exported_booley_dir(root, rows, commit)
    booley_dir = root / BOOLEY_DIR_NAME
    selected = (
        configured_submodule_paths(resolve_toml(booley_dir))
        if booley_dir.is_dir() and not booley_dir.is_symlink()
        else None
    )
    drift: list[SubmoduleDrift] = []
    _export_gitlinks(repository, rows, root, PurePosixPath(), selected, drift)
    return tuple(drift)


def _refuse_unnormalizable_old_entries(rows: Mapping[bytes, bytes], commit: str) -> None:
    """Refuse old-layout ``cores/`` and old-layout gitlinks before writing to disk."""
    prefix = f"{BOOLEY_DIR_NAME}/"
    booley_bytes = BOOLEY_DIR_NAME.encode("ascii")
    for name, metadata in rows.items():
        _mode, kind, _oid = metadata.split()
        if name == booley_bytes and kind == b"commit":
            raise CommitExportError(
                f"commit {commit[:12]} keeps {BOOLEY_DIR_NAME} as a separate Git submodule; "
                f"pick a commit after {BOOLEY_DIR_NAME}/ was committed directly in the Project "
                "repository"
            )
        decoded = os.fsdecode(name)
        if not decoded.startswith(prefix):
            continue
        rel = decoded[len(prefix) :]
        for legacy in _LEGACY_CORES_NAMES:
            if rel == legacy or rel.startswith(f"{legacy}/"):
                raise CommitExportError(
                    f"commit {commit[:12]} keeps {BOOLEY_DIR_NAME}/{legacy}/ in the old Booley "
                    f"Directory layout; pick a commit after the move to {BOOLEY_DIR_NAME}/config/"
                )
        rel_path = PurePosixPath(rel)
        if kind == b"commit" and booley_dir_parts.current_relative_path(rel_path) != rel_path:
            raise CommitExportError(
                f"commit {commit[:12]} keeps submodule {decoded} in the old Booley Directory "
                f"layout; pick a commit after the move to {BOOLEY_DIR_NAME}/config/"
            )


def _refuse_escaping_config_tomls(root: Path, booley_dir: Path, commit: str) -> None:
    """Refuse any committed config TOML symlink that resolves outside the export."""
    resolved_root = root.resolve()
    candidates = (
        *(row.under(booley_dir) for row in _CONFIG_TOML_ROWS),
        *(booley_dir / name for name in _LEGACY_CONFIG_TOML_NAMES),
    )
    for path in candidates:
        if path.exists() and not path.resolve().is_relative_to(resolved_root):
            raise CommitExportError(
                f"commit {commit[:12]} redirects {BOOLEY_DIR_NAME}/ config outside the export"
            )


def _refuse_waiver_gitlinks(
    waiver_dirs: tuple[PurePosixPath, ...], rows: Mapping[bytes, bytes], commit: str
) -> None:
    """Refuse gitlinks under ``.booley/`` covered by a configured waiver directory."""
    if not waiver_dirs:
        return
    prefix = f"{BOOLEY_DIR_NAME}/"
    for name, metadata in rows.items():
        if metadata.split()[1] != b"commit":
            continue
        decoded = os.fsdecode(name)
        if not decoded.startswith(prefix):
            continue
        rel = PurePosixPath(decoded[len(prefix) :])
        if any(
            rel == wd
            or rel.is_relative_to(wd)
            or (wd.parts[0] != "config" and wd.is_relative_to(rel))
            for wd in waiver_dirs
        ):
            raise CommitExportError(
                f"commit {commit[:12]} keeps waiver submodule {decoded} in the old Booley "
                f"Directory layout; pick a commit after the move to {BOOLEY_DIR_NAME}/config/"
            )


def _refuse_unnormalizable_waiver_entries(
    booley_dir: Path, waiver_dirs: tuple[PurePosixPath, ...], commit: str
) -> None:
    """Refuse old-layout waiver paths blocked by a committed symlink or non-directory."""
    for wd in waiver_dirs:
        if wd.parts[0] == "config":
            continue
        current = booley_dir
        for part in wd.parts:
            current = current / part
            if not os.path.lexists(current):
                break
            if current.is_symlink() or not current.is_dir():
                raise CommitExportError(
                    f"commit {commit[:12]} keeps {BOOLEY_DIR_NAME}/{wd.as_posix()} as a symlink "
                    f"or non-directory in the old Booley Directory layout; pick a commit after "
                    f"the move to {BOOLEY_DIR_NAME}/config/"
                )


def _map_moved_path(rel: PurePosixPath, move_rules: tuple[_MoveRule, ...]) -> PurePosixPath:
    """Map *rel* through deepest-first *move_rules*, returning on the first covering rule."""
    for old_rel, new_rel, is_dir_rule in move_rules:
        if rel == old_rel:
            return new_rel
        if is_dir_rule and rel.is_relative_to(old_rel):
            return new_rel / rel.relative_to(old_rel)
    return rel


def _collect_retargeted_links(
    booley_dir: Path, move_rules: tuple[_MoveRule, ...]
) -> list[tuple[Path, str]]:
    """Compute new relative targets for symlinks inside *booley_dir* before entries move."""
    retargets: list[tuple[Path, str]] = []
    for entry in _symlinks_under(booley_dir):
        raw_target = entry.readlink()
        if raw_target.is_absolute():
            continue
        old_rel = PurePosixPath(*entry.relative_to(booley_dir).parts)
        new_rel = _map_moved_path(old_rel, move_rules)
        old_resolved = Path(os.path.normpath(entry.parent / raw_target))
        if old_resolved.is_relative_to(booley_dir):
            target_old_rel = PurePosixPath(*old_resolved.relative_to(booley_dir).parts)
            mapped_target = _map_moved_path(target_old_rel, move_rules)
            if mapped_target == target_old_rel:
                mapped_target = booley_dir_parts.current_relative_path(target_old_rel)
            target_new_path = booley_dir / mapped_target
        else:
            target_new_path = old_resolved
        new_link_path = booley_dir / new_rel
        new_target = PurePosixPath(
            *Path(os.path.relpath(target_new_path, new_link_path.parent)).parts
        ).as_posix()
        if new_target != raw_target.as_posix():
            retargets.append((new_link_path, new_target))
    return retargets


def _ensure_real_directory(booley_dir: Path, directory: Path, commit: str) -> None:
    """Create *directory* under *booley_dir*, refusing any symlink or non-directory component."""
    current = booley_dir
    for part in directory.relative_to(booley_dir).parts:
        current = current / part
        if current.is_symlink():
            rel = current.relative_to(booley_dir).as_posix()
            raise CommitExportError(
                f"commit {commit[:12]} cannot normalize {BOOLEY_DIR_NAME}/ through committed "
                f"symlink {BOOLEY_DIR_NAME}/{rel}"
            )
        if os.path.lexists(current):
            if not current.is_dir():
                rel = current.relative_to(booley_dir).as_posix()
                raise CommitExportError(
                    f"commit {commit[:12]} cannot normalize {BOOLEY_DIR_NAME}/: "
                    f"{BOOLEY_DIR_NAME}/{rel} is not a directory"
                )
        else:
            current.mkdir()


def _move_normalized_entry(booley_dir: Path, source: Path, target: Path, commit: str) -> None:
    """Move *source* to *target* inside *booley_dir*, merging disjoint dirs and refusing collisions."""
    if not os.path.lexists(target):
        source.rename(target)
        return
    if not source.is_symlink() and source.is_dir() and not target.is_symlink() and target.is_dir():
        for child in sorted(source.iterdir()):
            _move_normalized_entry(booley_dir, child, target / child.name, commit)
        source.rmdir()
        return
    rel = target.relative_to(booley_dir).as_posix()
    raise CommitExportError(
        f"commit {commit[:12]} has both old and new paths colliding at {BOOLEY_DIR_NAME}/{rel}"
    )


def _prune_empty_parents(directory: Path, *, stop: Path) -> None:
    """Remove empty old container directories up to (not including) *stop*."""
    current = directory
    while current != stop and current.is_relative_to(stop):
        if any(current.iterdir()):
            break
        current.rmdir()
        current = current.parent


def _apply_retargeted_links(retargets: list[tuple[Path, str]]) -> None:
    for link_path, new_target in retargets:
        _replace_symlink(
            link_path,
            new_target,
            target_is_directory=Path(os.path.normpath(link_path.parent / new_target)).is_dir(),
        )


def _normalize_exported_booley_dir(root: Path, rows: Mapping[bytes, bytes], commit: str) -> None:
    """Normalize an exported old-layout ``.booley/`` to the current layout before overlays."""
    booley_dir = Path(os.path.normpath(root / BOOLEY_DIR_NAME))
    if booley_dir.is_symlink() or not booley_dir.is_dir():
        return
    if booley_dir_parts.CONFIG_FOLDER.under(booley_dir).is_symlink():
        raise CommitExportError(
            f"commit {commit[:12]} cannot normalize {BOOLEY_DIR_NAME}/ through committed "
            f"symlink {BOOLEY_DIR_NAME}/config"
        )
    _refuse_escaping_config_tomls(root, booley_dir, commit)
    waiver_dirs = tuple(PurePosixPath(d) for d in configured_project_data_waiver_dirs(booley_dir))
    _refuse_waiver_gitlinks(waiver_dirs, rows, commit)
    _refuse_unnormalizable_waiver_entries(booley_dir, waiver_dirs, commit)
    error = old_layout_error(booley_dir)
    if error is None:
        return
    if error.ambiguous_waiver_dirs:
        dirs = ", ".join(error.ambiguous_waiver_dirs)
        raise CommitExportError(
            f"commit {commit[:12]} has ambiguous [coverage.waivers] directory ({dirs}) in the "
            f"old Booley Directory layout; pick a commit after the move to {BOOLEY_DIR_NAME}/config/"
        )
    if error.collisions:
        first = error.destination(error.collisions[0]).pattern.rstrip("/")
        raise CommitExportError(
            f"commit {commit[:12]} has both old and new paths colliding at {BOOLEY_DIR_NAME}/{first}"
        )
    ordered = sorted(
        error.remaining, key=lambda old: (-len(PurePosixPath(old.rstrip("/")).parts), old)
    )
    move_rules: tuple[_MoveRule, ...] = tuple(
        (
            PurePosixPath(old.rstrip("/")),
            PurePosixPath(error.destination(old).pattern.rstrip("/")),
            old.endswith("/"),
        )
        for old in ordered
    )
    retargets = _collect_retargeted_links(booley_dir, move_rules)
    for old in ordered:
        source = booley_dir / old.rstrip("/")
        if not os.path.lexists(source):
            continue
        target = error.destination(old).under(booley_dir)
        _ensure_real_directory(booley_dir, target.parent, commit)
        _move_normalized_entry(booley_dir, source, target, commit)
        _prune_empty_parents(source.parent, stop=booley_dir)
    _apply_retargeted_links(retargets)


def require_real_placement(root: Path, place: Path) -> None:
    """Refuse a Booley Directory placement that a committed symlink redirects elsewhere.

    The commit's own rows are written first, so a tracked symlink at (or above) the
    placement would otherwise send the Booley Directory export, and its config read,
    to a live path outside the export.
    """
    current = root
    for part in place.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise CommitExportError(
                f"committed symlink {current.relative_to(root).as_posix()} redirects the "
                "Booley Directory placement out of the export"
            )
    if place.exists() and not place.resolve().is_relative_to(root.resolve()):
        raise CommitExportError(f"Booley Directory placement {place} escapes the export")


def _export_repository(
    repository: Path, commit: str, destination: Path, *, is_project_root: bool = False
) -> dict[bytes, bytes]:
    """One repository's tree at *commit*, refusing collisions and transformations first."""
    rows = tree_rows(repository, commit)
    if is_project_root:
        _refuse_unnormalizable_old_entries(rows, commit)
    _refuse_case_collisions(rows)
    attrs = pinned_attributes(repository, commit, list(rows))
    transformed = transformed_path(attrs)
    if transformed is not None:
        raise CommitExportError(
            f"unsupported committed input transformation: {os.fsdecode(transformed)}; "
            "Git LFS and other Git filters or working-tree-encoding attributes are not supported"
        )
    materialize_tree(repository, commit, destination, rows)
    return rows


def _refuse_case_collisions(rows: Mapping[bytes, bytes]) -> None:
    """Refuse paths that a case-insensitive filesystem would merge or overwrite."""
    spellings: dict[str, str] = {}
    for name in rows:
        parts = PurePosixPath(os.fsdecode(name)).parts
        for end in range(1, len(parts) + 1):
            spelling = PurePosixPath(*parts[:end]).as_posix()
            # NFC first: macOS treats canonically equivalent Unicode spellings as one name.
            key = unicodedata.normalize("NFC", spelling).casefold()
            earlier = spellings.setdefault(key, spelling)
            if earlier != spelling:
                raise CommitExportError(
                    f"case-colliding paths cannot be exported: {earlier} and {spelling}"
                )


def _export_gitlinks(
    repository: Path,
    rows: Mapping[bytes, bytes],
    root: Path,
    prefix: PurePosixPath,
    selected: tuple[str, ...] | None,
    drift: list[SubmoduleDrift],
) -> None:
    """Export each selected gitlink of *rows* at its pinned commit, recursively."""
    for name, metadata in rows.items():
        _mode, kind, oid = metadata.split()
        relative = os.fsdecode(name)
        if kind != b"commit":
            continue
        if selected is not None and relative not in selected:
            continue
        source = repository / relative
        shown = prefix / relative
        pinned = oid.decode("ascii")
        if not (source / ".git").exists() or not has_commit(source, pinned):
            raise CommitExportError(
                f"submodule objects missing for {shown}: no initialized checkout holds the "
                f"pinned commit {pinned}; run git submodule update --init"
            )
        nested = _export_repository(source, pinned, root / relative)
        _record_drift(source, shown, pinned, drift)
        _export_gitlinks(source, nested, root / relative, shown, None, drift)


def has_commit(repository: Path, oid: str) -> bool:
    """Whether *oid* is a commit present in *repository*'s object database."""
    try:
        raw_git(repository, "cat-file", "-e", f"{oid}^{{commit}}")
    except FileCommitError:
        return False
    return True


def _record_drift(
    source: Path, shown: PurePosixPath, pinned: str, drift: list[SubmoduleDrift]
) -> None:
    """Report, never raise, a live submodule that differs from its exported gitlink."""
    head = raw_git(source, "rev-parse", "HEAD").strip().decode("ascii")
    changes = raw_git(
        source,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=normal",
        "--ignore-submodules=all",
    )
    if head != pinned or changes:
        drift.append(SubmoduleDrift(shown, pinned, head, dirty=bool(changes)))
