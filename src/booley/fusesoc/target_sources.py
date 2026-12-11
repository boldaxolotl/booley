"""Classify a Target's sources and close over its core dependencies.

Walks CAPI2 ``depend`` closures for the selectable Targets, canonicalizes
core-relative paths against the Project Root, inventories filesets and
parameters a Target can select, preflights missing sources, and classifies
each file as RTL or testbench source.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from fusesoc.capi2 import exprs as _fusesoc_exprs

from booley.core.boundary import is_str_list
from booley.core.host_shell import quote_arg
from booley.fusesoc import core_discovery, target_enumeration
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


def _depend_entries(entries: Any) -> set[tuple[str, str]]:
    """``(identity key, written form)`` pairs named by a CAPI2 ``depend:`` list.

    A ``depend`` entry may carry a version and a comparison operator
    (``vendor:lib:name``, ``vendor:lib:name:1.2``, ``(>=vendor:lib:name:1.0)``);
    the closure matches on the version-independent ``vendor:library:name``
    identity (:func:`_vlnv_key`), so parentheses, a leading operator, and the
    version segment are stripped before keying. The written form keeps the
    operator and version (without parentheses) so a failure can name the entry
    as authored. Non-string / non-list input yields no entries — a malformed
    ``depend`` is FuseSoC's to reject at resolve.
    """
    pairs: set[tuple[str, str]] = set()
    if not isinstance(entries, (list, tuple)):
        return pairs
    for entry in entries:
        if not isinstance(entry, str):
            continue
        for possible in _possible_expression_values(entry):
            written = possible.strip().strip("()").strip()
            token = written.lstrip("<>=~^! ").strip()
            if token:
                pairs.add((_vlnv_key(token), written))
    return pairs


def _fileset_depend_entries(fileset: Mapping[str, Any]) -> set[tuple[str, str]]:
    """A fileset's ``depend`` plus ``depend_append``, which FuseSoC merges into it."""
    return _depend_entries(fileset.get("depend")) | _depend_entries(fileset.get("depend_append"))


def _target_depend_entries(core_doc: Mapping[str, Any], target: str) -> set[tuple[str, str]]:
    """Depend entries a single Target pulls in.

    Its own ``depend`` plus the ``depend`` of each fileset it references
    (``filesets`` union ``filesets_append``, via :func:`target_fileset_names`, so a
    YAML-anchor ``filesets_append`` dependency is not silently dropped).
    """
    targets = core_doc.get("targets") or {}
    target_def = targets.get(target) if isinstance(targets, Mapping) else None
    if not isinstance(target_def, Mapping):
        return set()
    pairs = _depend_entries(target_def.get("depend"))
    filesets = core_doc.get("filesets") or {}
    for fs_name in possible_target_fileset_names(target_def):
        fileset = filesets.get(fs_name) if isinstance(filesets, Mapping) else None
        if isinstance(fileset, Mapping):
            pairs |= _fileset_depend_entries(fileset)
    return pairs


def _core_depend_entries(core_doc: Mapping[str, Any]) -> set[tuple[str, str]]:
    """Every depend entry a core declares (all targets + all filesets).

    A core reached *transitively* is pulled in generically — a ``depend`` selects
    the whole core, not one Target — so its full depend surface is walked. (A
    *root* core, by contrast, seeds the closure from only its selectable Targets'
    depends, so its other, unselectable Targets never widen the audit scope.)
    """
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
                pairs |= _fileset_depend_entries(fileset)
    return pairs


def _index_core_documents(
    project_root: Path, documents: Mapping[Path, Mapping[str, Any]] | None = None
) -> tuple[dict[Path, Mapping[str, Any]], dict[str, list[Path]]]:
    """Capture/index core documents, or index a catalog's frozen capture.

    Unreadable cores are left out of a fresh capture.
    """
    if documents is None:
        documents = core_discovery.read_core_documents(project_root).documents
    docs = {core_file.resolve(): doc for core_file, doc in documents.items()}
    by_key: dict[str, list[Path]] = {}
    for core_file, doc in docs.items():
        vlnv = doc.get("name")
        if isinstance(vlnv, str) and vlnv:
            by_key.setdefault(_vlnv_key(vlnv), []).append(core_file)
    return docs, by_key


