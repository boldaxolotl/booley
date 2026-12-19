"""Classify a Target's sources and close over its core dependencies.

Walks CAPI2 ``depend`` closures for the selectable Targets, canonicalizes
core-relative paths against the Project Root, inventories filesets a Target
can select, preflights missing sources, and classifies each file as RTL or
testbench source.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from fusesoc.capi2.exprs import Expr
from fusesoc.capi2.schema.fileset import Fileset
from fusesoc.capi2.schema.target import Target
from fusesoc.coremanager import DependencyError
from fusesoc.vlnv import Vlnv
from pydantic import ValidationError

from booley.core.host_shell import quote_arg
from booley.fusesoc import core_discovery, core_schema, target_enumeration
from booley.targets.domain import (
    CoreSources,
    FuseSocError,
    MissingSourceError,
    TargetHandle,
    TargetRef,
)
from booley.targets.selection import vlnv_key as _vlnv_key

# ---------------------------------------------------------------------------
# Selectable-target dependency closure — scopes host-side ``.core`` audits to
# the cores the project actually drives (SETUP-19). On a 208-core FuseSoC
# monorepo the security/provenance audit would otherwise fold in every
# unselectable core's scripts/paths and FAIL doctor on cores that can never be
# a selectable Target. No ``[fusesoc]`` scope configured → ``None`` (audit every
# core, the historical single-core behavior).
# ---------------------------------------------------------------------------


def _vln_identity(token: str) -> str:
    """Canonical ``vendor:library:name`` identity via FuseSoC's ``Vlnv``."""
    try:
        return str(Vlnv(token).vln_str())
    except (SyntaxError, ValueError):
        return _vlnv_key(token)


def _str_tuple(raw: Any) -> tuple[str, ...]:
    return (
        tuple(item for item in raw if isinstance(item, str))
        if isinstance(raw, (list, tuple))
        else ()
    )


def _parse_target_filesets(raw: Any) -> list[str]:
    """Merge a Target's ``filesets`` and ``filesets_append`` via FuseSoC's ``Target`` model."""
    if not isinstance(raw, Mapping):
        return []
    projected = {
        k: raw[k] for k in ("filesets", "filesets_append") if k in raw and raw[k] is not None
    }
    if not projected:
        return []
    try:
        return [str(name) for name in Target[Expr].model_validate(projected).filesets]
    except ValidationError:
        return [
            *_str_tuple(projected.get("filesets")),
            *_str_tuple(projected.get("filesets_append")),
        ]


def _parse_fileset(raw: Any, *, keys: tuple[str, ...]) -> Fileset[Expr] | None:
    """Project *keys* of a raw fileset mapping through FuseSoC's ``Fileset`` model."""
    if not isinstance(raw, Mapping):
        return None
    projected = {key: raw[key] for key in keys if key in raw and raw[key] is not None}
    if not projected:
        return Fileset[Expr]()
    try:
        return Fileset[Expr].model_validate(projected)
    except ValidationError:
        return None


def _depend_entries(entries: Any) -> set[tuple[str, str]]:
    """``(identity key, written form)`` pairs named by a CAPI2 ``depend:`` list."""
    pairs: set[tuple[str, str]] = set()
    if not isinstance(entries, (list, tuple)):
        return pairs
    for entry in entries:
        if not isinstance(entry, str):
            continue
        for possible in core_schema.capi2_expr_values(entry):
            written = possible.strip().strip("()").strip()
            if written:
                pairs.add((_vln_identity(written), written))
    return pairs


def _fileset_depends(fileset: Mapping[str, Any]) -> set[tuple[str, str]]:
    """A fileset's ``depend`` merged with ``depend_append`` via FuseSoC's ``Fileset``."""
    parsed = _parse_fileset(fileset, keys=("depend", "depend_append"))
    if parsed is not None:
        return _depend_entries(parsed.depend)
    return _depend_entries(fileset.get("depend")) | _depend_entries(fileset.get("depend_append"))


def _target_depend_entries(core_doc: Mapping[str, Any], target: str) -> set[tuple[str, str]]:
    """Depend entries a single Target pulls in."""
    targets = core_doc.get("targets") or {}
    target_def = targets.get(target) if isinstance(targets, Mapping) else None
    if not isinstance(target_def, Mapping):
        return set()
    pairs = _depend_entries(target_def.get("depend"))
    filesets = core_doc.get("filesets") or {}
    for fs_name in possible_target_fileset_names(target_def):
        fileset = filesets.get(fs_name) if isinstance(filesets, Mapping) else None
        if isinstance(fileset, Mapping):
            pairs |= _fileset_depends(fileset)
    return pairs


