"""Discover and read the project's authored ``.core`` files.

Finds every authored ``.core`` under the Project Root (skipping build trees,
the Booley Directory, and projected cores), reads one into a YAML document,
detects static setup hazards, fingerprints the set into the Target catalog's snapshot id, plans
the core library FuseSoC setup scans, and reads per-Target fields from a core
document. Data-only: no FuseSoC CLI runs here.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from fusesoc.utils import yaml_read as fusesoc_yaml_read

from booley.core import doctor_selftest
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.fusesoc.projected_core_cleanup import PROJECTED_CORE_PREFIX
from booley.targets.domain import FuseSocError
from booley.targets.selection import vlnv_key as _vlnv_key

# FuseSoC's implicit fallback Target — CAPI2 plumbing, not a Booley config, so
# it is never enumerated as a selectable ``--target`` name (decision 10).
_IMPLICIT_TARGET = "default"

# Path components that mark a generated FuseSoC build/cache tree. ``.core`` files
# unearthed under these are resolution artifacts, not authored design-description.
_BUILD_DIR_NAMES = frozenset({"build", "_build", ".runtime"})

# The Booley Directory (``.booley``). It holds linked git worktrees
# (``.booley/t3-worktrees/`` and ``.booley/worktrees/<name>``) — each a full clone
# carrying a COPY of the project's ``.core`` files with the same VLNV. A stale copy left
# there shadows the core at the Project Root in FuseSoC's recursive ``--cores-root`` scan
# (silently building the worktree's RTL, not ``/work``'s) and collapses under
# Booley's own version-dedup (:func:`_enumerate_all`). No ``.core`` below it is a
# source. Setup hands the core library plan's ignored directories to the launcher, so its
# walk skips them; ``booley init`` also drops a ``FUSESOC_IGNORE`` marker here to protect
# FuseSoC runs started by hand.
_STATE_DIR_NAME = ".booley"


@dataclass(frozen=True)
class CoreSetupHazard:
    """A statically detectable condition that makes FuseSoC setup unsafe."""

    kind: str
    path: Path
    detail: str
    target: Path | None = None


# ---------------------------------------------------------------------------
# .core enumeration — trusted, data-only, no CLI
# ---------------------------------------------------------------------------


DOCTOR_FLOW_NAMES = frozenset({"sim", "lint", "synth", "fpga"})


def core_target_eda_tool(core_doc: Mapping[str, Any], name: str) -> str | None:
    """Return the EDA tool a Target declares, read from ``.core`` YAML.

    Prefers the flow-API ``flow_options.tool`` (the authoring convention,
    Phase-0) and falls back to the upstream ``default_tool`` mirror. ``None`` when the
    Target is absent or declares neither.
    """
    targets = core_doc.get("targets") or {}
    if not isinstance(targets, Mapping):
        return None
    target = targets.get(name)
    if not isinstance(target, Mapping):
        return None
    flow_options = target.get("flow_options")
    if isinstance(flow_options, Mapping) and flow_options.get("tool"):
        return str(flow_options["tool"])
    default_eda_tool = target.get("default_tool")  # upstream FuseSoC CAPI2 field
    return str(default_eda_tool) if default_eda_tool else None


def core_target_flow(core_doc: Mapping[str, Any], name: str) -> str | None:
    """Return a Target's CAPI2 ``flow`` (``sim``/``lint``/``generic``…), or ``None``.

    The intent discriminator the EDA tool cannot give (``verilator`` backs both
    ``sim`` and ``lint``): a Target needs a testbench iff ``flow == 'sim'``.
    """
    targets = core_doc.get("targets") or {}
    if not isinstance(targets, Mapping):
        return None
    target = targets.get(name)
    if not isinstance(target, Mapping):
        return None
    flow = target.get("flow")
    return str(flow) if flow else None


def core_target_toplevel(core_doc: Mapping[str, Any], name: str) -> str:
    """Return a Target's statically-declared ``toplevel``, read from ``.core`` YAML.

    The cheap, subprocess-free analog of :attr:`ResolvedTarget.toplevel`: a sim
    Target's ``toplevel`` is its TB top (decision 4). Most Targets declare it as a
    literal in the ``.core`` (only a ``depends``/parameter-derived top needs a full
    resolve), so a display/preview that needs the TB top can read it here without
    running ``fusesoc``. CAPI2 also allows a *list* of tops (common in upstream
    cores: ``toplevel: [testbench]``); that renders space-joined rather than as
    Python's ``['testbench']`` repr. ``""`` when the Target is absent or declares
    no toplevel.
    """
    targets = core_doc.get("targets") or {}
    if not isinstance(targets, Mapping):
        return ""
    target = targets.get(name)
    if not isinstance(target, Mapping):
        return ""
    toplevel = target.get("toplevel")
    if isinstance(toplevel, (list, tuple)):
        return " ".join(str(t) for t in toplevel)
    return str(toplevel) if toplevel else ""


def discover_cores(project_root: Path | str) -> list[Path]:
    """Return every authored ``.core`` under *project_root*, sorted.

    Git metadata and generated build/cache trees (``build/``, ``.runtime/``)
    are skipped — a ``.core`` copied there by a prior resolution is an
    artifact, not a source.
    The Booley Directory (:data:`_STATE_DIR_NAME`) is skipped:
    linked git worktrees carry stale VLNV-colliding copies of the project's
    cores that must never shadow the authored source. Directories
    carrying a ``FUSESOC_IGNORE`` marker file are skipped as well, mirroring
    FuseSoC's own library-scanner convention, so vendored third-party cores
    (with their unresolvable deps and colliding Target names) stay out of the
    project's selectable Targets.

    Doctor's lint fail-path self-test also gets its packaged cores, listed last.
    """
    root = Path(project_root)
    cores = sorted(_scan_core_root(root, root / BOOLEY_DIR_NAME))
    for extra in _doctor_fixture_roots():
        cores += sorted(_scan_core_root(extra, extra / BOOLEY_DIR_NAME))
    return cores


def _doctor_fixture_roots() -> tuple[Path, ...]:
    """Return the packaged cores roots this process's Doctor self-test adds."""
    if not doctor_selftest.lint_fixture_requested(os.environ):
        return ()
    return (doctor_selftest.lint_fixture_root(),)


