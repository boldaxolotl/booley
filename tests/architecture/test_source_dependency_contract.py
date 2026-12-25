from __future__ import annotations

import ast
import functools
import importlib
import importlib.util
import re
from collections.abc import Iterable
from pathlib import Path

import pytest

from booley.flows.sim import execution, record
from booley.flows.sim.record import codec, model
from tests.architecture import booley_contract, import_graph, test_private_name_ratchet
from tests.architecture import contract as contract_module
from tests.architecture.booley_contract import (
    BOOLEY_SOURCE_DEPENDENCY_CONTRACT,
    MCP_SERVER_ADAPTER_MODULES,
)
from tests.architecture.contract import evaluate_contract, format_problems
from tests.architecture.import_graph import (
    Dependency,
    SourceModule,
    SourceTreeAnalysis,
    analyze_imports,
    analyze_source_tree,
    iter_import_nodes,
    iter_statement_nodes,
    mutual_package_pairs,
)

_SOURCE_ROOT = Path(__file__).parents[2] / "src" / "booley"
_TESTS_ROOT = Path(__file__).parents[1]
_SEED = Path("seed.py")

_SIMULATION_RECORD_STORAGE_TYPES = frozenset({"SimulatorBundleStore", "SharedBuildRecovery"})
_SIMULATION_RECORD_STORAGE_OWNERS = frozenset(
    {"booley.flows.sim.record.bundle_store", "booley.flows.sim.record.coordinator"}
)
_SIMULATION_RECORD_PREFIX = "booley.flows.sim.record"
_SIMULATION_RECORD_SCAN = "simulation-record-storage-types"
_TARGET_SCAN = "target-mechanics"
_RECORD_PACKAGE_IMPORT_SCAN = "simulation-record-package-imports"
_FUNCTION_SCAN = "defined-functions"
_EXECUTION_PACKAGE_IMPORT_SCAN = "simulation-execution-package-imports"
_EXECUTION_PACKAGE = "booley.flows.sim.execution"
_SIMULATION_PACKAGE = "booley.flows.sim"
_RETIRED_REEXPORT_SHIM_SCAN = "retired-reexport-shim-imports"
_RETIRED_SHIM_SHORTS = (
    "eda.config",
    "flows.execution",
    "flows.sim.coverage_acceptance",
    "flows.sim.coverage_flow_context",
    "flows.sim.coverage_patch",
    "flows.sim.coverage_point_query",
    "flows.sim.coverage_progress",
    "flows.sim.coverage_record_store",
    "flows.sim.execution.pre_sim_reporting",
    "flows.sim.execution.pre_sim_turn",
    "flows.sim.execution.telemetry",
    "flows.sim.record.facts",
    "flows.sim.record.pre_sim_collection",
    "flows.sim.record_invocation",
    "flows.synth.profiles",
    "harness.setup.plan",
    "runtime.checkout_role",
    "runtime.file_lock",
    "specialists.coverage_input",
)
_RETIRED_SHIM_MODULES = frozenset(f"booley.{s}" for s in _RETIRED_SHIM_SHORTS)
_RETIRED_SHIM_TEXT_PATTERN = re.compile(
    r"\b(?:"
    + "|".join(
        re.escape(token)
        for s in _RETIRED_SHIM_SHORTS
        for token in (f"booley.{s}", f"{s.replace('.', '/')}.py", s.replace(".", "/"))
    )
    + r")\b"
)
_RETIRED_SHIM_SHORT_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(s) for s in _RETIRED_SHIM_SHORTS) + r")\b"
)
_RETIRED_SHIM_LEAF_PATTERN = re.compile(
    "|".join(re.escape(s.rsplit(".", 1)[-1]) for s in _RETIRED_SHIM_SHORTS)
)


@functools.lru_cache(maxsize=4)
def _cached_repo_py_texts(root: Path) -> tuple[tuple[Path, str], ...]:
    """Read every Python file under an immutable repository root once per worker."""
    return tuple((path, path.read_text(encoding="utf-8")) for path in sorted(root.rglob("*.py")))


def _py_texts_under(root: Path) -> tuple[tuple[Path, str], ...]:
    if root in (_SOURCE_ROOT, _TESTS_ROOT, _SOURCE_ROOT.parents[1] / ".github" / "scripts"):
        return _cached_repo_py_texts(root)
    return tuple((path, path.read_text(encoding="utf-8")) for path in sorted(root.rglob("*.py")))


def _test_module_info(path: Path) -> tuple[str, bool]:
    rel = path.relative_to(_TESTS_ROOT.parent).with_suffix("")
    is_package = rel.name == "__init__"
    parts = rel.parts[:-1] if is_package else rel.parts
    return ".".join(parts), is_package


@pytest.fixture(scope="module")
def production_source() -> SourceTreeAnalysis:
    """The production tree, parsed once for every whole-source assertion in this module."""
    return analyze_source_tree(
        _SOURCE_ROOT,
        {
            _SIMULATION_RECORD_SCAN: _simulation_record_storage_scan,
            _TARGET_SCAN: _target_mechanics_scan,
            _RECORD_PACKAGE_IMPORT_SCAN: _simulation_record_package_imports,
            _EXECUTION_PACKAGE_IMPORT_SCAN: _simulation_execution_package_imports,
            _FUNCTION_SCAN: _defined_functions,
            _RETIRED_REEXPORT_SHIM_SCAN: _retired_shim_import_scan,
        },
    )


def test_production_source_dependencies_obey_approved_contract(
    production_source: SourceTreeAnalysis,
) -> None:
    dependencies = production_source.dependencies
    mutation_import = Dependency(
        "booley.flows.mutation.flow", "booley.flows.sim.build", _SEED, 1, 0
    )
    # The contract holds the Mutation Flow to the Simulation execution interface.
    assert "D42" in {
        problem.rule
        for problem in evaluate_contract((mutation_import,), BOOLEY_SOURCE_DEPENDENCY_CONTRACT)
    }

    problems = evaluate_contract(dependencies, BOOLEY_SOURCE_DEPENDENCY_CONTRACT)

    assert not problems, (
        "Source dependency contract failures:\n"
        + format_problems(problems)
        + "\nDo not add a permission to make the import pass. Move the shared piece below both"
        " packages; the module docstring of tests/architecture/booley_contract.py says where"
        " shared code lives and how to change the contract. To see what a change moved, run"
        " `python3 tests/architecture/compare_report.py --before-ref <base> --after-ref <head>"
        " --repo-root .` and attach it to the PR."
    )
    # Flows reach Harness only through what the command layer supplies (#3062).
    assert ("booley.flows", "booley.harness") not in mutual_package_pairs(dependencies)
    assert not [
        dependency
        for dependency in dependencies
        if dependency.source.startswith("booley.flows")
        and dependency.target.startswith("booley.harness")
    ]
    _assert_callers_issue_through_requests()


def _assert_callers_issue_through_requests() -> None:
    """Only Sandbox Issuance uses the prepared steps, and it prints nothing itself."""
    steps = re.compile(
        r"inspect_prepared|issue_prepared|SpecBuilder|PreparedSessionSpec|SessionSpecInputs"
        r"|current_sandbox_spec_sources|(?:session_issuance|issuance|runtime_spec)\.preview\("
    )
    issuance = _SOURCE_ROOT / "runtime" / "session" / "session_issuance.py"
    source = issuance.read_text(encoding="utf-8")
    users = [
        path.relative_to(_SOURCE_ROOT).as_posix()
        for path in _SOURCE_ROOT.rglob("*.py")
        if path != issuance and steps.search(path.read_text(encoding="utf-8"))
    ]
    assert users == [], "prepared steps used outside Sandbox Issuance"
    retired = re.compile(
        r"\b(inspect_prepared|issue_prepared|SpecBuilder|_?PreparedSessionSpec|_?SessionSpecInputs)\b"
        r"|\._build\(|(?:session_issuance|runtime_spec)\.preview\("
    )
    test_users = [
        path.relative_to(_TESTS_ROOT).as_posix()
        for path in _TESTS_ROOT.rglob("*.py")
        if path != Path(__file__) and retired.search(path.read_text(encoding="utf-8"))
    ]
    assert test_users == [], "Sandbox Issuance's prepared steps used outside it"
    printed = [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"print", "err", "warn"}
    ]
    assert printed == [], "Sandbox Issuance prints"


def test_legacy_devcontainer_module_is_retired() -> None:
    """The dict-spec builder is gone: Sandbox Issuance builds the typed spec (#7087)."""
    legacy = "booley.runtime.session.devcontainer"

    assert importlib.util.find_spec(legacy) is None, f"{legacy} must be retired"


def test_production_source_interface_widths_match_their_ceilings(
    production_source: SourceTreeAnalysis,
) -> None:
    widths = import_graph.interface_widths(production_source)

    problems = contract_module.evaluate_interface_widths(
        widths, booley_contract.INTERFACE_CEILINGS
    )

    assert not problems, (
        "Interface width failures:\n"
        + format_problems(problems)
        + "\nSee 'Interface widths' in the module docstring of"
        " tests/architecture/booley_contract.py."
    )


def test_job_and_report_owners_have_no_dependency_path_to_mcp_adapter(
    production_source: SourceTreeAnalysis,
) -> None:
    dependencies = production_source.dependencies
    edges: dict[str, set[str]] = {}
    for dependency in dependencies:
        edges.setdefault(dependency.source, set()).add(dependency.target)
    for owner in (
        "booley.mcp.job_lifecycle",
        "booley.mcp.job_results",
        "booley.mcp.endpoint_process",
        "booley.mcp.report_encoding",
    ):
        pending, visited = [owner], set()
        while pending:
            module = pending.pop()
            if module in visited:
                continue
            assert module not in MCP_SERVER_ADAPTER_MODULES, (
                f"{owner} depends on the MCP adapter ({module})"
            )
            visited.add(module)
            pending.extend(edges.get(module, set()) - visited)