def _core_depend_entries(core_doc: Mapping[str, Any]) -> set[tuple[str, str]]:
    """Every depend entry a core declares (all targets + all filesets)."""
    pairs: set[tuple[str, str]] = set()
    targets = core_doc.get("targets")
    if isinstance(targets, Mapping):
        for target_def in targets.values():
            if isinstance(target_def, Mapping):
                pairs |= _depend_entries(target_def.get("depend"))
    filesets = core_doc.get("filesets")
    if isinstance(filesets, Mapping):
        for fileset in filesets.values():
            if isinstance(fileset, Mapping):
                pairs |= _fileset_depends(fileset)
    return pairs


def _index_core_documents(
    project_root: Path, documents: Mapping[Path, Mapping[str, Any]] | None = None
) -> tuple[dict[Path, Mapping[str, Any]], dict[str, list[Path]]]:
    """Capture/index core documents by VLNV identity."""
    if documents is None:
        documents = core_discovery.read_core_documents(project_root).documents
    docs = {core_file.resolve(): doc for core_file, doc in documents.items()}
    by_key: dict[str, list[Path]] = {}
    for core_file, doc in docs.items():
        vlnv = doc.get("name")
        if isinstance(vlnv, str) and vlnv:
            by_key.setdefault(_vln_identity(vlnv), []).append(core_file)
    return docs, by_key


def _safe_project_core_manager(project_root: Path) -> Any | None:
    """Build an ``IgnoringCoreManager`` for *project_root*, returning ``None`` on error."""
    try:
        return core_schema.project_core_manager(project_root)[1]
    except (DependencyError, FuseSocError, OSError, RuntimeError, SyntaxError, ValueError):
        return None


def _core_manager_closure(
    project_root: Path,
    seed_refs: Collection[TargetRef | TargetHandle],
    core_manager: Any | None,
    docs: Mapping[Path, Mapping[str, Any]],
) -> tuple[set[Path], set[str]]:
    """Return in-project dependency core paths and provided keys resolved by ``CoreManager``."""
    manager = (
        core_manager if core_manager is not None else _safe_project_core_manager(project_root)
    )
    if manager is None:
        return set(), set()
    resolved_paths: set[Path] = set()
    provided_keys: set[str] = set()
    for ref in seed_refs:
        if not ref.vlnv:
            continue
        try:
            top = manager.get_core(Vlnv(ref.vlnv))
            if Path(top.core_file).resolve() != ref.core_file.resolve():
                continue
            flags = core_schema.target_dependency_flags(top, ref.name)
            top.get_depends(dict(flags))
            resolved = manager.get_depends(top.name, dict(flags))
        except (DependencyError, OSError, RuntimeError, SyntaxError, ValueError):
            continue
        for core in resolved:
            core_path = Path(core.core_file).resolve()
            if core_path not in docs:
                continue
            resolved_paths.add(core_path)
            provided_keys.add(_vln_identity(str(core.name)))
            for virtual in core.get_virtuals():
                provided_keys.add(_vln_identity(str(virtual)))
    return resolved_paths, provided_keys


def _walk_core_closure(
    project_root: Path,
    seed_refs: Collection[TargetRef | TargetHandle],
    *,
    documents: Mapping[Path, Mapping[str, Any]] | None = None,
    core_manager: Any | None = None,
    use_core_manager: bool = True,
) -> tuple[frozenset[Path], frozenset[str]]:
    """Walk the dependency cores of *seed_refs*: ``(closure, unprovided entries)``.

    Combines the conservative all-branch identity walk with FuseSoC's
    ``CoreManager`` resolution (unioning any in-project ``virtual:`` providers
    ``CoreManager`` resolves without shrinking the conservative set).
    """
    docs, by_key = _index_core_documents(project_root, documents)
    closure: set[Path] = set()
    unprovided: set[tuple[str, str]] = set()
    frontier: set[tuple[str, str]] = set()
    for ref in seed_refs:
        resolved_ref = ref.core_file.resolve()
        closure.add(resolved_ref)
        doc = docs.get(resolved_ref)
        if doc is not None:
            frontier |= _target_depend_entries(doc, ref.name)
    has_depends = bool(frontier)
    checked_manager = not use_core_manager
    while frontier or (has_depends and not checked_manager):
        if not frontier:
            checked_manager = True
            manager_paths, provided_keys = _core_manager_closure(
                project_root, seed_refs, core_manager, docs
            )
            unprovided = {(k, w) for k, w in unprovided if k not in provided_keys}
            for core_file in manager_paths - closure:
                closure.add(core_file)
                frontier |= _core_depend_entries(docs[core_file])
            continue
        next_frontier: set[tuple[str, str]] = set()
        for key, written in frontier:
            providers = by_key.get(key, ())
            if not providers:
                unprovided.add((key, written))
            for core_file in providers:
                if core_file in closure:
                    continue
                closure.add(core_file)
                next_frontier |= _core_depend_entries(docs.get(core_file, {}))
        frontier = next_frontier
    return frozenset(closure), frozenset(written for _key, written in unprovided)


