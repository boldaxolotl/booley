"""Lease and allocate immutable-path Simulation build generations."""

from __future__ import annotations

import contextvars
import hashlib
import importlib.metadata
import importlib.util
import json
import logging
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from enum import StrEnum
from pathlib import Path
from typing import IO, Any, TypeVar

import yaml

from booley.core.atomic_files import atomic_write_once
from booley.core.boundary import as_dict, require_dict
from booley.core.build_paths import prepare_work_roots, work_root_for, write_build_tree_stamp
from booley.core.directories import make_directories, safe_rmtree
from booley.core.doctor_selftest import bad_selftest_requested
from booley.core.file_hash import file_sha256
from booley.core.file_lock import (
    WAIT_REPORT_GRACE_S,
    LockTimeoutError,
    release_file_lock,
    reset_child_lease_fd,
    set_child_lease_fd,
    wait_for_file_lock,
)
from booley.core.sharing_retry import replace_file
from booley.flows import edam as edam_layer
from booley.flows import state_retention
from booley.flows.run_log import RUN_LOG_NAME
from booley.flows.terminal_progress import announce_unit
from booley.fusesoc import target_setup
from booley.runtime.supervised_execution import current_supervised_execution
from booley.targets.catalog import TargetCatalog, TargetCompileSurface
from booley.targets.domain import FuseSocError, TargetHandle

from . import build_reuse
from .build import PreparedSimulationBuild


class SimulationBuildSlotError(RuntimeError):
    """A Simulation build slot cannot be used safely."""


class SimulationBuildLeaseTimeoutError(SimulationBuildSlotError):
    """The Target slot lease stayed busy for the whole bounded wait."""


class SimulationBuildLeaseStoppedError(SimulationBuildSlotError):
    """The supervised execution stopped while waiting for the Target slot lease."""


class CacheDecision(StrEnum):
    """Why a build was, or was not, served by the slot's retained image."""

    UNEXAMINED = "unexamined"
    HIT = "hit"
    REUSE_UNSUPPORTED = "reuse unsupported"
    MISSING_PROVENANCE = "missing provenance"
    CHANGED_KEY = "changed source, recipe, or tool"
    CHANGED_SOURCE = "changed source"
    CHANGED_ARTIFACT = "changed artifact"


logger = logging.getLogger(__name__)

_GENERATION_DIR = "g"
# The names ``new_generation`` allocates.
_GENERATION_NAME = re.compile(r"[0-9a-f]{16}")
# How long one lease attempt blocks before the wait rechecks cancellation.
_LEASE_SLICE_S = 0.5


def _runtime_artifacts(prepared: PreparedSimulationBuild) -> tuple[Path, ...]:
    """Select the exact image that the current concrete adapter will launch."""
    root = prepared.build_root
    if prepared.eda_tool == "icarus":
        scripts = tuple(root.glob("*.scr"))
        if len(scripts) != 1:
            raise SimulationBuildSlotError(
                f"expected one Icarus image descriptor in {root}, found {len(scripts)}"
            )
        native = tuple(sorted(root.glob("*.vpi")))
        return (scripts[0], scripts[0].with_suffix(""), *native)
    if prepared.resolved.cocotb_module:
        names = ("Vtop",)
    else:
        names = (f"V{prepared.toplevel}", f"V{prepared.toplevel}.exe")
    images = tuple(root / name for name in names if (root / name).is_file())
    if len(images) != 1:
        raise SimulationBuildSlotError(
            f"expected one Verilator image in {root}, found {len(images)}"
        )
    if not os.access(images[0], os.X_OK):
        raise SimulationBuildSlotError(f"Verilator image is not executable: {images[0]}")
    return images


_IdentityT = TypeVar("_IdentityT")
_BUILD_MANIFEST = ".booley-build-manifest.json"
_RUNTIME_INPUTS_DIR = ".booley-runtime-inputs"
# Files Booley itself writes into a generation around a build or launch.
_RESERVED_PREFIXES = (".booley-adapter-", ".a-")


def _has_unhashed_source_name(prepared: PreparedSimulationBuild) -> bool:
    """Report a generation file the build-input snapshot skips by its name or folder.

    FuseSoC exports sources and headers into the generation, where
    a listed file named like one Booley writes (a reserved prefix, ``run.log`` or a
    file under the runtime-input folder) would escape the reuse key, so its edit
    would reuse a stale build. Only Booley's own run log and overlay are exempt.
    """
    own = (prepared.build_root / RUN_LOG_NAME, prepared.build_root / _RUNTIME_INPUTS_DIR)
    return any(
        (
            path.name == RUN_LOG_NAME
            or path.name.startswith(_RESERVED_PREFIXES)
            or _RUNTIME_INPUTS_DIR in path.parts
        )
        and not any(path == item or item in path.parents for item in own)
        for path in prepared.work_root.rglob("*")
    )


