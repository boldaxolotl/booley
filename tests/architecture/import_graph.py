"""Normalize static imports from an in-repository Python package."""

from __future__ import annotations

import ast
import functools
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

NAMED_HOTSPOTS = (
    "booley.harness.doctor",
    "booley.harness.booley",
    "booley.harness.init_cmd",
    "booley.flows.sim.flow",
    "booley.flows.synth.flow",
    "booley.mcp.server",
    "booley.flows.fpga.flow",
    "booley.flows.mutation.flow",
    "booley.specialists.coverage_analyst",
)


@dataclass(frozen=True)
class Dependency:
    """One normalized source-module dependency at its source location."""

    source: str
    target: str
    path: Path
    line: int
    column: int
    names: tuple[str, ...] = ()
    """The names taken from ``target``; empty for a whole-module import."""


@dataclass(frozen=True)
class InterfaceWidth:
    """How much of one unit the modules outside it import."""

    unit: str
    names: int
    modules: int


@dataclass(frozen=True)
class ModuleFanOut:
    """The unique in-repository modules known by one source module."""

    source: str
    targets: tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.targets)


@dataclass(frozen=True)
class DependencyGraphSnapshot:
    """Immutable diagnostics for one exact package source tree."""

    modules: tuple[str, ...]
    dependency_fact_count: int
    edges: tuple[tuple[str, str], ...]
    mutual_pairs: tuple[tuple[str, str], ...]
    scc_membership: tuple[tuple[str, tuple[str, ...]], ...]
    hotspot_fan_out: tuple[tuple[str, int], ...]

    @property
    def parsed_module_count(self) -> int:
        return len(self.modules)


@dataclass(frozen=True)
class SccMembershipTransition:
    """One package's before/after strongly connected component membership."""

    package: str
    before: tuple[str, ...] | None
    after: tuple[str, ...] | None


@dataclass(frozen=True)
class FanOutTransition:
    """One named importer's changed unique-module fan-out."""

    source: str
    before: int
    after: int

    @property
    def delta(self) -> int:
        return self.after - self.before


@dataclass(frozen=True)
class DependencyGraphDiff:
    """Deterministic informational differences between two graph snapshots."""

    added_edges: tuple[tuple[str, str], ...]
    removed_edges: tuple[tuple[str, str], ...]
    added_mutual_pairs: tuple[tuple[str, str], ...]
    removed_mutual_pairs: tuple[tuple[str, str], ...]
    scc_transitions: tuple[SccMembershipTransition, ...]
    fan_out_transitions: tuple[FanOutTransition, ...]


@dataclass(frozen=True)
class SourceModule:
    """One discovered module of an analyzed package tree."""

    name: str
    path: Path
    is_package: bool


SourceScan = Callable[[SourceModule, ast.Module], Iterable[str]]


@dataclass(frozen=True)
class SourceTreeAnalysis:
    """Immutable dependency facts and named scan findings from one parse of a tree."""

    dependencies: tuple[Dependency, ...]
    scan_findings: tuple[tuple[str, tuple[str, ...]], ...]
    modules: tuple[SourceModule, ...]

    def findings(self, scan: str) -> tuple[str, ...]:
        """Return one named scan's findings in module path order."""
        return dict(self.scan_findings)[scan]


@functools.lru_cache(maxsize=2048)
def _parse_file_cached(path_str: str, _mtime_ns: int, _size: int) -> ast.Module:
    return ast.parse(Path(path_str).read_text(encoding="utf-8"), filename=path_str)


def parse_source_file(path: Path) -> ast.Module:
    """Parse *path*, reusing the AST across scans while the file is unchanged."""
    st = path.stat()
    return _parse_file_cached(str(path), st.st_mtime_ns, st.st_size)