def test_every_simulation_record_storage_permission_is_a_current_exact_edge(
    production_source: SourceTreeAnalysis,
) -> None:
    dependencies = production_source.dependencies
    edges = {(item.source, item.target) for item in dependencies}
    permissions = tuple(
        item for item in BOOLEY_SOURCE_DEPENDENCY_CONTRACT.permissions if item.rule == "D31"
    )

    assert permissions
    assert all((item.source, item.target) in edges for item in permissions)


def test_simulation_record_storage_types_do_not_escape_their_exact_owners(
    production_source: SourceTreeAnalysis,
) -> None:
    production_modules = {module.name for module in production_source.modules}
    missing_owners = sorted(_SIMULATION_RECORD_STORAGE_OWNERS - production_modules)
    assert not missing_owners, (
        "Simulation Record storage owners missing from production source:\n"
        + "\n".join(missing_owners)
    )
    violations = list(production_source.findings(_SIMULATION_RECORD_SCAN))

    assert not violations, "Simulation Record storage types escaped their owners:\n" + "\n".join(
        violations
    )


def _simulation_record_storage_scan(module: SourceModule, tree: ast.Module) -> list[str]:
    if module.name in _SIMULATION_RECORD_STORAGE_OWNERS:
        return []
    text = module.path.read_text(encoding="utf-8")
    if (
        "SimulatorBundleStore" not in text
        and "SharedBuildRecovery" not in text
        and "record" not in text
    ):
        return []
    return _simulation_record_storage_type_violations(tree, module.name, module.is_package)


def _simulation_record_storage_violations_for_source(
    tree: ast.Module, module: str, is_package: bool
) -> list[str]:
    if module in _SIMULATION_RECORD_STORAGE_OWNERS:
        return []
    return _simulation_record_storage_type_violations(tree, module, is_package)


def _simulation_record_storage_type_violations(
    tree: ast.Module, module: str, is_package: bool
) -> list[str]:
    aliases: dict[str, str] = {"booley": "booley"}
    violations: list[str] = []
    for node in iter_import_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(_SIMULATION_RECORD_PREFIX):
                    bound = alias.asname or alias.name.split(".", maxsplit=1)[0]
                    aliases[bound] = alias.name if alias.asname else bound
        else:
            imported_from = _resolved_import_from(module, is_package, node)
            if imported_from is None or not imported_from.startswith(_SIMULATION_RECORD_PREFIX):
                continue
            for alias in node.names:
                if alias.name in _SIMULATION_RECORD_STORAGE_TYPES or alias.name == "*":
                    violations.append(f"{module}:{node.lineno}: {alias.name}")
                else:
                    aliases[alias.asname or alias.name] = f"{imported_from}.{alias.name}"
    for node in ast.walk(tree):
        if (
            not isinstance(node, ast.Attribute)
            or node.attr not in _SIMULATION_RECORD_STORAGE_TYPES
        ):
            continue
        dotted = _dotted_name(node)
        root, separator, suffix = dotted.partition(".")
        resolved = aliases.get(root)
        if (
            resolved is not None
            and separator
            and f"{resolved}.{suffix}".startswith(_SIMULATION_RECORD_PREFIX)
        ):
            violations.append(f"{module}:{node.lineno}: {node.attr}")
    return violations


def _resolved_import_from(module: str, is_package: bool, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    package = module if is_package else module.rpartition(".")[0]
    parts = package.split(".")
    parents = node.level - 1
    if parents >= len(parts):
        return None
    base = parts[: len(parts) - parents]
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


_ESCAPE_SOURCES = (
    "from booley.flows.sim.record.coordinator import SimulatorBundleStore\n",
    "from booley.flows.sim.record.coordinator import SimulatorBundleStore as Store\n",
    "from booley.flows.sim.record.bundle_store import SimulatorBundleStore\n",
    "from booley.flows.sim.record.bundle_store import SharedBuildRecovery\n",
    "import booley.flows.sim.record.coordinator\n"
    "booley.flows.sim.record.coordinator.SharedBuildRecovery\n",
    "import booley.flows.sim.record.coordinator as coordinator\ncoordinator.SimulatorBundleStore\n",
    "from booley.flows.sim.record import coordinator\ncoordinator.SharedBuildRecovery\n",
    "def deferred():\n    from booley.flows.sim.record.coordinator import SimulatorBundleStore\n",
    "if enabled:\n    from booley.flows.sim.record.coordinator import SharedBuildRecovery\n",
    "from typing import TYPE_CHECKING\n"
    "if TYPE_CHECKING:\n"
    "    from booley.flows.sim.record.coordinator import SharedBuildRecovery\n",
)
_RELATIVE_SOURCE = "from .record.coordinator import SimulatorBundleStore\n"
_PUBLIC_IMPORT = "from booley.flows.sim.record.bundle_store import SimulatorBundleStore\n"


@pytest.mark.parametrize(
    ("source", "module", "is_package", "flagged"),
    [
        *((source, "booley.flows.sim.rogue", False, True) for source in _ESCAPE_SOURCES),
        # A relative import resolves against the package only for a package module.
        (_RELATIVE_SOURCE, "booley.flows.sim", True, True),
        (_RELATIVE_SOURCE, "booley.flows.sim", False, False),
        *(
            (_PUBLIC_IMPORT, owner, False, False)
            for owner in sorted(_SIMULATION_RECORD_STORAGE_OWNERS)
        ),
    ],
)
def test_simulation_record_storage_type_gate(
    source: str, module: str, is_package: bool, flagged: bool
) -> None:
    """Escape forms are flagged, a package-relative import resolves, exact owners are exempt."""
    tree = ast.parse(source)

    violations = _simulation_record_storage_violations_for_source(tree, module, is_package)

    assert bool(violations) is flagged


_LOW_LEVEL_TARGET_MECHANICS = frozenset(
    {
        "available_targets",
        "doctor_target_seed",
        "doctor_target_selectors",
        "enumerate_targets",
        "enumerate_all",
        "index_core_documents",
        "minimal_selector",
        "resolve_public_ref",
        "resolve_ref",
        "resolve_target_selection",
        "selectable_core_closure",
        "selectable_core_closure_for_refs",
        "select_target",
        "select_targets",
        "target_cocotb_modules",
        "target_declarations",
        "target_eda_tools",
        "sim_target_has_untagged_tb",
        "target_referenced_files",
        "target_source_files",
        "TargetSourceInspector",
        "resolve",
        "split_selector",
        "vlnv_key",
    }
)

# The FuseSoC adapter split into strict downward layers (#6982): name -> layer index.
_FUSESOC_ADAPTER_LAYERS = {
    "booley.fusesoc.core_discovery": 0,
    "booley.fusesoc.core_schema": 1,
    "booley.fusesoc.target_enumeration": 1,
    "booley.fusesoc.target_sources": 2,
    "booley.fusesoc.target_setup": 3,
}
_LOW_LEVEL_MODULES = frozenset(
    {*_FUSESOC_ADAPTER_LAYERS, "booley.fusesoc.target_inspection", "booley.targets.selection"}
)
_TARGET_ADAPTER_PATHS = frozenset(
    {
        *(
            f"{name.removeprefix('booley.').replace('.', '/')}.py"
            for name in _FUSESOC_ADAPTER_LAYERS
        ),
        "fusesoc/target_inspection.py",
        "targets/catalog.py",
    }
)


def _target_mechanics_scan(module: SourceModule, tree: ast.Module) -> list[str]:
    relative = module.path.relative_to(_SOURCE_ROOT.resolve()).as_posix()
    if relative in _TARGET_ADAPTER_PATHS:
        return []
    return _target_mechanics_violations(tree, relative)


def _target_mechanics_violations(tree: ast.Module, relative: str) -> list[str]:
    module_aliases: set[str] = set()
    violations: list[str] = []
    for node in iter_import_nodes(tree):
        if isinstance(node, ast.Import):
            module_aliases.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name in _LOW_LEVEL_MODULES
            )
        elif node.module in _LOW_LEVEL_MODULES:
            violations.extend(
                f"{relative}:{node.lineno}: {alias.name}"
                for alias in node.names
                # Strip the underscore so a private alias of a public mechanism is still flagged.
                if alias.name.lstrip("_") in _LOW_LEVEL_TARGET_MECHANICS
            )
        elif node.module == "booley.fusesoc":
            module_aliases.update(
                alias.asname or alias.name
                for alias in node.names
                if f"booley.fusesoc.{alias.name}" in _LOW_LEVEL_MODULES
            )
    if not module_aliases:
        return violations
    for node in ast.walk(tree):
        dotted = _dotted_name(node)
        if (
            isinstance(node, ast.Attribute)
            and any(dotted == f"{module}.{node.attr}" for module in module_aliases)
            # Same underscore normalization as the import check above.
            and node.attr.lstrip("_") in _LOW_LEVEL_TARGET_MECHANICS
        ):
            violations.append(f"{relative}:{node.lineno}: {node.attr}")
    return violations


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def test_only_target_adapters_use_low_level_target_mechanics(
    production_source: SourceTreeAnalysis,
) -> None:
    """Keep discovery/selection behind TargetCatalog and the FuseSoC adapter."""
    violations = list(production_source.findings(_TARGET_SCAN))

    assert not violations, "Low-level Target mechanics escaped their adapters:\n" + "\n".join(
        violations
    )