def _selectable_core_closure_for_refs(
    project_root: Path,
    seed_refs: Collection[TargetRef | TargetHandle],
    *,
    documents: Mapping[Path, Mapping[str, Any]] | None = None,
    core_manager: Any | None = None,
    use_core_manager: bool = True,
) -> frozenset[Path]:
    """Walk dependency cores from references already selected by an adapter."""
    return _walk_core_closure(
        project_root,
        seed_refs,
        documents=documents,
        core_manager=core_manager,
        use_core_manager=use_core_manager,
    )[0]


def _unprovided_dependencies(
    project_root: Path,
    seed_refs: Collection[TargetRef | TargetHandle],
    *,
    documents: Mapping[Path, Mapping[str, Any]] | None = None,
    core_manager: Any | None = None,
) -> tuple[str, ...]:
    """Written ``depend:`` entries in the closure that no Project core provides, sorted."""
    return tuple(
        sorted(
            _walk_core_closure(
                project_root, seed_refs, documents=documents, core_manager=core_manager
            )[1]
        )
    )


def unprovided_dependency_hint(dependencies: Sequence[str]) -> str:
    """The one hint naming ``depend:`` entries no Project ``.core`` provides."""
    names = ", ".join(f"'{name}'" for name in dependencies)
    many = len(dependencies) > 1
    return (
        f"no Project .core provides {names}: the Sandbox has no FuseSoC libraries "
        f"and cannot fetch them; copy {'each' if many else 'it'} into the repository "
        f"as a .core, or drop {'its' if many else 'the'} depend: (check first whether "
        "the testbench guards its use with an `ifdef` or defines the module itself)"
    )


def unprovided_dependency_suffix(
    project_root: Path,
    seed_refs: Collection[TargetRef | TargetHandle],
    *,
    documents: Mapping[Path, Mapping[str, Any]] | None = None,
    core_manager: Any | None = None,
) -> str:
    """``"\\n" + hint`` for a failure message, or ``""`` when every depend is provided."""
    missing = _unprovided_dependencies(
        project_root, seed_refs, documents=documents, core_manager=core_manager
    )
    return f"\n{unprovided_dependency_hint(missing)}" if missing else ""


def core_relative_to_project(core_file: Path | str, project_root: Path | str, path: str) -> str:
    """A fileset path (core-dir-relative per CAPI2) re-based project-root-relative.

    For a ``.core`` at the Project Root this is the identity — which is why consumers that
    joined fileset paths straight onto the Project Root used to get away with
    it — but a nested core declares its files relative to the ``.core``'s own
    directory. Purely lexical (normpath, never ``resolve()``): reach-through
    symlinks must keep their project-relative spelling, not collapse to their
    targets.
    """
    # FuseSoC values can cross a Windows/POSIX process boundary (for example,
    # a provider-generated prospective checkout inspected in Linux). Treat both
    # separators as lexical path separators regardless of this process's host.
    portable_path = path.replace("\\", "/")
    joined = os.path.normpath(str(Path(core_file).parent / portable_path))
    # Forward slashes always — .core files are authored that way, and consumers
    # compare against git ls-files output (also forward-slash on every OS).
    return os.path.relpath(joined, str(project_root)).replace("\\", "/")


def canonical_project_path(project_root: Path | str, path: Path | str) -> str:
    """Resolve *path* and express an in-project target project-relative.

    Target files exposed beside a ``.core`` can be symlinks into the repository. Consumers that edit files or compare them with Git output
    need the tracked target path, not the resolution-link spelling. Paths that
    resolve outside the project stay absolute so they cannot masquerade as
    project-owned files.
    """
    root = Path(project_root).resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved.as_posix()


def all_referenced_files(project_root: Path | str) -> list[str]:
    """Every source path any ``.core`` fileset references, project-relative, sorted.

    A cheap ``.core`` YAML read (no resolve) that walks every fileset of every
    discovered core, including ``file_type: user`` data files (firmware hex,
    memory-init images) and include headers. Used by doctor to catch a ``.core``
    that references a file which exists on disk but is not tracked by git — the
    silent trap when a vendored data file matches the upstream ``.gitignore`` and
    ``git add`` no-ops without ``-f``.
    """
    root = Path(project_root)
    files: set[str] = set()
    for core_file in core_discovery.discover_cores(root):
        try:
            doc = core_discovery.read_core(core_file)
        except FuseSocError:
            continue
        filesets = doc.get("filesets")
        if not isinstance(filesets, Mapping):
            continue
        for fs in filesets.values():
            if isinstance(fs, Mapping):
                for path, _tags, _is_include in _fileset_entries(fs):
                    files.add(core_relative_to_project(core_file, root, path))
    return sorted(files)


