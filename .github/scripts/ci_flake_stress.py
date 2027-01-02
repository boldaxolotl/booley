#!/usr/bin/env python3
"""Choose the test modules the `flake-stress` CI job repeats for a pull request.

A pull request's added or modified test modules run many times on Linux and
Windows (pytest-repeat ``--count`` spread over xdist workers), so a test that
fails only sometimes is caught before it reaches the merge queue. Deleted
modules are ignored and a renamed module is stressed under its new path.
Modules marked ``native_bwave`` as a whole are skipped: they need the Rust
binary and run only in bwave-integration, and the job deselects that marker.

Only ordinary pull requests run the job: pushes, scheduled and manual runs, and
Mergify queue drafts skip it. A failed repetition fails ``ci-required``.

The Windows leg repeats only the changed modules registered as OS-specific.

Cost cap: Linux and Windows each plan their own repeat count against their own
serial budget (``LINUX_BUDGET_SECONDS`` and ``WINDOWS_BUDGET_SECONDS``). Each
test function costs the larger of its Windows and Linux times in the durations
the last ``main`` run recorded. One neither records costs its module's recorded
average, per literal ``parametrize`` case or, when the cases cannot be counted,
per function; a module with no records uses ``DEFAULT_SECONDS`` as both
averages; never less than ``DEFAULT_SECONDS``. Costs are floored per module at
``MODULE_FLOOR_SECONDS``. Each leg's count is at most ``MAX_COUNT``. When even
``MIN_COUNT`` repeats of a leg's eligible changed modules would exceed its
budget (a broad refactor), that leg stresses only its eligible added modules;
if they still do not fit, that leg stresses nothing. ``unstressed`` names the
modules the cap dropped so the classifier can report them.
"""

from __future__ import annotations

import ast
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import cast

MAX_COUNT = 10
MIN_COUNT = 3
# Serial test-seconds on a runner; four xdist workers make Linux roughly
# ten minutes of wall time, inside the job's 25-minute timeout.
LINUX_BUDGET_SECONDS = 2400.0
# Windows runs with BOOLEY_TEST_TIME_SCALE=2 and slower process startup, so 60%
# of Linux's budget fits inside the 25-minute timeout while keeping the heaviest
# OS-specific module (tests/harness/test_doctor.py, ~471.5 s) at MIN_COUNT.
WINDOWS_BUDGET_SECONDS = 1440.0
MODULE_FLOOR_SECONDS = 5.0
# Mergify validates queued pull requests on draft PRs from these branches. The
# PR already passed flake-stress, so the queue skips it.
QUEUE_BRANCH_PREFIX = "mergify/merge-queue/"
# Both OS legs share the per-function maximum of these pytest-split durations
# files, which the ``changes`` job downloads from a ``main`` run. A function
# neither records is estimated from its module (see the module docstring).
DURATIONS_FILES = ("windows.json", "linux.json")
DEFAULT_SECONDS = 1.0
# A literal tuple there, read without importing the module.
_REGISTRY = "tests/os_specific.py"
_REGISTRY_NAME = "OS_SPECIFIC_TESTS"
# tests/fixtures/ holds sample projects whose tests run only inside them.
_EXCLUDED_PREFIXES = ("tests/fixtures/",)
_ADDED_STATUSES = frozenset("AC")
_CHANGED_STATUSES = frozenset("ACMRT")


@dataclass(frozen=True)
class StressPlan:
    """The modules to repeat, the repeat count, and modules the cost cap dropped."""

    modules: tuple[str, ...]
    count: int
    unstressed: tuple[str, ...]


@dataclass(frozen=True)
class StressLegs:
    """Independent flake-stress plans for the Linux and Windows matrix legs."""

    linux: StressPlan
    windows: StressPlan


def stress_enabled(event_name: str, head_ref: str) -> bool:
    """Return whether this run is an ordinary pull request (not a queue draft)."""
    return event_name == "pull_request" and not head_ref.startswith(QUEUE_BRANCH_PREFIX)


def _is_test_module(path: str) -> bool:
    """Match pytest's default ``python_files`` patterns under tests/."""
    name = PurePosixPath(path).name
    return (
        path.isprintable()  # a newline in a path could forge an Actions log command
        and path.startswith("tests/")
        and not path.startswith(_EXCLUDED_PREFIXES)
        and name.endswith(".py")
        and (name.startswith("test_") or name.endswith("_test.py"))
    )


def _parse(source: Path) -> ast.Module | None:
    try:
        return ast.parse(source.read_bytes(), filename=str(source))
    except SyntaxError:
        return None  # stress it anyway so pytest reports the broken module


def _marked_native(source: Path) -> bool:
    """Return whether a module-level ``pytestmark`` applies ``native_bwave``."""
    tree = _parse(source)
    return tree is not None and any(
        isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets
        )
        and any(
            isinstance(mark, ast.Attribute) and mark.attr == "native_bwave"
            for mark in ast.walk(node.value)
        )
        for node in tree.body
    )


def changed_test_modules(
    entries: Iterable[tuple[str, tuple[str, ...]]], repo: Path
) -> dict[str, bool]:
    """Map each changed, runnable test module in ``repo`` to whether the diff added it.

    ``entries`` are ``git diff --name-status`` records: a status letter and its
    paths, the last of which is the post-change path.
    """
    modules: dict[str, bool] = {}
    for status, paths in entries:
        kind, path = status[:1], paths[-1]
        if kind in _CHANGED_STATUSES and _is_test_module(path) and not _marked_native(repo / path):
            modules[path] = kind in _ADDED_STATUSES
    return modules


def _is_test(node: ast.stmt) -> bool:
    return isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
        "test"
    )