# The underscore-prefixed names below are seeded source text: the gate must flag a private
# alias of a public mechanism, and no public name expresses that spelling.
@pytest.mark.parametrize(
    "source",
    [
        "import booley.fusesoc.target_enumeration as registry\nregistry.resolve_ref('.', 'sim')\n",
        "import booley.fusesoc.target_enumeration\n"
        "booley.fusesoc.target_enumeration.resolve_ref('.', 'sim')\n",
        "from booley.fusesoc import target_enumeration as registry\n"
        "registry.resolve_ref('.', 'sim')\n",
        "from booley.fusesoc.target_enumeration import resolve_ref as choose\nchoose('.', 'sim')\n",
        "from booley.fusesoc.target_inspection import TargetSourceInspector\n"
        "TargetSourceInspector('.')\n",
        "from booley.fusesoc.target_enumeration import _resolve_ref as choose\nchoose('.', 'sim')\n",
        "from booley.fusesoc.target_inspection import _TargetSourceInspector\n"
        "_TargetSourceInspector('.')\n",
        "from booley.fusesoc import target_enumeration as registry\n"
        "registry._target_declarations('.')\n",
        "from booley.fusesoc.target_enumeration import _enumerate_all as enumerate_all\n"
        "enumerate_all('.')\n",
        "from booley.fusesoc.target_sources import _selectable_core_closure_for_refs\n"
        "_selectable_core_closure_for_refs('.', [])\n",
        "from booley.fusesoc.target_sources import _index_core_documents\n"
        "_index_core_documents('.')\n",
        "from booley.targets.selection import resolve as choose\nchoose({}, 'sim')\n",
    ],
)
def test_low_level_target_gate_resolves_import_aliases(source: str) -> None:
    assert _target_mechanics_violations(ast.parse(source), "consumer.py")


@pytest.mark.parametrize(
    "module", sorted(_FUSESOC_ADAPTER_LAYERS), ids=lambda name: name.rsplit(".", 1)[-1]
)
def test_low_level_target_gate_flags_the_split_fusesoc_modules(module: str) -> None:
    """A consumer reaching Target mechanics through any split adapter module is caught."""
    short = module.rsplit(".", 1)[-1]
    source = f"from booley.fusesoc import {short} as owner\nowner._target_declarations('.')\n"

    assert _target_mechanics_violations(ast.parse(source), "consumer.py") == [
        "consumer.py:2: _target_declarations"
    ]


def test_fusesoc_adapter_modules_form_acyclic_layers(
    production_source: SourceTreeAnalysis,
) -> None:
    """The split FuseSoC adapter modules form strict downward acyclic layers (#6982)."""
    layers = _FUSESOC_ADAPTER_LAYERS
    present = {module.name for module in production_source.modules}
    missing = sorted(set(layers) - present)
    assert not missing, f"Missing FuseSoC adapter modules: {missing}"
    assert "booley.fusesoc.fusesoc_registry" not in present
    upward = sorted(
        (edge.source, edge.target)
        for edge in production_source.dependencies
        if edge.source in layers
        and edge.target in layers
        and layers[edge.source] <= layers[edge.target]
    )
    assert not upward, f"Non-downward FuseSoC adapter module edges: {upward}"
    cyclic = [
        scc
        for scc in import_graph.module_sccs(production_source.dependencies)
        if len(scc) > 1 and (set(scc) & set(layers))
    ]
    assert not cyclic, f"FuseSoC adapter modules participate in cycles: {cyclic}"
    private = sorted(
        (user, line, name, owner)
        for user, line, name, owner in test_private_name_ratchet._source_sites()
        if user in layers and owner in layers
    )
    assert not private, f"Private names cross the FuseSoC adapter modules: {private}"


def test_shared_health_has_no_transitive_command_or_sdk_dependency(
    production_source: SourceTreeAnalysis,
) -> None:
    edges: dict[str, set[str]] = {}
    for item in production_source.dependencies:
        edges.setdefault(item.source, set()).add(item.target)
    pending = {
        "booley.audit.health",
        "booley.runtime.health",
        "booley.runtime.doctor_stamp",
        "booley.runtime.health_presentation",
    }
    visited: set[str] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        assert not current.startswith(("booley.harness", "booley.mcp", "booley.specialists")), (
            current
        )
        pending.update(edges.get(current, set()) - visited)


def test_health_consumers_reach_shared_health_without_the_doctor_worker(
    production_source: SourceTreeAnalysis,
) -> None:
    consumers = {"booley.mcp._protocol_handlers"}
    shared = {"booley.runtime.health", "booley.runtime.health_presentation"}
    worker = "booley.harness.auto_doctor"
    targets: dict[str, set[str]] = {consumer: set() for consumer in consumers}
    for edge in production_source.dependencies:
        if edge.source in consumers:
            targets[edge.source].add(edge.target)
    for consumer, imported in targets.items():
        # Proves the analyzer saw this consumer's health imports, deferred ones included.
        assert imported & shared, consumer
        assert worker not in imported, consumer
    server_imports = {
        edge.target
        for edge in production_source.dependencies
        if edge.source == "booley.mcp.server"
    }
    assert "booley.runtime.health_presentation" not in server_imports
    assert (_SOURCE_ROOT / "harness" / "auto_doctor.py").is_file()


def test_mcp_server_modules_form_acyclic_layers(production_source: SourceTreeAnalysis) -> None:
    """The six split MCP server modules form strict downward acyclic layers."""
    layers = {name: index for index, name in enumerate(MCP_SERVER_ADAPTER_MODULES)}
    present = {module.name for module in production_source.modules}
    missing = sorted(set(layers) - present)
    assert not missing, f"Missing MCP server modules: {missing}"
    upward = sorted(
        (edge.source, edge.target)
        for edge in production_source.dependencies
        if edge.source in layers
        and edge.target in layers
        and layers[edge.source] <= layers[edge.target]
    )
    assert not upward, f"Non-downward MCP server module edges: {upward}"
    cyclic = [
        scc
        for scc in import_graph.module_sccs(production_source.dependencies)
        if len(scc) > 1 and (set(scc) & set(layers))
    ]
    assert not cyclic, f"MCP server modules participate in cycles: {cyclic}"


@pytest.mark.parametrize(
    ("seeded", "imported", "forbidden"),
    (
        ("flows/sim/execution/__init__.py", "booley.flows.sim.execution", False),
        ("flows/sim/build.py", "booley.flows.sim.build", True),
    ),
)
def test_mutation_flow_may_compose_the_simulation_flow(
    tmp_path: Path, seeded: str, imported: str, forbidden: bool
) -> None:
    """The Mutation Flow imports only the Simulation execution interface."""
    root = tmp_path / "booley"
    for relative, text in (
        (seeded, "def prepare(): ...\n"),
        ("flows/mutation/flow.py", f"from {imported} import prepare\n"),
    ):
        path = root / relative
        for package in (root, *(root / parent for parent in Path(relative).parents[:-1])):
            package.mkdir(parents=True, exist_ok=True)
            (package / "__init__.py").touch()
        path.write_text(text, encoding="utf-8")

    dependencies = analyze_imports(root)
    report = format_problems(evaluate_contract(dependencies, BOOLEY_SOURCE_DEPENDENCY_CONTRACT))

    assert any(
        edge.source == "booley.flows.mutation.flow" and edge.target == imported
        for edge in dependencies
    )
    assert ("D42" in report) is forbidden
    assert "D8" not in report


def test_every_d26_diagnostic_owner_names_an_importable_module() -> None:
    """A renamed or deleted owner would leave D26 blind: the rule would select nothing."""
    selectors = [
        selector
        for rule in BOOLEY_SOURCE_DEPENDENCY_CONTRACT.rules
        if rule.identifier == "D26"
        for selector in rule.sources
    ]

    assert selectors
    missing = [
        selector.module
        for selector in selectors
        if selector.kind == "exact" and importlib.util.find_spec(selector.module) is None
    ]
    assert not missing, f"D26 names modules that no longer exist: {missing}"


def _simulation_record_package_imports(module: SourceModule, tree: ast.Module) -> list[str]:
    return [
        alias.name
        for node in iter_import_nodes(tree)
        if isinstance(node, ast.ImportFrom)
        and _resolved_import_from(module.name, module.is_package, node)
        == _SIMULATION_RECORD_PREFIX
        for alias in node.names
    ]


def _simulation_execution_package_imports(module: SourceModule, tree: ast.Module) -> list[str]:
    """Names a module outside Simulation imports from the execution package."""
    if module.name == _SIMULATION_PACKAGE or module.name.startswith(f"{_SIMULATION_PACKAGE}."):
        return []
    return [
        alias.name
        for node in iter_import_nodes(tree)
        if isinstance(node, ast.ImportFrom)
        and _resolved_import_from(module.name, module.is_package, node) == _EXECUTION_PACKAGE
        for alias in node.names
    ]