def _walk_build_inputs(
    prepared: PreparedSimulationBuild, identify: Callable[[Path], _IdentityT]
) -> dict[str, _IdentityT]:
    """Map each file already present in a generation to *identify* of it, with the usual refusals."""
    root = prepared.work_root
    identities: dict[str, _IdentityT] = {}
    try:
        for path in sorted(root.rglob("*")):
            if _RUNTIME_INPUTS_DIR in path.parts:
                continue
            if path.is_symlink():
                raise SimulationBuildSlotError(f"symlinked generated build input: {path}")
            if path.is_dir():
                continue
            if path.name == RUN_LOG_NAME or path.name.startswith(_RESERVED_PREFIXES):
                continue
            if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                raise SimulationBuildSlotError(f"unsafe generated build input: {path}")
            identities[path.relative_to(root).as_posix()] = identify(path)
        return identities
    except OSError as exc:
        raise SimulationBuildSlotError(f"cannot read generated build input: {exc}") from exc


def snapshot_build_inputs(prepared: PreparedSimulationBuild) -> dict[str, str]:
    """Snapshot files already present in a newly resolved generation."""
    return _walk_build_inputs(prepared, file_sha256)


def stat_identity(path: Path) -> tuple[int, ...]:
    """The inode, mode, size and times of *path*: any write, chmod or replace changes it."""
    info = path.lstat()
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def stat_build_inputs(prepared: PreparedSimulationBuild) -> dict[str, tuple[int, ...]]:
    """Like :func:`snapshot_build_inputs`, by stat identity, so no file is read."""
    return _walk_build_inputs(prepared, stat_identity)


def verify_existing_build_inputs(
    prepared: PreparedSimulationBuild, before: Mapping[str, str]
) -> None:
    """Reject edits to staged inputs while allowing new Pre-Sim outputs."""
    after = snapshot_build_inputs(prepared)
    if any(after.get(name) != digest for name, digest in before.items()):
        raise SimulationBuildSlotError("Simulation build input changed during Pre-Sim Commands")


def verify_existing_build_stats(
    prepared: PreparedSimulationBuild, before: Mapping[str, tuple[int, ...]]
) -> None:
    """:func:`verify_existing_build_inputs` by stat identity."""
    after = stat_build_inputs(prepared)
    if any(after.get(name) != identity for name, identity in before.items()):
        raise SimulationBuildSlotError("Simulation build input changed during Pre-Sim Commands")


def resolve_target_compile_surface(handle: TargetHandle) -> TargetCompileSurface:
    """Resolve explicit compile inputs once through the handle's catalog snapshot."""
    try:
        return TargetCatalog.build(handle.project_root).compile_inputs(handle)
    except (FuseSocError, OSError, RuntimeError, ValueError) as exc:
        raise SimulationBuildSlotError(
            f"cannot resolve compile inputs for Target {handle.identity!r}: {exc}"
        ) from exc


def _compile_input_identity(project_root: Path, path: Path) -> str:
    try:
        identity = path.relative_to(project_root).as_posix()
    except ValueError:
        identity = str(path)
    if path.is_symlink():
        identity += f" -> {path.readlink()}"
    return identity


def project_compile_surface(surface: TargetCompileSurface) -> dict[str, str]:
    """Snapshot one already-resolved Target compile-input surface."""
    result: dict[str, str] = {}
    try:
        for path in surface.authored_paths:
            identity = _compile_input_identity(surface.project_root, path)
            if identity in result:
                continue
            if not path.is_file():
                raise SimulationBuildSlotError(f"Project compile input is not a file: {path}")
            result[identity] = file_sha256(path)
    except OSError as exc:
        raise SimulationBuildSlotError(f"cannot capture Project compile inputs: {exc}") from exc
    return result


