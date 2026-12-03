"""Parent-side Simulation adapter composition contract."""

import ast
import base64
import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest

from booley.flows.sim.adapter_contract import (
    PreparedSimulationWork,
    SimulationWorkError,
    decode_simulation_work,
    encode_simulation_work,
)
from booley.flows.sim.execution.composition import prepare_adapter_invocation
from booley.flows.test_runs import build_test_run


def _work(adapter: str = "verilator", **fields: Any) -> PreparedSimulationWork:
    return PreparedSimulationWork(
        adapter=adapter,  # type: ignore[arg-type]
        build_dir="build/sim",
        run_cwd="assets",
        timeout_s=12,
        **fields,
    )


def test_every_adapter_launch_is_one_work_document() -> None:
    for adapter, module in (
        ("verilator", "booley.flows.sim.backends.verilator"),
        ("icarus", "booley.flows.sim.backends.icarus"),
        ("cocotb", "booley.flows.sim.backends.cocotb"),
    ):
        work = _work(adapter, plusargs=("--firmware=image.elf",), trace=True)
        document = encode_simulation_work(work)

        assert prepare_adapter_invocation(work) == ["python3", "-m", module, document]
        assert re.fullmatch(r"[\w-]+", document)  # nothing a shell or Git Bash would rewrite
        assert prepare_adapter_invocation(work, python="/venv/python")[0] == "/venv/python"


def test_work_document_round_trips_every_field() -> None:
    plain = build_test_run("test_a")
    varied = build_test_run("test_b", variant="slow", seed=7, args=("+slow",), env={"K": "V"})
    given: dict[str, Any] = {
        "work_dir": "attempt/evidence",
        "eda_tool": "icarus",
        "max_rundir_bytes": 2048,
        "plusargs": ("test_id=2", "--firmware=a b.elf"),
        "environment": (("K", "V"), ("K", "again"), ("EMPTY", "")),
        "cocotb_seed": 7,
        "test_runs": (plain, varied),
        "artifact_group": "g",
        "trace": True,
        "trace_mode": "native_fst",
        "trace_scope": "tb",
        "trace_args": ("--trace={file}",),
        "trace_files": ("dump.vcd",),
        "booley_dir": "project/.booley",
        "trace_convert_timeout_s": 90,
        "runtime_inputs": ("firmware.hex",),
        "pass_sentinels": ("PASS",),
        "fail_sentinels": ("FAIL",),
        "top": "tb",
        "cocotb_module": "tests.counter",
        "tests": ("test_a", "test_b"),
        "sim_time_grace_s": float("inf"),  # project config may say inf
        "adapter_result_path": "result.json",
        "attempt_token": "token",
        "target_identity": "target",
    }
    every_field = {f.name for f in dataclasses.fields(PreparedSimulationWork)}
    # A field added to the work description must be given a value here, or it is not proven.
    assert set(given) | {"adapter", "build_dir", "run_cwd", "timeout_s"} == every_field

    work = _work("cocotb", **given)

    assert decode_simulation_work(encode_simulation_work(work)) == work
    assert decode_simulation_work(encode_simulation_work(_work())) == _work()