def _fileset_file_attrs(fileset: Mapping[str, Any]) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Yield ``(path, attrs)`` for each file entry via FuseSoC's ``Fileset`` model."""
    parsed = _parse_fileset(fileset, keys=("files", "files_append"))
    if parsed is not None:
        for item in parsed.files:
            if isinstance(item, str):
                yield str(item), {}
            elif len(item) == 1:
                ((name, attrs),) = item.items()
                yield str(name), attrs.model_dump(exclude_none=True)
        return
    for key in ("files", "files_append"):
        raw = fileset.get(key)
        for entry in raw if isinstance(raw, (list, tuple)) else ():
            if isinstance(entry, str):
                yield entry, {}
            elif isinstance(entry, Mapping):
                if "name" in entry:
                    yield str(entry["name"]), entry
                elif len(entry) == 1:
                    ((name, raw_attrs),) = entry.items()
                    yield str(name), raw_attrs if isinstance(raw_attrs, Mapping) else {}


def _fileset_entries(fileset: Mapping[str, Any]) -> Iterator[tuple[str, tuple[str, ...], bool]]:
    """Yield ``(path, tags, is_include)`` for each file in a ``.core`` fileset."""
    default_tags = _str_tuple(fileset.get("tags"))
    for name, attrs in _fileset_file_attrs(fileset):
        yield (
            name,
            default_tags + _str_tuple(attrs.get("tags")),
            bool(attrs.get("is_include_file")),
        )


def vendored_files(project_root: Path | str) -> set[str]:
    """Project-relative paths any ``.core`` fileset tags ``vendored``.

    A vendored file is an upstream-shipped binary with no in-repo source that
    Booley cannot rebuild (a prebuilt test ELF, a golden memory image). The
    marker is the CAPI2-valid per-file ``tags: [vendored]`` attribute — an
    explicit opt-out of doctor's "committed artifact looks built from in-repo
    source" heuristic, which otherwise can't distinguish a frozen build of
    *local* source (bad — ship the toolchain) from a genuinely un-rebuildable
    vendored blob (fine). ``tags`` is used rather than a bare ``vendored: true``
    key because the latter is NOT a CAPI2 file attribute: real fusesoc rejects
    the whole core on it (QA-3), and Booley's own shallow ``.core`` check now
    flags it. Read cheaply from ``.core`` YAML, no resolve.
    """
    root = Path(project_root)
    vendored: set[str] = set()
    for core_file in core_discovery.discover_cores(root):
        try:
            doc = core_discovery.read_core(core_file)
        except FuseSocError:
            continue
        filesets = doc.get("filesets")
        if not isinstance(filesets, Mapping):
            continue
        for fs in filesets.values():
            if not isinstance(fs, Mapping):
                continue
            for name, attrs in _fileset_file_attrs(fs):
                tags = attrs.get("tags")
                if isinstance(tags, (list, tuple)) and "vendored" in tags:
                    vendored.add(name)
    return vendored


def files_tagged(project_root: Path | str, tags: Collection[str]) -> set[str]:
    """Canonical project paths any ``.core`` fileset or file tags with one of *tags*.

    A cheap ``.core`` YAML read, no resolve: a Target inspection keeps only a
    file's testbench role, so ``vendored`` and ``generated`` tags are read here.
    """
    root = Path(project_root)
    wanted = set(tags)
    found: set[str] = set()
    for core_file in core_discovery.discover_cores(root):
        try:
            filesets = core_discovery.read_core(core_file).get("filesets")
        except FuseSocError:
            continue
        for fileset in filesets.values() if isinstance(filesets, Mapping) else ():
            for name, file_tags, _include in _fileset_entries(fileset):
                if wanted & set(file_tags):
                    found.add(
                        canonical_project_path(
                            root, core_relative_to_project(core_file, root, name)
                        )
                    )
    return found


def effective_source_tags(tags: tuple[str, ...], file_type: str, *, sim: bool) -> tuple[str, ...]:
    """Preserve explicit roles; typed C/C++ Sim inputs otherwise belong to TB."""
    if sim and file_type.lower() in {"cppsource", "csource"} and not ({"tb", "rtl"} & set(tags)):
        return (*tags, "tb")
    return tags


def _sim_fileset_inventory(
    root: Path, documents: Mapping[Path, Mapping[str, Any]]
) -> dict[Path, set[str]]:
    """Read Sim dependency declarations, never resolve unselected EDA Targets."""
    from booley.targets.domain import flow_can_drive

    inventory: dict[Path, set[str]] = {path: set() for path in documents}
    for core_file, doc in documents.items():
        targets = doc.get("targets") or {}
        for name, target in targets.items():
            ref = target_enumeration.enumerated_ref(doc, name, str(doc.get("name", "")), core_file)
            if not flow_can_drive("sim", ref):
                continue
            inventory[core_file].update(possible_target_fileset_names(target))
            for dependency in _selectable_core_closure_for_refs(
                root, [ref], documents=documents, use_core_manager=False
            ):
                if dependency != core_file and dependency in documents:
                    inventory[dependency].update(
                        fs_name
                        for expression in _dependency_fileset_names(documents[dependency])
                        for fs_name in core_schema.capi2_expr_values(expression)
                    )
    return inventory