def _walk_core_closure(
    project_root: Path,
    seed_refs: Collection[TargetRef | TargetHandle],
    *,
    documents: Mapping[Path, Mapping[str, Any]] | None = None,
) -> tuple[frozenset[Path], frozenset[str]]:
    """Walk the dependency cores of *seed_refs*: ``(closure, unprovided entries)``.

    The unprovided entries are the written forms of every ``depend:`` in the
    closure whose identity no Project core provides.
    """
    docs, by_key = _index_core_documents(project_root, documents)

    # Seed the closure with the declaring core of each seeded Target; the first
    # frontier is only those Targets' depends (precise per-Target — a root core's
    # *other*, unselectable Targets must not widen the closure).
    closure: set[Path] = set()
    unprovided: set[str] = set()
    frontier: set[tuple[str, str]] = set()
    for ref in seed_refs:
        closure.add(ref.core_file)
        doc = docs.get(ref.core_file)
        if doc is not None:
            frontier |= _target_depend_entries(doc, ref.name)

    # BFS the depend graph. Visited-tracking is by core file, so a key whose cores
    # are all already in the closure contributes nothing — the walk terminates
    # even on a cyclic depend graph.
    while frontier:
        next_frontier: set[tuple[str, str]] = set()
        for key, written in frontier:
            providers = by_key.get(key, ())
            if not providers:
                unprovided.add(written)
            for core_file in providers:
                if core_file in closure:
                    continue
                closure.add(core_file)
                next_frontier |= _core_depend_entries(docs.get(core_file, {}))
        frontier = next_frontier
    return frozenset(closure), frozenset(unprovided)


def _selectable_core_closure_for_refs(
    project_root: Path,
    seed_refs: Collection[TargetRef | TargetHandle],
    *,
    documents: Mapping[Path, Mapping[str, Any]] | None = None,
) -> frozenset[Path]:
    """Walk dependency cores from references already selected by an adapter.

    A catalog supplies its frozen *documents*. Legacy registry-internal callers
    omit them and get one live document capture without any token selection.
    """
    return _walk_core_closure(project_root, seed_refs, documents=documents)[0]


def _unprovided_dependencies(
    project_root: Path,
    seed_refs: Collection[TargetRef | TargetHandle],
    *,
    documents: Mapping[Path, Mapping[str, Any]] | None = None,
) -> tuple[str, ...]:
    """Written ``depend:`` entries in the closure that no Project core provides, sorted."""
    return tuple(sorted(_walk_core_closure(project_root, seed_refs, documents=documents)[1]))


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
) -> str:
    """``"\\n" + hint`` for a failure message, or ``""`` when every depend is provided."""
    missing = _unprovided_dependencies(project_root, seed_refs, documents=documents)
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
    """Yield ``(path, attrs)`` for each file entry in a ``.core`` fileset.

    Normalizes the three accepted entry forms — a bare string (no attrs), the
    CAPI2 ``{path: attrs}`` map, and a defensive resolved-EDAM ``{name, ...}``
    map — to a path plus its attribute mapping (empty for a bare string). This
    is the shared entry-shape dispatch behind :func:`_fileset_entries` and the
    per-file annotation readers (``tags``, ``is_include_file``).
    """
    for entry in fileset.get("files") or []:
        if isinstance(entry, str):
            yield entry, {}
            continue
        if not isinstance(entry, Mapping):
            continue
        if "name" in entry:  # defensive: resolved-EDAM-style entry
            yield str(entry["name"]), entry
        elif len(entry) == 1:  # CAPI2 ``{path: attrs}``
            ((name, raw_attrs),) = entry.items()
            yield str(name), raw_attrs if isinstance(raw_attrs, Mapping) else {}