def _defined_functions(_module: SourceModule, tree: ast.Module) -> list[str]:
    return [
        node.name
        for node in iter_statement_nodes(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def test_simulation_record_package_exports_only_names_something_imports(
    production_source: SourceTreeAnalysis,
) -> None:
    """D31 makes the package the public interface: an export no importer uses only widens it."""
    test_imported: list[str] = []
    for path, text in _py_texts_under(_TESTS_ROOT):
        if "record" not in text:
            continue
        mod_name, is_package = _test_module_info(path)
        tree = ast.parse(text, filename=str(path))
        test_imported.extend(
            _simulation_record_package_imports(SourceModule(mod_name, path, is_package), tree)
        )
    imported = {*production_source.findings(_RECORD_PACKAGE_IMPORT_SCAN), *test_imported}

    assert sorted(set(record.__all__) - imported) == []


def test_simulation_execution_package_exports_only_what_other_packages_import(
    production_source: SourceTreeAnalysis,
) -> None:
    """D42 makes the package the interface other packages use; an export needs such a user."""
    imported = set(production_source.findings(_EXECUTION_PACKAGE_IMPORT_SCAN))

    assert sorted(set(execution.__all__) - imported) == []


def test_contract_docstring_names_only_existing_functions(
    production_source: SourceTreeAnalysis,
) -> None:
    """A function the contract tells callers to use must exist."""
    named = set(re.findall(r"`(\w+)\(\)`", booley_contract.__doc__ or ""))

    assert named
    assert sorted(named - set(production_source.findings(_FUNCTION_SCAN))) == []


def _is_retired_shim(target: str) -> bool:
    return any(target == shim or target.startswith(f"{shim}.") for shim in _RETIRED_SHIM_MODULES)


def _retired_shim_import_scan(module: SourceModule, tree: ast.Module) -> list[str]:
    return _retired_shim_import_violations(tree, module.name, module.is_package)


def _retired_shim_import_violations(tree: ast.Module, module: str, is_package: bool) -> list[str]:
    """Flag imports targeting a retired shim without requiring the shim file to exist."""
    violations: list[str] = []
    for node in iter_import_nodes(tree):
        if isinstance(node, ast.Import):
            violations.extend(
                f"{module}:{node.lineno}: import {alias.name}"
                for alias in node.names
                if _is_retired_shim(alias.name)
            )
        else:
            imported_from = _resolved_import_from(module, is_package, node)
            if imported_from is None:
                continue
            if _is_retired_shim(imported_from):
                violations.append(f"{module}:{node.lineno}: from {imported_from}")
                continue
            violations.extend(
                f"{module}:{node.lineno}: from {imported_from} import {alias.name}"
                for alias in node.names
                if _is_retired_shim(f"{imported_from}.{alias.name}")
            )
    return violations


def _retired_shim_text_references() -> list[str]:
    this_file = Path(__file__).resolve()
    arch_root = (_TESTS_ROOT / "architecture").resolve()
    repo_root = _SOURCE_ROOT.parents[1]
    hits: list[str] = []
    for root in (_SOURCE_ROOT, _TESTS_ROOT):
        for path, text in _py_texts_under(root):
            if path.resolve() == this_file:
                continue
            if not _RETIRED_SHIM_LEAF_PATTERN.search(text):
                continue
            in_arch = path.resolve().is_relative_to(arch_root)
            for lineno, line in enumerate(text.splitlines(), 1):
                if _RETIRED_SHIM_TEXT_PATTERN.search(line) or (
                    in_arch and _RETIRED_SHIM_SHORT_PATTERN.search(line)
                ):
                    hits.append(
                        f"{path.relative_to(repo_root).as_posix()}:{lineno}: {line.strip()}"
                    )
    return hits


def test_retired_reexport_shims_are_deleted() -> None:
    existing_files = [
        rel
        for s in _RETIRED_SHIM_SHORTS
        if (_SOURCE_ROOT / (rel := f"{s.replace('.', '/')}.py")).exists()
    ]
    importable = [
        mod
        for s in _RETIRED_SHIM_SHORTS
        if importlib.util.find_spec(mod := f"booley.{s}") is not None
    ]
    assert existing_files == [], f"Retired re-export shim files still exist: {existing_files}"
    assert importable == [], f"Retired re-export shims are still importable: {importable}"


def test_retired_reexport_shims_have_no_references(production_source: SourceTreeAnalysis) -> None:
    prod_imports = list(production_source.findings(_RETIRED_REEXPORT_SHIM_SCAN))
    test_imports: list[str] = []
    for path, text in _py_texts_under(_TESTS_ROOT):
        if not _RETIRED_SHIM_LEAF_PATTERN.search(text):
            continue
        mod_name, is_package = _test_module_info(path)
        tree = ast.parse(text, filename=str(path))
        test_imports.extend(_retired_shim_import_violations(tree, mod_name, is_package))
    text_hits = _retired_shim_text_references()
    assert not prod_imports, "Production code imports retired shims:\n" + "\n".join(prod_imports)
    assert not test_imports, "Tests import retired shims:\n" + "\n".join(test_imports)
    assert not text_hits, "References to retired shims remain:\n" + "\n".join(text_hits)


@pytest.mark.parametrize(
    ("source", "module", "is_package", "flagged"),
    [
        ("from booley.flows import execution\n", "booley.flows.base", False, True),
        ("from booley.runtime import file_lock as fl\n", "booley.flows.edam", False, True),
        ("from .file_lock import try_file_lock\n", "booley.runtime.health", False, True),
        ("from . import checkout_role\n", "booley.runtime", True, True),
        ("from ..flows import execution\n", "booley.harness.doctor", False, True),
        ("from booley.runtime.checkout_role import X\n", "booley.mcp.server", False, True),
        ("import booley.eda.config\n", "booley.harness.doctor", False, True),
        (
            "from booley.core.file_lock import try_file_lock\n",
            "booley.runtime.health",
            False,
            False,
        ),
        ("from .init_plan import InitPlan\n", "booley.runtime.health", False, False),
    ],
)
def test_retired_reexport_shim_import_gate(
    source: str, module: str, is_package: bool, flagged: bool
) -> None:
    """Parent-package, relative, and dotted shim imports are flagged even after files are gone."""
    assert bool(_retired_shim_import_violations(ast.parse(source), module, is_package)) is flagged


def _resolved_import_from_module(
    path: Path, root: Path, node: ast.ImportFrom, package_root: str | None
) -> str | None:
    if node.level == 0:
        return node.module
    if package_root is None:
        return None
    rel_parts = path.relative_to(root).with_suffix("").parts
    pkg_parts = (package_root, *rel_parts[:-1])
    ascend = node.level - 1
    if ascend > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - ascend]
    if node.module:
        return ".".join((*base_parts, node.module))
    return ".".join(base_parts)


def _import_nodes_of(path: Path, text: str) -> tuple[ast.Import | ast.ImportFrom, ...]:
    tree = ast.parse(text, filename=str(path))
    return tuple(node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)))


def _files_importing_retired_runtime_module(
    root: Path, short_name: str, *, package_root: str | None = None
) -> list[str]:
    retired = f"booley.runtime.{short_name}"
    importers: list[str] = []
    for path, text in _py_texts_under(root):
        if short_name not in text:
            continue
        for node in _import_nodes_of(path, text):
            if isinstance(node, ast.Import) and any(
                alias.name == retired or alias.name.startswith(f"{retired}.")
                for alias in node.names
            ):
                importers.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom):
                resolved = _resolved_import_from_module(path, root, node, package_root)
                if resolved is not None and (
                    resolved == retired
                    or resolved.startswith(f"{retired}.")
                    or (
                        resolved == "booley.runtime"
                        and any(alias.name == short_name for alias in node.names)
                    )
                ):
                    importers.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    return importers