def target_snapshot_id(project_root: Path | str) -> str:
    """Content identity for one Project's authored Target inputs."""
    root = Path(project_root).resolve()
    digest = hashlib.sha256(str(root).encode())
    for path in discover_cores(root):
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            relative = str(path)
        digest.update(relative.encode())
        try:
            digest.update(path.read_bytes())
        except OSError as exc:
            digest.update(f"unreadable:{type(exc).__name__}:{exc}".encode())
    return digest.hexdigest()


@dataclass(frozen=True)
class CoreLibraryPlan:
    """Prepared FuseSoC library roots."""

    roots: tuple[Path, ...]
    ignored_dirs: tuple[frozenset[str], ...]


def _core_library_ignored_dirs(root: Path) -> frozenset[str]:
    """Return paths CoreManager must prune from the Project-root library."""
    booley_dir = root / BOOLEY_DIR_NAME
    excluded_roots: set[Path] = set()
    recursive_aliases: set[Path] = set()
    symlink_targets: set[Path] = set()
    for current, dirnames, _filenames in os.walk(root, followlinks=False):
        directory = Path(current)
        retained: list[str] = []
        for name in dirnames:
            candidate = directory / name
            resolved = Path(os.path.realpath(candidate))
            if name == _STATE_DIR_NAME or candidate == booley_dir or name in _BUILD_DIR_NAMES:
                if candidate.is_symlink() and (
                    directory == resolved or directory.is_relative_to(resolved)
                ):
                    recursive_aliases.add(candidate)
                else:
                    excluded_roots.add(resolved)
                continue
            retained.append(name)
            if candidate.is_symlink():
                symlink_targets.add(resolved)
        dirnames[:] = retained
    recursive_aliases.update(
        hazard.path
        for hazard in _recursive_symlink_hazards(root, booley_dir)
        if hazard.target is not None
    )
    ignored = (
        excluded_roots
        | recursive_aliases
        | {
            target
            for target in symlink_targets
            if any(target.is_relative_to(excluded) for excluded in excluded_roots)
        }
    )
    return frozenset(str(path) for path in ignored)


def prepare_core_library_plan(project_root: Path | str) -> CoreLibraryPlan:
    """Describe the FuseSoC library view for one Project."""
    root = Path(project_root).resolve()
    extra = _doctor_fixture_roots()
    return CoreLibraryPlan(
        (root, *extra), (_core_library_ignored_dirs(root), *(frozenset[str]() for _ in extra))
    )


