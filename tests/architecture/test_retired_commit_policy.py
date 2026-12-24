"""Guard the retired commit policy and Project Git-hook bundle code out (issue 6963)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.source_checkout_support import source_checkout_files

_ROOT = Path(__file__).resolve().parents[2]
_RETIRED = frozenset(
    {
        "commit_policy",
        "project_git_hook_bundle",
        "project_git_hook_reconcile",
        "stealth_retirement",
        "pre_push_hook",
        "commit_msg_hook",
        "validate_commit_msg",
        "commit_msg_utils",
    }
)


@pytest.mark.parametrize(
    "module",
    [
        "booley.commit_policy",
        "booley.harness.setup.project_git_hook_bundle",
        "booley.harness.setup.project_git_hook_reconcile",
        "booley.harness.setup.stealth_retirement",
    ],
)
def test_retired_hook_modules_are_gone(module: str) -> None:
    # Not find_spec: an ignored __pycache__/ left by a pull still resolves as a package.
    path = _ROOT / "src" / Path(*module.split("."))

    assert [*path.parent.glob(f"{path.name}.py"), *path.glob("**/*.py")] == []


def _imported_names(path: Path) -> list[str]:
    raw = path.read_bytes()
    if not any(token.encode("ascii") in raw for token in _RETIRED):
        return []
    names: list[str] = []
    for node in ast.walk(ast.parse(raw, filename=str(path))):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
            names.extend(alias.name for alias in node.names)
    return names


def test_no_module_or_test_imports_a_retired_hook_module() -> None:
    offenders = [
        f"{path.relative_to(_ROOT).as_posix()}: {name}"
        for path in source_checkout_files(_ROOT, "src", "tests")
        if path.suffix == ".py"
        for name in _imported_names(path)
        if _RETIRED.intersection(name.split("."))
    ]

    assert offenders == []