def test_retired_runtime_module_scanner_catches_seeded_imports(tmp_path: Path) -> None:
    """The retired-module AST scanner catches absolute, package, and relative imports."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    (runtime_dir / "caller.py").write_text(
        "import booley.runtime.timefmt\n"
        "from booley.runtime import timefmt\n"
        "from .timefmt import utc_now_rfc3339\n"
        "from . import timefmt as tf\n",
        encoding="utf-8",
    )
    assert _files_importing_retired_runtime_module(tmp_path, "timefmt", package_root="booley") == [
        "runtime/caller.py:1",
        "runtime/caller.py:2",
        "runtime/caller.py:3",
        "runtime/caller.py:4",
    ]


@pytest.mark.parametrize(
    ("short_name", "core_exports"),
    [
        pytest.param(
            "timefmt",
            (("booley.core.timefmt", ("utc_now_rfc3339", "format_human_date")),),
            id="timefmt",
        ),
        pytest.param(
            "booley_dir",
            (("booley.core.booley_dir", ("contains", "BooleyPaths")),),
            id="booley_dir",
        ),
        pytest.param(
            "filesystem_utils",
            (
                ("booley.core.directories", ("safe_rmtree",)),
                ("booley.core.atomic_files", ("keep_unreadable",)),
            ),
            id="filesystem_utils",
        ),
    ],
)
def test_moved_core_utilities_have_no_runtime_shims_or_imports(
    short_name: str, core_exports: tuple[tuple[str, tuple[str, ...]], ...]
) -> None:
    """Moved Core utilities have no Runtime shim modules or production/test imports."""
    retired = f"booley.runtime.{short_name}"
    assert importlib.util.find_spec(retired) is None, f"{retired} must be retired"
    for owner_module, symbols in core_exports:
        owner = importlib.import_module(owner_module)
        missing = [name for name in symbols if not hasattr(owner, name)]
        assert not missing, f"{owner_module} missing moved symbols: {missing}"
    prod_importers = _files_importing_retired_runtime_module(
        _SOURCE_ROOT, short_name, package_root="booley"
    )
    assert not prod_importers, f"Production code still imports {retired}: {prod_importers}"
    test_importers = _files_importing_retired_runtime_module(_TESTS_ROOT, short_name)
    assert not test_importers, f"Test code still imports {retired}: {test_importers}"


_RETIRED_WORKTREE_RUNTIME_MODULES = (
    "primary_checkout",
    "project_worktree_pairing",
    "worktree_evidence",
    "worktree_mount_repair",
    "worktree_paths",
    "worktree_prepare",
    "worktree_setup",
    "worktree_snapshot",
)
_WORKTREES_PREFIX = "booley.runtime.worktrees"
_WORKTREES_TEST_FAULT_INJECTION_ALLOWLIST = frozenset({"harness/test_setup_workspace.py"})


def _has_internal_subpackage_import(nodes: Iterable[ast.AST], prefix: str) -> bool:
    for node in nodes:
        if (
            isinstance(node, ast.Import)
            and any(alias.name.startswith(f"{prefix}.") for alias in node.names)
        ) or (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and (
                node.module.startswith(f"{prefix}.")
                or (
                    node.module == prefix
                    and any(
                        alias.name.startswith("_") and not alias.name.startswith("__")
                        for alias in node.names
                    )
                )
            )
        ):
            return True
    return False


def _imports_internal_subpackage_submodule(tree: ast.AST, prefix: str) -> bool:
    """Return whether *tree* imports an internal *prefix* submodule."""
    return _has_internal_subpackage_import(ast.walk(tree), prefix)


def _files_importing_internal_subpackage_submodules(root: Path, prefix: str) -> set[str]:
    """Return test files relative to *root* that import an internal *prefix* submodule."""
    return {
        path.relative_to(root).as_posix()
        for path, text in _py_texts_under(root)
        if prefix in text and _has_internal_subpackage_import(_import_nodes_of(path, text), prefix)
    }


def test_worktrees_subpackage_owns_worktree_modules_behind_narrow_facade(
    production_source: SourceTreeAnalysis,
) -> None:
    """Worktree modules live in booley.runtime.worktrees behind a narrow public facade."""
    assert not (_SOURCE_ROOT / "runtime" / "worktrees.py").exists(), (
        "flat booley.runtime.worktrees.py must be retired"
    )
    spec = importlib.util.find_spec(_WORKTREES_PREFIX)
    assert spec is not None and spec.submodule_search_locations is not None, (
        f"{_WORKTREES_PREFIX} must be a subpackage"
    )
    package = importlib.import_module(_WORKTREES_PREFIX)
    exported = getattr(package, "__all__", None)
    assert isinstance(exported, (list, tuple)) and exported, (
        f"{_WORKTREES_PREFIX} must declare a non-empty __all__"
    )
    missing = [name for name in exported if not hasattr(package, name)]
    assert not missing, f"{_WORKTREES_PREFIX} __all__ names missing: {missing}"

    assert _imports_internal_subpackage_submodule(
        ast.parse(f"import {_WORKTREES_PREFIX}._paths\n"), _WORKTREES_PREFIX
    )
    assert _imports_internal_subpackage_submodule(
        ast.parse(f"from {_WORKTREES_PREFIX} import _paths\n"), _WORKTREES_PREFIX
    )
    assert not _imports_internal_subpackage_submodule(
        ast.parse(f"from {_WORKTREES_PREFIX} import prepare_worktree\n"), _WORKTREES_PREFIX
    )

    external_internal_imports = [
        f"{dep.source} -> {dep.target} ({dep.path.name}:{dep.line})"
        for dep in production_source.dependencies
        if not (dep.source == _WORKTREES_PREFIX or dep.source.startswith(f"{_WORKTREES_PREFIX}."))
        and dep.target.startswith(f"{_WORKTREES_PREFIX}.")
    ]
    assert not external_internal_imports, (
        f"Production code imports internal {_WORKTREES_PREFIX} submodules: "
        f"{external_internal_imports}"
    )

    test_internal = _files_importing_internal_subpackage_submodules(_TESTS_ROOT, _WORKTREES_PREFIX)
    unexpected_tests = sorted(test_internal - _WORKTREES_TEST_FAULT_INJECTION_ALLOWLIST)
    assert not unexpected_tests, (
        f"Tests import internal {_WORKTREES_PREFIX} submodules outside fault-injection allowlist: "
        f"{unexpected_tests}"
    )
    stale_allowlist = sorted(_WORKTREES_TEST_FAULT_INJECTION_ALLOWLIST - test_internal)
    assert not stale_allowlist, (
        f"Remove stale entries from _WORKTREES_TEST_FAULT_INJECTION_ALLOWLIST: {stale_allowlist}"
    )


@pytest.mark.parametrize("short_name", _RETIRED_WORKTREE_RUNTIME_MODULES)
def test_retired_worktree_runtime_modules_have_no_shims_or_imports(short_name: str) -> None:
    """Retired flat worktree Runtime modules have no shims or production/test imports."""
    retired = f"booley.runtime.{short_name}"
    assert importlib.util.find_spec(retired) is None, f"{retired} must be retired"
    prod_importers = _files_importing_retired_runtime_module(
        _SOURCE_ROOT, short_name, package_root="booley"
    )
    assert not prod_importers, f"Production code still imports {retired}: {prod_importers}"
    test_importers = _files_importing_retired_runtime_module(_TESTS_ROOT, short_name)
    assert not test_importers, f"Test code still imports {retired}: {test_importers}"


def test_worktrees_subpackage_has_no_module_cycles_or_private_leaks(
    production_source: SourceTreeAnalysis,
) -> None:
    """booley.runtime.worktrees has >1 module, zero module cycles, and zero private-name leaks."""
    known_modules = {mod.name for mod in production_source.modules}
    worktree_modules = {
        name
        for name in known_modules
        if name == _WORKTREES_PREFIX or name.startswith(f"{_WORKTREES_PREFIX}.")
    }
    assert len(worktree_modules) > 1, f"{_WORKTREES_PREFIX} must be a multi-module subpackage"

    cycles = [
        list(scc)
        for scc in import_graph.module_sccs(production_source.dependencies)
        if len(scc) > 1 and set(scc) & worktree_modules
    ]
    assert not cycles, f"Module cycles involving {_WORKTREES_PREFIX}: {cycles}"

    private_leaks = [
        f"{user}:{line} -> {owner}.{name}"
        for user, line, name, owner in test_private_name_ratchet._source_sites()
        if user in worktree_modules or owner in worktree_modules
    ]
    assert not private_leaks, f"Private-name leaks involving {_WORKTREES_PREFIX}: {private_leaks}"


_RETIRED_IMAGE_RUNTIME_MODULES = (
    "build_stamp",
    "docker_base_contract",
    "docker_build",
    "docker_capacity",
    "dockerfile_syntax",
    "host_base_acquisition",
    "image_build_contracts",
    "image_identity",
    "image_lifecycle",
    "image_provenance",
    "packaged_docs",
    "project_image",
)
_MOVED_HOST_DOCKER_IMAGE_INSPECTION_HELPERS = (
    "inspect_image_metadata",
    "compare_issued_build",
    "compare_issued_image",
    "compare_issued_selection",
    "compare_issued_reference",
)
_IMAGES_PREFIX = "booley.runtime.images"
_IMAGES_FORBIDDEN_ISSUANCE_MODULES = frozenset(
    {
        "booley.runtime.session",
        "booley.runtime.session.session_issuance",
        "booley.runtime.session.issuance_invalidation",
    }
)
_IMAGES_TEST_SUBMODULE_ALLOWLIST = frozenset(
    {
        "ci/test_docker_base_contract.py",
        "ci/test_picorv32_demo_contract.py",
        "ci/test_riscv_tooling.py",
        "ci/test_sandbox_image_contract.py",
        "docker/test_export_project_dependencies.py",
        "docker/test_validate_installed_artifact.py",
        "docker_cli_guard.py",
        "docker_host_support.py",
        "docs/test_sandbox_doc_citations.py",
        "docs/test_shipped_doc_link_forms.py",
        "harness/doctor_environment_support.py",
        "harness/setup/test_docker_image.py",
        "harness/setup/test_docker_image_host.py",
        "harness/test_bootstrap.py",
        "harness/test_bootstrap_host.py",
        "harness/test_bounded_docker_host_calls.py",
        "harness/test_build_stamp.py",
        "harness/test_doctor.py",
        "harness/test_host_docker.py",
        "harness/test_host_sidecars.py",
        "harness/test_image_build_contracts.py",
        "harness/test_image_build_contracts_host.py",
        "harness/test_image_lifecycle.py",
        "harness/test_image_lifecycle_host.py",
        "harness/test_init_agent_selection.py",
        "harness/test_init_flavor_image.py",
        "harness/test_init_rerun.py",
        "harness/test_pip_requirements_report.py",
        "harness/test_project_image.py",
        "harness/test_project_image_ownership.py",
        "harness/test_session_refresh.py",
        "harness/test_session_runtime.py",
        "harness/test_session_runtime_host.py",
        "installed_wheel_support.py",
        "runtime/test_bounded_docker_calls.py",
        "runtime/test_docker_build.py",
        "runtime/test_docs_links.py",
        "runtime/test_host_base_acquisition.py",
        "runtime/test_image_identity.py",
        "runtime/test_image_identity_host.py",
        "runtime/test_image_provenance.py",
        "runtime/test_inspection.py",
        "runtime/test_inspection_authority.py",
        "runtime/test_inspection_spec_drift.py",
        "runtime/test_packaged_docs.py",
        "runtime/test_project_image_native_dependencies.py",
        "shipped_docs_support.py",
    }
)


def _has_internal_images_import(nodes: Iterable[ast.AST], public_names: frozenset[str]) -> bool:
    for node in nodes:
        if (
            isinstance(node, ast.Import)
            and any(alias.name.startswith(f"{_IMAGES_PREFIX}.") for alias in node.names)
        ) or (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and (
                node.module.startswith(f"{_IMAGES_PREFIX}.")
                or (
                    node.module == _IMAGES_PREFIX
                    and any(alias.name not in public_names for alias in node.names)
                )
            )
        ):
            return True
    return False


def _imports_internal_images_submodule(tree: ast.AST, public_names: frozenset[str]) -> bool:
    """Return whether *tree* imports an internal ``booley.runtime.images`` submodule or non-facade name."""
    return _has_internal_images_import(ast.walk(tree), public_names)


def _files_importing_internal_images_submodules(
    root: Path, public_names: frozenset[str]
) -> set[str]:
    """Return test files relative to *root* that import an internal images submodule."""
    return {
        path.relative_to(root).as_posix()
        for path, text in _py_texts_under(root)
        if _IMAGES_PREFIX in text
        and _has_internal_images_import(_import_nodes_of(path, text), public_names)
    }


def _images_modules(production_source: SourceTreeAnalysis) -> set[str]:
    return {
        mod.name
        for mod in production_source.modules
        if mod.name == _IMAGES_PREFIX or mod.name.startswith(f"{_IMAGES_PREFIX}.")
    }


def test_images_subpackage_has_no_session_issuance_imports(
    production_source: SourceTreeAnalysis,
) -> None:
    """booley.runtime.images has no direct or transitive dependency on session issuance."""
    image_modules = _images_modules(production_source)
    assert len(image_modules) > 1, f"{_IMAGES_PREFIX} must be a multi-module subpackage"

    edges: dict[str, set[str]] = {}
    for dependency in production_source.dependencies:
        edges.setdefault(dependency.source, set()).add(dependency.target)

    for owner in sorted(image_modules):
        pending, visited = [owner], set()
        while pending:
            module = pending.pop()
            if module in visited:
                continue
            assert module not in _IMAGES_FORBIDDEN_ISSUANCE_MODULES, f"{owner} depends on {module}"
            visited.add(module)
            pending.extend(edges.get(module, set()) - visited)


def test_images_subpackage_owns_image_modules_behind_narrow_facade(
    production_source: SourceTreeAnalysis,
) -> None:
    """Sandbox Image modules live in booley.runtime.images behind a narrow public facade."""
    spec = importlib.util.find_spec(_IMAGES_PREFIX)
    assert spec is not None and spec.submodule_search_locations is not None, (
        f"{_IMAGES_PREFIX} must be a subpackage"
    )
    package = importlib.import_module(_IMAGES_PREFIX)
    exported = getattr(package, "__all__", None)
    assert isinstance(exported, (list, tuple)) and exported, (
        f"{_IMAGES_PREFIX} must declare a non-empty __all__"
    )
    missing = [name for name in exported if not hasattr(package, name)]
    assert not missing, f"{_IMAGES_PREFIX} __all__ names missing: {missing}"

    public_names = frozenset(exported)
    external_internal_imports = [
        f"{dep.source} -> {dep.target} ({dep.path.name}:{dep.line})"
        for dep in production_source.dependencies
        if not (dep.source == _IMAGES_PREFIX or dep.source.startswith(f"{_IMAGES_PREFIX}."))
        and (
            dep.target.startswith(f"{_IMAGES_PREFIX}.")
            or (
                dep.target == _IMAGES_PREFIX
                and any(name not in public_names for name in dep.names)
            )
        )
    ]
    assert not external_internal_imports, (
        f"Production code imports internal {_IMAGES_PREFIX} submodules or non-facade names: "
        f"{external_internal_imports}"
    )

    test_internal = _files_importing_internal_images_submodules(_TESTS_ROOT, public_names)
    unexpected_tests = sorted(test_internal - _IMAGES_TEST_SUBMODULE_ALLOWLIST)
    assert not unexpected_tests, (
        f"Tests import internal {_IMAGES_PREFIX} submodules outside allowlist: {unexpected_tests}"
    )
    stale_allowlist = sorted(_IMAGES_TEST_SUBMODULE_ALLOWLIST - test_internal)
    assert not stale_allowlist, (
        f"Remove stale entries from _IMAGES_TEST_SUBMODULE_ALLOWLIST: {stale_allowlist}"
    )


@pytest.mark.parametrize("short_name", _RETIRED_IMAGE_RUNTIME_MODULES)
def test_retired_image_runtime_modules_have_no_shims_or_imports(short_name: str) -> None:
    """Retired flat Sandbox Image Runtime modules have no shims or production/test imports."""
    retired = f"booley.runtime.{short_name}"
    assert importlib.util.find_spec(retired) is None, f"{retired} must be retired"
    prod_importers = _files_importing_retired_runtime_module(
        _SOURCE_ROOT, short_name, package_root="booley"
    )
    assert not prod_importers, f"Production code still imports {retired}: {prod_importers}"
    test_importers = _files_importing_retired_runtime_module(_TESTS_ROOT, short_name)
    assert not test_importers, f"Test code still imports {retired}: {test_importers}"

    host_docker = importlib.import_module("booley.runtime.host_docker")
    shims = [
        name for name in _MOVED_HOST_DOCKER_IMAGE_INSPECTION_HELPERS if hasattr(host_docker, name)
    ]
    assert not shims, f"booley.runtime.host_docker still defines moved image shims: {shims}"


def test_images_subpackage_has_no_module_cycles_or_private_leaks(
    production_source: SourceTreeAnalysis,
) -> None:
    """booley.runtime.images has >1 module, zero module cycles, and zero private-name leaks."""
    image_modules = _images_modules(production_source)
    assert len(image_modules) > 1, f"{_IMAGES_PREFIX} must be a multi-module subpackage"

    cycles = [
        list(scc)
        for scc in import_graph.module_sccs(production_source.dependencies)
        if len(scc) > 1 and set(scc) & image_modules
    ]
    assert not cycles, f"Module cycles involving {_IMAGES_PREFIX}: {cycles}"

    private_leaks = [
        f"{user}:{line} -> {owner}.{name}"
        for user, line, name, owner in test_private_name_ratchet._source_sites()
        if user in image_modules or owner in image_modules
    ]
    assert not private_leaks, f"Private-name leaks involving {_IMAGES_PREFIX}: {private_leaks}"


_RETIRED_RECORD_STORE_PATTERN = re.compile(
    r"\b(?:"
    r"SimulationRecordStore"
    r"|WorkItemRecovery"
    r"|SimulationRecordRecovery"
    r"|authenticate_work_item"
    r"|SimulationRecordWorkItemError"
    r"|publish_summary"
    r"|regenerate_summary"
    r"|summary_path"
    r"|SUMMARY_MAX_BYTES"
    r"|encode_simulation_attempt"
    r"|decode_simulation_attempt"
    r"|encode_simulation_result"
    r"|decode_simulation_result"
    r"|encode_simulation_record_manifest"
    r"|summary_replace"
    r"|simulation-record-summary"
    r"|sim\.record\.store"
    r"|sim\.record\.inspection"
    r"|simulation_record_results"
    r"|read_durable_results"
    r"|DurableSimulationRecordResults"
    r"|SimulationRecordResultsReader"
    r"|SimulationRecordBusyError"
    r"|booley\.simulation-record-manifest"
    r"|decode_simulation_record_manifest"
    r"|checkpoint_manifest"
    r"|MANIFEST_SCHEMA"
    r")\b"
)


def test_retired_simulation_record_store_and_readers_are_deleted() -> None:
    """The legacy record store, its readers, codecs, and exports are deleted."""
    for module in ("store", "inspection"):
        assert importlib.util.find_spec(f"booley.flows.sim.record.{module}") is None
    for name in (
        "encode_simulation_attempt",
        "decode_simulation_attempt",
        "encode_simulation_result",
        "decode_simulation_result",
        "encode_simulation_record_manifest",
        "SUMMARY_MAX_BYTES",
        "decode_simulation_record_manifest",
        "MANIFEST_SCHEMA",
    ):
        assert not hasattr(codec, name), name
    assert not hasattr(model.SimulationRecordDocument, "canonical_bytes")
    assert not set(record.__all__) & {
        "authenticate_work_item",
        "encode_simulation_record_manifest",
        "SimulationRecordWorkItemError",
        "checkpoint_manifest",
        "decode_simulation_record_manifest",
    }
    assert importlib.util.find_spec("booley.flows.simulation_record_results") is None
    assert not (_SOURCE_ROOT / "flows" / "simulation_record_results.py").exists()
    assert codec.OlderBooleyRecordError.__module__ != "booley.flows.simulation_record_results"
    assert not hasattr(record, "read_durable_results")

    this_file = Path(__file__).resolve()
    repo_root = _SOURCE_ROOT.parents[1]
    hits: list[str] = []
    # ``tests/qa`` validates captured Booley 0.5 evidence, which still holds the old schemas.
    captured = _TESTS_ROOT / "qa"
    for root in (_SOURCE_ROOT, _TESTS_ROOT):
        for path in sorted(root.rglob("*.py")):
            if path.resolve() == this_file or path.is_relative_to(captured):
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if _RETIRED_RECORD_STORE_PATTERN.search(line):
                    hits.append(
                        f"{path.relative_to(repo_root).as_posix()}:{lineno}: {line.strip()}"
                    )
    assert not hits, "References to the retired record store remain:\n" + "\n".join(hits)


_STALE_DEV_SUPPORT_PATTERN = re.compile(
    r"booley\.dev_support\b"
    r"|src/booley/dev_support/"
    r"|booley\.runtime\.images(?:\.dockerfile_syntax\b|[^\n]*\bimport\b[^\n]*\bdockerfile_syntax\b)"
    r"|src/booley/runtime/images/dockerfile_syntax\.py"
)

_RELOCATED_CI_SCRIPTS = (
    "agent_readiness.py",
    "changed_line_coverage.py",
    "demo_contract_codec.py",
    "dockerfile_syntax.py",
    "flow_specialist_reference.py",
    "markdown_line_length.py",
    "picorv32_demo_contract.py",
    "pytest_basetemp.py",
    "test_profiles.py",
    "toolchain_provenance.py",
)

_GITHUB_TEXT_SUFFIXES = frozenset({".py", ".sh", ".yml", ".yaml", ".json", ".toml", ".md"})


def test_dev_support_removed_and_ci_scripts_relocated() -> None:
    """``booley.dev_support`` is deleted and all CI scripts live directly under ``.github/scripts/``."""
    assert importlib.util.find_spec("booley.dev_support") is None
    assert not (_SOURCE_ROOT / "dev_support").exists()
    assert importlib.util.find_spec("booley.runtime.images.dockerfile_syntax") is None
    assert not (_SOURCE_ROOT / "runtime" / "images" / "dockerfile_syntax.py").exists()
    assert not hasattr(importlib.import_module("booley.runtime.paths"), "dev_support_dir")

    repo_root = _SOURCE_ROOT.parents[1]
    scripts_dir = repo_root / ".github" / "scripts"
    missing = [name for name in _RELOCATED_CI_SCRIPTS if not (scripts_dir / name).is_file()]
    assert not missing, f"Missing relocated CI scripts under .github/scripts/: {missing}"

    this_file = Path(__file__).resolve()
    candidates = [
        *(path for root in (_SOURCE_ROOT, _TESTS_ROOT) for path in sorted(root.rglob("*.py"))),
        *(
            path
            for path in sorted((repo_root / ".github").rglob("*"))
            if "__pycache__" not in path.parts
            and path.suffix in _GITHUB_TEXT_SUFFIXES
            and path.is_file()
        ),
    ]
    hits = [
        f"{path.relative_to(repo_root).as_posix()}:{lineno}: {line.strip()}"
        for path in candidates
        if path.resolve() != this_file
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _STALE_DEV_SUPPORT_PATTERN.search(line)
    ]
    assert not hits, (
        "Stale booley.dev_support or dockerfile_syntax references remain:\n" + "\n".join(hits)
    )


_RETIRED_AGENT_RUNTIME_MODULES = (
    "_claude_backend",
    "_claude_transcript_md",
    "_codex_backend",
    "_codex_live_usage",
    "_codex_transcript_md",
    "_cost",
    "_json_extract",
    "_retry",
    "agent",
    "agent_backend",
    "agent_config",
    "agent_errors",
    "agent_execution",
    "model_fallback",
    "prompt_artifacts",
    "text_only_agent",
)
_AGENTS_PREFIX = "booley.runtime.agents"
_AGENTS_PRIVATE_SYMBOLS = (
    "ClaudeSDKBackend",
    "CodexBackend",
    "write_claude_markdown",
    "parse_codex_events",
    "write_codex_markdown",
)
_AGENTS_TEST_INTERNAL_ALLOWLIST = frozenset(
    {
        "claude_cli_fake.py",
        "codex_cli_fake.py",
        "conftest.py",
        "harness/test_agent.py",
        "harness/test_agent_backend.py",
        "harness/test_auth_policy.py",
        "harness/test_claude_options_model.py",
        "harness/test_codex_live_usage.py",
        "harness/test_cost.py",
        "harness/test_developer_probe_isolation.py",
        "harness/test_doctor.py",
        "harness/test_doctor_deep_execution.py",
        "harness/test_gateway_auth_reporting.py",
        "harness/test_gateway_model_pin.py",
        "harness/test_mcp_config.py",
        "harness/test_prompt_artifacts.py",
        "harness/test_text_only_agent.py",
        "harness/test_transcript_rotation.py",
        "harness/test_web_isolation.py",
        "mcp_tools/test_coverage_analyst.py",
        "mcp_tools/test_reviewer_recheck.py",
        "mcp_tools/test_specialist.py",
        "runtime/test_agent_errors.py",
        "runtime/test_agent_execution.py",
        "runtime/test_codex_gateway_per_cli.py",
        "runtime/test_codex_gateway_spawn.py",
        "runtime/test_execution_ports.py",
        "runtime/test_private_codex_home_contract.py",
        "smoke/test_codex_text_only_smoke.py",
        "test_mcp_server.py",
    }
)


def test_agents_subpackage_owns_agent_modules_behind_narrow_facade(
    production_source: SourceTreeAnalysis,
) -> None:
    """Agent CLI modules live in booley.runtime.agents behind a narrow public facade."""
    spec = importlib.util.find_spec(_AGENTS_PREFIX)
    assert spec is not None and spec.submodule_search_locations is not None, (
        f"{_AGENTS_PREFIX} must be a subpackage"
    )
    package = importlib.import_module(_AGENTS_PREFIX)
    exported = getattr(package, "__all__", None)
    assert isinstance(exported, (list, tuple)) and exported, (
        f"{_AGENTS_PREFIX} must declare a non-empty __all__"
    )
    missing = [name for name in exported if not hasattr(package, name)]
    assert not missing, f"{_AGENTS_PREFIX} __all__ names missing: {missing}"
    leaked_private = [
        name for name in _AGENTS_PRIVATE_SYMBOLS if name in exported or hasattr(package, name)
    ]
    assert not leaked_private, (
        f"{_AGENTS_PREFIX} leaks private symbols on facade: {leaked_private}"
    )

    external_internal_imports = [
        f"{dep.source} -> {dep.target} ({dep.path.name}:{dep.line})"
        for dep in production_source.dependencies
        if not (dep.source == _AGENTS_PREFIX or dep.source.startswith(f"{_AGENTS_PREFIX}."))
        and dep.target.startswith(f"{_AGENTS_PREFIX}.")
    ]
    assert not external_internal_imports, (
        f"Production code imports internal {_AGENTS_PREFIX} submodules: {external_internal_imports}"
    )

    used_outside = {
        name
        for dep in production_source.dependencies
        if not (dep.source == _AGENTS_PREFIX or dep.source.startswith(f"{_AGENTS_PREFIX}."))
        and dep.target == _AGENTS_PREFIX
        for name in dep.names
    }
    assert set(exported) == used_outside, (
        f"{_AGENTS_PREFIX} __all__ must list exactly the names production code outside it imports: "
        f"unused={sorted(set(exported) - used_outside)}, "
        f"missing={sorted(used_outside - set(exported))}"
    )

    test_internal = _files_importing_internal_subpackage_submodules(_TESTS_ROOT, _AGENTS_PREFIX)
    unexpected_tests = sorted(test_internal - _AGENTS_TEST_INTERNAL_ALLOWLIST)
    assert not unexpected_tests, (
        f"Tests import internal {_AGENTS_PREFIX} submodules outside allowlist: {unexpected_tests}"
    )
    stale_allowlist = sorted(_AGENTS_TEST_INTERNAL_ALLOWLIST - test_internal)
    assert not stale_allowlist, (
        f"Remove stale entries from _AGENTS_TEST_INTERNAL_ALLOWLIST: {stale_allowlist}"
    )


@pytest.mark.parametrize("short_name", _RETIRED_AGENT_RUNTIME_MODULES)
def test_retired_agent_runtime_modules_have_no_shims_or_imports(short_name: str) -> None:
    """Retired flat Agent CLI Runtime modules have no shims or production/test imports."""
    retired = f"booley.runtime.{short_name}"
    assert importlib.util.find_spec(retired) is None, f"{retired} must be retired"
    prod_importers = _files_importing_retired_runtime_module(
        _SOURCE_ROOT, short_name, package_root="booley"
    )
    assert not prod_importers, f"Production code still imports {retired}: {prod_importers}"
    test_importers = _files_importing_retired_runtime_module(_TESTS_ROOT, short_name)
    assert not test_importers, f"Test code still imports {retired}: {test_importers}"


def test_agents_subpackage_has_no_module_cycles_or_private_leaks(
    production_source: SourceTreeAnalysis,
) -> None:
    """booley.runtime.agents has >1 module, zero module cycles, and zero private-name leaks."""
    known_modules = {mod.name for mod in production_source.modules}
    agent_modules = {
        name
        for name in known_modules
        if name == _AGENTS_PREFIX or name.startswith(f"{_AGENTS_PREFIX}.")
    }
    assert len(agent_modules) > 1, f"{_AGENTS_PREFIX} must be a multi-module subpackage"

    cycles = [
        list(scc)
        for scc in import_graph.module_sccs(production_source.dependencies)
        if len(scc) > 1 and set(scc) & agent_modules
    ]
    assert not cycles, f"Module cycles involving {_AGENTS_PREFIX}: {cycles}"

    private_leaks = [
        f"{user}:{line} -> {owner}.{name}"
        for user, line, name, owner in test_private_name_ratchet._source_sites()
        if user in agent_modules or owner in agent_modules
    ]
    assert not private_leaks, f"Private-name leaks involving {_AGENTS_PREFIX}: {private_leaks}"


_RETIRED_SESSION_RUNTIME_MODULES = (
    "_session_ops",
    "devcontainer",
    "image_keepers",
    "incontainer_setup",
    "inspection",
    "issuance_invalidation",
    "license_relay",
    "path_absence",
    "private_store",
    "project_resources",
    "runtime_attachment",
    "sandbox_up",
    "session_admission",
    "session_argv",
    "session_issuance",
    "session_refresh",
    "session_runtime",
    "t3_inspection",
    "t3_relay",
)
_SESSION_PREFIX = "booley.runtime.session"
_SESSION_TEST_SUBMODULE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "architecture/test_retired_vscode_terms.py",
        "diagnostic_helpers.py",
        "docker/agent_policy_probe.py",
        "docker/test_sandbox_dockerfile.py",
        "docker/test_vivado_mount_e2e.py",
        "docker/test_vivado_paid_license_e2e.py",
        "docker_cli_guard.py",
        "eda/test_cli.py",
        "fake_docker_executable.py",
        "harness/doctor_environment_support.py",
        "harness/session_support.py",
        "harness/setup/test_interactive.py",
        "harness/setup/test_project_origin.py",
        "harness/test_auth_policy.py",
        "harness/test_auth_token.py",
        "harness/test_auto_doctor.py",
        "harness/test_booley.py",
        "harness/test_bootstrap.py",
        "harness/test_bootstrap_egress.py",
        "harness/test_bounded_docker_host_calls.py",
        "harness/test_doctor.py",
        "harness/test_doctor_deep.py",
        "harness/test_doctor_deep_execution.py",
        "harness/test_doctor_pending_recovery.py",
        "harness/test_eda_grants.py",
        "harness/test_host_diagnostics.py",
        "harness/test_host_diagnostics_host.py",
        "harness/test_init_agent_selection.py",
        "harness/test_init_auth.py",
        "harness/test_init_bootstrap.py",
        "harness/test_init_host_skills.py",
        "harness/test_init_rerun.py",
        "harness/test_project_image_ownership.py",
        "harness/test_refresh_project_initialization.py",
        "harness/test_runtime_attachment.py",
        "harness/test_sandbox_stop_warning_host.py",
        "harness/test_session_down_deleted_project.py",
        "harness/test_session_refresh.py",
        "harness/test_session_refresh_docker.py",
        "harness/test_session_refresh_host.py",
        "harness/test_session_runtime.py",
        "harness/test_session_runtime_host.py",
        "runtime/test_agent_app_auto.py",
        "runtime/test_bounded_docker_calls.py",
        "runtime/test_codex_gateway_per_cli.py",
        "runtime/test_credential_policy_transport.py",
        "runtime/test_incontainer_gateway_provider.py",
        "runtime/test_incontainer_http_server_inspection.py",
        "runtime/test_inspection.py",
        "runtime/test_inspection_authority.py",
        "runtime/test_inspection_interactive_git.py",
        "runtime/test_inspection_runtime_failures.py",
        "runtime/test_inspection_spec_drift.py",
        "runtime/test_issuance_invalidation.py",
        "runtime/test_issuance_invalidation_host.py",
        "runtime/test_license_relay.py",
        "runtime/test_project_resources.py",
        "runtime/test_sandbox_remedy_workflows.py",
        "runtime/test_session_admission.py",
        "runtime/test_session_admission_host.py",
        "runtime/test_session_argv.py",
        "runtime/test_session_issuance.py",
        "runtime/test_session_issuance_host.py",
        "runtime/test_session_stores.py",
        "session_issuance_support.py",
        "t3code_fake.py",
        "test_incontainer_register.py",
        "test_interactive_smoke.py",
        "test_project_inventory_cli.py",
    }
)


def _imports_internal_session_submodule(tree: ast.AST, public_names: frozenset[str]) -> bool:
    """Return whether *tree* imports an internal ``booley.runtime.session`` submodule or non-facade name."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Import)
            and any(alias.name.startswith(f"{_SESSION_PREFIX}.") for alias in node.names)
        ) or (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and (
                node.module.startswith(f"{_SESSION_PREFIX}.")
                or (
                    node.module == _SESSION_PREFIX
                    and any(alias.name not in public_names for alias in node.names)
                )
            )
        ):
            return True
    return False