def core_setup_hazards(project_root: Path | str) -> list[CoreSetupHazard]:
    """Return offline ``provider:`` and recursive-symlink setup hazards.

    FuseSoC follows source-tree directory symlinks while scanning core roots.
    A link back to its own ancestor therefore makes setup recurse forever.
    Walking with ``followlinks=False`` lets Booley detect that shape without
    entering it. Published cores with a top-level ``provider:`` are reported
    separately because selecting one asks FuseSoC to fetch remote sources even
    when the checkout already contains them.
    """
    root = Path(project_root)
    hazards = _recursive_symlink_hazards(root, root / BOOLEY_DIR_NAME)
    for core_file in discover_cores(root):
        try:
            provider = read_core(core_file).get("provider")
        except FuseSocError:
            continue  # the schema/readability audit owns malformed cores
        if provider:
            hazards.append(
                CoreSetupHazard(
                    kind="provider",
                    path=core_file,
                    detail="top-level provider block requests a remote source fetch",
                )
            )
    return sorted(hazards, key=lambda h: (h.kind, str(h.path)))


def _recursive_symlink_hazards(scan_root: Path, skip: Path) -> list[CoreSetupHazard]:
    """Find directory links that resolve to their own ancestor.

    *skip* is the Booley Directory pruned from the walk; the default ``.booley``
    name is pruned with it.
    """
    hazards: list[CoreSetupHazard] = []
    excluded = {".git", _STATE_DIR_NAME, *_BUILD_DIR_NAMES}
    for current, dirnames, filenames in os.walk(scan_root, followlinks=False):
        directory = Path(current)
        if (directory / "FUSESOC_IGNORE").is_file():
            dirnames.clear()
            continue
        dirnames[:] = [
            name for name in dirnames if name not in excluded and directory / name != skip
        ]
        for name in (*dirnames, *filenames):
            link = directory / name
            if not link.is_symlink():
                continue
            try:
                target = link.resolve(strict=True)
            except RuntimeError:
                hazards.append(
                    CoreSetupHazard(
                        kind="recursive-symlink",
                        path=link,
                        detail="symlink chain contains a cycle",
                    )
                )
                continue
            except OSError:
                continue  # broken/non-readable links are not recursion hazards
            if not target.is_dir():
                continue
            if directory == target or directory.is_relative_to(target):
                hazards.append(
                    CoreSetupHazard(
                        kind="recursive-symlink",
                        path=link,
                        detail=f"directory link resolves to ancestor {target}",
                        target=target,
                    )
                )
        # ``followlinks=False`` is the primary guard; removing links from the
        # pending names makes that non-recursion explicit and future-proof.
        dirnames[:] = [name for name in dirnames if not (directory / name).is_symlink()]
    return hazards


def _scan_core_root(root: Path, skip: Path) -> list[Path]:
    """Collect authored ``.core`` files under *root* (unsorted).

    *skip* is an extra directory to prune, the relocated Booley Directory of a
    Project-root walk; the default ``.booley`` name is always pruned.
    """
    cores: list[Path] = []
    excluded = {".git", _STATE_DIR_NAME, *_BUILD_DIR_NAMES}
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        directory = Path(current)
        if "FUSESOC_IGNORE" in filenames:
            dirnames.clear()
            continue
        # Prune before descent so mutable Git object directories cannot race
        # discovery. Exclusions are relative to this scan root, preserving the
        # F-13 rule for Project roots that are themselves ticket worktrees.
        dirnames[:] = [
            name for name in dirnames if name not in excluded and directory / name != skip
        ]
        for name in filenames:
            if not name.endswith(".core"):
                continue
            if name.startswith(PROJECTED_CORE_PREFIX):
                continue  # generated view; authoritative copy is scanned separately
            cores.append(directory / name)
    return cores