def _fileset_entries(fileset: Mapping[str, Any]) -> Iterator[tuple[str, tuple[str, ...], bool]]:
    """Yield ``(path, tags, is_include)`` for each file in a ``.core`` fileset.

    Fileset-level ``tags`` are the per-file default; a file given as a
    ``{path: {tags: [...]}}`` map appends its own (CAPI2 semantics, ADR Q1).
    Both the CAPI2 ``{path: attrs}`` form and a defensive ``{name, ...}`` form
    are accepted; a bare string carries only the fileset default tags.
    """
    default_tags = tuple(fileset.get("tags") or ())
    for name, attrs in _fileset_file_attrs(fileset):
        file_tags = tuple(attrs.get("tags") or ())
        yield name, default_tags + file_tags, bool(attrs.get("is_include_file"))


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
                if isinstance(tags, list) and "vendored" in tags:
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
            for dependency in _selectable_core_closure_for_refs(root, [ref], documents=documents):
                if dependency != core_file and dependency in documents:
                    inventory[dependency].update(
                        name
                        for expression in _dependency_fileset_names(documents[dependency])
                        for name in _possible_expression_values(expression)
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
        name for expression in fileset_names for name in _possible_expression_values(expression)
    ]
    for fs_name in names:
        fileset = filesets.get(fs_name)
        if not isinstance(fileset, Mapping):
            continue
        for path, tags, is_include in _fileset_entries(fileset):
            for declared in _possible_expression_values(path):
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
        closure = _selectable_core_closure_for_refs(root, [ref], documents=documents)
        for core_file in sorted(closure - {ref.core_file}):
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
    name rather than reaching for a private helper (principle 9). Both keys it
    consumes are schema-audited as arrays (:data:`_CAPI2_TARGET_ARRAY_FIELDS`),
    so the splat below cannot silently explode a stray scalar into
    per-character fileset names.

    CAPI2 lets a target extend an inherited list with ``<key>_append`` — the
    idiom for YAML-anchor targets (``<<: *default_target`` + ``filesets_append``),
    since a plain ``filesets:`` override REPLACES the anchor's list. Every
    pre-resolve reader that walks a Target's filesets must union both keys or
    appended filesets silently vanish (the source-existence preflight, the
    tagged-TB / simulation-tag audits, and the trace dump-module check
    all shared this blind spot). Order is base filesets then appended, matching
    CAPI2 append semantics.
    """
    td = target_def or {}
    return [*(td.get("filesets") or []), *(td.get("filesets_append") or [])]


def _possible_expression_values(value: str) -> list[str]:
    """Return every value a CAPI2 conditional expression can select.

    This is a conservative inventory, independent of the active FuseSoC flag
    set: callers that promise every Target-referenced input must include both
    conditional branches. Invalid expressions are returned unchanged so the
    caller can apply the same conservative non-literal policy as FuseSoC.
    """
    try:
        ast = _parse_capi2_expression(value)
    except ValueError:
        return [value]

    values: list[str] = []

    def _walk(nodes: list[Any]) -> None:
        for node in nodes:
            if isinstance(node, str):
                # A leaf is one expanded value; spaces may belong to a filename.
                values.append(node)
            elif isinstance(node, tuple) and len(node) == 3 and isinstance(node[2], list):
                _walk(node[2])

    _walk(ast)
    return values


def _parse_capi2_expression(value: str) -> list[Any]:
    """Parse a CAPI2 expression with FuseSoC's expression parser."""
    return _fusesoc_exprs.parse(value)


def possible_target_fileset_names(target_def: Mapping[str, Any] | None) -> list[str]:
    """Every fileset a Target may select, including conditional entries."""
    return [
        name
        for expression in target_fileset_names(target_def)
        if isinstance(expression, str)
        for name in _possible_expression_values(expression)
    ]