def _files_importing_internal_session_submodules(
    root: Path, public_names: frozenset[str]
) -> set[str]:
    """Return test files relative to *root* that import an internal session submodule."""
    importers: set[str] = set()
    for path, text in _py_texts_under(root):
        if _SESSION_PREFIX not in text:
            continue
        tree = ast.parse(text, filename=str(path))
        if _imports_internal_session_submodule(tree, public_names):
            importers.add(path.relative_to(root).as_posix())
    return importers


def test_session_subpackage_owns_session_modules_behind_narrow_facade(
    production_source: SourceTreeAnalysis,
) -> None:
    """Sandbox session lifecycle modules live in booley.runtime.session behind a narrow facade."""
    spec = importlib.util.find_spec(_SESSION_PREFIX)
    assert spec is not None and spec.submodule_search_locations is not None, (
        f"{_SESSION_PREFIX} must be a subpackage"
    )
    package = importlib.import_module(_SESSION_PREFIX)
    exported = getattr(package, "__all__", None)
    assert isinstance(exported, (list, tuple)) and exported, (
        f"{_SESSION_PREFIX} must declare a non-empty __all__"
    )
    missing = [name for name in exported if not hasattr(package, name)]
    assert not missing, f"{_SESSION_PREFIX} __all__ names missing: {missing}"

    public_names = frozenset(exported)
    external_internal_imports = [
        f"{dep.source} -> {dep.target} ({dep.path.name}:{dep.line})"
        for dep in production_source.dependencies
        if not (dep.source == _SESSION_PREFIX or dep.source.startswith(f"{_SESSION_PREFIX}."))
        and (
            dep.target.startswith(f"{_SESSION_PREFIX}.")
            or (
                dep.target == _SESSION_PREFIX
                and any(name not in public_names for name in dep.names)
            )
        )
    ]
    assert not external_internal_imports, (
        f"Production code imports internal {_SESSION_PREFIX} submodules or non-facade names: "
        f"{external_internal_imports}"
    )

    test_internal = _files_importing_internal_session_submodules(_TESTS_ROOT, public_names)
    unexpected_tests = sorted(test_internal - _SESSION_TEST_SUBMODULE_ALLOWLIST)
    assert not unexpected_tests, (
        f"Tests import internal {_SESSION_PREFIX} submodules outside allowlist: {unexpected_tests}"
    )
    stale_allowlist = sorted(_SESSION_TEST_SUBMODULE_ALLOWLIST - test_internal)
    assert not stale_allowlist, (
        f"Remove stale entries from _SESSION_TEST_SUBMODULE_ALLOWLIST: {stale_allowlist}"
    )