def read_core(core_file: Path | str) -> dict[str, Any]:
    """Parse a ``.core`` (CAPI2) into a dict, resolving ``<<:`` inheritance as FuseSoC does.

    A ``.core`` is YAML with a leading ``CAPI=2:`` marker line; it parses as an
    ordinary mapping (the marker becomes a harmless ``CAPI=2`` key), so no
    special stripping is needed. Merge keys are deep-merged by FuseSoC's own
    reader, so a child Target's ``flow_options`` read here match what FuseSoC
    builds from it (#5077). FuseSoC's schema validation is not run.
    """
    path = Path(core_file)
    try:
        # SyntaxError: FuseSoC's verdict on a non-mapping merge value, and its wrapper
        # of YAML parser errors. TypeError/AttributeError: merge_dict meeting a mapping
        # and a non-mapping under one key. RecursionError: a cyclic merge.
        # UnicodeDecodeError: a file that is not UTF-8 (a ValueError, not an OSError).
        doc = fusesoc_yaml_read(path.read_text(encoding="utf-8"))
    except (
        OSError,
        UnicodeDecodeError,
        yaml.YAMLError,
        SyntaxError,
        TypeError,
        AttributeError,
        RecursionError,
    ) as exc:
        raise FuseSocError(f"could not read .core {path}: {exc}") from exc
    if not isinstance(doc, Mapping):
        raise FuseSocError(f".core {path} is not a YAML mapping")
    return dict(doc)


@dataclass(frozen=True)
class CoreDocuments:
    """One read of every discovered ``.core``.

    Documents are keyed by discovered path, in discovery order, so classification
    rebases a symlinked core's files from the link's directory; read failures keep
    discovery order so the first one is raised first.
    """

    documents: Mapping[Path, dict[str, Any]]
    failures: tuple[FuseSocError, ...]


def read_core_documents(project_root: Path | str) -> CoreDocuments:
    """Read every authored ``.core`` once, keeping each read failure apart."""
    documents: dict[Path, dict[str, Any]] = {}
    failures: list[FuseSocError] = []
    for core_file in discover_cores(project_root):
        try:
            documents[core_file] = read_core(core_file)
        except FuseSocError as exc:
            failures.append(exc)
    return CoreDocuments(documents, tuple(failures))


def core_target_flow_options(core_doc: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """Return a Target's declared ``flow_options`` mapping, ``{}`` when absent or not a mapping."""
    targets = core_doc.get("targets") or {}
    if not isinstance(targets, Mapping):
        return {}
    target = targets.get(name)
    if not isinstance(target, Mapping):
        return {}
    flow_options = target.get("flow_options")
    return flow_options if isinstance(flow_options, Mapping) else {}


def core_target_flow_option(core_doc: Mapping[str, Any], name: str, option: str) -> Any:
    """Return a Target's ``flow_options.<option>`` value, or ``None``.

    Reads the flow-API ``flow_options`` mapping the same way :func:`core_target_eda_tool`
    reads ``flow_options.tool`` — used to check host-side that mandatory edalize
    plumbing (e.g. Yosys's required ``arch``) is present without a full resolve.
    """
    return core_target_flow_options(core_doc, name).get(option)


def core_target_doctor_flows(core_doc: Mapping[str, Any], name: str) -> tuple[str, ...]:
    """Return the validated Doctor Flow list declared by one Target.

    Invalid metadata is returned as no selection; :func:`core_schema_errors`
    owns the actionable boundary error so cheap enumeration can still present
    every healthy Target in a core containing one malformed declaration.
    """
    booley = core_target_flow_option(core_doc, name, "booley")
    if not isinstance(booley, Mapping):
        return ()
    doctor = booley.get("doctor")
    if not isinstance(doctor, list):
        return ()
    if any(not isinstance(flow, str) or flow not in DOCTOR_FLOW_NAMES for flow in doctor):
        return ()
    if len(set(doctor)) != len(doctor):
        return ()
    return tuple(doctor)


def core_target_is_doctor_selftest(core_doc: Mapping[str, Any], name: str) -> bool:
    """Return whether one Target is reserved for Doctor's fail-path proof."""
    booley = core_target_flow_option(core_doc, name, "booley")
    return isinstance(booley, Mapping) and booley.get("doctor_selftest") is True


def core_target_names(core_doc: Mapping[str, Any]) -> list[str]:
    """Return the selectable Target names declared by a parsed ``.core``.

    The implicit ``default`` Target is excluded — it is FuseSoC's resolution
    fallback, not a Booley config (decision 10).
    """
    targets = core_doc.get("targets") or {}
    if not isinstance(targets, Mapping):
        return []
    return [name for name in targets if name != _IMPLICIT_TARGET]


def core_identity_key(core_doc: Mapping[str, Any]) -> str:
    """The parsed core's version-independent ``vendor:library:name`` identity.

    ``""`` when the ``.core`` declares no usable ``name:`` — a malformed core is
    FuseSoC's to reject at resolve, not this reader's.
    """
    vlnv = core_doc.get("name")
    return _vlnv_key(vlnv) if isinstance(vlnv, str) and vlnv else ""