def _role_entries(
    doc: Mapping[str, Any], core_file: Path, sim_sets: Collection[str]
) -> Iterator[tuple[str, str, tuple[str, ...], bool, bool]]:
    """Declared paths, effective tags, include status and explicit-role evidence."""
    filesets = doc.get("filesets") or {}
    for fs_name, fs in filesets.items():
        for path, attrs in _fileset_file_attrs(fs):
            tags = tuple(fs.get("tags") or ()) + tuple(attrs.get("tags") or ())
            if {"tb", "rtl"} <= set(tags):
                raise FuseSocError(f"{core_file}:{fs_name}: conflicting source roles for {path}")
            explicit = bool({"tb", "rtl"} & set(tags))
            kind = str(attrs.get("file_type", fs.get("file_type", "")))
            tags = effective_source_tags(tags, kind, sim=fs_name in sim_sets)
            yield fs_name, path, tags, bool(attrs.get("is_include_file")), explicit


def _partition_fileset_files(
    core_file: Path,
    project_root: Path | str,
    filesets: Any,
    fileset_names: Collection[str],
    rtl: list[str],
    tb: list[str],
    *,
    effective_tb: set[str],
    include_headers: bool = False,
) -> None:
    """Append one core's fileset files into the RTL/TB partition, in place."""
    if not isinstance(filesets, Mapping):
        return
    names = [
        name for expression in fileset_names for name in core_schema.capi2_expr_values(expression)
    ]
    for fs_name in names:
        fileset = filesets.get(fs_name)
        if not isinstance(fileset, Mapping):
            continue
        for path, tags, is_include in _fileset_entries(fileset):
            for declared in core_schema.capi2_expr_values(path):
                lexical = core_relative_to_project(core_file, project_root, declared)
                rel = canonical_project_path(project_root, lexical)
                if rel in effective_tb or ("tb" in tags and "rtl" not in tags):
                    tb.append(rel)
                elif include_headers or not is_include:
                    rtl.append(rel)


def _dependency_fileset_names(doc: Mapping[str, Any]) -> list[str]:
    """Fileset names a core contributes when pulled in as a plain dependency.

    A CAPI2 ``depend`` selects the whole core, and FuseSoC builds it through
    its ``default`` target. When the core declares no ``default``, fall back to
    every fileset it defines — over-collecting a dependency's sources is
    recoverable, while missing the RTL entirely is the F-27 failure.
    """
    targets = doc.get("targets")
    default_def = targets.get("default") if isinstance(targets, Mapping) else None
    if isinstance(default_def, Mapping):
        return target_fileset_names(default_def)
    filesets = doc.get("filesets")
    return list(filesets) if isinstance(filesets, Mapping) else []


def _selected_core_document(
    ref: TargetRef, indexed: Mapping[Path, Mapping[str, Any]]
) -> Mapping[str, Any]:
    """The selected Target's core document; one missing from *indexed* is read, so it raises."""
    doc = indexed.get(ref.core_file.resolve())
    return doc if doc is not None else core_discovery.read_core(ref.core_file)


def _effective_tb_files(root: Path, documents: Mapping[Path, Mapping[str, Any]]) -> set[str]:
    """The testbench files :func:`classified_sources` reports, from already-read documents."""
    return set(_classify(root, _usable_classification_documents(documents), strict=False).tb_files)


def target_source_files_for_ref(
    project_root: Path | str,
    ref: TargetRef,
    include_dependencies: bool = False,
    *,
    include_headers: bool = False,
    documents: Mapping[Path, Mapping[str, Any]] | None = None,
    core_manager: Any | None = None,
) -> CoreSources:
    """Partition sources for a Target reference already resolved by the caller.

    *documents* (discovered ``.core`` path to document) is a capture the caller
    already read; without it every core is read once here. The effective TB set,
    the dependency closure, and each partitioned core come from that one capture.
    Every closure core besides the selected one is in that capture, so an
    unreadable dependency is never partitioned: resolution reports it.
    """
    root = Path(project_root).resolve()
    if documents is None:
        documents = core_discovery.read_core_documents(root).documents
    indexed, _by_key = _index_core_documents(root, documents)
    doc = _selected_core_document(ref, indexed)
    targets = doc.get("targets") or {}
    target_def = targets.get(ref.name) if isinstance(targets, Mapping) else None
    rtl: list[str] = []
    tb: list[str] = []
    effective_tb = _effective_tb_files(root, documents)
    _partition_fileset_files(
        ref.core_file,
        project_root,
        doc.get("filesets") or {},
        target_fileset_names(target_def),
        rtl,
        tb,
        effective_tb=effective_tb,
        include_headers=include_headers,
    )

    if include_dependencies:
        closure = _selectable_core_closure_for_refs(
            root, [ref], documents=documents, core_manager=core_manager
        )
        for core_file in sorted(closure - {ref.core_file.resolve()}):
            dep_doc = indexed[core_file]
            _partition_fileset_files(
                core_file,
                project_root,
                dep_doc.get("filesets") or {},
                _dependency_fileset_names(dep_doc),
                rtl,
                tb,
                effective_tb=effective_tb,
                include_headers=include_headers,
            )
    # Preserve first-seen order while dropping duplicates: a file reachable
    # through two dependency paths must not be mutated or counted twice.
    return CoreSources(
        rtl_source_files=tuple(dict.fromkeys(rtl)), tb_files=tuple(dict.fromkeys(tb))
    )