def _python_recipe_identity() -> str | None:
    """Hash the Python implementations that produce and interpret this recipe."""
    digest = hashlib.sha256()
    try:
        for name in ("booley", "fusesoc", "edalize"):
            spec = importlib.util.find_spec(name)
            if spec is None:
                return None
            locations = (
                (Path(spec.origin).parent,)
                if spec.origin is not None
                else tuple(Path(path) for path in spec.submodule_search_locations or ())
            )
            if not locations:
                return None
            for package in locations:
                for path in sorted(package.rglob("*.py")):
                    digest.update(name.encode("utf-8"))
                    digest.update(path.relative_to(package).as_posix().encode("utf-8"))
                    digest.update(file_sha256(path).encode("ascii"))
        return digest.hexdigest()
    except OSError:
        return None


def _json_digest(value: object) -> str:
    """Return the SHA-256 of *value*'s canonical JSON encoding."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _recipe_package_versions() -> dict[str, str]:
    """Versions of the packages that write and interpret the build recipe."""
    return {name: importlib.metadata.version(name) for name in ("fusesoc", "edalize")}


# Make variables that can rewrite the recipe out of sight; reuse declines.
_REUSE_DECLINING_ENVIRONMENT = ("EDALIZE_LAUNCHER", "MAKEFLAGS", "MFLAGS")
_REUSE_SCHEMA = 2


def _verilator_reuse_key(
    prepared: PreparedSimulationBuild,
    inputs: Mapping[str, str],
    environment: Mapping[str, str],
    variant: str,
) -> tuple[str, build_reuse.VerilatorIdentity] | None:
    """Key a stock Edalize Verilator recipe by its complete pre-build identity.

    The variant is keyed, so no two variants share a key even when their builds
    are identical; Doctor's deliberately broken self-test image is never retained.
    Includes, dependency cores and C++/DPI sources are accepted: the
    post-build read closure proves what was actually read.
    """
    if (
        prepared.resolved.cocotb_module
        or prepared.core_closure is None
        or bad_selftest_requested(environment)
        or any(environment.get(name) for name in _REUSE_DECLINING_ENVIRONMENT)
    ):
        return None
    try:
        if not _stock_verilator_recipe(prepared):
            return None
        build_environment = {**environment, **_generation_neutral(prepared)}
        identity_environment = dict(build_environment)
        if build_reuse.SANDBOX_IMAGE_ID_ENV in environment:
            identity_environment[build_reuse.SANDBOX_IMAGE_ID_ENV] = environment[
                build_reuse.SANDBOX_IMAGE_ID_ENV
            ]
        else:
            identity_environment.pop(build_reuse.SANDBOX_IMAGE_ID_ENV, None)
        identity = build_reuse.verilator_identity(identity_environment)
        python_recipe = _python_recipe_identity()
        if identity is None or python_recipe is None:
            return None
        keyed_inputs = _jobs_neutral_inputs(prepared, inputs)
        if keyed_inputs is None:
            return None
        record = _verilator_key_record(
            prepared, keyed_inputs, identity, python_recipe, build_environment, variant
        )
        return _json_digest(record), identity
    except (OSError, UnicodeError, yaml.YAMLError, importlib.metadata.PackageNotFoundError):
        return None


def _stock_verilator_recipe(prepared: PreparedSimulationBuild) -> bool:
    """Accept an EDAM without hooks or VPI whose Makefile is the stock recipe."""
    edam = as_dict(yaml.safe_load(prepared.resolved.edam_path.read_text(encoding="utf-8")))
    if edam is None or edam.get("hooks") or edam.get("vpi"):
        return False
    return build_reuse.stock_verilator_recipe(prepared.build_root)


def _verilator_key_record(
    prepared: PreparedSimulationBuild,
    inputs: Mapping[str, str],
    identity: build_reuse.VerilatorIdentity,
    python_recipe: str,
    build_environment: Mapping[str, str],
    variant: str,
) -> dict[str, object]:
    """Assemble everything a Verilator reuse key hashes."""
    return {
        "schema": _REUSE_SCHEMA,
        "tool_kind": "verilator",
        "target": prepared.target_identity,
        "variant": variant,
        "inputs": dict(inputs),
        "cores": dict(prepared.core_closure or {}),
        "tool": identity.digest,
        "recipe": python_recipe,
        "versions": _recipe_package_versions(),
        "environment": build_reuse.build_environment_digest(
            build_environment, prepared.build_root, identity
        ),
        "target_environment": sorted(_generation_neutral(prepared).items()),
        "option_patch": prepared.option_patch.to_json() if prepared.option_patch else None,
    }


def _generation_neutral(prepared: PreparedSimulationBuild) -> dict[str, str]:
    """Return the Target build environment without its generation path.

    The compiler cache stamps the generation into ``CCACHE_BASEDIR`` and a
    ``-fdebug-prefix-map``; neither changes simulation behavior, and keeping
    them would make every generation's key unique.
    """
    generation = str(prepared.build_root.absolute())
    return {
        name: value.replace(generation, "<generation>")
        for name, value in prepared.environment.items()
    }


def _jobs_neutral_inputs(
    prepared: PreparedSimulationBuild, inputs: Mapping[str, str]
) -> dict[str, str] | None:
    """Return *inputs* with Booley's own make jobs count left out of the key.

    The count follows the Job's core share, so it differs between otherwise
    identical runs. FuseSoC writes it into the Makefile's compile line and the
    EDAM's ``make_options`` list; each carrier is keyed by the text around that
    one token. ``None`` when a carrier does not hold Booley's options exactly
    once, so reuse declines instead of keying something unproven.
    """
    keyed = dict(inputs)
    if not prepared.booley_make_options:
        return keyed
    jobs, *rest = (re.escape(option) for option in prepared.booley_make_options)
    patterns = {
        prepared.build_root / "Makefile": re.compile(
            rf"(?m) (?P<jobs>{jobs})" + "".join(f" {option}" for option in rest) + "$"
        ),
        prepared.resolved.edam_path: re.compile(
            rf"(?m)^(?P<indent>[ \t]*)- (?P<jobs>{jobs})"
            + "".join(rf"\n(?P=indent)- {option}" for option in rest)
            + "$"
        ),
    }
    for path, pattern in patterns.items():
        text = path.read_text(encoding="utf-8")
        matches = list(pattern.finditer(text))
        if len(matches) != 1:
            return None
        start, end = matches[0].span("jobs")
        # The prefix keeps a neutral digest distinct from any raw SHA-256.
        keyed[path.relative_to(prepared.work_root).as_posix()] = "booley-jobs-neutral:" + (
            _json_digest([text[:start], text[end:]])
        )
    return keyed


def _ambient_environment(prepared: PreparedSimulationBuild) -> dict[str, str]:
    """The process environment minus what the Target build environment overrides.

    The key hashes the Target build environment whole, so only ambient names
    can reach a generated makefile unhashed.
    """
    return {name: value for name, value in os.environ.items() if name not in prepared.environment}


def _matching_hashes(root: Path, recorded: Mapping[str, str]) -> bool:
    """Whether every recorded file exists under *root* with its recorded digest."""
    return all(
        (root / name).is_file() and file_sha256(root / name) == digest
        for name, digest in recorded.items()
    )


def _build_identity_key(build_root: Path) -> str:
    """The manifest's reuse input key when the build is reusable, else the manifest's digest."""
    manifest_path = build_root / ".booley-build-manifest.json"
    manifest = require_dict(
        json.loads(manifest_path.read_text(encoding="utf-8")), field="build manifest"
    )
    if manifest["reusable"] is True:
        return str(manifest["input_key"])
    return file_sha256(manifest_path)


def _seal_generation(root: Path) -> None:
    """Clear the write bits of every file under *root*, and of its folders on POSIX.

    Windows folders stay as they are: their read-only attribute does not stop adding
    files and only gets in the way of deleting them. A link a build step left behind is
    skipped: chmod would follow it out of the generation. A path with no write bit is
    left alone, so pinning a sealed generation again does not touch its ctime, which a
    coverage run launching from it compares.
    """
    for directory, _folders, files in os.walk(root, topdown=False):
        for name in files:
            path = Path(directory, name)
            if not path.is_symlink():
                _clear_write_bits(path)
        if os.name != "nt":
            _clear_write_bits(Path(directory))


def _clear_write_bits(path: Path) -> None:
    """Drop the write bits of *path* unless it has none."""
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o222:
        path.chmod(mode & ~0o222)


def simulation_build_slot(handle: TargetHandle, variant: str = "") -> Path:
    """Return a selector-independent, checkout-local slot for one Target variant."""
    parent = work_root_for(handle.project_root, "sim", "slot").parent
    identity = f"{handle.identity}\0{variant}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return parent / digest[:20]


def locate_pinned_build(slot: Path, recorded: Mapping[str, str]) -> Path:
    """Return the build root of the generation a record pinned, without leasing *slot*.

    It is the folder of the generation's one build manifest, which is written only at the
    build root. A pin keeps the generation from pruning, so reading it needs no lease.

    Raises ``SimulationBuildSlotError`` when the generation is missing or its build identity
    key differs from the recorded one.
    """
    name = recorded.get("generation", "")
    if not _GENERATION_NAME.fullmatch(name):
        raise SimulationBuildSlotError(f"recorded Simulation generation {name!r} is invalid")
    root = slot / _GENERATION_DIR / name
    try:
        manifests = [] if root.is_symlink() else list(root.rglob(_BUILD_MANIFEST))
        if len(manifests) != 1 or manifests[0].is_symlink():
            raise SimulationBuildSlotError("expected one build manifest")
        build_root = manifests[0].parent
        key = _build_identity_key(build_root)
    except (OSError, ValueError, KeyError, TypeError, SimulationBuildSlotError) as exc:
        raise SimulationBuildSlotError(
            f"recorded Simulation generation {name} is missing: {exc}"
        ) from exc
    if key != recorded.get("build_identity_key"):
        raise SimulationBuildSlotError(
            f"recorded Simulation generation {name} has a different build identity key"
        )
    return build_root


def preview_generation_root(handle: TargetHandle, variant: str = "") -> Path:
    """Describe an unallocated generation path without touching slot state."""
    return simulation_build_slot(handle, variant) / _GENERATION_DIR / "<generation>"


class TargetBuildLease(AbstractContextManager["TargetBuildLease"]):
    """Hold the Target build lease of one slot, marked for child processes to inherit."""

    def __init__(self, slot: Path, *, wait_s: float) -> None:
        self.slot = slot
        self._wait_s = wait_s
        self._lock: IO[str] | None = None
        self._lease_token: contextvars.Token[int | None] | None = None

    def __enter__(self) -> TargetBuildLease:
        try:
            make_directories(self.slot)
            lock = (self.slot / "lease.lock").open("a+", encoding="utf-8")
            try:
                self._wait_for_lease(lock)
            except BaseException:
                lock.close()
                raise
            self._lock = lock
            write_build_tree_stamp(self.slot / state_retention.SLOT_STAMP)
            self._lease_token = set_child_lease_fd(lock.fileno())
            return self
        except SimulationBuildSlotError:
            raise
        except (OSError, RuntimeError) as exc:
            raise SimulationBuildSlotError(
                f"cannot lease Simulation slot {self.slot}: {exc}"
            ) from exc

    def _wait_for_lease(self, lock: IO[str]) -> None:
        """Wait up to the build timeout for the lease, reporting and watching for a stop."""
        started = time.monotonic()
        deadline = started + self._wait_s
        reported = False
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                wait_for_file_lock(lock, timeout_s=min(_LEASE_SLICE_S, remaining))
                return
            except LockTimeoutError:
                pass
            if not reported and time.monotonic() - started >= WAIT_REPORT_GRACE_S:
                announce_unit("waiting for the Simulation build slot")
                reported = True
            scope = current_supervised_execution()
            if scope is not None and scope.cancelled():
                raise SimulationBuildLeaseStoppedError(
                    f"stopped waiting for Simulation slot {self.slot}: "
                    f"{scope.describe_cancellation()}"
                )
            if time.monotonic() >= deadline:
                raise SimulationBuildLeaseTimeoutError(
                    f"Simulation slot {self.slot} stayed busy for {self._wait_s:g}s "
                    "(the build timeout)"
                )

    def __exit__(self, _type: object, _value: object, _traceback: object) -> None:
        lock, self._lock = self._lock, None
        token, self._lease_token = self._lease_token, None
        if token is not None:
            reset_child_lease_fd(token)
        if lock is not None:
            try:
                release_file_lock(lock)
            finally:
                lock.close()


class SimulationBuildSession(AbstractContextManager["SimulationBuildSession"]):
    """Hold one Target slot across preparation, selected tests, and artifact capture."""

    def __init__(self, handle: TargetHandle, variant: str = "", *, wait_s: float) -> None:
        """Lease one slot; leaving it deletes generations no pointer names and no pin holds."""
        self.handle = handle
        self.variant = variant
        self.slot = simulation_build_slot(handle, variant)
        self._lease = TargetBuildLease(self.slot, wait_s=wait_s)
        self._leased = False
        self.cache_decision: CacheDecision = CacheDecision.UNEXAMINED
        # Set by the last Verilator ``reusable_key``; scopes read-closure paths.
        self._verilator_identity: build_reuse.VerilatorIdentity | None = None
        # Wall-clock time each generation's inputs were first captured.
        self._captured_ns: dict[Path, int] = {}

    def __enter__(self) -> SimulationBuildSession:
        prepare_work_roots(self.handle.project_root)
        self._lease.__enter__()
        self._leased = True
        return self

    def new_generation(self) -> Path:
        """Allocate an empty, never-reused FuseSoC output root under the lease."""
        if not self._leased:
            raise SimulationBuildSlotError("Simulation slot is not leased")
        generations = self.slot / _GENERATION_DIR
        try:
            generations.mkdir(exist_ok=True)
            candidate = generations / secrets.token_hex(8)
            candidate.mkdir()
            return candidate
        except OSError as exc:
            raise SimulationBuildSlotError(
                f"cannot allocate Simulation generation: {exc}"
            ) from exc

    def capture_inputs(self, prepared: PreparedSimulationBuild) -> Mapping[str, str]:
        """Capture the bytes present immediately before compilation."""
        self._captured_ns.setdefault(prepared.work_root, time.time_ns())
        return snapshot_build_inputs(prepared)

    def reusable_key(
        self, prepared: PreparedSimulationBuild, inputs: Mapping[str, str]
    ) -> str | None:
        """Return a key only for an input and installation closure we can prove.

        Only a Verilator build is keyed; an Icarus build is cheap, so it always
        builds fresh.
        """
        # A declined call must not leave an earlier identity scoping closures.
        self._verilator_identity = None
        if prepared.eda_tool != "verilator":
            return None
        keyed = _verilator_reuse_key(prepared, inputs, os.environ, self.variant)
        if keyed is None or _has_unhashed_source_name(prepared):
            return None
        key, self._verilator_identity = keyed
        return key

    def try_reuse(
        self, candidate: PreparedSimulationBuild, key: str | None
    ) -> PreparedSimulationBuild | None:
        """Validate the current pointer and reconstruct its resolved build data."""
        if key is None:
            self.cache_decision = CacheDecision.REUSE_UNSUPPORTED
            return None
        self.cache_decision = CacheDecision.MISSING_PROVENANCE
        try:
            pointer = json.loads((self.slot / "current.json").read_text(encoding="utf-8"))
            root = self.slot / _GENERATION_DIR / pointer["generation"]
            build_root = root / pointer["build_root"]
            manifest = json.loads(
                (build_root / ".booley-build-manifest.json").read_text(encoding="utf-8")
            )
            rejection = self._hit_rejection(root, build_root, manifest, key)
            if rejection is None and not self._read_closure_matches(root, manifest):
                rejection = CacheDecision.CHANGED_SOURCE
            if rejection is not None:
                self.cache_decision = rejection
                return None
            selected = self._restore_prepared_build(root, candidate)
            self.cache_decision = CacheDecision.HIT
            return selected
        except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError):
            # A record Booley wrote is parseable; anything else is missing provenance.
            return None

    def retained_artifacts(self, prepared: PreparedSimulationBuild) -> tuple[Path, ...]:
        """Return the launch artifacts of an image ``try_reuse`` just verified."""
        return _runtime_artifacts(prepared)

    def _read_closure_matches(self, root: Path, manifest: Mapping[str, object]) -> bool:
        """Re-hash every file a retained Verilator build reported reading."""
        identity = self._verilator_identity
        if identity is None:
            return False
        return build_reuse.verify_read_closure(
            manifest.get("read_closure"), root, identity, self.handle.project_root
        )

    def _restore_prepared_build(
        self, root: Path, candidate: PreparedSimulationBuild
    ) -> PreparedSimulationBuild:
        edam_rel = candidate.resolved.edam_path.relative_to(candidate.work_root)
        resolved = target_setup.parse_edam(
            root / edam_rel, target=candidate.resolved.name, vlnv=candidate.resolved.vlnv
        )
        make_rel = edam_layer.relpath_for_make(resolved.build_root, self.handle.project_root)
        return PreparedSimulationBuild(
            target=candidate.target,
            target_identity=candidate.target_identity,
            resolved=resolved,
            work_root=root,
            build_root=resolved.build_root,
            eda_tool=candidate.eda_tool,
            toplevel=candidate.toplevel,
            make_argv=tuple(edam_layer.make_command(make_rel)),
            environment=candidate.environment,
            fileset=candidate.fileset,
            core_closure=candidate.core_closure,
        )

    def discard_candidate(self, root: Path) -> None:
        """Remove the unused fresh generation after a verified hit."""
        try:
            if root.exists():
                safe_rmtree(root, protect_git_root=False)
        except OSError as exc:
            raise SimulationBuildSlotError(f"cannot discard unused candidate: {exc}") from exc

    @staticmethod
    def _hit_rejection(
        root: Path, build_root: Path, manifest: Mapping[str, Any], key: str
    ) -> CacheDecision | None:
        """Name why a manifest does not match the candidate, or ``None`` for a hit."""
        if (
            manifest.get("schema") != _REUSE_SCHEMA
            or manifest.get("reusable") is not True
            or manifest.get("input_key") != key
        ):
            return CacheDecision.CHANGED_KEY
        if not _matching_hashes(root, manifest["inputs"]):
            return CacheDecision.CHANGED_SOURCE
        if not _matching_hashes(build_root, manifest["artifacts"]):
            return CacheDecision.CHANGED_ARTIFACT
        return None

    def authorize_fresh_image(
        self, prepared: PreparedSimulationBuild, inputs: Mapping[str, str], key: str | None = None
    ) -> tuple[Path, ...]:
        """Record the built image and return its launch artifact paths."""
        try:
            current_inputs = snapshot_build_inputs(prepared)
            if any(current_inputs.get(name) != digest for name, digest in inputs.items()):
                raise SimulationBuildSlotError("Simulation build input changed during compilation")
            closure, reason = self._fresh_read_closure(prepared, key)
            if closure is None:
                if key is not None:
                    logger.info(
                        "Simulation build %s is not reusable: %s", prepared.work_root.name, reason
                    )
                key = None
            artifacts = _runtime_artifacts(prepared)
            hashes = {
                path.relative_to(prepared.build_root).as_posix(): file_sha256(path)
                for path in artifacts
            }
            self._write_manifest(prepared, inputs, key, hashes, closure or {}, reason)
            if key is not None:
                self._promote_pointer(prepared)
            return artifacts
        except (OSError, RuntimeError) as exc:
            raise SimulationBuildSlotError(f"cannot record Simulation image: {exc}") from exc

    def _fresh_read_closure(
        self, prepared: PreparedSimulationBuild, key: str | None
    ) -> tuple[dict[str, str] | None, str]:
        """Record what a keyed build read; ``None`` downgrades it to non-reusable."""
        unproven = "complete compiler input closure not established"
        if key is None:
            return None, unproven
        identity = self._verilator_identity
        captured_ns = self._captured_ns.get(prepared.work_root)
        if identity is None or captured_ns is None:
            return None, unproven
        try:
            closure = build_reuse.collect_read_closure(
                prepared.build_root,
                prepared.work_root,
                identity,
                self.handle.project_root,
                captured_ns,
            )
            unkeyed = build_reuse.unkeyed_build_environment(
                prepared.build_root, identity, _ambient_environment(prepared)
            )
        except (build_reuse.ReadClosureError, OSError, UnicodeError) as exc:
            return None, f"{unproven}: {exc}"
        if unkeyed:
            return None, f"{unproven}: generated makefiles read unkeyed environment {unkeyed}"
        return closure, ""

    @staticmethod
    def _write_manifest(
        prepared: PreparedSimulationBuild,
        inputs: Mapping[str, str],
        key: str | None,
        hashes: Mapping[str, str],
        read_closure: Mapping[str, str],
        reason: str,
    ) -> None:
        manifest = {
            "schema": _REUSE_SCHEMA,
            "target_identity": prepared.target_identity,
            "generation": prepared.work_root.name,
            "reusable": key is not None,
            "reason": reason,
            "input_key": key,
            "inputs": dict(inputs),
            "artifacts": dict(hashes),
            "read_closure": dict(read_closure),
        }
        root = prepared.build_root
        temporary = root / f".booley-build-manifest-{secrets.token_hex(8)}.tmp"
        temporary.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        replace_file(temporary, root / ".booley-build-manifest.json")

    def _promote_pointer(self, prepared: PreparedSimulationBuild) -> None:
        pointer = {
            "generation": prepared.work_root.name,
            "build_root": prepared.build_root.relative_to(prepared.work_root).as_posix(),
        }
        temporary = self.slot / f".current-{secrets.token_hex(8)}.tmp"
        temporary.write_text(json.dumps(pointer, sort_keys=True), encoding="utf-8")
        replace_file(temporary, self.slot / "current.json")

    def pin_generation(self, prepared: PreparedSimulationBuild, holder: Path) -> dict[str, str]:
        """Keep *prepared*'s generation while the folder *holder* exists; return its identity.

        The build identity key is the manifest's reuse input key when the build is
        reusable, else the digest of the manifest.
        """
        if not self._leased:
            raise SimulationBuildSlotError("Simulation build slot is not leased")
        try:
            key = _build_identity_key(prepared.build_root)
            generation = prepared.work_root.name
            pin = state_retention.pin_text(holder, self.slot).encode("ascii")
            pins = self.slot / state_retention.SLOT_PINS / generation
            make_directories(pins)
            atomic_write_once(pins / hashlib.sha256(pin).hexdigest(), pin)
            _seal_generation(prepared.work_root)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SimulationBuildSlotError(f"cannot pin Simulation generation: {exc}") from exc
        return {"generation": generation, "build_identity_key": key}

    def restore_pinned(
        self, candidate: PreparedSimulationBuild, recorded: Mapping[str, str]
    ) -> PreparedSimulationBuild:
        """Rebind *candidate* to the generation a record pinned, when it is still that build.

        Raises ``SimulationBuildSlotError`` when the generation is missing or its build
        identity key differs from the recorded one.
        """
        if not self._leased:
            raise SimulationBuildSlotError("Simulation build slot is not leased")
        name = recorded.get("generation", "")
        if not _GENERATION_NAME.fullmatch(name):
            raise SimulationBuildSlotError(f"recorded Simulation generation {name!r} is invalid")
        root = self.slot / _GENERATION_DIR / name
        build_root = root / candidate.build_root.relative_to(candidate.work_root)
        try:
            key = _build_identity_key(build_root)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SimulationBuildSlotError(
                f"recorded Simulation generation {name} is missing: {exc}"
            ) from exc
        if key != recorded.get("build_identity_key"):
            raise SimulationBuildSlotError(
                f"recorded Simulation generation {name} has a different build identity key"
            )
        return self._restore_prepared_build(root, candidate)

    def __exit__(self, _type: object, _value: object, _traceback: object) -> None:
        if self._leased:
            self._leased = False
            try:
                self._prune_generations()
            finally:
                self._lease.__exit__(None, None, None)

    def _prune_generations(self) -> None:
        """Delete every unpinned generation ``current.json`` does not name; log what cannot go."""
        try:
            pointer = json.loads((self.slot / "current.json").read_text(encoding="utf-8"))
            current = pointer["generation"]
        except (OSError, ValueError, KeyError, TypeError):
            current = None
        generations = self.slot / _GENERATION_DIR
        if generations.is_symlink():
            logger.warning("not pruning Simulation generations through the link %s", generations)
            return
        try:
            pinned = state_retention.pinned_generations(self.slot)
        except OSError as exc:
            pins = self.slot / state_retention.SLOT_PINS
            logger.warning("not pruning Simulation generations; cannot read %s: %s", pins, exc)
            return
        try:
            entries = list(generations.iterdir())
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning("cannot list Simulation generations in %s: %s", generations, exc)
            return
        for entry in entries:
            if entry.name == current or entry.name in pinned:
                continue
            if not _GENERATION_NAME.fullmatch(entry.name):
                continue
            try:
                safe_rmtree(entry, protect_git_root=False)
            except OSError as exc:
                logger.warning("cannot delete unused Simulation generation %s: %s", entry, exc)
        self._prune_dead_pins(pinned)

    def _prune_dead_pins(self, pinned: frozenset[str]) -> None:
        """Delete the pins of generations no pin with an existing holder keeps."""
        try:
            folders = list((self.slot / state_retention.SLOT_PINS).iterdir())
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning("cannot list Simulation generation pins in %s: %s", self.slot, exc)
            return
        for folder in folders:
            if folder.name in pinned or not folder.is_dir():
                continue
            try:
                safe_rmtree(folder, protect_git_root=False)
            except OSError as exc:
                logger.warning("cannot delete dead Simulation generation pins %s: %s", folder, exc)


__all__ = [
    "CacheDecision",
    "SimulationBuildLeaseStoppedError",
    "SimulationBuildLeaseTimeoutError",
    "SimulationBuildSession",
    "SimulationBuildSlotError",
    "TargetCompileSurface",
    "locate_pinned_build",
    "preview_generation_root",
    "project_compile_surface",
    "resolve_target_compile_surface",
    "simulation_build_slot",
    "snapshot_build_inputs",
    "stat_build_inputs",
    "verify_existing_build_inputs",
    "verify_existing_build_stats",
]