def target_fileset_definitions(
    core_doc: Mapping[str, Any], target_def: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Return every possibly selected local fileset, rejecting unresolved names."""
    raw_filesets = core_doc.get("filesets", {})
    if raw_filesets is None:
        raw_filesets = {}
    if not isinstance(raw_filesets, Mapping):
        raise FuseSocError("core filesets must be a mapping")
    names = tuple(dict.fromkeys(possible_target_fileset_names(target_def)))
    missing = sorted(set(names) - set(raw_filesets))
    if missing:
        raise FuseSocError("Target references undefined fileset(s): " + ", ".join(missing))
    return {name: raw_filesets[name] for name in names}


def target_parameter_specs(target_def: Mapping[str, Any] | None) -> list[str]:
    """Parameter specifications selected by a Target, including appended entries."""
    td = target_def or {}
    return [*(td.get("parameters") or []), *(td.get("parameters_append") or [])]


def _possible_parameter_specs(value: str) -> list[str]:
    """Return possible CAPI2 parameter specs without splitting values on spaces."""
    try:
        ast = _parse_capi2_expression(value)
    except ValueError:
        return [value]

    values: list[str] = []

    def _walk(nodes: list[Any]) -> None:
        for node in nodes:
            if isinstance(node, str):
                values.append(node)
            elif isinstance(node, tuple) and len(node) == 3 and isinstance(node[2], list):
                _walk(node[2])

    _walk(ast)
    return values


def possible_target_parameter_names(target_def: Mapping[str, Any] | None) -> list[str]:
    """Every parameter a Target may select, preserving FuseSoC ``NAME=value`` syntax."""
    names = (
        spec.split("=", 1)[0]
        for expression in target_parameter_specs(target_def)
        if isinstance(expression, str)
        for spec in _possible_parameter_specs(expression)
    )
    return list(dict.fromkeys(name for name in names if name))


def target_parameter_definitions(
    core_doc: Mapping[str, Any], target_def: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Return locally declared parameters selected by a Target.

    A Target may also select a parameter supplied by a dependency core. FuseSoC
    resolution, rather than this source-level inventory, validates those names.
    """
    raw_parameters = core_doc.get("parameters", {})
    if raw_parameters is None:
        raw_parameters = {}
    if not isinstance(raw_parameters, Mapping):
        raise FuseSocError("core parameters must be a mapping")
    names = possible_target_parameter_names(target_def)
    return {name: raw_parameters[name] for name in names if name in raw_parameters}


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


def _validate_source_attributes(attrs: Mapping[str, Any], core_file: Path, location: str) -> None:
    """Validate role/type metadata before it can affect category membership."""
    if "tags" in attrs and not is_str_list(attrs["tags"]):
        raise FuseSocError(f"{core_file}: {location}.tags must be an array of strings")
    if "file_type" in attrs and not isinstance(attrs["file_type"], str):
        raise FuseSocError(f"{core_file}: {location}.file_type must be a string")
    if "is_include_file" in attrs and not isinstance(attrs["is_include_file"], bool):
        raise FuseSocError(f"{core_file}: {location}.is_include_file must be a boolean")


def _validate_classification_doc(doc: Mapping[str, Any], core_file: Path) -> None:
    """Validate the declaration shapes consumed by security-critical inventory."""
    filesets = doc.get("filesets", {})
    if not isinstance(filesets, Mapping):
        raise FuseSocError(f"{core_file}: category isolation needs usable filesets")
    for name, fileset in filesets.items():
        if not isinstance(fileset, Mapping):
            raise FuseSocError(f"{core_file}: invalid fileset {name}")
        if "files" in fileset and not isinstance(fileset["files"], list):
            raise FuseSocError(f"{core_file}: filesets.{name}.files must be array")
        _validate_source_attributes(fileset, core_file, f"filesets.{name}")
        for entry in fileset.get("files", ()):
            if isinstance(entry, str):
                continue
            if not isinstance(entry, Mapping) or len(entry) != 1:
                raise FuseSocError(f"{core_file}: malformed file declaration: {entry}")
            path, attrs = next(iter(entry.items()))
            if not isinstance(path, str) or not isinstance(attrs, Mapping):
                raise FuseSocError(f"{core_file}: malformed source {path}")
            _validate_source_attributes(attrs, core_file, path)
    _validate_classification_targets(doc.get("targets", {}), core_file)


def _validate_classification_targets(targets: Any, core_file: Path) -> None:
    """Validate only Target fields needed to identify potential Sim inputs."""
    if not isinstance(targets, Mapping):
        raise FuseSocError(f"{core_file}: targets must be a mapping")
    for name, target in targets.items():
        if not isinstance(target, Mapping):
            raise FuseSocError(f"{core_file}: invalid Target {name}")
        for key in ("filesets", "filesets_append"):
            if key in target and not is_str_list(target[key]):
                raise FuseSocError(f"{core_file}: Target {name}.{key} must be array of strings")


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
            for candidate in _possible_expression_values(path):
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
                for candidate in _possible_expression_values(path):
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
            if core_file == ref.core_file
            else _dependency_fileset_names(doc)
        )
        for name in (
            name for expression in names for name in _possible_expression_values(expression)
        ):
            fileset = (doc.get("filesets") or {}).get(name)
            if not isinstance(fileset, Mapping):
                continue
            for path, tags, _include in _fileset_entries(fileset):
                for candidate in _possible_expression_values(path):
                    rel = _core_relative_path(core_file, Path(project_root), candidate)
                    (tb if "tb" in tags else rtl).append(rel)
    return CoreSources(rtl_source_files=tuple(rtl), tb_files=tuple(tb))