def target_fileset_names(target_def: Mapping[str, Any] | None) -> list[str]:
    """Fileset names a Target pulls in — ``filesets`` unioned with ``filesets_append``.

    Public interface: Simulation trace patching and Doctor depend on this
    name rather than reaching for a private helper (principle 9). Merged via
    FuseSoC's ``Target`` model (and validated by FuseSoC's ``Core2Parser``), so
    a stray scalar cannot explode into per-character fileset names.
    """
    return _parse_target_filesets(target_def)


def possible_target_fileset_names(target_def: Mapping[str, Any] | None) -> list[str]:
    """Every fileset a Target may select, including conditional entries."""
    return [
        name
        for expression in target_fileset_names(target_def)
        for name in core_schema.capi2_expr_values(expression)
    ]


# Characters that mark a fileset path as non-literal (a glob or a CAPI2
# conditional expression). FuseSoC itself does not expand globs in ``files``
# lists, but the preflight stays conservative: anything that is not a plain
# literal path is left for FuseSoC to judge rather than hard-failed here.
_NON_LITERAL_PATH_CHARS = frozenset("*?[")

# The directory-name convention for git-worktree baselines a ``.core`` may
# reference (e.g. ``worktrees/scalar_1bfe1733/rtl/alu.sv``). A missing path
# under it gets a ``git worktree add`` fix-hint in :class:`MissingSourceError`.
_WORKTREE_DIR_NAME = "worktrees"


def _literal_target_source_paths(core_doc: Mapping[str, Any], target: str) -> list[str]:
    """Literal source paths a Target's own filesets declare, in ``.core`` order.

    Walks the Target's filesets exactly like :func:`target_source_files` does —
    through :func:`target_fileset_names`, so ``filesets_append`` entries are
    included (unconditional fileset names only — a CAPI2 conditional such as
    ``"tool_x ? (fs)"`` is not a key of the ``filesets`` mapping, so it is
    skipped, and ``depend``-ed cores are not walked). Non-literal entries
    (globs / conditional expressions, :data:`_NON_LITERAL_PATH_CHARS`) are
    excluded so the existence preflight can never false-positive on them.
    De-duplicated, first occurrence wins.
    """
    targets = core_doc.get("targets") or {}
    target_def = targets.get(target) if isinstance(targets, Mapping) else None
    fileset_names = target_fileset_names(target_def)
    filesets = core_doc.get("filesets") or {}
    paths: list[str] = []
    seen: set[str] = set()
    for fs_name in fileset_names:
        fileset = filesets.get(fs_name) if isinstance(filesets, Mapping) else None
        if not isinstance(fileset, Mapping):
            continue
        for path, _tags, _is_include in _fileset_entries(fileset):
            if _NON_LITERAL_PATH_CHARS.intersection(path):
                continue
            if path not in seen:
                seen.add(path)
                paths.append(path)
    return paths


def _worktree_root_of(path: str) -> str | None:
    """The ``worktrees/<name>`` prefix of *path*, or ``None`` when not under one.

    ``worktrees/scalar_1bfe1733/rtl/alu.sv`` → ``worktrees/scalar_1bfe1733``.
    """
    parts = PurePosixPath(path).parts
    for i, part in enumerate(parts[:-1]):  # need at least one component below it
        if part == _WORKTREE_DIR_NAME:
            return str(PurePosixPath(*parts[: i + 2]))
    return None


def missing_target_sources_for_ref(ref: TargetRef) -> list[str]:
    """Return missing literal paths for an already-selected Target declaration."""
    try:
        doc = core_discovery.read_core(ref.core_file)
    except FuseSocError:
        return []
    if doc is None:
        return []
    core_root = ref.core_file.parent
    missing: list[str] = []
    for declared in _literal_target_source_paths(doc, ref.name):
        pure = PurePosixPath(declared)
        candidate = Path(declared) if pure.is_absolute() else core_root / pure
        if not candidate.exists():
            missing.append(declared)
    return missing


