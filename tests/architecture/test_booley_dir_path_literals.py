"""No module joins a path literal onto a Booley Directory (ADR 0111).

A name heuristic: a join is flagged when its left operand is called like a
Booley Directory and its right operand is a string literal. Every module under
src/booley is audited except the path helpers, which define the named rows.
"""

from __future__ import annotations

import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "src" / "booley"
PATH_HELPERS = frozenset({"core/booley_dir.py", "core/booley_dir_parts.py"})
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


def _names_booley_dir(node: ast.expr) -> bool:
    """Return whether *node* is the Booley Directory's own name."""
    if isinstance(node, ast.Name):
        return node.id == "BOOLEY_DIR_NAME"
    return isinstance(node, ast.Constant) and node.value == BOOLEY_DIR_LITERAL


def _is_booley_dir(node: ast.expr) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "joinpath":
            return bool(node.args) and _names_booley_dir(node.args[-1])
        return node.func.attr in {"resolve", "absolute"} and _is_booley_dir(node.func.value)
    if isinstance(node, ast.Name):
        return node.id in BOOLEY_DIR_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in BOOLEY_DIR_NAMES
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _names_booley_dir(node.right)
    return False


def _spells_child(node: ast.expr) -> bool:
    """Return whether *node* is a literal naming the Booley Directory and a child."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith(f"{BOOLEY_DIR_LITERAL}/")
    )


def _joinpath_onto_dir(node: ast.Call, receiver: ast.expr) -> bool:
    """Return whether a literal argument follows a Booley Directory in a joinpath."""
    onto_dir = _is_booley_dir(receiver)
    for arg in node.args:
        if (onto_dir and _is_literal(arg)) or _spells_child(arg):
            return True
        onto_dir = onto_dir or _names_booley_dir(arg)
    return False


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
            and _joinpath_onto_dir(node, node.func.value)
        ):
            lines.append(node.lineno)
    return sorted(lines)


def test_no_module_joins_a_path_literal_onto_a_booley_directory() -> None:
    assert all((SOURCE / helper).is_file() for helper in PATH_HELPERS), "stale PATH_HELPERS entry"
    found: list[str] = []
    for module in sorted(SOURCE.rglob("*.py")):
        rel = module.relative_to(SOURCE).as_posix()
        if rel in PATH_HELPERS:
            continue
        tree = ast.parse(module.read_text(encoding="utf-8"))
        found += [f"{rel}:{line}" for line in _literal_joins(tree)]
    hint = "Resolve a named row of core/booley_dir_parts.py with BooleyPaths.path or BooleyDirPath.under"
    assert found == [], f"{hint} instead:\n" + "\n".join(found)


def test_an_injected_inline_join_is_reported() -> None:
    snippet = 'runtime_dir / "flow-reports"\nmain_booley_dir.resolve() / "tmp"\n'
    snippet += 'checkout_dir.joinpath("x")\nroot / BOOLEY_DIR_NAME / "y"\n'
    snippet += 'root.joinpath(BOOLEY_DIR_NAME, "z")\nroot.joinpath(".booley").joinpath("w")\n'
    snippet += 'root.joinpath(".booley")\n'
    assert _literal_joins(ast.parse(snippet)) == [2, 3, 4, 5, 6]