def _armor(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def _document(**overrides: Any) -> str:
    document = json.loads(base64.urlsafe_b64decode(encode_simulation_work(_work()) + "=="))
    for name, value in overrides.items():
        if value is None:
            document.pop(name)
        else:
            document[name] = value
    return _armor(json.dumps(document))


def test_work_document_rejects_wrong_schema_and_field_set() -> None:
    rejected = {
        "schema 2 is not supported": _document(schema=2),
        "unknown fields: surprise": _document(surprise=1),
        "missing fields: top": _document(top=None),
        "plusargs": _document(plusargs="not-a-list"),
        "environment entries must be": _document(environment=[["only-a-name"]]),
        "timeout_s": _document(timeout_s=True),
        "sim_time_grace_s must be a number": _document(sim_time_grace_s="1"),
        "must be a mapping": _armor("[]"),
        "Expecting value": _armor("not json"),
        "Invalid base64": "A",
        "timeout must be positive": _document(timeout_s=0),
        "Test Run record": _document(test_runs=[{"name": "x"}]),
    }
    for message, text in rejected.items():
        with pytest.raises(SimulationWorkError, match=message):
            decode_simulation_work(text)


def test_undecodable_document_is_an_infrastructure_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from booley.flows.sim.backends import cocotb, icarus, verilator

    for main in (verilator.main, icarus.main, cocotb.main):
        for argv in (["not a document"], [], [_document(), "extra"]):
            assert main(argv) == 2
            out = capsys.readouterr().out
            assert out.startswith("[SIM_INFRA_ERROR] Simulation adapter work document rejected")


def test_transport_identity_is_all_or_nothing() -> None:
    with pytest.raises(ValueError, match="transport requires"):
        PreparedSimulationWork(
            adapter="icarus",
            build_dir="build/sim",
            run_cwd=".",
            timeout_s=20,
            adapter_result_path="result.json",
        )


def test_leaf_contracts_do_not_import_flow_or_execution_engine() -> None:
    package = Path(__file__).parents[4] / "src" / "booley" / "flows" / "sim"
    forbidden = {
        "booley.flows.sim.flow",
        "booley.flows.sim.record_presentation",
        "booley.flows.sim.record_scaffold",
        "booley.flows.sim.watchdog_sizing",
        "booley.flows.sim.test_selection",
        "booley.flows.sim.elab_only",
        "booley.flows.sim.flow_resume",
        "booley.flows.sim.execution.engine",
        "booley.flows.sim.execution.composition",
    }
    for relative in ("adapter_contract.py", "adapter_transport.py"):
        tree = ast.parse((package / relative).read_text(encoding="utf-8"))
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported.update(
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        )
        assert forbidden.isdisjoint(imported)


def test_execution_engine_does_not_branch_on_adapter_names_or_rederive_adapter_kind() -> None:
    engine_path = (
        Path(__file__).parents[4] / "src" / "booley" / "flows" / "sim" / "execution" / "engine.py"
    )
    tree = ast.parse(engine_path.read_text(encoding="utf-8"))
    docstrings = {
        node.body[0].value
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    adapter_literals = [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and node not in docstrings
        and isinstance(node.value, str)
        and node.value in {"cocotb", "icarus", "verilator"}
    ]
    assert adapter_literals == [], f"engine.py contains adapter-name literals: {adapter_literals}"

    forbidden_imports = {
        "launches_cocotb",
        "simulation_adapter_kind",
        "validate_cocotb_trace_mode",
        "BOOLEY_DUMP_VCD_NAME",
    }
    found_imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
        if alias.name in forbidden_imports
    }
    assert found_imports == set(), f"engine.py imports simulator-specific helpers: {found_imports}"

    cocotb_branches = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, (ast.If, ast.IfExp))
        and any(
            (isinstance(sub, ast.Attribute) and sub.attr == "cocotb_module")
            or (isinstance(sub, ast.Name) and sub.id == "cocotb_module")
            for sub in ast.walk(node.test)
        )
    ]
    assert cocotb_branches == [], f"engine.py branches on cocotb_module: {cocotb_branches}"


def _assert_adapter_selection(tmp_path: Path, v_adp: Any, i_adp: Any, c_adp: Any) -> None:
    from booley.flows.sim.build import PreparedSimulationBuild
    from booley.flows.sim.execution.composition import (
        UnsupportedSimulationAdapterError,
        adapter_for_kind,
        select_adapter_for_build,
        select_adapter_for_inspection,
    )
    from booley.fusesoc.fusesoc_registry import ResolvedTarget

    with pytest.raises(UnsupportedSimulationAdapterError):
        adapter_for_kind("unknown")
    with pytest.raises(ValueError, match="no supported declared simulator"):
        select_adapter_for_inspection(None, {}, target="sim")
    assert select_adapter_for_inspection("iverilog", {}, target="sim") == (i_adp, "icarus")
    assert select_adapter_for_inspection("verilator", {"cocotb_module": "m"}, target="sim") == (
        c_adp,
        "verilator",
    )
    resolved = ResolvedTarget(
        name="sim",
        vlnv="a:b:c:1",
        toplevel="tb",
        eda_tool="verilator",
        files=(),
        parameters={},
        build_root=tmp_path,
        edam_path=tmp_path / "e.eda.yml",
        flow_options={"cocotb_module": "m"},
        cocotb_module="m",
    )
    prepared = PreparedSimulationBuild(
        target="sim",
        target_identity="a:b:c:1#sim",
        resolved=resolved,
        work_root=tmp_path,
        build_root=tmp_path,
        eda_tool="verilator",
        toplevel="tb",
        make_argv=("make",),
    )
    assert select_adapter_for_build(prepared) == c_adp
    native = dataclasses.replace(
        prepared, resolved=dataclasses.replace(resolved, cocotb_module=None)
    )
    assert select_adapter_for_build(native) == v_adp