def preflight_target_sources_for_ref(ref: TargetRef) -> None:
    """Fail fast when *ref*'s Target references source paths that don't exist on disk.

    The shared seam every built-in resolves through (:func:`resolve_target_handle` —
    simulate, elaborate, lint, asic_synthesize's RTL source list,
    fpga_impl, coverage/mutation) so a dangling fileset reference dies here
    with an actionable message instead of FuseSoC's first-file-only
    ``Cannot find <file> in .`` — or worse, a confusing downstream EDA-tool error.

    Raises :class:`MissingSourceError` listing **all** missing literal paths;
    paths under a ``worktrees/`` directory get a ``git worktree add`` fix-hint
    (the motivating incident: a baseline Target pointing at a worktree checkout
    the user was expected to create). The selected token is not resolved again.
    """
    missing = missing_target_sources_for_ref(ref)
    if missing:
        _raise_missing_target_sources(ref.name, ref, missing)


def _raise_missing_target_sources(target: str, ref: TargetRef, missing: list[str]) -> None:
    lines = [
        f"cannot resolve Target '{target}': {len(missing)} source path(s) "
        f"declared by {ref.core_file} do not exist on disk "
        f"(paths are relative to the .core's directory):"
    ]
    lines.extend(f"  - {path}" for path in missing)
    # One hint per distinct worktrees/<name> root, in first-seen order.
    worktree_roots = list(
        dict.fromkeys(root for path in missing if (root := _worktree_root_of(path)) is not None)
    )
    lines.extend(
        f"hint: '{root}' looks like a git worktree baseline; create it with: "
        f"git worktree add {quote_arg(root)} <commit-ish>"
        for root in worktree_roots
    )
    raise MissingSourceError("\n".join(lines))


def _core_relative_path(core_file: Path, root: Path, declared: str) -> str:
    """Normalize a ``.core``-declared fileset path to project-root-relative POSIX.

    CAPI2 fileset paths are relative to the ``.core`` file's own directory, not
    the Project Root. For a flat repo (ADR 0026) the ``.core`` sits at the root
    so the two coincide; for a ``.core`` in a subdir they don't. This joins the
    declared path onto the core's directory, then re-expresses it relative to
    *root* (collapsing any ``..``). An absolute or escaping path that lands
    outside *root* is returned verbatim (POSIX-normalized) so it can never be
    silently mis-attributed to an in-tree file.
    """
    pure = PurePosixPath(declared)
    candidate = Path(declared) if pure.is_absolute() else core_file.parent / pure
    return canonical_project_path(root, candidate)


def _validate_classification_doc(doc: Mapping[str, Any], core_file: Path) -> None:
    """Validate classification-relevant CAPI2 shapes via FuseSoC's ``Core2Parser``."""
    try:
        core_schema.validate_capi2_classification(doc)
    except (SyntaxError, TypeError, ValueError) as exc:
        raise FuseSocError(f"{core_file}: {exc}") from exc


def _usable_classification_documents(
    documents: Mapping[Path, Mapping[str, Any]],
) -> dict[Path, Mapping[str, Any]]:
    """Keep the documents whose declarations classification can read."""
    usable: dict[Path, Mapping[str, Any]] = {}
    for core_file, doc in documents.items():
        try:
            _validate_classification_doc(doc, core_file)
        except FuseSocError:
            continue
        usable[core_file] = doc
    return usable


def _classification_documents(root: Path, *, strict: bool) -> dict[Path, Mapping[str, Any]]:
    """Read classification documents; strict raises the first unusable core."""
    if not strict:
        return _usable_classification_documents(core_discovery.read_core_documents(root).documents)
    documents: dict[Path, Mapping[str, Any]] = {}
    for core_file in core_discovery.discover_cores(root):
        doc = core_discovery.read_core(core_file)
        _validate_classification_doc(doc, core_file)
        documents[core_file] = doc
    if not documents:
        raise FuseSocError("category isolation requires a usable .core; run booley setup")
    return documents


def _classification_declarations(
    root: Path, documents: Mapping[Path, Mapping[str, Any]], *, strict: bool
) -> dict[str, list[tuple[str, bool, str]]]:
    sim_sets = _sim_fileset_inventory(root, documents)
    declarations: dict[str, list[tuple[str, bool, str]]] = {}
    for core_file, doc in documents.items():
        for fs_name, path, tags, _include, explicit in _role_entries(
            doc, core_file, sim_sets[core_file]
        ):
            for candidate in core_schema.capi2_expr_values(path):
                rel = _core_relative_path(core_file, root, candidate)
                if strict and Path(rel).is_absolute():
                    raise FuseSocError(f"{core_file}: source escapes Project Root: {path}")
                declarations.setdefault(rel, []).append(
                    ("tb" if "tb" in tags else "rtl", explicit, f"{core_file}:{fs_name}")
                )
    return declarations