@pytest.mark.parametrize("short_name", _RETIRED_SESSION_RUNTIME_MODULES)
def test_retired_session_runtime_modules_have_no_shims_or_imports(short_name: str) -> None:
    """Retired flat Sandbox session Runtime modules have no shims or production/test imports."""
    retired = f"booley.runtime.{short_name}"
    assert importlib.util.find_spec(retired) is None, f"{retired} must be retired"
    prod_importers = _files_importing_retired_runtime_module(
        _SOURCE_ROOT, short_name, package_root="booley"
    )
    assert not prod_importers, f"Production code still imports {retired}: {prod_importers}"
    test_importers = _files_importing_retired_runtime_module(_TESTS_ROOT, short_name)
    assert not test_importers, f"Test code still imports {retired}: {test_importers}"


def test_session_subpackage_has_no_module_cycles_cross_unit_cycles_or_private_leaks(
    production_source: SourceTreeAnalysis,
) -> None:
    """booley.runtime.session has >1 module, zero module/unit cycles, and zero private leaks."""
    known_modules = {mod.name for mod in production_source.modules}
    session_modules = {
        name
        for name in known_modules
        if name == _SESSION_PREFIX or name.startswith(f"{_SESSION_PREFIX}.")
    }
    assert len(session_modules) > 1, f"{_SESSION_PREFIX} must be a multi-module subpackage"

    module_cycles = [
        list(scc)
        for scc in import_graph.module_sccs(production_source.dependencies)
        if len(scc) > 1 and set(scc) & session_modules
    ]
    assert not module_cycles, f"Module cycles involving {_SESSION_PREFIX}: {module_cycles}"

    unit_by_module = {
        mod.name: import_graph._interface_unit(mod) for mod in production_source.modules
    }
    unit_adjacency: dict[str, set[str]] = {
        unit: set() for unit in unit_by_module.values() if unit is not None
    }
    for dep in production_source.dependencies:
        src_unit = unit_by_module[dep.source]
        tgt_unit = unit_by_module[dep.target]
        if src_unit is not None and tgt_unit is not None and src_unit != tgt_unit:
            unit_adjacency[src_unit].add(tgt_unit)
    unit_cycles = [
        list(scc)
        for scc in import_graph._strongly_connected_components(unit_adjacency)
        if len(scc) > 1 and (set(scc) & {_SESSION_PREFIX, _IMAGES_PREFIX})
    ]
    assert not unit_cycles, (
        f"Cross-unit cycles involving {_SESSION_PREFIX} or {_IMAGES_PREFIX}: {unit_cycles}"
    )

    private_leaks = [
        f"{user}:{line} -> {owner}.{name}"
        for user, line, name, owner in test_private_name_ratchet._source_sites()
        if user in session_modules or owner in session_modules
    ]
    assert not private_leaks, f"Private-name leaks involving {_SESSION_PREFIX}: {private_leaks}"