def test_adapter_seam_owns_simulator_specific_facts(tmp_path: Path) -> None:
    from booley.flows.sim import adapter_contract
    from booley.flows.sim.execution import composition

    assert (
        hasattr(adapter_contract, "AdapterCapabilities")
        and hasattr(composition, "SimulationAdapter")
        and hasattr(composition, "select_adapter_for_build")
        and hasattr(composition, "select_adapter_for_inspection")
    ), "AdapterCapabilities missing"

    from booley.flows.sim.backends import cocotb, icarus, verilator
    from booley.flows.sim.execution.composition import adapter_for_kind
    from booley.flows.sim.trace_recipe import TraceMode
    from booley.flows.target_test_plan import build_target_test_plan
    from booley.targets.domain import FuseSocError

    for kind, mod in (("verilator", verilator), ("icarus", icarus), ("cocotb", cocotb)):
        adapter = adapter_for_kind(kind)
        assert adapter.capabilities == mod.ADAPTER_CAPABILITIES
        assert adapter.kind == kind

    v_adp, i_adp, c_adp = (
        adapter_for_kind("verilator"),
        adapter_for_kind("icarus"),
        adapter_for_kind("cocotb"),
    )
    _assert_adapter_selection(tmp_path, v_adp, i_adp, c_adp)
    assert (v_adp.batches_test_runs, i_adp.batches_test_runs, c_adp.batches_test_runs) == (
        False,
        False,
        True,
    )
    assert (v_adp.work_seed(7), i_adp.work_seed(7), c_adp.work_seed(7)) == (None, None, 7)
    assert (
        v_adp.fallback_test_name("sim"),
        i_adp.fallback_test_name("sim"),
        c_adp.fallback_test_name("sim"),
    ) == ("sim", "sim", "")

    v_adp.validate_trace_mode("sim", TraceMode.VCD_FIFO)
    v_adp.validate_trace_mode("sim", TraceMode.NATIVE_FST)
    i_adp.validate_trace_mode("sim", TraceMode.VCD_FIFO)
    with pytest.raises(FuseSocError):
        i_adp.validate_trace_mode("sim", TraceMode.NATIVE_FST)
    c_adp.validate_trace_mode("sim", TraceMode.VCD_FIFO)
    with pytest.raises(FuseSocError, match="Cocotb Target 'sim' requests native FST tracing"):
        c_adp.validate_trace_mode("sim", TraceMode.NATIVE_FST)

    plan = build_target_test_plan(target="sim", adapter="cocotb", section={})
    assert v_adp.artifact_group(plan, (build_test_run("smoke"),)) == "smoke"
    assert i_adp.artifact_group(plan, (build_test_run(None),)) == ""
    assert (
        c_adp.artifact_group(plan, (build_test_run("smoke", seed=plan.default_seed),)) == "batch"
    )
    assert c_adp.artifact_group(plan, (build_test_run("smoke", seed=9),)).startswith("batch-")

    assert v_adp.compatibility_artifact_root(_work("verilator", work_dir="w")) == Path("build/sim")
    assert i_adp.compatibility_artifact_root(_work("icarus", work_dir="w")) == Path("build/sim")
    assert c_adp.compatibility_artifact_root(_work("cocotb", work_dir="w")) == Path("w")
    assert c_adp.compatibility_artifact_root(_work("cocotb", work_dir="")) == Path("build/sim")

    wd, cwd = tmp_path / "work", tmp_path / "run"
    base_traces = {wd / "trace.fst", wd / "trace.vcd"}
    assert v_adp.owned_trace_paths(wd, cwd) == base_traces
    assert i_adp.owned_trace_paths(wd, cwd) == base_traces | {cwd / "dump.vcd"}
    assert c_adp.owned_trace_paths(wd, cwd) == base_traces | {cwd / "dump.vcd"}
