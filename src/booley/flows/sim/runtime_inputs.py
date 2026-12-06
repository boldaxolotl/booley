"""Materialize Target-declared runtime inputs at the Simulation execution seam."""

from __future__ import annotations

import filecmp
import shutil
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from booley.core.directories import make_directories
from booley.core.file_hash import file_sha256_and_size
from booley.flows.artifact_durability import durable_copy, durable_directory

if TYPE_CHECKING:
    from booley.fusesoc.fusesoc_registry import ResolvedTarget
    from booley.targets.domain import TargetInput


class RuntimeInputError(RuntimeError):
    """A declared staged input cannot be made available safely."""


@dataclass(frozen=True)
class RuntimeInputBinding:
    """Authenticated attempt-owned input and its exposed destination."""

    declaration_id: str
    authoritative_copy: Path
    destination: str
    method: str
    bytes: int
    sha256: str
    owned: bool

    def result_document(self, *, reference_path: str, owner: str) -> dict[str, object]:
        """Return the exact durable Result binding."""
        return {
            "declaration_id": self.declaration_id,
            "authoritative_copy": {
                "path": reference_path,
                "bytes": self.bytes,
                "sha256": self.sha256,
                "kind": "runtime_input",
                "owner": owner,
            },
            "destination": self.destination,
            "method": self.method,
            "destination_bytes": self.bytes,
            "destination_sha256": self.sha256,
            "owned": self.owned,
        }


def declared_runtime_inputs(resolved: ResolvedTarget) -> tuple[str, ...]:
    """Return build-relative ``user`` files staged by FuseSoC ``copyto``."""
    return tuple(
        file.name
        for file in resolved.files
        if file.file_type.lower() == "user" and not Path(file.name).is_absolute()
    )


def preview_runtime_inputs(inputs: Iterable[TargetInput]) -> tuple[str, ...]:
    """Return declared ``copyto`` destinations before FuseSoC resolution."""
    destinations: list[str] = []
    for item in inputs:
        copyto = item.attributes.get("copyto")
        if item.file_type.lower() == "user" and copyto and not Path(str(copyto)).is_absolute():
            destinations.append(str(copyto))
    return tuple(destinations)


def _runtime_input_matches(source: Path, destination: Path) -> bool:
    """Whether the destination preserves the declared input bytes."""
    return destination.is_file() and filecmp.cmp(source, destination, shallow=False)


def _destination_parent_conflict(run_cwd: Path, relative: Path) -> str | None:
    """Describe an existing parent that cannot hold a runtime input."""
    current = run_cwd
    for component in relative.parts[:-1]:
        current /= component
        if current.is_symlink():
            return f"run input destination contains a symlink: {relative}"
        if not current.exists():
            return None
        if not current.is_dir():
            return f"run input destination parent is not a directory: {relative}"
    return None


def _prepare_destination_parent(
    run_cwd: Path, destination: Path, owned_directories: list[Path]
) -> None:
    """Create and remember only missing parent directories."""
    if conflict := _destination_parent_conflict(run_cwd, destination):
        raise RuntimeInputError(conflict)
    current = run_cwd
    for component in destination.parts[:-1]:
        current /= component
        if not current.exists():
            current.mkdir()
            owned_directories.append(current)


def _copy_to_destination(source: Path, destination: Path, owned_destinations: list[Path]) -> None:
    """Copy *source* to *destination* as a regular file and record ownership."""
    try:
        shutil.copyfile(source, destination, follow_symlinks=False)
    except OSError:
        if not destination.is_symlink() and destination.is_file():
            with suppress(OSError):
                destination.unlink()
        raise
    owned_destinations.append(destination)


def _cleanup_staged_copies(owned_destinations: list[Path], owned_directories: list[Path]) -> None:
    """Remove staged copies and empty directories created for this run."""
    failure: OSError | None = None
    for destination in reversed(owned_destinations):
        try:
            if destination.is_file() and not destination.is_symlink():
                destination.unlink()
        except OSError as exc:
            failure = failure or exc
    for directory in reversed(owned_directories):
        # A missing directory, or a consumer-created sibling that this run does not own:
        # never recurse through a shared directory to remove it.
        with suppress(OSError):
            directory.rmdir()
    if failure is not None:
        raise RuntimeInputError(
            f"could not clean simulation runtime inputs: {failure}"
        ) from failure


