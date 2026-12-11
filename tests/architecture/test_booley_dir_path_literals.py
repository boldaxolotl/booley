"""Audited packages reach Booley Directory paths through named rows (ADR 0111).

A name heuristic: a join is flagged when its left operand is called like a
Booley Directory and its right operand is a string literal. The harness (#7266)
and runtime (#7304) packages are audited; #7268 widens the audit to every package.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "src" / "booley"
AUDITED = ("harness", "runtime")
# Names that hold a Booley Directory in the audited modules.
BOOLEY_DIR_NAMES = frozenset(
    {
        "booley_dir",
        "checkout_dir",
        "common_dir",
        "common_booley_dir",
        "main_booley_dir",
        "booley_res",
        "cb_res",
        "checkout_runtime_dir",
        "common_runtime_dir",
        "project_data",
        "selected",
        "state_dir",
    }
)
BOOLEY_DIR_LITERAL = ".booley"


def _is_literal(node: ast.expr) -> bool:
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


def _is_booley_dir(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id in BOOLEY_DIR_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in BOOLEY_DIR_NAMES
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        right = node.right
        if isinstance(right, ast.Name):
            return right.id == "BOOLEY_DIR_NAME"
        return isinstance(right, ast.Constant) and right.value == BOOLEY_DIR_LITERAL
    return False


def _spells_child(node: ast.expr) -> bool:
    """Return whether *node* is a literal naming the Booley Directory and a child."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith(f"{BOOLEY_DIR_LITERAL}/")
    )


def _literal_joins(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            onto_dir = _is_booley_dir(node.left) and _is_literal(node.right)
            if onto_dir or _spells_child(node.right):
                lines.append(node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "joinpath"
            and _is_booley_dir(node.func.value)
            and any(_is_literal(arg) for arg in node.args)
        ):
            lines.append(node.lineno)
    return sorted(lines)


@pytest.mark.parametrize("package", AUDITED)
def test_package_joins_no_path_literal_onto_a_booley_directory(package: str) -> None:
    modules = sorted((SOURCE / package).rglob("*.py"))
    assert modules, f"no module found under {SOURCE / package}"
    found: list[str] = []
    for module in modules:
        rel = module.relative_to(SOURCE).as_posix()
        tree = ast.parse(module.read_text(encoding="utf-8"))
        found += [f"{rel}:{line}" for line in _literal_joins(tree)]
    assert found == [], "Resolve a named BooleyDirPath row instead:\n" + "\n".join(found)