def classified_sources(project_root: Path | str, *, strict: bool = False) -> CoreSources:
    """Exact conservative declaration inventory; selected inspection keeps conditions.

    Strict isolation refuses unusable cores; diagnostic diff callers retain the
    no-core fallback. Sim inference follows cheap dependency declarations only.
    """
    root = Path(project_root).resolve()
    return _classify(root, _classification_documents(root, strict=strict), strict=strict)


def _classify(
    root: Path, documents: Mapping[Path, Mapping[str, Any]], *, strict: bool
) -> CoreSources:
    """Classify already-read documents' declarations as RTL or testbench sources."""
    declarations = _classification_declarations(root, documents, strict=strict)
    rtl: list[str] = []
    tb: list[str] = []
    for path, roles in declarations.items():
        explicit = {role for role, tagged, _origin in roles if tagged}
        if len(explicit) > 1:
            raise FuseSocError(f"conflicting source roles for {path}: {roles}")
        role = (
            next(iter(explicit))
            if explicit
            else ("tb" if any(r == "tb" for r, _, _ in roles) else "rtl")
        )
        (tb if role == "tb" else rtl).append(path)
    if strict and not declarations:
        raise FuseSocError("category isolation requires usable .core source declarations")
    return CoreSources(rtl_source_files=tuple(sorted(rtl)), tb_files=tuple(sorted(tb)))


def source_dirs_from_core(project_root: Path | str) -> tuple[list[str], list[str], list[str]]:
    """Derive ``(rtl_dirs, tb_dirs, tb_include_dirs)`` from ``.core`` filesets.

    The directory-granularity view of :func:`classified_sources`, for consumers
    that need *where* sources live rather than *which* files they are — write
    boundaries, workspace staging, fingerprint enumeration roots.

    Each entry is the project-relative **parent directory** of a declared file,
    except a **root-level** file (flat repo, ADR 0026), whose entry is the file
    path itself — exactly what ``[sources.*].source_dirs`` used to list (e.g.
    ``picorv32.v``). This keeps the file-vs-dir mix that :func:`shared_infra
    .source_dir_prefixes` already file-detects, so migrating off ``[sources.*]``
    is behaviour-preserving for both flat and structured repos. TB include dirs
    are the parents (or file paths) of ``is_include_file`` entries in TB-tagged
    filesets. Sorted and de-duplicated.

    A resolvable ``.core`` is a precondition for every Booley Flow (ADR 0039):
    a project with none raises rather than guessing — the old hardcoded
    ``(["rtl", "fw"], ["tb"])`` fallback silently fed a wrong partition into
    the Specialist Source Isolation boundary (Reviewer snapshot / Mutation Flow
    blindness). ``booley doctor`` FAILs the same condition up front.
    """
    root = Path(project_root)
    documents = _classification_documents(root, strict=True)
    sources = classified_sources(root)
    effective_tb = set(sources.tb_files)

    def _entry(rel: str) -> str:
        parent = PurePosixPath(rel).parent.as_posix()
        return rel if parent == "." else parent

    tb_incl: set[str] = set()
    for core_file, doc in documents.items():
        for fileset in doc.get("filesets", {}).values():
            for path, _tags, include in _fileset_entries(fileset):
                for candidate in core_schema.capi2_expr_values(path):
                    rel = _core_relative_path(core_file, root, candidate)
                    if include and rel in effective_tb:
                        tb_incl.add(_entry(rel))
    return (
        sorted({_entry(path) for path in sources.rtl_source_files}),
        sorted({_entry(path) for path in sources.tb_files}),
        sorted(tb_incl),
    )


def explicit_target_sources(
    project_root: Path | str, ref: TargetRef | TargetHandle
) -> CoreSources:
    """Raw tag inventory for Doctor; inferred harness roles are not explicit tags."""
    rtl: list[str] = []
    tb: list[str] = []
    closure = _selectable_core_closure_for_refs(Path(project_root), [ref])
    for core_file in sorted(closure):
        doc = core_discovery.read_core(core_file)
        names = (
            possible_target_fileset_names((doc.get("targets") or {}).get(ref.name))
            if core_file == ref.core_file.resolve()
            else _dependency_fileset_names(doc)
        )
        for name in (
            name for expression in names for name in core_schema.capi2_expr_values(expression)
        ):
            fileset = (doc.get("filesets") or {}).get(name)
            if not isinstance(fileset, Mapping):
                continue
            for path, tags, _include in _fileset_entries(fileset):
                for candidate in core_schema.capi2_expr_values(path):
                    rel = _core_relative_path(core_file, Path(project_root), candidate)
                    (tb if "tb" in tags else rtl).append(rel)
    return CoreSources(rtl_source_files=tuple(rtl), tb_files=tuple(tb))
