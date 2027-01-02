"""Selection and cost-cap contracts for the flake-stress CI job."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / ".github/scripts"))

from ci_flake_stress import (
    MAX_COUNT,
    StressLegs,
    StressPlan,
    changed_test_modules,
    module_costs,
    os_specific_modules,
    plan_stress,
    plan_stress_legs,
    stress_enabled,
)
from tests.os_specific import OS_SPECIFIC_TESTS


def test_selects_surviving_test_modules_and_marks_added_ones(tmp_path: Path) -> None:
    entries = [
        ("A", ("tests/ci/test_new.py",)),
        ("M", ("tests/runtime/test_pid.py",)),
        ("D", ("tests/runtime/test_gone.py",)),
        ("R087", ("tests/old/test_moved.py", "tests/new/test_moved.py")),
        ("C100", ("tests/a/test_src.py", "tests/a/test_copy.py")),
        ("M", ("tests/conftest.py",)),
        ("A", ("tests/fixtures/cocotb_counter/test_counter.py",)),
        ("M", ("src/booley/test_like_name.py",)),
        ("A", ("tests/bwave/test_native.py",)),
        ("A", ("tests/bwave/test_native_list.py",)),
        ("A", ("tests/bwave/test_broken.py",)),
    ]
    for _status, paths in entries:
        if _status != "D":
            target = tmp_path / paths[-1]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("def test_ok():\n    pass\n", encoding="utf-8")
    (tmp_path / "tests/bwave/test_native.py").write_text(
        "import pytest\npytestmark = pytest.mark.native_bwave\n", encoding="utf-8"
    )
    (tmp_path / "tests/bwave/test_native_list.py").write_text(
        "import pytest\npytestmark = [pytest.mark.slow, pytest.mark.native_bwave]\n",
        encoding="utf-8",
    )
    (tmp_path / "tests/bwave/test_broken.py").write_text("def broken(:\n", encoding="utf-8")
    # A newline in a path could forge an Actions log command; no file is needed.
    entries.append(("A", ("tests/ci/test_x\n::error::forged_test.py",)))

    assert changed_test_modules(entries, tmp_path) == {
        "tests/ci/test_new.py": True,
        "tests/runtime/test_pid.py": False,
        "tests/new/test_moved.py": False,
        "tests/a/test_copy.py": True,
        "tests/bwave/test_broken.py": True,
    }


@pytest.mark.parametrize(
    ("event_name", "head_ref", "expected"),
    [
        ("pull_request", "codex/feature", True),
        ("pull_request", "mergify/merge-queue/5f9ee8efb7", False),
        ("push", "", False),
        ("workflow_dispatch", "", False),
    ],
)
def test_only_ordinary_pull_requests_are_stressed(
    event_name: str, head_ref: str, expected: bool
) -> None:
    assert stress_enabled(event_name, head_ref) is expected


@pytest.mark.parametrize(
    ("modules", "costs", "expected"),
    [
        pytest.param(
            {"tests/test_a.py": True, "tests/test_b.py": False},
            {},
            StressPlan(("tests/test_a.py", "tests/test_b.py"), MAX_COUNT, ()),
            id="cheap-modules-get-the-full-count",
        ),
        pytest.param(
            {"tests/test_slow.py": False},
            {"tests/test_slow.py": 568.0},
            StressPlan(("tests/test_slow.py",), 4, ()),
            id="count-shrinks-to-fit-a-slow-module",
        ),
        pytest.param(
            {"tests/test_huge.py": True},
            {"tests/test_huge.py": 2400.0},
            StressPlan((), 0, ("tests/test_huge.py",)),
            id="unaffordable-change-stresses-nothing",
        ),
    ],
)
def test_plan_stress(
    modules: dict[str, bool], costs: dict[str, float], expected: StressPlan
) -> None:
    assert plan_stress(modules, costs) == expected


def test_broad_change_falls_back_to_added_modules() -> None:
    modified = {f"tests/test_old_{index}.py": False for index in range(4)}
    costs = dict.fromkeys(modified, 400.0)

    plan = plan_stress({**modified, "tests/test_new.py": True}, costs)

    assert plan.modules == ("tests/test_new.py",)
    assert plan.count == MAX_COUNT
    assert plan.unstressed == tuple(sorted(modified))


@pytest.mark.parametrize(
    ("modules", "costs", "windows_eligible", "expected"),
    [
        pytest.param(
            {f"tests/session/test_s{i}.py": False for i in range(6)},
            {f"tests/session/test_s{i}.py": 55.0 + (4.0 if i == 0 else 0.0) for i in range(6)},
            tuple(f"tests/session/test_s{i}.py" for i in range(6)),
            StressLegs(
                linux=StressPlan(tuple(f"tests/session/test_s{i}.py" for i in range(6)), 7, ()),
                windows=StressPlan(tuple(f"tests/session/test_s{i}.py" for i in range(6)), 4, ()),
            ),
            id="mid-sized-six-os-specific-session-modules",
        ),
        pytest.param(
            {"tests/test_linux_slow.py": False, "tests/test_os_fast.py": False},
            {"tests/test_linux_slow.py": 450.0, "tests/test_os_fast.py": 40.0},
            ("tests/test_os_fast.py",),
            StressLegs(
                linux=StressPlan(("tests/test_linux_slow.py", "tests/test_os_fast.py"), 4, ()),
                windows=StressPlan(("tests/test_os_fast.py",), MAX_COUNT, ()),
            ),
            id="linux-budget-unaffected-and-windows-uses-only-eligible",
        ),
        pytest.param(
            {
                "tests/test_os_a.py": False,
                "tests/test_os_b.py": False,
                "tests/test_os_new.py": True,
                "tests/test_linux_new.py": True,
            },
            {
                "tests/test_os_a.py": 260.0,
                "tests/test_os_b.py": 260.0,
                "tests/test_os_new.py": 50.0,
                "tests/test_linux_new.py": 10.0,
            },
            ("tests/test_os_a.py", "tests/test_os_b.py", "tests/test_os_new.py"),
            StressLegs(
                linux=StressPlan(
                    (
                        "tests/test_linux_new.py",
                        "tests/test_os_a.py",
                        "tests/test_os_b.py",
                        "tests/test_os_new.py",
                    ),
                    4,
                    (),
                ),
                windows=StressPlan(
                    ("tests/test_os_new.py",),
                    MAX_COUNT,
                    ("tests/test_os_a.py", "tests/test_os_b.py"),
                ),
            ),
            id="windows-degrades-to-added-os-specific-only",
        ),
        pytest.param(
            {"tests/test_os_mod.py": False, "tests/test_os_new.py": True},
            {"tests/test_os_mod.py": 250.0, "tests/test_os_new.py": 500.0},
            ("tests/test_os_mod.py", "tests/test_os_new.py"),
            StressLegs(
                linux=StressPlan(("tests/test_os_mod.py", "tests/test_os_new.py"), 3, ()),
                windows=StressPlan((), 0, ("tests/test_os_mod.py", "tests/test_os_new.py")),
            ),
            id="windows-skips-while-linux-keeps-all",
        ),
        pytest.param(
            {**{f"tests/test_u{i}.py": False for i in range(3)}, "tests/test_os_small.py": False},
            {**{f"tests/test_u{i}.py": 300.0 for i in range(3)}, "tests/test_os_small.py": 50.0},
            ("tests/test_os_small.py",),
            StressLegs(
                linux=StressPlan(
                    (),
                    0,
                    (
                        "tests/test_os_small.py",
                        "tests/test_u0.py",
                        "tests/test_u1.py",
                        "tests/test_u2.py",
                    ),
                ),
                windows=StressPlan(("tests/test_os_small.py",), MAX_COUNT, ()),
            ),
            id="windows-survives-when-linux-drops-all",
        ),
    ],
)
def test_plan_stress_legs(
    modules: dict[str, bool],
    costs: dict[str, float],
    windows_eligible: tuple[str, ...],
    expected: StressLegs,
) -> None:
    assert plan_stress_legs(modules, costs, windows_eligible) == expected


def test_cost_charges_recorded_time_or_the_module_average(tmp_path: Path) -> None:
    module = tmp_path / "tests/test_mixed.py"
    module.parent.mkdir()
    module.write_text(
        "def test_slow(n): pass\ndef test_fast(): pass\ndef helper(): pass\n"
        "class TestGroup:\n    def test_member(self): pass\n",
        encoding="utf-8",
    )
    durations = tmp_path / "durations"
    durations.mkdir()
    (durations / "windows.json").write_bytes(
        b'{"tests/test_mixed.py::test_slow[1]": 30.0, "tests/test_mixed.py::test_slow[2]": 20.0,'
        b'"tests/test_other.py::test_fast": 99.0}'
    )
    (durations / "linux.json").write_bytes(
        b'{"tests/test_mixed.py::test_slow[1]": 10.0,'
        b'"tests/test_mixed.py::TestGroup::test_member": 7.0}'
    )

    costs = module_costs(["tests/test_mixed.py"], tmp_path, durations)

    assert costs == {"tests/test_mixed.py": 76.0}
    assert module_costs(["tests/test_mixed.py"], tmp_path, None) == {"tests/test_mixed.py": 3.0}
    assert module_costs(["tests/test_mixed.py"], tmp_path, tmp_path / "absent") == {
        "tests/test_mixed.py": 3.0
    }


_TWO_CASES = {"tests/test_m.py::test_a[1]": 10.0, "tests/test_m.py::test_a[2]": 20.0}
_THREE_CASES = '@pytest.mark.parametrize("x", [1, 2, 3])\ndef test_new(x): pass\n'


@pytest.mark.parametrize(
    ("source", "durations", "cost"),
    [
        pytest.param("def test_new(): pass\n", _TWO_CASES, 15.0, id="plain"),
        pytest.param(_THREE_CASES, _TWO_CASES, 45.0, id="parametrized"),
        pytest.param(
            '@pytest.mark.parametrize("y", (1, 2))\nclass TestNew:\n'
            + "".join(f"    {line}\n" for line in _THREE_CASES.splitlines()),
            _TWO_CASES,
            90.0,
            id="stacked-on-a-class",
        ),
        pytest.param(
            '@pytest.mark.parametrize("x", CASES)\ndef test_new(x): pass\n',
            _TWO_CASES,
            30.0,
            id="uncountable",
        ),
        pytest.param(_THREE_CASES, {}, 3.0, id="no-recorded-durations"),
        pytest.param(
            "def test_new(): pass\n",
            {"tests/test_m.py::test_a": 0.01},
            1.0,
            id="cheap-module-floor",
        ),
    ],
)
def test_unrecorded_function_is_charged_by_case_count_and_module_average(
    tmp_path: Path, source: str, durations: dict[str, float], cost: float
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_m.py").write_bytes(source.encode())
    (tmp_path / "linux.json").write_bytes(json.dumps(durations).encode())

    assert module_costs(["tests/test_m.py"], tmp_path, tmp_path) == {"tests/test_m.py": cost}


@pytest.mark.parametrize("content", [b"not json", b"[]", b'{"t::a": -1}'])
def test_malformed_durations_are_rejected(tmp_path: Path, content: bytes) -> None:
    (tmp_path / "linux.json").write_bytes(content)

    with pytest.raises(ValueError, match=r"linux\.json"):
        module_costs(["tests/test_a.py"], tmp_path, tmp_path)


def test_the_registry_is_read_without_importing_it(tmp_path: Path) -> None:
    """The checked-in registry stays readable as a literal; a missing one is an error."""
    root = Path(__file__).parents[2]
    assert os_specific_modules(OS_SPECIFIC_TESTS, root) == OS_SPECIFIC_TESTS

    registry = tmp_path / "tests/os_specific.py"
    registry.parent.mkdir()
    registry.write_bytes(b"OTHER_TESTS: tuple[str, ...] = ()\n")
    with pytest.raises(ValueError, match="assigns no OS_SPECIFIC_TESTS"):
        os_specific_modules(["tests/test_a.py"], tmp_path)