_RETIRED_GIT_SCOPE_SYMBOLS = (
    "BlockingError",
    "git_run",
    "_is_index_lock_failure",
    "_git_dir_for_worktree",
    "git_common_dir",
    "_GitProcessCheckError",
    "_remove_stale_index_lock",
    "_git_process_owns_worktree",
    "_iter_git_process_cmdlines",
    "_iter_git_process_cmdlines_procfs",
    "_iter_git_process_cmdlines_windows",
    "_normalize_process_path",
    "_normalize_process_text",
    "_get_submodule_paths",
    "expand_scope_globs",
    "scope_matches_dirty_file",
    "commit_scope",
    "_guard_main_worktree",
    "_stage_scope_files",
    "_isolate_scope_staging",
    "_run_commit",
)

_RETIRED_GIT_SCOPE_SYMBOL_SET = frozenset(_RETIRED_GIT_SCOPE_SYMBOLS)

_RETIRED_GIT_SCOPE_REF_PATTERN = re.compile(
    r"\bbooley\.core\.scope_matching\b"
    r"|src/booley/core/scope_matching\.py\b"
    r"|\bbooley\.runtime\.git\.(?:"
    + "|".join(re.escape(name) for name in _RETIRED_GIT_SCOPE_SYMBOLS)
    + r")\b"
)


def _retired_git_scope_refs(path: Path, text: str, repo_root: Path) -> list[str]:
    if "scope_matching" not in text and "runtime.git" not in text:
        return []
    rel = path.relative_to(repo_root).as_posix()
    tree = ast.parse(text, filename=str(path))
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "booley.core.scope_matching" or alias.name.startswith(
                    "booley.core.scope_matching."
                ):
                    hits.append(f"{rel}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "booley.core.scope_matching" or mod.startswith(
                "booley.core.scope_matching."
            ):
                hits.append(f"{rel}:{node.lineno}: from {mod} import ...")
            elif mod == "booley.core" and any(a.name == "scope_matching" for a in node.names):
                hits.append(f"{rel}:{node.lineno}: from booley.core import scope_matching")
            elif mod == "booley.runtime.git":
                bad = [a.name for a in node.names if a.name in _RETIRED_GIT_SCOPE_SYMBOL_SET]
                if bad:
                    hits.append(f"{rel}:{node.lineno}: from booley.runtime.git import {bad}")
    for lineno, line in enumerate(text.splitlines(), 1):
        if _RETIRED_GIT_SCOPE_REF_PATTERN.search(line):
            hits.append(f"{rel}:{lineno}: {line.strip()}")
    return hits


def test_retired_git_scope_helpers_and_scope_matching_are_deleted() -> None:
    """Retired Git scoped-commit helpers, stale-lock scanners, and scope_matching are deleted."""
    assert importlib.util.find_spec("booley.core.scope_matching") is None
    assert not (_SOURCE_ROOT / "core" / "scope_matching.py").exists()

    git_module = importlib.import_module("booley.runtime.git")
    present = [name for name in _RETIRED_GIT_SCOPE_SYMBOLS if hasattr(git_module, name)]
    assert not present, f"Retired booley.runtime.git symbols still exist: {present}"

    this_file = Path(__file__).resolve()
    repo_root = _SOURCE_ROOT.parents[1]
    hits = [
        hit
        for root in (_SOURCE_ROOT, repo_root / ".github" / "scripts", _TESTS_ROOT)
        for path, text in _py_texts_under(root)
        if path.resolve() != this_file
        for hit in _retired_git_scope_refs(path, text, repo_root)
    ]
    assert not hits, (
        "References to retired Git scope helpers or scope_matching remain:\n" + "\n".join(hits)
    )