@contextmanager
def materialize_runtime_inputs(
    build_dir: Path, run_cwd: Path, inputs: Iterable[str]
) -> Iterator[None]:
    """Expose declared build-staged inputs in ``run_cwd`` as regular copies for one run."""
    declared = tuple(inputs)
    if not declared:
        yield
        return
    build = build_dir.resolve()
    run = run_cwd.resolve()
    if not build.is_dir():
        raise RuntimeInputError(f"simulation build directory does not exist: {build}")
    if not run.is_dir():
        raise RuntimeInputError(f"simulation run directory does not exist: {run}")
    owned_destinations: list[Path] = []
    owned_directories: list[Path] = []
    try:
        for value in declared:
            relative = safe_runtime_relative(value)
            source = (build / relative).resolve()
            if not source.is_relative_to(build) or not source.is_file():
                raise RuntimeInputError(f"declared staged input is missing: {value}")
            _prepare_destination_parent(run, relative, owned_directories)
            destination = run / relative
            if destination.exists() or destination.is_symlink():
                if not _runtime_input_matches(source, destination):
                    raise RuntimeInputError(
                        f"run input conflicts with an existing path: {relative}"
                    )
                continue
            _copy_to_destination(source, destination, owned_destinations)
        yield
    except OSError as exc:
        raise RuntimeInputError(f"could not expose runtime input: {exc}") from exc
    finally:
        _cleanup_staged_copies(owned_destinations, owned_directories)


@contextmanager
def materialize_simulation_record_runtime_inputs(
    *,
    bundle_root: Path,
    attempt_root: Path,
    run_cwd: Path,
    declarations: Iterable[dict[str, str]],
    owned_run_directory: bool,
) -> Iterator[tuple[RuntimeInputBinding, ...]]:
    """Copy declared inputs into one attempt, then expose and clean them safely.

    The attempt copy is authoritative. A shared or owned run directory receives
    temporary copies; no path is sourced from the mutable bundle again after
    this step.
    """
    copies_root = attempt_root / "runtime-inputs"
    if copies_root.exists():
        raise RuntimeInputError("attempt runtime-input directory already exists")
    durable_directory(copies_root)
    bindings: list[RuntimeInputBinding] = []
    owned_destinations: list[Path] = []
    owned_directories: list[Path] = []
    try:
        for declaration in declarations:
            bindings.append(
                _materialize_simulation_record_input(
                    declaration,
                    bundle_root,
                    copies_root,
                    run_cwd,
                    owned_run_directory,
                    owned_destinations,
                    owned_directories,
                )
            )
        yield tuple(bindings)
    finally:
        _cleanup_staged_copies(owned_destinations, owned_directories)


def _materialize_simulation_record_input(
    declaration: dict[str, str],
    bundle_root: Path,
    copies_root: Path,
    run_cwd: Path,
    owned_run_directory: bool,
    owned_destinations: list[Path],
    owned_directories: list[Path],
) -> RuntimeInputBinding:
    required = {"declaration_id", "source_artifact_path", "destination"}
    if set(declaration) != required:
        raise RuntimeInputError("runtime input declaration has unexpected fields")
    source_relative = safe_runtime_relative(declaration["source_artifact_path"])
    destination_relative = safe_runtime_relative(declaration["destination"])
    source = bundle_root / source_relative
    if source.is_symlink() or not source.is_file():
        raise RuntimeInputError(f"declared runtime input is missing: {source_relative}")
    authoritative = copies_root / destination_relative
    make_directories(authoritative.parent)
    durable_copy(source, authoritative)
    hex_digest, size = file_sha256_and_size(authoritative)
    digest = "sha256:" + hex_digest
    destination = run_cwd / destination_relative
    _prepare_destination_parent(run_cwd, destination_relative, owned_directories)
    method, owned = _expose_simulation_record_input(
        authoritative, destination, destination_relative, owned_run_directory, owned_destinations
    )
    if file_sha256_and_size(destination) != (hex_digest, size):
        raise RuntimeInputError(f"runtime input authentication failed: {destination_relative}")
    return RuntimeInputBinding(
        declaration["declaration_id"],
        authoritative,
        destination_relative.as_posix(),
        method,
        size,
        digest,
        owned,
    )


def _expose_simulation_record_input(
    authoritative: Path,
    destination: Path,
    relative: Path,
    owned_run_directory: bool,
    owned_destinations: list[Path],
) -> tuple[str, bool]:
    if owned_run_directory and destination.resolve(strict=False) == authoritative.resolve():
        return "copy", True
    if destination.exists() or destination.is_symlink():
        if not _runtime_input_matches(authoritative, destination):
            raise RuntimeInputError(f"run input conflicts with an existing path: {relative}")
        return "identical_existing", False
    _copy_to_destination(authoritative, destination, owned_destinations)
    return "copy", True


def safe_runtime_relative(value: str) -> Path:
    path = Path(value)
    if (
        not value
        or "\\" in value
        # Same verdict on every OS: a rooted ("/abs") or drive ("C:x") path is
        # not relative, even where the host's own Path would call it relative.
        or PurePosixPath(value).anchor
        or PureWindowsPath(value).anchor
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise RuntimeInputError(f"invalid runtime input path: {value!r}")
    return path


__all__ = [
    "RuntimeInputBinding",
    "RuntimeInputError",
    "declared_runtime_inputs",
    "materialize_runtime_inputs",
    "materialize_simulation_record_runtime_inputs",
    "preview_runtime_inputs",
    "safe_runtime_relative",
]
