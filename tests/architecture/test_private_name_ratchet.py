"""Ratchet on one source module using another source module's private name.

A site is a from-import of such a name, or a read of it as an attribute of an
imported source module. The count may only shrink.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

_SOURCE_ROOT = Path(__file__).parents[2] / "src"
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)

PRIVATE_NAME_CEILING = 33

# A local name keeps every import target it gets, as in a try/except ImportError fallback.
_Bindings = dict[str, set[str]]


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def _module_name(relative_path: str) -> str:
    return relative_path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def _body(scope: ast.AST) -> list[ast.AST]:
    if isinstance(scope, ast.Lambda):
        return [scope.body]
    assert isinstance(scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    return list(scope.body)


def _scope_nodes(scope: ast.AST) -> tuple[list[ast.AST], list[ast.AST]]:
    """One scope's own nodes, and the scopes it directly nests.

    A nested scope's header (decorators, defaults, annotations, bases) runs in this scope.
    """
    own: list[ast.AST] = []
    nested: list[ast.AST] = []
    pending = _body(scope)
    while pending:
        node = pending.pop()
        if isinstance(node, _SCOPES):
            nested.append(node)
            body = _body(node)
            pending.extend(child for child in ast.iter_child_nodes(node) if child not in body)
        else:
            own.append(node)
            pending.extend(ast.iter_child_nodes(node))
    return own, nested


def _targets(value: ast.expr, bindings: _Bindings) -> set[str]:
    if isinstance(value, ast.Name):
        return bindings.get(value.id, set())
    if isinstance(value, ast.Attribute):
        return {f"{target}.{value.attr}" for target in _targets(value.value, bindings)}
    return set()


class _Module:
    def __init__(self, relative_path: str, modules: set[str]) -> None:
        self.name = _module_name(relative_path)
        is_package = relative_path.endswith("/__init__.py")
        self.package = self.name if is_package else self.name.rpartition(".")[0]
        self.modules = modules
        self.sites: list[tuple[int, str, str]] = []  # (line, name, owner module)

    def _other_source_module(self, name: str) -> bool:
        return name in self.modules and name != self.name

    def _imports(self, node: ast.AST) -> Iterator[tuple[str, str]]:
        """The (local name, target) pairs of an import; records from-import sites."""
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition(".")[0]
                yield (alias.asname, alias.name) if alias.asname else (top, top)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = self.package.split(".")
                parent = parts[: len(parts) - node.level + 1]
                base = ".".join([*parent, base] if base else parent)
            for alias in node.names:
                target = f"{base}.{alias.name}"
                yield alias.asname or alias.name, target
                # `from pkg import _module` imports a module: not a use of a name.
                is_name = _is_private(alias.name) and target not in self.modules
                if is_name and self._other_source_module(base):
                    self.sites.append((node.lineno, alias.name, base))

    def visit(self, scope: ast.AST, inherited: _Bindings) -> None:
        own, nested = _scope_nodes(scope)
        imported: _Bindings = {}
        for node in own:
            for local, target in self._imports(node):
                imported.setdefault(local, set()).add(target)
        bindings = inherited | imported
        for node in own:
            if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
                continue
            if not _is_private(node.attr):
                continue
            for target in sorted(_targets(node.value, bindings)):
                if (
                    self._other_source_module(target)
                    and f"{target}.{node.attr}" not in self.modules
                ):
                    self.sites.append((node.lineno, node.attr, target))
                    break
        # A class body's imports are not visible to the functions inside it.
        passed_on = inherited if isinstance(scope, ast.ClassDef) else bindings
        for child in nested:
            self.visit(child, passed_on)


def _private_name_uses(
    source: str, relative_path: str, modules: set[str]
) -> list[tuple[int, str]]:
    module = _Module(relative_path, modules)
    module.visit(ast.parse(source), {})
    return sorted((line, name) for line, name, _owner in module.sites)


def _ceiling_failure(sites: list[str], ceiling: int) -> str | None:
    if len(sites) > ceiling:
        return (
            f"{len(sites)} uses of another module's private name, ceiling {ceiling}. "
            "Make the name public or move the use into its module:\n" + "\n".join(sites)
        )
    if len(sites) < ceiling:
        return f"lower PRIVATE_NAME_CEILING to {len(sites)}"
    return None


def _source_sites() -> list[tuple[str, int, str, str]]:
    """Every site in the source tree: (user module, line, name, owner module)."""
    paths = {
        path.relative_to(_SOURCE_ROOT).as_posix(): path
        for path in sorted((_SOURCE_ROOT / "booley").rglob("*.py"))
    }
    modules = {_module_name(relative) for relative in paths}
    sites: list[tuple[str, int, str, str]] = []
    for relative, path in paths.items():
        module = _Module(relative, modules)
        module.visit(ast.parse(path.read_text(encoding="utf-8")), {})
        sites.extend((module.name, line, name, owner) for line, name, owner in module.sites)
    return sites


def test_private_names_across_modules_stay_at_the_ceiling() -> None:
    sites = [f"{user}:{line} {name}" for user, line, name, _owner in _source_sites()]

    failure = _ceiling_failure(sites, PRIVATE_NAME_CEILING)
    assert failure is None, failure


@pytest.mark.parametrize(
    ("owner", "user"),
    [
        ("booley.flows.endpoint_reporting", None),
        ("booley.flows.endpoint_session", None),
        ("booley.flows.fpga.backends.vivado.metrics", None),
        ("booley.flows.sim.coverage_record", None),
        ("booley.flows.sim.record.model", None),
        ("booley.flows.sim.record.pre_sim_evidence", None),
        ("booley.flows.sim.record_scaffold", None),
        ("booley.flows.sim.standalone", None),
        ("booley.flows.sim.test_selection", None),
        ("booley.flows.synth.backends.openroad.timing", None),
        ("booley.flows.synth.backends.yosys.core", None),
        ("booley.flows.sim.record_presentation", None),
        ("booley.flows.sim.record.coverage_execution", "booley.flows.sim.record_presentation"),
        ("booley.mcp.catalog", None),
        ("booley.mcp.endpoint_process", None),
        ("booley.mcp.job_lifecycle", None),
        ("booley.mcp.job_results", None),
        ("booley.mcp.report_encoding", None),
        ("booley.runtime.agents._claude_transcript_md", None),
        ("booley.runtime.agents._codex_backend", None),
        ("booley.runtime.agents._codex_transcript_md", None),
        ("booley.runtime.agents._retry", None),
        ("booley.runtime.shared_infra", None),
        ("booley.runtime.images.image_lifecycle", None),
        ("booley.runtime.host_docker", None),
        ("booley.runtime.job_records", None),
        ("booley.runtime.cpu_budget", None),
        ("booley.runtime.session.session_admission", None),
    ],
    ids=[
        "flows-endpoint-reporting",
        "flows-endpoint-session",
        "flows-fpga-vivado-metrics",
        "flows-sim-coverage-record",
        "flows-sim-record-model",
        "flows-sim-record-pre-sim-evidence",
        "flows-sim-record-scaffold",
        "flows-sim-standalone",
        "flows-sim-test-selection",
        "flows-synth-openroad-timing",
        "flows-synth-yosys-core",
        "record-presentation",
        "coverage-executor-by-presentation",
        "mcp-catalog",
        "mcp-endpoint-process",
        "mcp-job-lifecycle",
        "mcp-job-results",
        "mcp-report-encoding",
        "runtime-claude-transcript-md",
        "runtime-codex-backend",
        "runtime-codex-transcript-md",
        "runtime-retry",
        "runtime-shared-infra",
        "runtime-image-lifecycle",
        "runtime-host-docker",
        "runtime-job-records",
        "runtime-cpu-budget",
        "runtime-session-admission",
    ],
)
def test_private_names_stay_in_their_module(owner: str, user: str | None) -> None:
    """Another source module (or *user* alone) uses none of *owner*'s private names."""
    sites = [
        f"{site_user}:{line} {name}"
        for site_user, line, name, site_owner in _source_sites()
        if site_owner == owner and user in (None, site_user)
    ]

    assert sites == []


