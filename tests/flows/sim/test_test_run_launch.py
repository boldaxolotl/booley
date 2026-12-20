"""The simulator command and environment Booley builds for a Test Run (ADR 0072).

These tests use no simulator: they prove what reaches the adapter for each
seed mechanism. The real-simulator proofs (same seed repeats, another seed
differs) live in ``tests/docker``.
"""

from __future__ import annotations

import re
import shlex
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from booley.flows.sim.execution import SimulationExecution, SimulationOptions
from booley.flows.sim.execution.contract import DefaultSelection, NamedTests, SelectedTestRuns
from booley.flows.sim.execution.engine import launch_environment, target_test_plan
from booley.targets.domain import TargetHandle
from tests.flows.sim.launched_work import launched_work

_VARIANTS = """
[sim.variants.stress]
default = "short"
short = ["+iters=1000"]
soak = ["+iters=100000"]
fault = { args = ["+err_rate=5"], env = { FAULT_MODE = "1" } }
"""


def _project(root: Path, tests_toml: str) -> Path:
    project = root / ".booley"
    (project / "config").mkdir(parents=True, exist_ok=True)
    (project / "config" / "booley.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (project / "config" / "tests.toml").write_text(tests_toml, encoding="utf-8")
    return root


def _handle(root: Path, selector: str = "sim") -> TargetHandle:
    return cast(
        TargetHandle,
        SimpleNamespace(
            project_root=root.resolve(),
            selector=selector,
            identity=f"acme:lib:demo:1#{selector}",
            vlnv="acme:lib:demo:1",
            eda_tool="verilator",
            snapshot_id="",
        ),
    )


def _inspection(eda_tool: str, *, cocotb: bool = False, parameters=None) -> SimpleNamespace:
    inspection = SimpleNamespace(
        toplevel="tb_demo",
        eda_tool=eda_tool,
        parameters=parameters or {},
        flow_options={"cocotb_module": "test_demo"} if cocotb else {},
        tool_options={},
        inputs=(),
    )
    inspection.inspect = lambda _handle: inspection
    return inspection


def _preview(root: Path, inspection: SimpleNamespace, selection):
    execution = SimulationExecution(invoke=MagicMock(), options=SimulationOptions())
    with (
        patch("booley.flows.sim.execution.engine.TargetCatalog.build", return_value=inspection),
        patch(
            "booley.flows.sim.execution.engine.target_setup.setup_command_for_handle",
            return_value=["setup"],
        ),
    ):
        return execution.preview(_handle(root), selection)


def _work(root: Path, inspection: SimpleNamespace, names: tuple[str, ...], runs=None):
    """The work document of the first previewed command for the selection."""
    selection = (
        SelectedTestRuns(runs)
        if runs is not None
        else NamedTests(names)
        if names
        else DefaultSelection()
    )
    return launched_work(_preview(root, inspection, selection).commands[0])


def _plusargs(command: tuple[str, ...]) -> list[str]:
    """The plusargs of the adapter invocation's work document, in order."""
    return list(launched_work(command).plusargs)


def _chain_steps(command: tuple[str, ...]) -> list[list[str]]:
    """The ``&&``-joined steps of a previewed ``sh -c`` chain, as shell words."""
    words = shlex.split(command[-1])
    return [list(step) for is_join, step in groupby(words, "&&".__eq__) if not is_join]


class TestVerilatorNativeSeed:
    def test_default_run_gets_the_default_seed_after_select(self, tmp_path: Path):
        root = _project(tmp_path, '[sim]\ntests = ["reset", "stress"]\nselect = "+test={name}"\n')
        preview = _preview(root, _inspection("verilator"), NamedTests(("reset", "stress")))
        assert [_plusargs(command) for command in preview.commands] == [
            ["test=reset", "verilator+seed+1"],
            ["test=stress", "verilator+seed+1"],
        ]
        assert [[run.name for run in group] for group in preview.run_groups] == [
            ["reset@1"],
            ["stress@1"],
        ]

    def test_argument_order_is_target_select_variant_seed(self, tmp_path: Path):
        root = _project(
            tmp_path,
            '[sim]\ntests = ["reset", "stress"]\nselect = "+test={name}"\ndefault_seed = 7\n'
            + _VARIANTS,
        )
        parameters = {"depth": {"paramtype": "plusarg", "default": 4}}
        preview = _preview(
            root, _inspection("verilator", parameters=parameters), NamedTests(("stress",))
        )
        assert _plusargs(preview.commands[0]) == [
            "depth=4",
            "test=stress",
            "iters=1000",
            "verilator+seed+7",
        ]

    @pytest.mark.parametrize(
        "parameters", [None, {"seed": {"paramtype": "plusarg", "default": 99}}]
    )
    def test_seed_template_is_passed_in_addition_to_the_native_option(
        self, tmp_path: Path, parameters
    ):
        """A target plusarg of the same name is replaced by the template."""
        root = _project(tmp_path, '[sim]\ntests = ["reset"]\nseed = "+seed={seed}"\n')
        preview = _preview(
            root, _inspection("verilator", parameters=parameters), NamedTests(("reset",))
        )
        assert _plusargs(preview.commands[0]) == ["test_id=0", "verilator+seed+1", "seed=1"]

    def test_unnamed_invocation_is_seeded_too(self, tmp_path: Path):
        preview = _preview(tmp_path, _inspection("verilator"), DefaultSelection())
        assert _plusargs(preview.commands[0]) == ["verilator+seed+1"]
        assert [[run.name for run in group] for group in preview.run_groups] == [["<default>@1"]]

    def test_named_test_runs_carry_their_variant_and_seed(self, tmp_path: Path):
        root = _project(
            tmp_path, '[sim]\ntests = ["reset", "stress"]\nselect = "+test={name}"\n' + _VARIANTS
        )
        inspection = _inspection("verilator")
        plan = target_test_plan(_handle(root), "verilator", {})
        runs = (plan.run("stress", "soak", 42), plan.run("stress", "fault", 2**31 - 1))
        preview = _preview(root, inspection, SelectedTestRuns(runs))
        assert preview.groups == (("stress",), ("stress",))
        assert [_plusargs(command) for command in preview.commands] == [
            ["test=stress", "iters=100000", "verilator+seed+42"],
            ["test=stress", "err_rate=5", "verilator+seed+2147483647"],
        ]


class TestIcarus:
    @pytest.mark.parametrize(
        ("adapter", "template", "plusargs"),
        [
            pytest.param("icarus", "", ["test_id=0"], id="without-a-template-the-run-is-unseeded"),
            pytest.param(
                "iverilog", "+seed={seed}", ["test_id=0", "seed=1"], id="iverilog-spelling"
            ),
            pytest.param(
                "icarus", "--seed={seed}", ["test_id=0", "--seed=1"], id="getopt-template-verbatim"
            ),
        ],
    )
    def test_seed_template_reaches_the_plusargs_verbatim_or_not_at_all(
        self, tmp_path: Path, adapter: str, template: str, plusargs: list[str]
    ):
        seed = f'seed = "{template}"\n' if template else ""
        root = _project(tmp_path, f'[sim]\ntests = ["reset"]\n{seed}')
        preview = _preview(root, _inspection(adapter), NamedTests(("reset",)))
        assert _plusargs(preview.commands[0]) == plusargs
        if not template:
            assert [[run.name for run in group] for group in preview.run_groups] == [["reset"]]


class TestVariantEnvironment:
    def test_variant_environment_reaches_the_launch_only(self, tmp_path: Path):
        root = _project(
            tmp_path, '[sim]\ntests = ["stress"]\nenv = { FLAVOR = "a" }\n' + _VARIANTS
        )
        inspection = _inspection("verilator")
        plan = target_test_plan(_handle(root), "verilator", {})
        work = _work(root, inspection, ("stress",), (plan.run("stress", "fault"),))
        assert work.environment == (("FAULT_MODE", "1"),)
        assert launch_environment({"FLAVOR": "a"}, work.environment) == {
            "FLAVOR": "a",
            "FAULT_MODE": "1",
        }
        assert work.cocotb_seed is None

    def test_default_variant_has_no_extra_environment(self, tmp_path: Path):
        root = _project(tmp_path, '[sim]\ntests = ["stress"]\n' + _VARIANTS)
        assert _work(root, _inspection("verilator"), ("stress",)).environment == ()


_COCOTB_TESTS = """
[sim]
tests = ["test_a", "test_b", "test_c"]

[sim.variants.test_c]
default = "plain"
plain = []
slow = { env = { SPEED = "slow" } }
"""


class TestCocotb:
    def test_batch_is_seeded_through_the_adapter_not_a_plusarg(self, tmp_path: Path):
        root = _project(tmp_path, _COCOTB_TESTS)
        preview = _preview(
            root, _inspection("icarus", cocotb=True), NamedTests(("test_a", "test_b", "test_c"))
        )
        assert preview.groups == (("test_a", "test_b", "test_c"),)
        work = launched_work(preview.commands[0])
        assert work.cocotb_module == "test_demo"
        assert work.cocotb_seed == 1
        assert not any("seed" in plusarg for plusarg in work.plusargs)

    def test_default_variants_that_differ_in_environment_split_the_batch(self, tmp_path: Path):
        root = _project(tmp_path, _COCOTB_TESTS.replace('default = "plain"', 'default = "slow"'))
        preview = _preview(
            root, _inspection("icarus", cocotb=True), NamedTests(("test_a", "test_b", "test_c"))
        )
        assert preview.groups == (("test_a", "test_b"), ("test_c",))

    def test_named_runs_batch_by_environment_and_seed(self, tmp_path: Path):
        root = _project(tmp_path, _COCOTB_TESTS)
        inspection = _inspection("icarus", cocotb=True)
        plan = target_test_plan(_handle(root), "cocotb", {})
        runs = (
            plan.run("test_a"),
            plan.run("test_c", "slow"),
            plan.run("test_b", seed=5),
            plan.run("test_c"),
        )
        preview = _preview(root, inspection, SelectedTestRuns(runs))
        assert preview.groups == (("test_a", "test_c"), ("test_c",), ("test_b",))
        assert [launched_work(command).cocotb_seed for command in preview.commands] == [1, 1, 5]

    def test_work_carries_the_seed_and_the_variant_environment(self, tmp_path: Path):
        root = _project(tmp_path, _COCOTB_TESTS)
        inspection = _inspection("icarus", cocotb=True)
        plan = target_test_plan(_handle(root), "cocotb", {})
        work = _work(root, inspection, ("test_c",), (plan.run("test_c", "slow", 9),))
        assert work.cocotb_seed == 9
        assert work.environment == (("SPEED", "slow"),)

    def test_verilator_variant_plusargs_follow_target_plusargs(self, tmp_path: Path):
        root = _project(
            tmp_path,
            '[sim]\ntests = ["test_a", "test_b"]\n'
            '[sim.variants.test_a]\ndefault = "rand"\nrand = ["+verilator+rand+reset+2"]\n'
            '[sim.variants.test_b]\ndefault = "rand"\nrand = ["+verilator+rand+reset+2"]\n',
        )
        parameters = {"depth": {"paramtype": "plusarg", "default": 4}}
        inspection = _inspection("verilator", cocotb=True, parameters=parameters)
        plan = target_test_plan(_handle(root), "cocotb", parameters, eda_tool="verilator")
        for runs in (
            (plan.run("test_a", "rand"),),
            (plan.run("test_a", "rand"), plan.run("test_b", "rand")),
        ):
            work = launched_work(_preview(root, inspection, SelectedTestRuns(runs)).commands[0])
            assert work.plusargs == ("depth=4", "verilator+rand+reset+2")
            assert work.cocotb_seed == 1

    def test_default_selection_groups_arg_bearing_default_variants(self, tmp_path: Path):
        root = _project(
            tmp_path,
            '[sim]\ntests = ["test_a", "test_b", "test_c"]\n'
            '[sim.variants.test_b]\ndefault = "rand"\nrand = ["+verilator+rand+reset+2"]\n'
            '[sim.variants.test_c]\ndefault = "rand"\nrand = ["+verilator+rand+reset+2"]\n',
        )
        preview = _preview(root, _inspection("verilator", cocotb=True), DefaultSelection())
        assert preview.groups == (("test_a",), ("test_b", "test_c"))
        assert [launched_work(c).plusargs for c in preview.commands] == [
            (),
            ("verilator+rand+reset+2",),
        ]


class TestDeclarationsTheTargetCannotApply:
    def test_cocotb_variant_arguments_stop_the_launch(self, tmp_path: Path):
        root = _project(tmp_path, '[sim]\ntests = ["stress"]\n' + _VARIANTS)
        with pytest.raises(ValueError, match="carry environment only"):
            _work(root, _inspection("icarus", cocotb=True), ("stress",))

    def test_runs_of_one_process_must_agree(self, tmp_path: Path):
        root = _project(tmp_path, _COCOTB_TESTS)
        plan = target_test_plan(_handle(root), "cocotb", {})
        with pytest.raises(ValueError, match="cannot share one simulator process"):
            plan.launch((plan.run("test_a"), plan.run("test_b", seed=5)))


class TestPreviewMatchesLaunch:
    def test_preview_exports_the_test_variant_environment_for_the_launch_only(
        self, tmp_path: Path
    ):
        """Regression: the previewed command ran the Test Variant without its env."""
        root = _project(
            tmp_path, '[sim]\ntests = ["stress"]\nenv = { FLAVOR = "a" }\n' + _VARIANTS
        )
        inspection = _inspection("verilator")
        plan = target_test_plan(_handle(root), "verilator", {})
        fault = plan.run("stress", "fault")

        preview = _preview(root, inspection, SelectedTestRuns((fault,)))
        steps = _chain_steps(preview.commands[0])

        assert steps[-2] == ["export", "FAULT_MODE=1"]
        assert steps[-1][:3] == ["python3", "-m", "booley.flows.sim.backends.verilator"]
        # The build steps before it see the Target's environment only.
        build_steps = steps[: steps.index(["export", "FAULT_MODE=1"])]
        assert ["export", "FLAVOR=a"] in build_steps
        assert not any("FAULT_MODE" in word for step in build_steps for word in step)

    def test_preview_of_a_run_without_variant_environment_is_unchanged(self, tmp_path: Path):
        root = _project(tmp_path, '[sim]\ntests = ["stress"]\n' + _VARIANTS)
        preview = _preview(root, _inspection("verilator"), NamedTests(("stress",)))
        steps = _chain_steps(preview.commands[0])
        assert steps[-2][0] != "export"


class TestEvidenceGroups:
    def test_each_hdl_test_run_has_its_own_evidence_directory(self, tmp_path: Path):
        root = _project(tmp_path, '[sim]\ntests = ["stress"]\n' + _VARIANTS)
        plan = target_test_plan(_handle(root), "verilator", {})
        inspection = _inspection("verilator")
        groups = [
            _work(root, inspection, ("stress",), None if run is None else (run,)).artifact_group
            for run in (None, plan.run("stress", "soak"), plan.run("stress", seed=7))
        ]
        assert groups == ["stress+short@1", "stress+soak@1", "stress+short@7"]

    def test_unseeded_default_run_keeps_its_bare_test_directory(self, tmp_path: Path):
        root = _project(tmp_path, '[sim]\ntests = ["reset"]\n')
        assert _work(root, _inspection("icarus"), ("reset",)).artifact_group == "reset"

    def test_unnamed_invocation_has_no_group_of_its_own(self, tmp_path: Path):
        assert _work(tmp_path, _inspection("verilator"), ()).artifact_group == ""

    def test_cocotb_batches_never_share_an_evidence_directory(self, tmp_path: Path):
        root = _project(tmp_path, _COCOTB_TESTS)
        inspection = _inspection("icarus", cocotb=True)
        plan = target_test_plan(_handle(root), "cocotb", {})
        slow = plan.run("test_c", "slow")
        groups = [
            _work(root, inspection, names, runs).artifact_group
            for names, runs in (
                (("test_a", "test_b"), None),
                (("test_b",), (plan.run("test_b", seed=5),)),
                (("test_c",), (slow,)),
                (("test_c",), (plan.run("test_c", "slow", 5),)),
            )
        ]
        assert groups[0] == "batch"
        assert len(set(groups)) == 4
        assert all(re.fullmatch(r"batch-[0-9a-f]{12}", group) for group in groups[1:])

    def test_two_variants_of_one_test_with_one_environment_get_two_directories(
        self, tmp_path: Path
    ):
        """They need two batches (a batch selects by Test name), so two directories."""
        root = _project(
            tmp_path,
            '[sim]\ntests = ["test_a"]\n'
            '[sim.variants.test_a]\ndefault = "one"\none = []\ntwo = []\n'
            'three = { env = { MODE = "x" } }\nfour = { env = { MODE = "x" } }\n',
        )
        inspection = _inspection("icarus", cocotb=True)
        plan = target_test_plan(_handle(root), "cocotb", {})
        runs = [plan.run("test_a", variant) for variant in ("one", "two", "three", "four")]
        assert {(run.env, run.seed) for run in runs[:2]} == {((), 1)}

        def groups() -> list[str]:
            return [_work(root, inspection, ("test_a",), (run,)).artifact_group for run in runs]

        assert groups()[0] == "batch"
        assert len(set(groups())) == 4
        # Deterministic: the same batch is always the same directory.
        assert groups() == groups()

    def test_arg_bearing_default_cocotb_batches_do_not_collide(self, tmp_path: Path):
        root = _project(
            tmp_path,
            '[sim]\ntests = ["test_a", "test_b", "test_c"]\n'
            '[sim.variants.test_b]\ndefault = "r1"\nr1 = ["+verilator+rand+reset+1"]\n'
            '[sim.variants.test_c]\ndefault = "r2"\nr2 = ["+verilator+rand+reset+2"]\n',
        )
        preview = _preview(root, _inspection("verilator", cocotb=True), DefaultSelection())
        groups = [launched_work(command).artifact_group for command in preview.commands]
        assert groups[0] == "batch"
        assert len(set(groups)) == 3
        assert all(re.fullmatch(r"batch-[0-9a-f]{12}", group) for group in groups[1:])