def _case_count(decorators: Iterable[ast.expr]) -> int | None:
    """Cases that stacked ``parametrize`` decorators make, or None if not all are literal."""
    total = 1
    for decorator in decorators:
        if not (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "parametrize"
        ):
            continue
        values = decorator.args[1] if len(decorator.args) > 1 else None
        if not isinstance(values, ast.List | ast.Tuple) or any(
            isinstance(value, ast.Starred) for value in values.elts
        ):
            return None
        total *= len(values.elts)
    return total


def _test_functions(tree: ast.Module | None) -> list[tuple[str, int | None]]:
    """Node-ID suffix and case count of each test function pytest collects by default."""
    functions: list[tuple[str, int | None]] = []
    for node in tree.body if tree else ():
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _is_test(node):
            functions.append((node.name, _case_count(node.decorator_list)))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            functions.extend(
                (
                    f"{node.name}::{item.name}",
                    _case_count(node.decorator_list + item.decorator_list),
                )
                for item in node.body
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and _is_test(item)
            )
    return functions


def _load_durations(path: Path) -> dict[str, float]:
    """Read one pytest-split durations file; an absent file records nothing."""
    if not path.exists():
        return {}
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot read durations {path}: {error}") from error
    tests = cast("dict[str, object]", payload) if isinstance(payload, dict) else None
    if tests is None or not all(
        name
        and isinstance(seconds, int | float)
        and not isinstance(seconds, bool)
        and 0 <= seconds <= sys.float_info.max  # also rejects NaN and infinity
        for name, seconds in tests.items()
    ):
        raise ValueError(f"durations {path} must map test IDs to finite seconds >= 0")
    return cast("dict[str, float]", tests)


def _recorded_per_function(durations: Mapping[str, float]) -> dict[str, tuple[float, int]]:
    """Each test function's seconds and case count, summed over its parametrized cases."""
    recorded: dict[str, tuple[float, int]] = {}
    for node_id, seconds in durations.items():
        function = node_id.split("[", 1)[0]
        total, cases = recorded.get(function, (0.0, 0))
        recorded[function] = (total + seconds, cases + 1)
    return recorded


def _module_cost(
    module: str,
    functions: Iterable[tuple[str, int | None]],
    recorded: Mapping[str, tuple[float, int]],
) -> float:
    """Sum recorded times, estimating the unrecorded functions (see the module docstring)."""
    known = [value for name, value in recorded.items() if name.split("::", 1)[0] == module]
    seconds = sum(total for total, _ in known)
    per_case = seconds / sum(cases for _, cases in known) if known else DEFAULT_SECONDS
    per_function = seconds / len(known) if known else DEFAULT_SECONDS
    cost = 0.0
    for name, count in functions:
        if (entry := recorded.get(f"{module}::{name}")) is not None:
            cost += entry[0]
        else:
            estimate = per_function if count is None else count * per_case
            cost += max(DEFAULT_SECONDS, estimate)
    return cost


def module_costs(
    modules: Iterable[str], repo: Path, durations_dir: Path | None
) -> dict[str, float]:
    """Estimate each module's serial seconds for one repetition."""
    recorded: dict[str, tuple[float, int]] = {}
    for name in DURATIONS_FILES if durations_dir is not None else ():
        per_function = _recorded_per_function(_load_durations(durations_dir / name))
        for function, entry in per_function.items():
            # The slower OS wins, so the cases come with its seconds.
            recorded[function] = max(entry, recorded.get(function, entry))
    return {
        module: _module_cost(module, _test_functions(_parse(repo / module)), recorded)
        for module in modules
    }


def os_specific_modules(modules: Sequence[str], repo: Path) -> tuple[str, ...]:
    """Keep the modules that ``repo``'s OS-specific registry lists.

    The registry is parsed, not imported: importing it imports pytest, which the
    ``changes`` job does not install.
    """
    if not modules:
        return ()
    source = repo / _REGISTRY
    for node in ast.parse(source.read_bytes(), filename=str(source)).body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == _REGISTRY_NAME
            and node.value is not None
        ):
            registered: tuple[str, ...] = ast.literal_eval(node.value)
            return tuple(module for module in modules if module in registered)
    raise ValueError(f"{_REGISTRY} assigns no {_REGISTRY_NAME}")


def _fitting_count(
    modules: Iterable[str], costs: Mapping[str, float], budget: float = LINUX_BUDGET_SECONDS
) -> int:
    total = sum(max(MODULE_FLOOR_SECONDS, costs.get(module, 0.0)) for module in modules)
    return min(MAX_COUNT, int(budget // total)) if total else 0


def plan_stress(
    modules: Mapping[str, bool], costs: Mapping[str, float], budget: float = LINUX_BUDGET_SECONDS
) -> StressPlan:
    """Apply the cost cap to the changed modules (see the module docstring)."""
    everything = tuple(sorted(modules))
    added = tuple(module for module in everything if modules[module])
    for selected in (everything, added):
        count = _fitting_count(selected, costs, budget=budget)
        if selected and count >= MIN_COUNT:
            dropped = tuple(module for module in everything if module not in selected)
            return StressPlan(selected, count, dropped)
    return StressPlan((), 0, everything)


def plan_stress_legs(
    modules: Mapping[str, bool], costs: Mapping[str, float], windows_eligible: Iterable[str]
) -> StressLegs:
    """Plan Linux and Windows flake-stress legs under their own serial budgets."""
    eligible = frozenset(windows_eligible)
    windows_modules = {path: is_added for path, is_added in modules.items() if path in eligible}
    return StressLegs(
        linux=plan_stress(modules, costs, budget=LINUX_BUDGET_SECONDS),
        windows=plan_stress(windows_modules, costs, budget=WINDOWS_BUDGET_SECONDS),
    )