def test_runtime_package_has_no_cross_module_private_name_uses() -> None:
    """No source module uses a private name owned by any module in ``booley.runtime``."""
    sites = [
        f"{site_user}:{line} {name} ({site_owner})"
        for site_user, line, name, site_owner in _source_sites()
        if site_owner == "booley.runtime" or site_owner.startswith("booley.runtime.")
    ]

    assert sites == []


def test_record_presentation_has_at_most_four_operations() -> None:
    path = _SOURCE_ROOT / "booley/flows/sim/record_presentation.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    operations = [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")
    ]

    assert sorted(operations) == [
        "coverage_failure_outcome",
        "coverage_target_outcome",
        "simulation_record_detail",
        "simulation_record_report",
    ]


_USER = "booley/pkg/user.py"


@pytest.mark.parametrize(
    ("source", "path", "uses"),
    [
        ("from booley.pkg.owner import _x, public\n", _USER, [(1, "_x")]),
        ("from .owner import _x\n", _USER, [(1, "_x")]),
        ("from .owner import _x\n", "booley/pkg/__init__.py", [(1, "_x")]),
        ("from booley.pkg import owner as o\no._x()\n", _USER, [(2, "_x")]),
        ("import booley.pkg.owner as o\no._x\n", _USER, [(2, "_x")]),
        (
            "from booley.pkg.owner import __version__\nimport booley.pkg.owner as o\no.__all__\n",
            _USER,
            [],
        ),
        ("from booley.pkg.user import _x\nimport booley.pkg.user as me\nme._x\n", _USER, []),
        (
            "from booley.pkg import _helpers\nfrom booley.pkg._helpers import run\n"
            "_helpers.run()\nimport booley.pkg._helpers\nbooley.pkg._helpers.run()\n",
            _USER,
            [],
        ),
        ("import booley.pkg._helpers\nbooley.pkg._helpers._y()\n", _USER, [(2, "_y")]),
        (
            "def f():\n    import booley.pkg.owner as o\n    return o._x\n"
            "def g():\n    import os as o\n    return o._x\n",
            _USER,
            [(3, "_x")],
        ),
        ("from os import _exit\n", _USER, []),
        (
            "try:\n    import os as o\nexcept ImportError:\n    import booley.pkg.owner as o\no._x\n",
            _USER,
            [(5, "_x")],
        ),
        (
            "class C:\n    import booley.pkg.owner as o\n    def f(self):\n        o._x\n",
            _USER,
            [],
        ),
        (
            "class C:\n    import booley.pkg.owner as o\n"
            "    @o._d\n    def f(self, x=o._x):\n        pass\n",
            _USER,
            [(3, "_d"), (4, "_x")],
        ),
    ],
    ids=[
        "from-import",
        "relative-from-import",
        "package-relative",
        "aliased-module",
        "dotted-import-alias",
        "dunder",
        "defining-module",
        "private-module",
        "private-module-private-name",
        "scoped-alias",
        "outside-source",
        "fallback-import",
        "class-body-import",
        "class-body-header",
    ],
)
def test_detector_counts_private_name_uses(
    source: str, path: str, uses: list[tuple[int, str]]
) -> None:
    modules = {"booley.pkg", "booley.pkg.owner", "booley.pkg.user", "booley.pkg._helpers"}

    assert _private_name_uses(source, path, modules) == uses


@pytest.mark.parametrize(
    ("ceiling", "failure"),
    [
        (
            1,
            "2 uses of another module's private name, ceiling 1. "
            "Make the name public or move the use into its module:\na.py:3 _x\nb.py:7 _y",
        ),
        (3, "lower PRIVATE_NAME_CEILING to 2"),
        (2, None),
    ],
    ids=["above", "below", "equal"],
)
def test_ceiling_failure_lists_sites_or_the_value_to_record(
    ceiling: int, failure: str | None
) -> None:
    assert _ceiling_failure(["a.py:3 _x", "b.py:7 _y"], ceiling) == failure