def child_stmt_blocks(node: ast.stmt) -> tuple[list[ast.stmt], ...]:
    """Return every nested statement list directly owned by *node*."""
    if isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.With, ast.AsyncWith)
    ):
        return (node.body,)
    if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
        return (node.body, node.orelse) if node.orelse else (node.body,)
    if isinstance(node, (ast.Try, ast.TryStar)):
        blocks: list[list[ast.stmt]] = [node.body, *(h.body for h in node.handlers)]
        if node.orelse:
            blocks.append(node.orelse)
        if node.finalbody:
            blocks.append(node.finalbody)
        return tuple(blocks)
    if isinstance(node, ast.Match):
        return tuple(case.body for case in node.cases)
    return ()


def iter_statement_nodes(tree: ast.AST) -> Iterator[ast.stmt]:
    """Yield every statement in *tree* without descending into expressions."""
    stack: list[list[ast.stmt]] = [list(getattr(tree, "body", ()))]
    while stack:
        for node in stack.pop():
            yield node
            blocks = child_stmt_blocks(node)
            if blocks:
                stack.extend(reversed(blocks))


def iter_import_nodes(tree: ast.AST) -> Iterator[ast.Import | ast.ImportFrom]:
    """Yield every import statement in *tree* without walking expression subtrees."""
    for node in iter_statement_nodes(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node


def analyze_source_tree(
    source_root: Path, scans: Mapping[str, SourceScan] = MappingProxyType({})
) -> SourceTreeAnalysis:
    """Parse each module once; derive dependencies and every scan's findings from that tree."""
    modules = _discover_modules(source_root)
    known_modules = frozenset(modules)
    dependencies: set[Dependency] = set()
    findings: dict[str, list[str]] = {name: [] for name in scans}
    for source in modules.values():
        tree = parse_source_file(source.path)
        for node in iter_import_nodes(tree):
            targets = _node_targets(node, source, known_modules)
            dependencies.update(
                Dependency(source.name, target, source.path, node.lineno, node.col_offset, names)
                for target, names in targets
            )
        for name, scan in scans.items():
            findings[name].extend(scan(source, tree))
    return SourceTreeAnalysis(
        tuple(sorted(dependencies, key=_dependency_key)),
        tuple((name, tuple(found)) for name, found in findings.items()),
        tuple(modules[name] for name in sorted(modules)),
    )


def analyze_imports(source_root: Path) -> tuple[Dependency, ...]:
    """Return every static import that resolves within ``source_root``."""
    return analyze_source_tree(source_root).dependencies


def interface_widths(analysis: SourceTreeAnalysis) -> tuple[InterfaceWidth, ...]:
    """Return every unit's names and modules widths, in unit order."""
    units = {module.name: _interface_unit(module) for module in analysis.modules}
    imported: dict[str, set[tuple[str, str]]] = {
        unit: set() for unit in units.values() if unit is not None
    }
    for dependency in analysis.dependencies:
        unit = units[dependency.target]
        if unit is None or unit == units[dependency.source]:
            continue
        imported[unit].update((dependency.target, name) for name in dependency.names or ("",))
    return tuple(
        InterfaceWidth(unit, len(pairs), len({module for module, _ in pairs}))
        for unit, pairs in sorted(imported.items())
    )


def dependency_graph_snapshot(
    source_root: Path, *, named_hotspots: tuple[str, ...] = NAMED_HOTSPOTS
) -> DependencyGraphSnapshot:
    """Analyze one package tree into immutable comparison diagnostics."""
    modules = tuple(sorted(_discover_modules(source_root)))
    dependencies = analyze_imports(source_root)
    edges = tuple(sorted({(item.source, item.target) for item in dependencies}))
    memberships = _scc_memberships(modules, dependencies)
    fan_out = {item.source: item.count for item in file_fan_out(dependencies)}
    return DependencyGraphSnapshot(
        modules=modules,
        dependency_fact_count=len(dependencies),
        edges=edges,
        mutual_pairs=mutual_package_pairs(dependencies),
        scc_membership=tuple(sorted(memberships.items())),
        hotspot_fan_out=tuple((source, fan_out.get(source, 0)) for source in named_hotspots),
    )


def compare_dependency_graphs(
    before: DependencyGraphSnapshot, after: DependencyGraphSnapshot
) -> DependencyGraphDiff:
    """Return a pure, deterministic comparison of two graph snapshots."""
    before_membership = dict(before.scc_membership)
    after_membership = dict(after.scc_membership)
    transitions = tuple(
        SccMembershipTransition(
            package, before_membership.get(package), after_membership.get(package)
        )
        for package in sorted(before_membership.keys() | after_membership.keys())
        if before_membership.get(package) != after_membership.get(package)
    )
    before_fan_out = dict(before.hotspot_fan_out)
    after_fan_out = dict(after.hotspot_fan_out)
    fan_out_transitions = tuple(
        FanOutTransition(source, before_fan_out.get(source, 0), after_fan_out.get(source, 0))
        for source in dict.fromkeys((*before_fan_out, *after_fan_out))
        if before_fan_out.get(source, 0) != after_fan_out.get(source, 0)
    )
    return DependencyGraphDiff(
        added_edges=tuple(sorted(set(after.edges) - set(before.edges))),
        removed_edges=tuple(sorted(set(before.edges) - set(after.edges))),
        added_mutual_pairs=tuple(sorted(set(after.mutual_pairs) - set(before.mutual_pairs))),
        removed_mutual_pairs=tuple(sorted(set(before.mutual_pairs) - set(after.mutual_pairs))),
        scc_transitions=transitions,
        fan_out_transitions=fan_out_transitions,
    )


def top_level_package_sccs(dependencies: tuple[Dependency, ...]) -> tuple[tuple[str, ...], ...]:
    """Return deterministic SCCs after projection to ``booley.<package>`` owners."""
    return _strongly_connected_components(_package_adjacency(dependencies))


def module_sccs(dependencies: tuple[Dependency, ...]) -> tuple[tuple[str, ...], ...]:
    """Return deterministic module-level SCCs across all resolved dependencies."""
    return _strongly_connected_components(_module_adjacency(dependencies))


def mutual_package_pairs(dependencies: tuple[Dependency, ...]) -> tuple[tuple[str, str], ...]:
    """Return top-level package pairs with direct edges in both directions."""
    adjacency = _package_adjacency(dependencies)
    return tuple(
        (source, target)
        for source in sorted(adjacency)
        for target in sorted(adjacency[source])
        if source < target and source in adjacency[target]
    )


def file_fan_out(dependencies: tuple[Dependency, ...]) -> tuple[ModuleFanOut, ...]:
    """Return deterministic unique target modules for each importing module."""
    targets_by_source: dict[str, set[str]] = defaultdict(set)
    for dependency in dependencies:
        targets_by_source[dependency.source].add(dependency.target)
    return tuple(
        ModuleFanOut(source, tuple(sorted(targets)))
        for source, targets in sorted(targets_by_source.items())
    )


def _discover_modules(source_root: Path) -> dict[str, SourceModule]:
    root = source_root.resolve()
    modules: dict[str, SourceModule] = {}
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        is_package = path.name == "__init__.py"
        suffix = relative.parent.parts if is_package else (*relative.parent.parts, path.stem)
        name = ".".join((root.name, *suffix))
        if name in modules:
            raise ValueError(f"multiple source files resolve to module {name}")
        modules[name] = SourceModule(name, path, is_package)
    if root.name not in modules:
        raise ValueError(f"source root is not a Python package: {root}")
    return modules


def _interface_unit(module: SourceModule) -> str | None:
    """Return the root plus the first two directories of a module, if it has any."""
    parts = module.name.split(".")
    directories = parts[1:] if module.is_package else parts[1:-1]
    return ".".join((parts[0], *directories[:2])) if directories else None


def _node_targets(
    node: ast.AST, source: SourceModule, known_modules: frozenset[str]
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Return each imported module with the names the statement takes from it."""
    if isinstance(node, ast.Import):
        return tuple((alias.name, ()) for alias in node.names if alias.name in known_modules)
    if not isinstance(node, ast.ImportFrom):
        return ()
    base = _from_base(node, source)
    if not base:
        return ()
    targets: dict[str, list[str]] = {}
    for alias in node.names:
        candidate = f"{base}.{alias.name}"
        if alias.name != "*" and candidate in known_modules:
            targets.setdefault(candidate, [])
        elif base in known_modules:
            targets.setdefault(base, []).append(alias.name)
    return tuple((target, tuple(names)) for target, names in targets.items())


def _from_base(node: ast.ImportFrom, source: SourceModule) -> str | None:
    if node.level == 0:
        return node.module
    package = source.name if source.is_package else source.name.rpartition(".")[0]
    parts = package.split(".")
    parents = node.level - 1
    if parents >= len(parts):
        return None
    base = parts[: len(parts) - parents]
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _dependency_key(dependency: Dependency) -> tuple[str, str, str, int, int]:
    return (
        dependency.source,
        dependency.target,
        dependency.path.as_posix(),
        dependency.line,
        dependency.column,
    )


def top_level_package(module: str) -> str | None:
    """Return the immediate ``booley.<package>`` owner of a module."""
    parts = module.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else None


def _package_adjacency(dependencies: tuple[Dependency, ...]) -> dict[str, set[str]]:
    adjacency: dict[str, set[str]] = defaultdict(set)
    for dependency in dependencies:
        source = top_level_package(dependency.source)
        target = top_level_package(dependency.target)
        if source is None or target is None:
            continue
        adjacency[source]
        adjacency[target]
        if source != target:
            adjacency[source].add(target)
    return dict(adjacency)


def _module_adjacency(dependencies: tuple[Dependency, ...]) -> dict[str, set[str]]:
    adjacency: dict[str, set[str]] = defaultdict(set)
    for dependency in dependencies:
        adjacency[dependency.source]
        adjacency[dependency.target]
        if dependency.source != dependency.target:
            adjacency[dependency.source].add(dependency.target)
    return dict(adjacency)


def _strongly_connected_components(adjacency: dict[str, set[str]]) -> tuple[tuple[str, ...], ...]:
    finishing_order = _finishing_order(adjacency)
    reverse = _reverse_adjacency(adjacency)
    assigned: set[str] = set()
    groups: list[tuple[str, ...]] = []
    for node in reversed(finishing_order):
        if node in assigned:
            continue
        members = _reachable(node, reverse, assigned)
        groups.append(tuple(sorted(members)))
    return tuple(sorted(groups))


def _scc_memberships(
    modules: tuple[str, ...], dependencies: tuple[Dependency, ...]
) -> dict[str, tuple[str, ...]]:
    packages = {
        package for module in modules if (package := top_level_package(module)) is not None
    }
    memberships = {package: (package,) for package in packages}
    for group in top_level_package_sccs(dependencies):
        for package in group:
            memberships[package] = group
    return memberships


def _finishing_order(adjacency: dict[str, set[str]]) -> list[str]:
    visited: set[str] = set()
    order: list[str] = []
    for start in sorted(adjacency):
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[str, Iterator[str]]] = [(start, iter(sorted(adjacency[start])))]
        while stack:
            node, targets = stack[-1]
            for target in targets:
                if target not in visited:
                    visited.add(target)
                    stack.append((target, iter(sorted(adjacency[target]))))
                    break
            else:
                stack.pop()
                order.append(node)
    return order


def _reverse_adjacency(adjacency: dict[str, set[str]]) -> dict[str, set[str]]:
    reverse = {package: set() for package in adjacency}
    for source, targets in adjacency.items():
        for target in targets:
            reverse[target].add(source)
    return reverse


def _reachable(start: str, adjacency: dict[str, set[str]], assigned: set[str]) -> set[str]:
    pending = [start]
    members: set[str] = set()
    while pending:
        package = pending.pop()
        if package in assigned:
            continue
        assigned.add(package)
        members.add(package)
        pending.extend(sorted(adjacency[package] - assigned, reverse=True))
    return members
