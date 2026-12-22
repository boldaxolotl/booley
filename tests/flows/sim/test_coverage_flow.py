import hashlib
import json
import os
import shlex
import shutil
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from booley.core.directories import safe_rmtree
from booley.flows.progress_lifecycle import abort_open_progress
from booley.flows.sim.coverage_analysis_input import coverage_sources
from booley.flows.sim.coverage_reference import (
    REFERENCE_SCHEMA,
    open_coverage_record_reference_query,
)
from booley.flows.sim.coverage_transaction import CoverageProgress
from booley.flows.sim.execution import SimulationExecution
from booley.flows.sim.execution.contract import SimulationOptions
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record import SimulationRecord, collect_pre_sim_firings
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.codec import canonical_json_bytes
from booley.flows.sim.request import SimRequest
from booley.flows.sim.verilator_coverage import SimulationRunResult
from booley.mcp.flow_adapter import flow_schema
from booley.targets.domain import FuseSocError
from tests.adapter_call_support import adapter_call
from tests.flows.sim.coverage_record_test_support import record_from_metadata
from tests.flows.sim.fault_point_support import inject_faults
from tests.flows.sim.simulation_record_test_support import (
    committed_results,
    publish_record,
    recorded_manifest,
    recovery_of,
)
from tests.flows.sim.test_coverage_invocation import project
from tests.flows.sim.test_coverage_transaction import NativeExecution
from tests.memory_budget_support import fail_budget
from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S


def _coverage_project(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    tests: str = '[sim_0]\ntests = ["reset"]\n',
    tools: tuple[str, ...] = ("verilator",),
) -> Path:
    """Create a coverage Project with its Tests registered; return its data directory."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(root, tools)
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "tests.toml").write_text(tests)
    return data


def _coverage(
    work_dir: Path,
    execution: NativeExecution | None = None,
    *,
    checkpoint=None,
    factory=None,
    **request,
):
    """Run a coverage invocation, or a resume, against a fresh or shared execution."""
    if "resume_from" not in request:
        request = {"target": "sim_0", "coverage": True, **request}
    request.setdefault("report_dir", work_dir / "reports")
    flow = SimulateFlow(
        coverage_execution=factory or (lambda *_args: execution or NativeExecution())
    )
    with inject_faults(checkpoint):
        return flow.execute(SimRequest(work_dir=work_dir, **request))


def _pin_revision(monkeypatch: pytest.MonkeyPatch, revision: str) -> None:
    """Fix the checkout revision every Flow module reads, as resume requires."""
    for module in ("flow", "record.resume"):
        monkeypatch.setattr(f"booley.flows.sim.{module}.git_full_sha", lambda *_args: revision)


class _SplitMetricsExecution(NativeExecution):
    def payload(self, _hits):
        records = (("line", 1, "block", 1), ("expr", 2, "true", 1), ("branch", 3, "true", 0))
        body = "".join(
            "C '\x01f\x02rtl/counter.sv"
            f"\x01l\x02{line}\x01n\x021\x01h\x02TOP.counter"
            f"\x01t\x02{metric}\x01o\x02{outcome}' {hits}\n"
            for metric, line, outcome, hits in records
        )
        return "# SystemC::Coverage-3\n" + body


class _PassingSplitMetricsExecution(_SplitMetricsExecution):
    def payload(self, hits):
        return super().payload(hits).replace("\x01o\x02true' 0", "\x01o\x02true' 1")


class _CustomMainHookExecution(NativeExecution):
    def __init__(self, events: list[dict[str, object]], *, missing_raw: bool = False) -> None:
        super().__init__(missing=missing_raw)
        self.events = events

    def run(self, request):
        result = super().run(request)
        assert request.hook_evidence_path is not None
        request.hook_evidence_path.parent.mkdir(parents=True, exist_ok=True)
        request.hook_evidence_path.write_text(
            json.dumps(
                {
                    "$schema": "booley.coverage-hook/v1",
                    "run_id": request.run_id,
                    "events": self.events,
                }
            ),
            encoding="utf-8",
        )
        return result


def _configure_custom_main_coverage(
    root: Path, recipe: str = "custom_main_hooks: [start_hook, write_hook], reset_included: false"
) -> None:
    (root / "main.cpp").write_text("int main() { return 0; }\n")
    core = root / "counter.core"
    core.write_text(
        core.read_text()
        .replace(
            "files: [rtl/counter.sv]",
            "files: [rtl/counter.sv, {main.cpp: {file_type: cppSource}}]",
        )
        .replace(
            "flow_options: {tool: verilator}",
            "flow_options: {tool: verilator, booley: {coverage: {" + recipe + "}}}",
        )
    )


def _prepare_console_scope_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _coverage_project(
        tmp_path,
        monkeypatch,
        '[sim_0]\ntests = ["half", "reset", "wrap", "carry", "zero"]\n'
        '[sim_1]\ntests = ["gap", "overflow", "underflow", "saturate"]\n',
        tools=("verilator", "verilator"),
    )
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "runtime"))


def test_console_lifecycle_reports_executed_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_console_scope_project(tmp_path, monkeypatch)

    result = _coverage(tmp_path, target="sim_0,sim_1")

    assert result.exit_code == 0, result.outcome
    assert {
        observation["test"]
        for simulation_record in result.outcome.detail["records"].values()
        for observation in simulation_record["observations"]
    } == {"half", "reset", "wrap", "carry", "zero", "gap", "overflow", "underflow", "saturate"}
    for simulation_record in result.outcome.detail["records"].values():
        path = tmp_path / "reports/sim/1" / simulation_record["artifacts"]["coverage"]["path"]
        with open_coverage_record_reference_query(path) as resolved:
            evaluation = resolved.query.metadata.evaluation
        assert evaluation["status"] == "not_requested"


def test_pre_outcome_coverage_failure_keeps_prepared_console_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_console_scope_project(tmp_path, monkeypatch)

    def fail_before_outcome(_simulation_record, _request):
        raise RuntimeError("failed before nested outcome")

    monkeypatch.setattr(SimulationRecord, "run", fail_before_outcome)
    result = _coverage(tmp_path, target="sim_0,sim_1")

    assert result.exit_code == 2
    assert result.outcome.detail["targets"]["sim_0"]["evaluation"] == "not_requested"
    assert result.outcome.detail["pending_targets"] == ["sim_0", "sim_1"]


COMPLETION_LABEL_CASES = (
    (("half", ""), "2 targets · tests"),
    (("half",), "2 targets · test half"),
)


def test_simulation_record_completion_label_requires_complete_test_identity(
    tmp_path: Path,
) -> None:
    flow = adapter_call(SimulateFlow())
    flow.parse_args(["--work-dir", str(tmp_path), "--target", "sim_0,sim_1", "--coverage"])

    for tests, expected in COMPLETION_LABEL_CASES:
        observations = tuple(SimpleNamespace(test=test) for test in tests)
        # No Flow run records an observation with an empty Test name; only a direct call reaches that label.
        label = flow._simulation_record_completed_display_label(
            [SimpleNamespace(observations=observations)]  # type: ignore[list-item]
        )
        assert label == expected


def _target_headline(report_text: str, selector: str) -> str:
    return next(line for line in report_text.splitlines() if line.startswith(f"{selector}:"))


def _target_block(report_text: str, selector: str) -> list[str]:
    """The card lines of *selector*: its headline and the indented lines after it."""
    lines = report_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{selector}:"))
    end = start + 1
    while end < len(lines) and lines[end].startswith("  "):
        end += 1
    return lines[start:end]


def _card_path(block: list[str], label: str) -> Path:
    """The path on the block's ``  <label>: <path>`` line."""
    prefix = f"  {label}: "
    return Path(next(line for line in block if line.startswith(prefix)).removeprefix(prefix))


def _assert_card_names_run_files(report_text: str, tmp_path: Path) -> None:
    """The ``sim_0`` card lists its metrics and names the existing run report and Simulation Record."""
    block = _target_block(report_text, "sim_0")
    assert _card_path(block, "report") == (tmp_path / "reports/sim/1/report.json").resolve()
    assert _card_path(block, "report").is_file()
    assert "  coverage: line 100.0%" in block
    coverage_record_file = (tmp_path / "reports/sim/1/targets/sim_0/coverage.json").resolve()
    assert _card_path(block, "Coverage Record") == coverage_record_file
    assert coverage_record_file.is_file()


def _assert_ungated_report(result, tmp_path: Path) -> None:
    simulation_record_id = result.outcome.detail["records"]["sim_0"]["simulation_record_id"]
    expected_headline = (
        "sim_0: simulation PASS · coverage collection COMPLETE · "
        f"evaluation NOT_REQUESTED (Simulation Record {simulation_record_id})"
    )
    assert _target_headline(result.outcome.report_text, "sim_0") == expected_headline
    persisted = json.loads((tmp_path / "reports/sim/1/report.json").read_text())
    assert persisted["report_text"] == result.outcome.report_text


def _prepare_sim_custom_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    core = tmp_path / "counter.core"
    core.write_text(core.read_text().replace("sim_0", "sim_custom"))
    project_data = tmp_path / ".booley"
    (project_data / "config").mkdir(parents=True, exist_ok=True)
    (project_data / "config" / "tests.toml").write_text('[sim_custom]\ntests = ["gap"]\n')


def _assert_enclosing_result_is_authenticated(coverage_record_path) -> None:
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query
    from booley.flows.sim.record.codec import canonical_json_bytes

    # Public coverage.json authentication uses sibling simulation.json.
    with open_coverage_point_query(coverage_record_path) as query:
        assert query.metadata.coverage_record_id

    projection_path = coverage_record_path.with_name("simulation.json")
    projection_raw = projection_path.read_bytes()
    hostile = json.loads(projection_raw)
    hostile["checkpoint"]["work_item_states"][-1]["result"]["evidence"][0]["sha256"] = (
        "sha256:" + "0" * 64
    )
    projection_path.write_bytes(canonical_json_bytes(hostile))
    with pytest.raises(ValueError, match="enclosing Simulation Record"):
        open_coverage_point_query(coverage_record_path)
    projection_path.write_bytes(projection_raw)


def _assert_simulation_record_report_schema(
    tmp_path: Path, simulation_record: dict[str, object]
) -> None:
    report = json.loads((tmp_path / "reports/sim/1/report.json").read_text())
    assert report["$schema"] == "booley.simulation-report/v3"
    assert report["detail"]["records"]["sim_0"]["artifacts"] == simulation_record["artifacts"]


def _assert_projection_tamper_rejected(coverage_record_path: Path) -> None:
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query

    projection_path = coverage_record_path.with_name("simulation.json")
    projection_raw = projection_path.read_bytes()
    projection = json.loads(projection_raw)
    projection["coverage_record"]["path"] = "other/coverage.json"
    projection_path.write_text(json.dumps(projection), encoding="utf-8")
    with pytest.raises(ValueError, match="not a regular file"):
        open_coverage_point_query(coverage_record_path)
    projection_path.write_bytes(projection_raw)


def test_flow_produces_numbered_target_reports_with_public_coverage_input(tmp_path, monkeypatch):
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query

    _coverage_project(tmp_path, monkeypatch, '[sim_0]\ntests = ["reset", "wrap"]\n')
    result = _coverage(tmp_path)
    assert result.exit_code == 0
    _assert_card_names_run_files(result.outcome.report_text, tmp_path)
    target = result.outcome.detail["targets"]["sim_0"]
    coverage_reference = target["coverage_record"]
    assert coverage_reference["path_base"] == "report_invocation"
    coverage_record_path = tmp_path / "reports/sim/1" / coverage_reference["path"]
    assert coverage_record_path == tmp_path / "reports/sim/1/targets/sim_0/coverage.json"
    assert json.loads(coverage_record_path.read_text())["$schema"] == REFERENCE_SCHEMA
    with open_coverage_record_reference_query(coverage_record_path) as resolved:
        assert resolved.query.metadata.evaluation["status"] == "not_requested"
    _assert_ungated_report(result, tmp_path)
    simulation_record = result.outcome.detail["records"]["sim_0"]
    assert simulation_record["dependency"] == "local_record"
    assert simulation_record["artifacts"]["simulation"]["path"] == (
        "targets/sim_0/simulation.json"
    )
    assert simulation_record["artifacts"]["coverage"]["path"] == "targets/sim_0/coverage.json"
    _assert_simulation_record_report_schema(tmp_path, simulation_record)
    assert simulation_record["observation_counts"] == {
        "execution": {"completed": 2},
        "functional": {"pass": 2},
        "assertions": {"clean": 2},
    }
    with open_coverage_point_query(coverage_record_path) as query:
        assert query.metadata.coverage_record_id
    _assert_enclosing_result_is_authenticated(coverage_record_path)
    _assert_projection_tamper_rejected(coverage_record_path)
    assert not (tmp_path / "reports/sim_sim_0.json").exists()
    properties = flow_schema(SimulateFlow())["properties"]
    assert properties["coverage"]["type"] == "boolean"
    assert properties["no_waivers"]["type"] == "boolean"


def test_coverage_simulation_projection_error_tail_is_text(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")

    for verdict, exit_code in (("pass", 0), ("fail", 1)):
        root = tmp_path / verdict
        root.mkdir()
        project(root)
        data = root / ".booley"
        (data / "config").mkdir(parents=True, exist_ok=True)
        (data / "config" / "tests.toml").write_text('[sim_0]\ntests = ["reset"]\n')

        result = _coverage(root, NativeExecution(verdict=verdict))

        assert result.exit_code == exit_code
        projection = json.loads((root / "reports/sim/1/targets/sim_0/simulation.json").read_text())
        error_tail = projection["tests"][0]["error_tail"]
        # A failed Test Run with no recorded reason reads as a silent plain run's: empty.
        assert error_tail == ""


def _frozen_hook_execution(tmp_path, data, received):
    class PreSimPassingExecution(NativeExecution):
        def run(self, request):
            result = super().run(request)
            from booley.flows.sim.execution.pre_sim import run_pre_sim_commands

            evidence = run_pre_sim_commands(
                SimpleNamespace(project_root=tmp_path, selector="sim_0", identity="sim_0-id"),
                test_names=(request.test.name,),
                build_root=tmp_path / "build",
                eda_tool="verilator",
                timeout_s=SUBPROCESS_TIMEOUT_S,
                resource_flags=(),
                commands=received[-1][1],
                run_cwd=Path("run"),
            )
            self.pre_sim_sink(evidence)
            return SimulationRunResult(result.verdict, result.output, evidence)

    def execution_factory(_handle, options, commands):
        received.append((options, commands))
        (data / "config" / "booley.toml").write_text(
            '[flows.sim]\npre_run_commands = ["echo live-hook; exit 7"]\n'
        )
        return PreSimPassingExecution()

    return execution_factory


def test_injected_coverage_execution_receives_frozen_pre_sim_policy(tmp_path, monkeypatch) -> None:
    data = _coverage_project(tmp_path, monkeypatch)
    (data / "config" / "booley.toml").write_text(
        "[flows.sim]\n"
        "build_timeout_ms = 7000\n"
        "timeout_ms = 5000\n"
        'pre_run_commands = ["echo frozen-hook"]\n'
    )
    received = []

    execution_factory = _frozen_hook_execution(tmp_path, data, received)

    result = _coverage(tmp_path, factory=execution_factory)

    assert result.exit_code == 0
    assert received == [
        (SimulationOptions(timeout_ms=5000, build_timeout_ms=7000), ("echo frozen-hook",))
    ]
    assert "pre_run_commands (1 line(s)) for sim_0/reset: rc=0 in " in result.outcome.report_text

    firings = collect_pre_sim_firings(tmp_path / "reports/sim/1/targets/sim_0/simulation.json")
    assert len(firings) == 1
    assert firings[0].document["stdout_tail"] == "frozen-hook\n"


def _publish_real_hook_series(request, handle, commands, count):
    from booley.flows.sim.execution.pre_sim import run_pre_sim_commands
    from booley.flows.sim.record.coordinator import publish_pre_sim_firing

    for ordinal in range(1, count + 1):
        evidence = run_pre_sim_commands(
            handle,
            test_names=("alpha",),
            build_root=request.attempt_directory / "build",
            eda_tool="icarus",
            timeout_s=SUBPROCESS_TIMEOUT_S,
            resource_flags=(),
            commands=commands,
            run_cwd=Path(),
        )
        assert evidence is not None
        publish_pre_sim_firing(request, evidence, ordinal=ordinal)


def test_many_current_coverage_firings_keep_all_lines_and_bounded_preview(tmp_path, monkeypatch):
    import json

    from booley.flows.sim.record.bundle_store import SimulatorBundleStore
    from booley.runtime.endpoint_execution import EndpointOutcome
    from tests.flows.sim.simulation_record_test_support import _executor, _handle, _request
    from tests.flows.sim.test_endpoint_record_lifecycle import _pre_sim_plan

    def transform(document):
        document["workload"]["coverage"] = True
        document["work_items"][0]["kind"] = "coverage_test_run"

    commands = ("echo hook-out; echo hook-err >&2",)
    plan, _disclosures = _pre_sim_plan("immutable", commands, transform)
    invocation = tmp_path / "reports/1"
    store = SimulatorBundleStore(invocation / "targets/sim/record")
    publish_record(store.root, plan.manifest, tmp_path)
    handle = _handle(tmp_path)
    item = plan.manifest.document["work_items"][0]
    request = _request(store, plan.manifest, item, tmp_path, invocation=1, checkpointed=True)
    flow = SimulateFlow()
    flow._current_published_pre_sim_keys = set()
    # The preview's read counts (one Manifest read, at most 32 previews for 40 firings) show only in spies on its readers.
    request = replace(request, pre_sim_firing_published=flow._record_pre_sim_firing)
    _executor(tmp_path / "build", {}).prepare_attempt(request)
    _publish_real_hook_series(request, handle, commands, 40)
    flow._reserved_invocation_dir = invocation
    reads = _observe_pre_sim_projection(monkeypatch)
    # The preview's read counts (one Manifest read, at most 32 previews for 40 firings) show only in spies on its readers.
    result = flow._attach_published_pre_sim(
        EndpointOutcome(exit_code=2, report_text="interrupted coverage")
    )
    assert result.detail["pre_sim_total"] == result.detail["pre_sim_current"] == 40
    assert (
        len(result.detail["pre_sim_lines"]) == result.report_text.count("pre_run_commands") == 40
    )
    assert len(result.detail["pre_sim_runs"]) <= 32
    assert len(json.dumps(result.detail["pre_sim_runs"]).encode()) <= 16 * 1024
    assert result.detail["pre_sim_preview_truncated"] is True
    assert reads["manifest"] == 1
    assert reads["preview"] <= 32
    firings = collect_pre_sim_firings(store.root.parent / "simulation.json")
    assert len(firings) == 40
    assert all(
        firing.document["stdout_tail"] == "hook-out\n"
        and firing.document["stderr_tail"] == "hook-err\n"
        for firing in firings
    )


@pytest.mark.parametrize(
    ("coverage_recipe", "message"),
    [
        (
            '{reset_included: "false"}',
            "targets.sim_0.flow_options.booley.coverage.reset_included must be a boolean",
        ),
        (
            "{bogus_key: 1}",
            "targets.sim_0.flow_options.booley.coverage.bogus_key is not a supported coverage key",
        ),
        (
            "{custom_main_hooks: write_hook}",
            "targets.sim_0.flow_options.booley.coverage.custom_main_hooks must be an array",
        ),
    ],
)
def test_coverage_recipe_schema_errors_are_atomic_preflight_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, coverage_recipe: str, message: str
) -> None:
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    core = tmp_path / "counter.core"
    core.write_text(
        core.read_text().replace(
            "flow_options: {tool: verilator}",
            f"flow_options: {{tool: verilator, booley: {{coverage: {coverage_recipe}}}}}",
        )
    )
    project_data = tmp_path / ".booley"
    (project_data / "config").mkdir(parents=True, exist_ok=True)
    (project_data / "config" / "tests.toml").write_text('[sim_0]\ntests = ["reset"]\n')
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}

    result = _coverage(tmp_path)

    assert result.exit_code == 2
    assert message in result.outcome.report_text
    assert result.outcome.detail["findings"][0]["code"] == "COV_TARGET_INVALID"
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == before


def test_valid_custom_main_coverage_recipe_passes_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    _configure_custom_main_coverage(tmp_path)
    project_data = tmp_path / ".booley"
    (project_data / "config").mkdir(parents=True, exist_ok=True)
    (project_data / "config" / "tests.toml").write_text('[sim_0]\ntests = ["reset"]\n')

    result = _coverage(tmp_path)

    assert result.exit_code == 2
    assert "COV_WINDOW_HOOK_MISSING" in result.outcome.report_text
    assert (tmp_path / "reports/sim/1").is_dir()


def test_custom_main_without_write_hook_fails_preflight_with_its_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    _configure_custom_main_coverage(tmp_path, "reset_included: true")
    project_data = tmp_path / ".booley"
    (project_data / "config").mkdir(parents=True, exist_ok=True)
    (project_data / "config" / "tests.toml").write_text('[sim_0]\ntests = ["reset"]\n')

    result = _coverage(tmp_path)

    assert result.exit_code == 2
    assert _finding_codes(result.outcome) == ["COV_CUSTOM_MAIN_WRITE_HOOK_REQUIRED"]
    for expected in (
        "sim_0: ",
        "flow_options.booley.coverage.custom_main_hooks",
        ".core",
        "booley_coverage_write()",
    ):
        assert expected in result.outcome.report_text


@pytest.mark.parametrize(
    ("events", "missing_raw", "expected_code"),
    [
        (
            [
                {"hook": "start", "sequence": 1, "success": True},
                {"hook": "write", "sequence": 2, "success": False},
            ],
            True,
            "COV_WRITE_HOOK_FAILED",
        ),
        (
            [
                {"hook": "write", "sequence": 1, "success": True},
                {"hook": "start", "sequence": 2, "success": True},
                {"hook": "write", "sequence": 3, "success": True},
            ],
            False,
            "COV_CUSTOM_MAIN_HOOK_OUT_OF_ORDER",
        ),
    ],
)
def test_custom_main_hook_failures_are_public_collector_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    events: list[dict[str, object]],
    missing_raw: bool,
    expected_code: str,
) -> None:
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    _configure_custom_main_coverage(tmp_path)
    project_data = tmp_path / ".booley"
    (project_data / "config").mkdir(parents=True, exist_ok=True)
    (project_data / "config" / "tests.toml").write_text('[sim_0]\ntests = ["reset"]\n')

    result = _coverage(tmp_path, _CustomMainHookExecution(events, missing_raw=missing_raw))

    assert result.exit_code == 2
    target = result.outcome.detail["targets"]["sim_0"]
    assert target["collection"] == "collector_error"
    assert expected_code in result.outcome.report_text


def test_publication_failure_reports_collector_error_as_infrastructure_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A post-commit publication failure maps a nested `collector_error` to the endpoint value."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    _configure_custom_main_coverage(tmp_path)
    project_data = tmp_path / ".booley"
    (project_data / "config").mkdir(parents=True, exist_ok=True)
    (project_data / "config" / "tests.toml").write_text('[sim_0]\ntests = ["reset"]\n')

    def fail_after_summary(boundary: str) -> None:
        if boundary == "before:coverage_reference":
            raise OSError("injected post-commit publication failure")

    result = _coverage(
        tmp_path,
        _CustomMainHookExecution(
            [{"hook": "start", "sequence": 1, "success": True}], missing_raw=True
        ),
        checkpoint=fail_after_summary,
    )

    assert result.exit_code == 2
    target = result.outcome.detail["targets"]["sim_0"]
    assert target["collection"] == "infrastructure_error"


def test_post_commit_collection_failure_reports_incomplete_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A committed `incomplete` collection survives a later publication failure."""

    class MissingInput(NativeExecution):
        def run(self, request):
            return SimulationRunResult(
                "fail",
                "$readmemh: Cannot open memory.hex",
                termination="fatal_init",
                failure_kind="missing_input",
            )

        def command(self, request):
            raise AssertionError("merge must not run after a design abort")

    def fail_after_commit(boundary: str) -> None:
        if boundary == "after:coverage_record":
            raise OSError("injected post-commit publication failure")

    _coverage_project(tmp_path, monkeypatch)
    result = _coverage(tmp_path, MissingInput(), checkpoint=fail_after_commit)

    assert result.exit_code == 2
    detail = result.outcome.detail["targets"]["sim_0"]
    assert detail["collection"] == "incomplete"
    assert detail["evaluation"] == "not_requested"
    assert detail["passed"] is False
    assert detail["simulation"] == "aborted"
    assert "coverage_record" not in detail


@pytest.mark.parametrize("relative", ["unreadable", ".booley/unreadable"])
def test_unreadable_unrelated_directory_does_not_block_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    _coverage_project(tmp_path, monkeypatch)
    unreadable = tmp_path / relative
    unreadable.mkdir(parents=True)
    unreadable.chmod(0)
    try:
        result = _coverage(tmp_path)
    finally:
        unreadable.chmod(0o700)

    assert result.exit_code == 0
    assert result.outcome.detail["targets"]["sim_0"]["collection"] == "complete"


def test_copied_complete_invocation_remains_analyzable_and_independent(tmp_path, monkeypatch):
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query

    _coverage_project(tmp_path, monkeypatch, '[sim_0]\ntests = ["reset", "wrap"]\n')
    reports = tmp_path / "reports"
    result = _coverage(tmp_path)
    assert result.exit_code == 0
    original = reports / "sim/1"
    copied_reports = tmp_path / "copied-reports"
    copied = copied_reports / "sim/1"
    copied.parent.mkdir(parents=True)
    shutil.copytree(original, copied)
    copied_coverage = copied / "targets/sim_0/coverage.json"

    with open_coverage_point_query(copied_coverage) as query:
        assert query.metadata.coverage_record_id
    hidden_original = original.with_name(".origin-hidden")
    original.rename(hidden_original)
    try:
        with open_coverage_point_query(copied_coverage) as query:
            assert query.metadata.coverage_record_id
    finally:
        hidden_original.rename(original)
    safe_rmtree(copied_reports)

    original_coverage = original / "targets/sim_0/coverage.json"
    with open_coverage_point_query(original_coverage) as query:
        assert query.metadata.coverage_record_id


def test_multi_target_collector_error_preserves_completed_and_later_targets(tmp_path, monkeypatch):
    _coverage_project(
        tmp_path,
        monkeypatch,
        "".join(f'[sim_{i}]\ntests = ["reset"]\n' for i in range(3)),
        tools=("verilator", "verilator", "verilator"),
    )
    flow = adapter_call(
        SimulateFlow(
            coverage_execution=lambda handle, options, _commands: NativeExecution(
                missing=handle.name == "sim_1"
            )
        )
    )
    request = flow.parse_args(
        [
            "--target",
            "sim_2",
            "--target",
            "sim_0,sim_1",
            "--work-dir",
            str(tmp_path),
            "--coverage",
            "--report-dir",
            str(tmp_path / "reports"),
        ]
    )
    result = flow.execute(request)
    assert result.exit_code == 2
    assert request.target == "sim_2,sim_0,sim_1"
    assert list(result.outcome.detail["targets"]) == ["sim_2", "sim_0", "sim_1"]
    assert list(result.outcome.detail["records"]) == ["sim_2", "sim_0", "sim_1"]
    assert result.outcome.detail["targets"]["sim_2"]["collection"] == "complete"
    simulation_record_id = result.outcome.detail["records"]["sim_1"]["simulation_record_id"]
    coverage_record_path = next(
        (tmp_path / "reports/sim/1/targets/sim_1").rglob("coverage-record/coverage.json")
    )
    invalid_manifest = json.loads(coverage_record_path.read_text())
    assert invalid_manifest["scoring"] == {"status": "invalid", "reason": "collector_error"}
    assert invalid_manifest["rollups"] == []
    failed_block = _target_block(result.outcome.report_text, "sim_1")
    assert not any(line.startswith("  coverage: ") for line in failed_block)
    assert _card_path(failed_block, "Coverage Record").is_file()
    completed_block = _target_block(result.outcome.report_text, "sim_2")
    assert "  coverage: line 100.0%" in completed_block
    assert _card_path(completed_block, "Coverage Record").is_file()
    headline = _target_headline(result.outcome.report_text, "sim_1")
    assert headline == (
        "sim_1: simulation PASS · coverage collection COLLECTOR_ERROR "
        "(COV_RAW_FILE_MISSING) · evaluation NOT_REQUESTED "
        f"(Simulation Record {simulation_record_id})"
    )
    assert (
        f"sim_1: PASS (Simulation Record {simulation_record_id})" not in result.outcome.report_text
    )


def test_fatal_coverage_failure_lists_completed_simulation_records(tmp_path, monkeypatch):
    _coverage_project(
        tmp_path,
        monkeypatch,
        "".join(f'[sim_{i}]\ntests = ["reset"]\n' for i in range(2)),
        tools=("verilator", "verilator"),
    )
    original = SimulationRecord.run
    calls: list[None] = []

    def run(self, request):
        calls.append(None)
        if len(calls) == 2:  # Targets run in request order: the second one is sim_1
            raise RuntimeError("second Target exploded")
        return original(self, request)

    monkeypatch.setattr(SimulationRecord, "run", run)
    result = _coverage(tmp_path, target="sim_0,sim_1")

    assert result.exit_code == 2
    lines = result.outcome.report_text.splitlines()
    assert "second Target exploded" in lines[0]
    expected = (tmp_path / "reports/sim/1/targets/sim_0/coverage.json").resolve()
    assert [line for line in lines if line.startswith("  Coverage Record: ")] == [
        f"  Coverage Record: {expected}"
    ]
    assert expected.is_file()


def test_unmatched_coverage_failure_lists_completed_simulation_records(tmp_path, monkeypatch):
    from booley.flows.sim import record_presentation as sim_flow

    # `SimulateFlow` reaches the unmatched-failure card only for a failed request that matches no prepared plan; no Flow input does.
    monkeypatch.setattr(
        sim_flow, "simulation_record_detail", lambda *_args, **_kwargs: {}
    )  # boundary: no Flow input reaches the unmatched card
    finished = SimpleNamespace(
        coverage_report_path=tmp_path / "targets/sim_0/coverage.json", coverage_reference={}
    )

    # `SimulateFlow` reaches the unmatched-failure card only for a failed request that matches no prepared plan; no Flow input does.
    result = sim_flow._unmatched_coverage_failure([finished], {}, RuntimeError("no such Target"))

    assert result.report_text.splitlines() == [
        "Simulation Record coverage execution failed: cannot match failed Target to the "
        "prepared Coverage plan (no such Target)",
        f"  Coverage Record: {(tmp_path / 'targets/sim_0/coverage.json').resolve()}",
    ]


def test_shared_execution_failure_terminalizes_without_losing_completed_reports(
    tmp_path, monkeypatch
):
    _coverage_project(
        tmp_path,
        monkeypatch,
        "".join(f'[sim_{i}]\ntests = ["reset"]\n' for i in range(3)),
        tools=("verilator", "verilator", "verilator"),
    )

    class Unavailable(NativeExecution):
        def build(self, request):
            raise FileNotFoundError("Sandbox executable disappeared")

    flow = SimulateFlow(
        coverage_execution=lambda handle, options, _commands: (
            Unavailable() if handle.name == "sim_1" else NativeExecution()
        )
    )
    result = flow.execute(
        SimRequest(
            target="sim_0,sim_1,sim_2",
            work_dir=tmp_path,
            coverage=True,
            report_dir=tmp_path / "reports",
        )
    )
    assert result.exit_code == 2
    assert result.outcome.detail["targets"]["sim_0"]["collection"] == "complete"
    failed = result.outcome.detail["targets"]["sim_1"]
    assert failed["abort_remaining"] is True
    assert failed["passed"] is None
    assert failed["simulation"] == "not_run"
    assert failed["collection"] == "infrastructure_error"
    assert failed["evaluation"] == "not_requested"
    target_root = tmp_path / "reports/sim/1/targets/sim_1"
    assert (
        list(target_root.glob("record/work-items/*/attempts/*/coverage-record/coverage.json"))
        == []
    )
    assert set(result.outcome.detail["records"]) == {"sim_0"}
    assert result.outcome.detail["pending_targets"] == ["sim_1", "sim_2"]
    assert "completion_error" not in result.outcome.detail
    assert recovery_of(SimulatorBundleStore(target_root / "record")).interrupted


def test_nested_coverage_publication_failure_preserves_simulation_truth(tmp_path, monkeypatch):
    _prepare_sim_custom_project(tmp_path, monkeypatch)

    def checkpoint(boundary):
        if boundary == "before:coverage_record":
            raise OSError("injected nested Coverage Record publication failure")

    result = _coverage(tmp_path, checkpoint=checkpoint, target="sim_custom")

    assert result.exit_code == 2
    detail = result.outcome.detail["targets"]["sim_custom"]
    assert detail["passed"] is True
    assert detail["simulation"] == "pass"
    assert detail["collection"] == "infrastructure_error"
    assert detail["evaluation"] == "not_requested"


def test_atomic_preflight_creates_no_report_or_build_path(tmp_path, monkeypatch):
    _coverage_project(
        tmp_path,
        monkeypatch,
        '[sim_0]\ntests = ["reset"]\n[sim_1]\ntests = ["reset"]\n',
        tools=("verilator", "icarus"),
    )
    before = set(tmp_path.rglob("*"))
    result = _coverage(tmp_path, target="sim_0,sim_1")
    assert result.exit_code == 2
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize(
    ("selected", "expected_runs", "exit_code"),
    [(("wrap",), ["wrap"], 1), (("reset", "wrap"), ["reset", "wrap"], 1), (None, ["reset"], 0)],
)
def test_explicit_coverage_selection_executes_configured_skips(
    tmp_path, monkeypatch, selected, expected_runs, exit_code
):
    _coverage_project(
        tmp_path, monkeypatch, '[sim_0]\ntests = ["reset", "wrap"]\nskip = ["wrap"]\n'
    )

    class PerTestVerdict(NativeExecution):
        def run(self, request):
            super().run(request)
            return SimulationRunResult("fail" if request.test.name == "wrap" else "pass")

    execution = PerTestVerdict()
    result = _coverage(tmp_path, execution, test=selected)

    assert result.exit_code == exit_code
    assert [request.test.name for request in execution.runs] == expected_runs


def test_projection_publication_failure_returns_structured_report_with_target_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare_sim_custom_project(tmp_path, monkeypatch)

    def fail_projection(*_args, **_kwargs) -> None:
        raise OSError(5, "injected projection publication failure")

    monkeypatch.setattr(
        "booley.flows.sim.acceptance.write_compatibility_projection", fail_projection
    )
    result = _coverage(tmp_path, _SplitMetricsExecution(), target="sim_custom")

    assert result.exit_code == 2
    # The Target whose projection failed stays pending: no card entry, no Coverage Record line.
    assert result.outcome.detail["pending_targets"] == ["sim_custom"]
    assert result.outcome.detail["completion_error"]["operation"] == (
        "publish Simulation Record projections"
    )
    assert "acceptance" not in result.outcome.detail
    report = json.loads((tmp_path / "reports/sim/1/report.json").read_text())
    assert report["detail"] == result.outcome.detail
    sim_json = tmp_path / "reports/sim/1/targets/sim_custom/simulation.json"
    assert sim_json.is_file()
    sim_doc = json.loads(sim_json.read_text(encoding="utf-8"))
    assert sim_doc["complete"] is False
    assert "coverage_record" not in sim_doc
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("tests_toml", "selected", "execution"),
    [
        pytest.param(None, (), _PassingSplitMetricsExecution, id="registered-suite"),
        pytest.param(
            '[sim_custom]\ntests = ["gap", "other"]\n',
            ("other",),
            NativeExecution,
            id="other-test-selected",
        ),
    ],
)
def test_plain_coverage_headline_reports_evaluation_not_requested(
    tmp_path, monkeypatch, tests_toml, selected, execution
):
    _prepare_sim_custom_project(tmp_path, monkeypatch)
    if tests_toml is not None:
        (tmp_path / ".booley/config/tests.toml").write_text(tests_toml)
    options = {"test": selected} if selected else {}
    result = _coverage(tmp_path, execution(), target="sim_custom", **options)

    assert result.exit_code == 0
    simulation_record_id = result.outcome.detail["records"]["sim_custom"]["simulation_record_id"]
    assert _target_headline(result.outcome.report_text, "sim_custom") == (
        "sim_custom: simulation PASS · coverage collection COMPLETE · evaluation NOT_REQUESTED "
        f"(Simulation Record {simulation_record_id})"
    )


def test_public_cli_aliases_select_same_request():
    from booley.flows.builtin_cli import build_parser

    flow = SimulateFlow()
    help_text = build_parser(flow).format_help()
    assert "--coverage" in help_text
    assert "--cov" in help_text
    assert flow.parse_args(["--target", "sim", "--coverage"]).coverage is True
    assert flow.parse_args(["--target", "sim", "--cov"]).coverage is True
    assert flow.parse_args(["--target", "sim"]).coverage is False


@pytest.mark.parametrize("config", ["coverage = true", "flows = []", "[flows]\nsim = 1"])
def test_invalid_coverage_tables_return_preflight_error(tmp_path, monkeypatch, config):
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    (data / "config" / "booley.toml").write_text(config)
    before = set(tmp_path.rglob("*"))
    result = SimulateFlow().execute(SimRequest(target="sim_0", work_dir=tmp_path, coverage=True))
    assert result.exit_code == 2
    assert "Coverage Preflight" in result.outcome.report_text
    assert set(tmp_path.rglob("*")) == before


def test_shared_build_prerequisite_failure_publishes_durable_terminal_results(
    tmp_path, monkeypatch
):
    from booley.flows.sim.verilator_coverage import SimulationBuildResult

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path, ("verilator", "verilator"))
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    (data / "config" / "tests.toml").write_text(
        '[sim_0]\ntests=["reset"]\n[sim_1]\ntests=["reset"]\n'
    )
    built = []

    class Unavailable(NativeExecution):
        def build(self, request):
            built.append(request.target.identity)
            return SimulationBuildResult(
                False,
                "Verilator 5.050 is not the pinned coverage collector; refresh the Sandbox image",
                infrastructure_error=True,
            )

    result = _coverage(tmp_path, target="sim_0,sim_1", factory=lambda *_args: Unavailable())
    assert result.exit_code == 2
    assert "Verilator 5.050 is not the pinned coverage collector" in result.outcome.report_text
    assert len(built) == 1
    assert result.outcome.detail["pending_targets"] == ["sim_0", "sim_1"]
    target = result.outcome.detail["targets"]["sim_0"]
    assert target["passed"] is None
    assert target["simulation"] == "not_run"
    assert target["collection"] == "infrastructure_error"
    assert "completion_error" not in result.outcome.detail
    assert "coverage_record" not in target
    progress = json.loads((tmp_path / "reports/sim/1/progress.json").read_text())
    assert progress["phase"] == "aborted"
    assert progress["complete"] is True
    assert progress["completed_targets"] == []
    assert progress["pending_targets"] == ["sim_0", "sim_1"]


def _pre_change_execution(old: str, infrastructure: bool, stage: str):
    """An execution that records *old* and its class, as a pre-change build or launch did.

    A launch then had its own adapter result file.
    """
    from booley.flows.sim.verilator_coverage import SimulationBuildResult

    class Stored(NativeExecution):
        def build(self, request):
            if stage == "run":
                return super().build(request)
            return SimulationBuildResult(False, old, infrastructure_error=infrastructure)

        def run(self, request):
            stale = self.evidence_root / f".booley-coverage-adapter-{'a' * 32}.json"
            stale.write_text("{}", encoding="utf-8")
            return SimulationRunResult("inconclusive", old, infrastructure_error=True)

    return Stored()


@pytest.mark.parametrize(
    ("old", "infrastructure", "stage"),
    [
        ("%Error: rtl/counter.sv:1:8: syntax error", False, "build"),
        ("Project compile inputs changed during coverage preparation", True, "build"),
        ("coverage build slot unavailable: slot lost", True, "run"),
    ],
    ids=["compile-error", "changed-input", "launch-slot"],
)
def test_coverage_record_with_pre_change_build_wording_loads_presents_and_evaluates(
    tmp_path, monkeypatch, old: str, infrastructure: bool, stage: str
):
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query
    from booley.flows.sim.coverage_policy import (
        CoverageCriterion,
        CoverageThreshold,
        WaiverSet,
        evaluate_coverage_record,
    )
    from booley.flows.sim.coverage_record import DurableTargetIdentity
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore

    data = _coverage_project(tmp_path, monkeypatch)
    result = _coverage(tmp_path, _pre_change_execution(old, infrastructure, stage))
    invocation = data.parent / "reports/sim/1/targets/sim_0"
    store = SimulatorBundleStore(invocation / "record")

    assert result.exit_code == 2
    assert old in result.outcome.report_text
    if infrastructure:
        assert recovery_of(store).interrupted
        assert list((invocation / "record").rglob("coverage-record/coverage.json")) == []
        (grade,) = [run["grade"] for run in result.outcome.detail["targets"]["sim_0"]["test_runs"]]
        assert grade == "error"
        return

    assert not recovery_of(store).interrupted
    with open_coverage_point_query(invocation / "coverage.json") as query:
        meta = query.metadata
    assert meta.total_points == 0
    assert meta.target.selector == "sim_0"
    assert "COV_COVERAGE_BUILD_FAILED" in result.outcome.report_text
    assert result.outcome.detail["records"]["sim_0"]["grade"] == "error"
    assert "simulation ERROR" in result.outcome.report_text
    assert (
        "Test Runs: 1 (not run — coverage-instrumented build failed)" in result.outcome.report_text
    )
    assert "Rerun a failed Test Run" not in result.outcome.report_text
    assert meta.evaluation["status"] == "not_requested"
    diagnostics = meta.collection["diagnostics"]
    assert diagnostics and all(item["message"].endswith(old) for item in diagnostics)
    record = record_from_metadata(meta)
    criterion = CoverageCriterion(
        DurableTargetIdentity(meta.target.identity),
        (CoverageThreshold("line", Fraction(50)),),
        None,
    )
    waivers = WaiverSet(MappingProxyType({"status": "disabled"}), "sha256:empty")
    assert evaluate_coverage_record(record, criterion, waivers).evaluation["status"] == "blocked"


@pytest.mark.parametrize(
    ("output", "expect_hint", "expect_rule"),
    [
        (
            "%Warning-UNOPTFLAT: rtl/counter.sv:4:5: Signal unoptimizable\n"
            "%Error: Exiting due to 2 warning(s)\n"
            "%Error: Command Failed /usr/local/bin/verilator_bin",
            True,
            "UNOPTFLAT",
        ),
        (
            "%Warning-UNOPTFLAT: rtl/counter.sv:4:5: Signal unoptimizable\n"
            "%Error: Exiting due to 2 warning(s)\n"
            "%Error: Command Failed " + ("x" * 1200),
            True,
            "UNOPTFLAT",
        ),
        ("%Error: Exiting due to 2 warning(s)", True, None),
        (
            "%Error: rtl/counter.sv:1:8: syntax error\n%Error: Exiting due to 1 error(s)",
            False,
            None,
        ),
    ],
    ids=[
        "unoptflat-warning",
        "long-command-failed-wrapper",
        "warning-epilogue-only",
        "hard-syntax-error",
    ],
)
def test_coverage_build_failure_reports_error_no_reruns_and_warning_hint(
    tmp_path, monkeypatch, output: str, expect_hint: bool, expect_rule: str | None
):
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query

    data = _coverage_project(tmp_path, monkeypatch, '[sim_0]\ntests = ["reset", "wrap"]\n')
    result = _coverage(tmp_path, _pre_change_execution(output, False, "build"))
    invocation = data.parent / "reports/sim/1/targets/sim_0"

    assert result.exit_code == 2
    assert "simulation ERROR" in result.outcome.report_text
    assert "simulation FAIL" not in result.outcome.report_text
    assert (
        "Test Runs: 2 (not run — coverage-instrumented build failed)" in result.outcome.report_text
    )
    assert "Rerun a failed Test Run" not in result.outcome.report_text
    assert "booley flow sim --target sim_0 --test=" not in result.outcome.report_text
    assert result.outcome.detail["records"]["sim_0"]["grade"] == "error"
    assert [row["grade"] for row in result.outcome.detail["records"]["sim_0"]["test_runs"]] == [
        "error",
        "error",
    ]
    sim_json = json.loads((invocation / "simulation.json").read_text(encoding="utf-8"))
    assert [row["grade"] for row in sim_json["test_runs"]] == ["error", "error"]

    with open_coverage_point_query(invocation / "coverage.json") as query:
        message = query.metadata.collection["diagnostics"][0]["message"]
    if expect_hint:
        assert "Hint:" in result.outcome.report_text
        assert "Hint:" in message
        assert "flow_options.verilator_options" in message
        assert "-Wno-fatal" in message
        if expect_rule is not None:
            assert f"-Wno-{expect_rule}" in message
    else:
        assert "Hint:" not in result.outcome.report_text
        assert "Hint:" not in message


def test_resumed_coverage_build_failure_recovers_persisted_warning_hint(tmp_path, monkeypatch):
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query

    reports = _prepare_coverage_origin(tmp_path, monkeypatch)
    output = (
        "%Warning-UNOPTFLAT: rtl/counter.sv:4:5: Signal unoptimizable\n"
        "%Error: Exiting due to 2 warning(s)\n"
        "%Error: Command Failed " + ("x" * 1200)
    )

    def checkpoint(actual):
        if actual == "after:build_result":
            raise KeyboardInterrupt("stop after persisted build failure")

    with inject_faults(checkpoint), pytest.raises(KeyboardInterrupt):
        _coverage(tmp_path, _pre_change_execution(output, False, "build"))

    class _NoRebuildExecution(NativeExecution):
        def build(self, request):
            raise AssertionError("resume must recover persisted build failure without rebuilding")

    resumed = _coverage(
        tmp_path,
        _NoRebuildExecution(),
        resume_from=reports / "sim/1/targets/sim_0/simulation.json",
    )
    assert resumed.exit_code == 2
    assert "simulation ERROR" in resumed.outcome.report_text
    assert "-Wno-UNOPTFLAT" in resumed.outcome.report_text
    with open_coverage_point_query(reports / "sim/1/targets/sim_0/coverage.json") as query:
        assert "-Wno-UNOPTFLAT" in query.metadata.collection["diagnostics"][0]["message"]


def _prepare_coverage_origin(tmp_path, monkeypatch, *, skipped=()):
    """Create the two-test coverage Project shared by the interruption fixtures."""
    _pin_revision(monkeypatch, "a" * 40)
    _coverage_project(
        tmp_path,
        monkeypatch,
        f'[sim_0]\ntests = ["reset", "wrap"]\nskip = {json.dumps(list(skipped))}\n',
    )
    return tmp_path / "reports"


def _interrupt_coverage_collection(
    tmp_path,
    monkeypatch,
    *,
    selected=None,
    skipped=(),
    boundary=None,
    no_waivers=False,
    signalled=False,
    report_dir=None,
):
    """Interrupt a coverage run before its collection records a result.

    Without ``boundary`` the interrupt lands inside the executor, leaving the
    aggregate work item ``interrupted``.  With ``"after:manifest_commit"`` it
    lands right after the Manifest is published, leaving the item ``pending``.
    With ``signalled`` the process ends in the executor without unwinding, as a
    SIGTERM does: only the handler's progress abort runs.
    """
    reports = _prepare_coverage_origin(tmp_path, monkeypatch, skipped=skipped)
    reports = report_dir or reports

    class Interrupted(NativeExecution):
        def run(self, request):
            super().run(request)
            if signalled:
                abort_open_progress()
            raise KeyboardInterrupt("simulated process interruption")

    def checkpoint(actual):
        if actual == boundary:
            raise KeyboardInterrupt(f"simulated interruption at {boundary}")

    request = SimRequest(
        target="sim_0",
        test=selected,
        work_dir=tmp_path,
        coverage=True,
        no_waivers=no_waivers,
        report_dir=reports,
    )
    flow = SimulateFlow(coverage_execution=lambda handle, options, _commands: Interrupted())
    with inject_faults(checkpoint if boundary else None), pytest.raises(KeyboardInterrupt):
        flow.execute(request)
    return reports, request


def test_signal_aborted_coverage_progress_stays_terminal(tmp_path, monkeypatch):
    reports, _request = _interrupt_coverage_collection(tmp_path, monkeypatch, signalled=True)
    progress_path = reports / "sim/1/progress.json"
    aborted = progress_path.read_bytes()
    assert json.loads(aborted)["phase"] == "aborted"

    refused = _coverage(tmp_path, resume_from=reports / "sim/1/targets/sim_0/record/manifest.json")
    assert refused.exit_code == 2
    assert progress_path.read_bytes() == aborted
    assert _coverage(tmp_path).exit_code == 0
    progress = json.loads(progress_path.read_text(encoding="utf-8"))
    assert (progress["phase"], progress["pending_targets"]) == ("aborted", ["sim_0"])


def _interrupt_coverage_publication(tmp_path, monkeypatch):
    """Interrupt a coverage run after its collection result committed; return its report root.

    The aggregate work item is complete, so only publication is unfinished.
    """
    reports = _prepare_coverage_origin(tmp_path, monkeypatch)

    def checkpoint(actual):
        if actual == "before:coverage_reference":
            raise KeyboardInterrupt("simulated publication interruption")

    request = SimRequest(target="sim_0", work_dir=tmp_path, coverage=True, report_dir=reports)
    flow = SimulateFlow(coverage_execution=lambda *_args: NativeExecution())
    with inject_faults(checkpoint), pytest.raises(KeyboardInterrupt):
        flow.execute(request)
    return reports


def test_resume_reports_busy_origin_lock(tmp_path, monkeypatch):
    from tests.flows.sim.test_simulation_record_resume_diagnostics import (
        _interrupted_simulation_record,
    )
    from tests.lifecycle_lock_support import held_lifecycle_lock

    reports, manifest, _executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    fail_budget(monkeypatch)

    # Another process holds the lock file of invocation 1.
    with held_lifecycle_lock(reports / "sim/.invocation-1.lock"):
        result = _coverage(tmp_path, resume_from=manifest)

    assert result.exit_code == 2
    assert result.outcome.report_text.startswith("Simulation Record resume origin is busy: ")
    detail = result.outcome.detail
    assert {"manifest_sha256", "completed", "interrupted", "pending"} <= set(detail)
    assert detail["interrupted"]
    assert "memory_admission_warning" not in detail


def _simulation_record_bytes(root):
    return {path: path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("state", ["interrupted", "pending", "completed"])
def test_resume_refuses_every_coverage_record(tmp_path, monkeypatch, state, dry_run):
    from tests.flows.sim.simulation_record_test_support import (
        rewrite_as_pre_cutover_coverage_aggregate,
    )

    reports, _request = _interrupt_coverage_collection(
        tmp_path, monkeypatch, boundary="after:manifest_commit"
    )
    simulation_record = reports / "sim/1/targets/sim_0/record"
    sim_json = reports / "sim/1/targets/sim_0/simulation.json"
    rewrite_as_pre_cutover_coverage_aggregate(sim_json, checkout_root=tmp_path, state=state)
    observed = recovery_of(SimulatorBundleStore(simulation_record))
    items = getattr(observed, state)
    assert len(items) == 1
    tree_before = set(reports.rglob("*"))
    bytes_before = _simulation_record_bytes(simulation_record)
    factory_calls = []

    def factory(*_args):
        factory_calls.append(_args)
        return NativeExecution()

    result = _coverage(tmp_path, factory=factory, resume_from=sim_json, dry_run=dry_run)

    assert result.exit_code == 2
    text = result.outcome.report_text
    assert "booley flow sim --target sim_0 --coverage" in text
    assert "one whole-Target coverage work item" in text
    assert "start a new run" in text
    assert "never resumes" not in text
    assert (f"work item {items[0]} is {state};" in text) is (state != "completed")
    assert factory_calls == []
    assert set(reports.rglob("*")) == tree_before
    assert _simulation_record_bytes(simulation_record) == bytes_before
    assert result.outcome.detail[state] == list(items)


def test_coverage_resume_with_legacy_build_access_names_the_migration(tmp_path, monkeypatch):
    reports, _request = _interrupt_coverage_collection(tmp_path, monkeypatch)
    (tmp_path / ".booley/config/booley.toml").write_text(
        '[flows.sim]\npre_sim_build_access = "legacy-per-test"\n'
    )
    tree_before = set(reports.rglob("*"))
    factory_calls = []

    result = _coverage(
        tmp_path,
        factory=lambda *args: factory_calls.append(args),
        resume_from=reports / "sim/1/targets/sim_0/simulation.json",
    )

    assert result.exit_code == 2
    assert "[flows.sim].pre_sim_build_access" in result.outcome.report_text
    assert "FuseSoC generators" in result.outcome.report_text
    assert factory_calls == []
    assert set(reports.rglob("*")) == tree_before


@pytest.mark.parametrize(
    ("selected", "no_waivers", "root", "expected"),
    [
        pytest.param(("reset",), False, None, ["--test=reset@1", "--coverage"], id="subset"),
        pytest.param(
            None,
            True,
            "my reports",
            ["--coverage", "--no-waivers", "--report-dir"],
            id="default-suite",
        ),
        pytest.param(None, False, "RUNTIME", ["--coverage"], id="runtime-default-root"),
        pytest.param(
            ("wrap@7", "reset"),
            False,
            "my reports",
            ["--test=reset@1", "--test=wrap@7", "--coverage", "--report-dir"],
            id="seeded",
        ),
    ],
)
def test_resume_refusal_command_repeats_the_record(
    tmp_path, monkeypatch, selected, no_waivers, root, expected
):
    from tests.flows.sim.simulation_record_test_support import (
        rewrite_as_pre_cutover_coverage_aggregate,
    )

    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    report_root = tmp_path / (root or ".booley/build/flow-reports")
    if root == "RUNTIME":
        monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "runtime"))
        report_root = tmp_path / "runtime/flow-reports"
    reports, _request = _interrupt_coverage_collection(
        tmp_path, monkeypatch, selected=selected, no_waivers=no_waivers, report_dir=report_root
    )
    manifest = reports / "sim/1/targets/sim_0/simulation.json"
    rewrite_as_pre_cutover_coverage_aggregate(
        manifest, checkout_root=tmp_path, state="interrupted"
    )
    texts = {
        _coverage(tmp_path, resume_from=manifest, dry_run=dry_run).outcome.report_text
        for dry_run in (False, True)
    }
    assert len(texts) == 1
    text = texts.pop()
    line = next(line for line in text.splitlines() if "booley flow sim" in line)
    if expected[-1] == "--report-dir":
        expected = [*expected, str(report_root)]
    assert shlex.split(line) == ["booley", "flow", "sim", "--target", "sim_0", *expected]
    assert "Add the original" not in text
    argv = shlex.split(line)[3:]
    request = adapter_call(SimulateFlow()).parse_args(["--work-dir", str(tmp_path), *argv])
    result = SimulateFlow(coverage_execution=lambda *_args: NativeExecution()).execute(request)
    assert result.exit_code == 0

    def frozen(root_dir, number):
        path = root_dir / f"sim/{number}/targets/sim_0/simulation.json"
        cp = json.loads(path.read_text())["checkpoint"]
        return [run for item in cp["work_items"] for run in item["test_runs"]]

    assert frozen(report_root, 2) == frozen(report_root, 1)


def test_resume_refusal_preserves_corrupt_result_integrity_error(tmp_path, monkeypatch):
    reports = _interrupt_coverage_publication(tmp_path, monkeypatch)
    sim_json = reports / "sim/1/targets/sim_0/simulation.json"
    raw = sim_json.read_bytes()
    sim_json.write_bytes(raw[: len(raw) // 2])

    result = _coverage(tmp_path, resume_from=sim_json)

    assert result.exit_code == 2
    assert result.outcome.report_text.startswith("sim Simulation Record preflight failed:")


def _crash_coverage_publication(tmp_path, monkeypatch, boundary):
    _pin_revision(monkeypatch, "b" * 40)
    _coverage_project(tmp_path, monkeypatch, '[sim_0]\ntests = ["reset", "wrap"]\n')
    armed = True

    def checkpoint(actual):
        nonlocal armed
        if armed and actual == boundary:
            armed = False
            raise OSError(f"injected crash at {boundary}")

    interrupted = _coverage(tmp_path, checkpoint=checkpoint)
    assert interrupted.exit_code == 2
    return tmp_path / "reports/sim/1/targets/sim_0/coverage.json", interrupted


def test_failure_reference_encoding_cannot_mask_original_error(tmp_path, monkeypatch):
    def fail_reference(*_args, **_kwargs):
        raise OSError("injected report reference failure")

    monkeypatch.setattr(
        # No input makes reference encoding fail after the coverage reference checkpoint.
        "booley.flows.sim.record_presentation.report_artifact_reference",  # boundary: no input fails reference encoding
        fail_reference,
    )
    _public, result = _crash_coverage_publication(
        tmp_path, monkeypatch, "after:coverage_reference"
    )

    detail = result.outcome.detail["targets"]["sim_0"]
    assert detail["passed"] is True
    assert detail["simulation"] == "pass"
    assert detail["error"] == "injected crash at after:coverage_reference"
    assert "coverage_record" not in detail


def test_unreadable_publication_evidence_preserves_simulation_truth(tmp_path, monkeypatch):
    def unreadable(*_args, **_kwargs):
        raise OSError("nested coverage evidence unreadable")

    monkeypatch.setattr(
        "booley.flows.sim.record_presentation.open_coverage_sqlite_query", unreadable
    )
    _public, result = _crash_coverage_publication(
        tmp_path, monkeypatch, "before:coverage_reference"
    )

    assert "targets" in result.outcome.detail
    detail = result.outcome.detail["targets"]["sim_0"]
    assert detail["simulation"] == "pass"
    assert detail["passed"] is True
    assert detail["collection"] == "infrastructure_error"
    assert detail["evaluation"] == "not_requested"
    assert [test["name"] for test in detail["tests"]] == ["reset", "wrap"]
    assert "coverage_record" not in detail


def _run_with_retention_reference_failure(monkeypatch, request):
    from booley.flows.sim.coverage_reference import open_coverage_record_reference_query

    calls = []

    def fail_once(public):
        calls.append(public)
        if len(calls) == 1:
            raise OSError("injected retention reference failure")
        return open_coverage_record_reference_query(public)

    with monkeypatch.context() as patch:
        patch.setattr(
            "booley.flows.sim.record_presentation.open_coverage_record_reference_query", fail_once
        )
        return SimulateFlow(coverage_execution=lambda *_args: NativeExecution()).execute(request)


def test_retention_failure_preserves_in_memory_simulation_record_truth(tmp_path, monkeypatch):
    _coverage_project(tmp_path, monkeypatch)

    result = _run_with_retention_reference_failure(
        monkeypatch,
        SimRequest(
            target="sim_0", work_dir=tmp_path, coverage=True, report_dir=tmp_path / "reports"
        ),
    )

    assert result.exit_code == 2
    detail = result.outcome.detail["targets"]["sim_0"]
    assert detail["passed"] is True
    assert detail["simulation"] == "pass"
    assert detail["collection"] == "infrastructure_error"
    assert detail["evaluation"] == "not_requested"
    assert detail["error"] == "injected retention reference failure"
    assert "coverage_record" not in detail
    assert [(test["name"], test["verdict"]) for test in detail["tests"]] == [("reset", "pass")]
    sim_files = list(tmp_path.rglob("simulation.json"))
    assert len(sim_files) == 1
    sim_doc = json.loads(sim_files[0].read_text(encoding="utf-8"))
    assert sim_doc["complete"] is False
    assert "coverage_record" not in sim_doc


def test_coverage_lock_covers_final_flow_report_publication(tmp_path, monkeypatch):
    from pathlib import Path

    from booley.core.file_lock import LockContentionError
    from booley.flows.sim.record_reports import simulation_record_invocation_lock

    _coverage_project(tmp_path, monkeypatch)
    replace = Path.replace
    checked = []

    def check_lock(path, destination):
        if destination.name == "report.json":
            with (
                pytest.raises(LockContentionError),
                simulation_record_invocation_lock(tmp_path / "reports/sim/1"),
            ):
                raise AssertionError("the producer lock must be held")
            checked.append(True)
        return replace(path, destination)

    monkeypatch.setattr(Path, "replace", check_lock)
    result = _coverage(tmp_path)
    assert result.exit_code == 0
    assert checked == [True]


def test_interactive_collection_then_exact_coverage_record_analysis(tmp_path, monkeypatch):
    from booley.specialists.coverage_analyst import CoverageAnalystSpecialist
    from tests.mcp_tools.test_coverage_analyst import Model

    _coverage_project(tmp_path, monkeypatch)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")  # the Sandbox spec hand-off
    result = _coverage(tmp_path)
    assert result.exit_code == 0
    coverage_record = next(tmp_path.rglob("targets/sim_0/coverage.json"))
    model = Model()
    analyst = CoverageAnalystSpecialist(model=model)
    adapter_call(analyst).parse_args(
        ["--work-dir", str(tmp_path), "--record", str(coverage_record)]
    )
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    report = analyst.coverage_analyst(coverage_record).to_dict()
    assert report["$schema"] == "booley.coverage-analysis/v4"
    assert report["observed_evidence"]["coverage_record_manifest"]["$schema"] == (
        "booley.coverage-record/v1"
    )
    assert "points" not in report["observed_evidence"]
    assert report["observed_evidence"]["point_store_sha256"].startswith("sha256:")
    assert report["eligibility"] == "eligible"
    assert len(model.calls) == 1
    prompt = json.loads(model.calls[0].prompt)
    assert "campaign" not in prompt
    assert prompt["coverage_record_reference"]["storage_schema"] == "booley.coverage-record/v1"
    assert prompt["coverage_record_reference"]["point_count"] == 1
    assert "points" not in prompt
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_failed_test_exit_code_is_recorded_per_target_in_progress(tmp_path, monkeypatch):
    _coverage_project(tmp_path, monkeypatch)

    result = _coverage(tmp_path, NativeExecution(verdict="fail"))

    assert result.exit_code == 1
    progress = json.loads((tmp_path / "reports/sim/1/progress.json").read_text())
    assert progress["detail"]["sim_0"]["exit_code"] == 1


# --- #992: --no-waivers -----------------------------------------------------------


def _configure_waiver_directory(root: Path, directory: str) -> None:
    (root / ".booley" / "config" / "booley.toml").write_text(
        f'[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "{directory}"\n'
    )


def _coverage_evaluation_status(reports: Path, selector: str) -> str:
    coverage_record = next(reports.rglob(f"targets/{selector}/coverage.json"))
    with open_coverage_record_reference_query(coverage_record) as resolved:
        return str(resolved.query.metadata.evaluation["status"])


def _finding_codes(outcome) -> list[str]:
    return [item["code"] for item in outcome.detail["findings"]]


def _workload(reports: Path, selector: str) -> dict[str, object]:
    record = next(reports.rglob(f"targets/{selector}/record"))
    manifest = recorded_manifest(SimulatorBundleStore(record))
    return json.loads(canonical_json_bytes(manifest.document))["workload"]


def test_no_waivers_reports_raw(tmp_path, monkeypatch):
    _prepare_sim_custom_project(tmp_path, monkeypatch)
    _configure_waiver_directory(tmp_path, "booley.toml")

    def run(name: str, **options):
        _coverage(
            tmp_path,
            _PassingSplitMetricsExecution(),
            target="sim_custom",
            report_dir=tmp_path / name,
            **options,
        )

    # Control: the same run with waivers applied is blocked by the invalid directory.
    run("control")
    assert _coverage_evaluation_status(tmp_path / "control", "sim_custom") == "blocked"
    run("raw", no_waivers=True)
    assert _coverage_evaluation_status(tmp_path / "raw", "sim_custom") != "blocked"
    assert _workload(tmp_path / "raw", "sim_custom")["no_waivers"] is True
    assert "no_waivers" not in _workload(tmp_path / "control", "sim_custom")


def test_default_coverage_manifest_omits_no_waivers(tmp_path, monkeypatch):
    _coverage_project(tmp_path, monkeypatch)

    def run(name: str, **options):
        result = _coverage(tmp_path, report_dir=tmp_path / name, **options)
        assert result.exit_code == 0, result.outcome
        return _workload(tmp_path / name, "sim_0")

    assert "no_waivers" not in run("default")
    assert run("raw", no_waivers=True)["no_waivers"] is True


def test_absent_waiver_directory_is_evaluated_and_an_invalid_one_blocks(tmp_path, monkeypatch):
    _coverage_project(tmp_path, monkeypatch)
    _configure_waiver_directory(tmp_path, "missing-waivers")

    def run(name: str, **options):
        return _coverage(tmp_path, report_dir=tmp_path / name, **options)

    absent = run("absent")
    assert absent.exit_code == 0
    assert _coverage_evaluation_status(tmp_path / "absent", "sim_0") == "not_requested"
    assert "No waivers found" in absent.outcome.report_text
    assert "missing-waivers" in absent.outcome.report_text

    _configure_waiver_directory(tmp_path, "booley.toml")
    blocked = run("default")
    assert blocked.exit_code == 2
    assert _coverage_evaluation_status(tmp_path / "default", "sim_0") == "blocked"
    assert "evaluation BLOCKED (COV_WAIVER_DIRECTORY_INVALID)" in blocked.outcome.report_text
    assert "--no-waivers" in blocked.outcome.report_text

    raw = run("raw", no_waivers=True)
    assert raw.exit_code == 0
    assert _coverage_evaluation_status(tmp_path / "raw", "sim_0") == "not_requested"


@pytest.mark.parametrize("verdict", ["pass", "fail"])
def test_public_coverage_simulation_record_headline(tmp_path, monkeypatch, verdict):
    reports = _prepare_coverage_origin(tmp_path, monkeypatch)
    runs = []

    class Counted(NativeExecution):
        def run(self, request):
            runs.append(request.test)
            return super().run(request)

    result = SimulateFlow(
        coverage_execution=lambda *_args: Counted(hits=0, verdict=verdict)
    ).execute(SimRequest(target="sim_0", work_dir=tmp_path, coverage=True, report_dir=reports))

    assert tuple(item.name for item in runs) == ("reset", "wrap")
    assert result.outcome.detail["targets"]["sim_0"]["evaluation"] == "not_requested"
    assert result.outcome.detail["targets"]["sim_0"]["simulation"] == verdict
    assert result.exit_code == (1 if verdict == "fail" else 0), result.outcome
    assert not (tmp_path / "state.json").exists()
    report = json.loads((reports / "sim.json").read_text())
    assert "criterion_key" not in report and "criterion_met" not in report


def _coverage_hook_flow_fixture(tmp_path, monkeypatch):
    data = _coverage_project(tmp_path, monkeypatch)
    (data / "config" / "booley.toml").write_text(
        '[flows.sim]\npre_run_commands = ["echo frozen-hook"]\n'
    )
    return SimulateFlow(coverage_execution=_frozen_hook_execution(tmp_path, data, []))


@pytest.mark.parametrize("side", ["before", "after"])
def test_actual_coverage_hook_publication_crash_keeps_only_durable_evidence(
    tmp_path, monkeypatch, side
):
    from tests.flows.sim.test_simulation_record_crash_matrix import (
        _CrashOnce,
        _InjectedProcessDeath,
    )

    crash = _CrashOnce(f"{side}:pre_sim_evidence")
    flow = _coverage_hook_flow_fixture(tmp_path, monkeypatch)
    with inject_faults(crash), pytest.raises(_InjectedProcessDeath):
        flow.execute(
            SimRequest(
                target="sim_0", work_dir=tmp_path, coverage=True, report_dir=tmp_path / "reports"
            )
        )
    assert crash.tripped
    target = tmp_path / "reports/sim/1/targets/sim_0"

    firings = collect_pre_sim_firings(target / "simulation.json")
    assert len(firings) == int(side == "after")
    assert all(f.document["stdout_tail"] == "frozen-hook\n" for f in firings)
    assert not committed_results(SimulatorBundleStore(target / "record"))


def test_coverage_hook_publication_integrity_failure_keeps_error_category(tmp_path, monkeypatch):
    from booley.flows.sim import flow as flow_module
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore
    from booley.flows.sim.record.codec import SimulationRecordIntegrityError

    original = SimulatorBundleStore.publish_pre_sim_evidence
    # The integrity error and its record carrier render the same text; only the type passed here tells them apart.
    failure_outcome = flow_module.coverage_failure_outcome
    categories = []

    def preserve_category(*args, **kwargs):
        categories.append(type(args[1]))
        return failure_outcome(*args, **kwargs)

    # The integrity error and its record carrier render the same text; only the type passed here tells them apart.
    monkeypatch.setattr(
        flow_module, "coverage_failure_outcome", preserve_category
    )  # boundary: spy on the error type passed

    def fail_after_publication(store, directory, ordinal, raw, **kwargs):
        original(store, directory, ordinal, raw, **kwargs)
        raise SimulationRecordIntegrityError("hook publication integrity probe")

    monkeypatch.setattr(SimulatorBundleStore, "publish_pre_sim_evidence", fail_after_publication)
    flow = _coverage_hook_flow_fixture(tmp_path, monkeypatch)
    result = flow.execute(
        SimRequest(
            target="sim_0", work_dir=tmp_path, coverage=True, report_dir=tmp_path / "reports"
        )
    )
    assert result.exit_code == 2
    assert "hook publication integrity probe" in result.outcome.report_text
    assert "collector_error" not in result.outcome.report_text
    assert categories == [SimulationRecordIntegrityError]

    firings = collect_pre_sim_firings(tmp_path / "reports/sim/1/targets/sim_0/simulation.json")
    assert len(firings) == 1
    assert firings[0].document["stdout_tail"] == "frozen-hook\n"
    assert result.outcome.detail["pre_sim_current"] == 1


def _observe_pre_sim_projection(monkeypatch):
    from booley.flows.sim import pre_sim_presentation as flow_module

    reads = {"manifest": 0, "preview": 0}
    # Spies on the bounded preview's readers: the Flow result does not show their read counts.
    artifact = flow_module.report_artifact_reference
    # Spies on the bounded preview's readers: the Flow result does not show their read counts.
    preview = flow_module._pre_sim_preview_record

    def reference(*args, **kwargs):
        reads["manifest"] += int(kwargs["kind"] == "simulation_projection")
        return artifact(*args, **kwargs)

    def record(*args):
        reads["preview"] += 1
        return preview(*args)

    # Spies on the bounded preview's readers: the Flow result does not show their read counts.
    monkeypatch.setattr(
        flow_module, "report_artifact_reference", reference
    )  # boundary: spy on bounded readers
    # Spies on the bounded preview's readers: the Flow result does not show their read counts.
    monkeypatch.setattr(flow_module, "_pre_sim_preview_record", record)
    return reads


def _owned_coverage_hook_request(tmp_path):
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore
    from booley.flows.sim.record.codec import canonical_json_bytes
    from booley.flows.sim.record.planning import finalize_manifest
    from booley.flows.sim.record.store_records import simulation_attempt
    from tests.flows.sim.simulation_record_test_support import (
        _maximum_hook_selection_plan,
        _request,
    )
    from tests.flows.sim.test_endpoint_record_lifecycle import _refresh_hook_workload_identity

    plan, _ = _maximum_hook_selection_plan(("wrap",))
    document = json.loads(canonical_json_bytes(plan.manifest.document))
    document.pop("fingerprints")
    document["target"]["vlnv"] = "acme:demo:counter:1"
    document["workload"]["source_recipe"]["pre_sim_commands"] = ["echo owned-hook"]
    _refresh_hook_workload_identity(document)
    manifest = finalize_manifest(document)
    store = SimulatorBundleStore(tmp_path / "reports/1/targets/sim/record")
    publish_record(store.root, manifest, tmp_path)
    item = manifest.document["work_items"][0]
    request = _request(store, manifest, item, tmp_path, invocation=1, checkpointed=True)
    attempt = simulation_attempt(request)[0]
    request.attempt_published(attempt)
    return request


@pytest.mark.parametrize("side", ["before", "after"])
def test_owned_coverage_sink_crash_preserves_actual_hook_before_adapter_launch(
    tmp_path, monkeypatch, side
):
    from booley.flows.sim.record.coverage_execution import _pre_sim_sink
    from tests.flows.sim.test_simulation_record_crash_matrix import (
        _CrashOnce,
        _InjectedProcessDeath,
    )
    from tests.flows.sim.test_verilator_coverage_execution import (
        _built_coverage,
        _execution_fixture,
        _run_request,
    )

    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        request = _owned_coverage_hook_request(tmp_path)
        assert target.identity == "acme:demo:counter:1#sim"
        monkeypatch.setattr(
            "booley.flows.sim.verilator_coverage_execution.resolve_pre_sim_commands",
            lambda _root: ("echo owned-hook",),
        )
        crash = _CrashOnce(f"{side}:pre_sim_evidence")
        # The crash boundary is inside the executor's hook sink, below the public execution.
        execution.set_pre_sim_evidence_sink(_pre_sim_sink(request))
        with inject_faults(crash), pytest.raises(_InjectedProcessDeath):
            execution.run(_run_request(target, raw_path))
        assert crash.tripped
        assert "run_script" not in captured
        firings = collect_pre_sim_firings(request.bundle_store.root.parent / "simulation.json")
        assert len(firings) == int(side == "after")
        assert all(f.document["stdout_tail"] == "owned-hook\n" for f in firings)
        assert all(f.document["returncode"] == 0 for f in firings)
        assert not committed_results(request.bundle_store)


def test_coverage_next_stage_keeps_returned_target_and_coverage_flag(tmp_path: Path) -> None:
    from booley.flows.sim.coverage_transaction import CoverageProgress, CoverageTargetOutcome
    from booley.flows.sim.live_progress import LiveProgressSink, attempt_scope, install_progress

    path = tmp_path / "progress.json"
    progress = CoverageProgress(tmp_path, ("first", "active"))
    first = CoverageTargetOutcome("first", 0, tmp_path / "coverage.json", {"grade": "pass"})
    sink = LiveProgressSink(path, tmp_path, os.environ.get("BOOLEY_RUN_ID", ""))
    with install_progress(sink):
        progress.checkpoint()
        progress.outcomes.append(first)
        progress.checkpoint()
        with attempt_scope("active"):
            payload = json.loads(path.read_text())
            assert payload["coverage"] is True
            assert payload["completed_targets"] == ["first"]
            assert payload["detail"]["first"] == {"grade": "pass", "exit_code": 0}
            assert payload["active"][0]["target"] == "active"
            assert payload["active"][0]["stage"] == "preparing"
        progress.checkpoint(complete=True, phase="aborted")
    final = json.loads(path.read_text())
    assert "active" not in final
    assert final["detail"]["first"]["grade"] == "pass"


def test_job_report_coverage_metrics_match_coverage_record(tmp_path, monkeypatch):
    _coverage_project(
        tmp_path,
        monkeypatch,
        '[sim_0]\ntests = ["reset"]\n[sim_1]\ntests = ["reset"]\n',
        tools=("verilator", "verilator"),
    )
    reports = tmp_path / "reports"
    result = SimulateFlow(coverage_execution=lambda *_args: _SplitMetricsExecution()).execute(
        SimRequest(target="sim_0,sim_1", work_dir=tmp_path, coverage=True, report_dir=reports)
    )
    assert result.exit_code == 0, result.outcome.report_text
    report = json.loads((reports / "sim/1/report.json").read_text())
    for selector in ("sim_0", "sim_1"):
        assert "  coverage: line 100.0% · branch 0.0% · expression 100.0%" in _target_block(
            result.outcome.report_text, selector
        )
        public_path = _card_path(
            _target_block(result.outcome.report_text, selector), "Coverage Record"
        )
        assert public_path == (reports / f"sim/1/targets/{selector}/coverage.json").resolve()
        assert public_path.is_file()
        detail = report["detail"]["targets"][selector]
        assert "coverage_metrics" in detail
        assert detail["coverage_metrics"] == {
            "line": {"percent": 100.0, "threshold": None, "met": None},
            "branch": {"percent": 0.0, "threshold": None, "met": None},
            "expression": {"percent": 100.0, "threshold": None, "met": None},
        }
        assert detail["simulation"] == "pass" and detail["collection"] == "complete"
        assert detail["evaluation"] == "not_requested"
        assert detail["target"] == selector and detail["abort_remaining"] is False
        assert detail["coverage_record"] and "coverage_overall" not in detail
    assert report["detail"]["targets"]["sim_0"]["coverage_metrics"]["line"]["met"] is None


def test_coverage_analysis_refuses_a_coverage_record_written_by_booley_0_3_0(tmp_path):
    from booley.flows.sim.coverage_analysis_input import (
        CoverageAnalysisError,
        open_coverage_point_query,
    )
    from tests.flows.sim.coverage_record_test_support import rewrite_manifest_as_v4
    from tests.mcp_tools.test_coverage_analyst import persist_coverage_record

    coverage_record_path = persist_coverage_record(tmp_path)
    manifest = json.loads(coverage_record_path.read_text(encoding="utf-8"))
    rewrite_manifest_as_v4(manifest)
    coverage_record_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(CoverageAnalysisError) as error:
        open_coverage_point_query(coverage_record_path)

    message = str(error.value)
    assert "COV_SCHEMA_VERSION_UNSUPPORTED" in message
    assert "booley.coverage-campaign/v4" in message
    assert "older Booley" not in message


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    """Map every path under *root* to its bytes (None for a directory)."""
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


@pytest.mark.parametrize(("failing", "dry_run"), ((None, True), ("sim_1", True), ("sim_1", False)))
def test_coverage_dry_run_previews_each_target_without_admission_or_mutation(
    tmp_path, monkeypatch, capsys, failing, dry_run
):
    """AC1-AC3: a coverage dry run previews per Target; planning errors precede reservation."""
    data = _coverage_project(
        tmp_path,
        monkeypatch,
        '[sim_0]\ntests=["reset"]\n[sim_1]\ntests=["reset"]\n',
        tools=("verilator", "verilator"),
    )
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    factory_calls: list[tuple[object, ...]] = []

    def execution_factory(*args):
        factory_calls.append(args)
        return NativeExecution()

    preview = SimulationExecution.preview

    # Private seam: both Targets of the test Project always plan.
    def preview_or_fail(self, handle, *args):
        if handle.selector == failing:
            raise FuseSocError("broken")
        return preview(self, handle, *args)

    monkeypatch.setattr(  # boundary: the test Project's Targets always plan, so planning cannot fail otherwise
        SimulationExecution, "preview", preview_or_fail
    )
    before = _tree_snapshot(tmp_path)

    result = adapter_call(SimulateFlow(coverage_execution=execution_factory)).execute_cli(
        [
            "--work-dir",
            str(tmp_path),
            "--report-dir",
            str(tmp_path / "reports"),
            "--target",
            "sim_0,sim_1",
            "--coverage",
            *(["--dry-run"] if dry_run else []),
        ]
    )

    if not dry_run:
        assert result.exit_code == 2, result.outcome.report_text
        assert result.outcome.report_text.splitlines()[0] == "sim planning failed: sim_1: broken"
        assert factory_calls == []
        # The refusal publishes its report; no Simulation Record is started.
        assert [path.name for path in (tmp_path / "reports/sim/1").iterdir()] == ["report.json"]
        return
    lines = ["sim_0: 2 pending work item(s)", "sim_1: 2 pending work item(s)"]
    if failing:
        lines[1] = "Dry-run planning failed: sim_1: broken"
        assert result.exit_code == 2, result.outcome.report_text
        assert result.outcome.report_text.splitlines() == lines
        assert result.outcome.detail["aggregate_errors"] == ["sim_1: broken"]
        assert _tree_snapshot(tmp_path) == before
        return
    assert result.exit_code == 0, result.outcome.report_text
    assert result.outcome.report_text.splitlines() == lines
    printed = capsys.readouterr().out
    assert all(line in printed for line in lines)
    detail = result.outcome.detail
    assert [entry["target"]["selector"] for entry in detail["record_preview"]] == [
        "sim_0",
        "sim_1",
    ]
    assert all(entry["work_items"] == 2 for entry in detail["record_preview"])
    assert all(entry["build_variants"] >= 1 for entry in detail["record_preview"])
    assert detail["mutated"] is False
    assert detail["coverage"] is True
    assert factory_calls == []
    assert _tree_snapshot(tmp_path) == before


def _tool_refusal_project(root: Path) -> None:
    project(root, ("verilator", "icarus"))


def _table_refusal_project(root: Path) -> None:
    project(root)
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley/config/booley.toml").write_text("[flows]\nsim = 1")


@pytest.mark.parametrize(
    ("configure", "target", "expected"),
    [
        (_tool_refusal_project, "sim_1", None),
        (_table_refusal_project, "sim_0", "Coverage Preflight"),
    ],
    ids=["unsupported-tool", "invalid-table"],
)
def test_coverage_preflight_refusal_is_unchanged_under_dry_run(
    tmp_path, monkeypatch, configure, target, expected
):
    """AC4: preflight refusals keep exit 2 and message under --dry-run."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    configure(tmp_path)
    if (tmp_path / ".booley").is_dir():
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    before = _tree_snapshot(tmp_path)

    def run(dry_run: bool):
        return SimulateFlow().execute(
            SimRequest(target=target, work_dir=tmp_path, coverage=True, dry_run=dry_run)
        )

    normal, dry = run(False), run(True)

    assert normal.exit_code == dry.exit_code == 2
    assert normal.outcome.report_text == dry.outcome.report_text
    if expected is None:
        assert _finding_codes(normal.outcome) == _finding_codes(dry.outcome) != []
    else:
        assert expected in dry.outcome.report_text
    assert _tree_snapshot(tmp_path) == before


def test_coverage_dry_run_reports_plan_failure_as_error(tmp_path, monkeypatch):
    """A plan that cannot be built after preflight fails the preview with an error."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path, ("verilator", "verilator"))
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    (data / "config" / "tests.toml").write_text('[sim_0]\ntests=["reset"]\n')

    def fail_plan(*_args, **_kwargs):
        raise ValueError("plan went stale")

    # No Project passes preflight and then fails planning, so the planning stage is made to fail.
    monkeypatch.setattr(SimulateFlow, "_coverage_simulation_record_plan", fail_plan)

    result = SimulateFlow().execute(
        SimRequest(target="sim_0", work_dir=tmp_path, coverage=True, dry_run=True)
    )

    assert result.exit_code == 2
    assert result.outcome.report_text == (
        "Simulation Record coverage preview failed: plan went stale"
    )


def test_coverage_progress_stamps_run_identity_and_timestamp(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_RUN_ID", "sim-run-1")
    invocation = tmp_path / "reports/sim/1"
    CoverageProgress(invocation, ("sim_0",)).checkpoint()
    progress = json.loads((invocation / "progress.json").read_text())
    assert progress["run_id"] == "sim-run-1"
    assert progress["timestamp"].endswith("Z")


def test_coverage_progress_rejects_inconsistent_terminal_phase(tmp_path):
    progress = CoverageProgress(tmp_path / "reports/sim/1", ("sim_0",))

    with pytest.raises(ValueError, match="complete and phase disagree"):
        progress.checkpoint(phase="complete")


def _drift_project(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A coverage Project with an RTL source, a testbench source and a dependency core."""
    _coverage_project(root, monkeypatch)
    (root / "tb").mkdir()
    (root / "tb/check.sv").write_bytes(b"module check; endmodule\n")
    (root / "dep.sv").write_bytes(b"module dep; endmodule\n")
    (root / "dep.core").write_bytes(
        b"CAPI=2:\nname: acme:demo:dep:1\nfilesets:\n  rtl:\n"
        b"    files: [dep.sv]\n    file_type: systemVerilogSource\n"
        b"targets:\n  default:\n    filesets: [rtl]\n"
    )
    core = root / "counter.core"
    text = core.read_text(encoding="utf-8").replace(
        "file_type: systemVerilogSource\n",
        "file_type: systemVerilogSource\n    depend: ['acme:demo:dep:1']\n"
        "  tb:\n    files: [tb/check.sv: {tags: [tb]}]\n"
        "    file_type: systemVerilogSource\n",
        1,
    )
    core.write_text(text.replace("filesets: [rtl]", "filesets: [rtl, tb]"), encoding="utf-8")


def _append_comment(path: Path) -> None:
    mark = b"# edited\n" if path.suffix == ".core" else b"// edited\n"
    path.write_bytes(path.read_bytes() + mark)


@pytest.mark.parametrize(
    ("edited", "verdict", "exit_code"),
    [
        pytest.param("rtl/counter.sv", "pass", 0, id="rtl-pass"),
        pytest.param("tb/check.sv", "fail", 1, id="testbench-fail"),
    ],
)
def test_source_edited_while_simulating_keeps_the_coverage_record(
    tmp_path, monkeypatch, edited, verdict, exit_code
):
    _drift_project(tmp_path, monkeypatch)
    original = (tmp_path / edited).read_bytes()

    class EditWhileRunning(NativeExecution):
        def run(self, request):
            if not self.runs:
                _append_comment(tmp_path / edited)
            return super().run(request)

    execution = EditWhileRunning(verdict=verdict)
    result = _coverage(tmp_path, execution)

    assert result.exit_code == exit_code, result.outcome.report_text
    assert execution.runs
    (manifest,) = (tmp_path / "reports").rglob("coverage-record/coverage.json")
    with open_coverage_record_reference_query(
        tmp_path / "reports/sim/1/targets/sim_0/coverage.json"
    ) as resolved:
        metadata = resolved.query.metadata
    closure = {
        item["path"]: item["sha256"]
        for category in ("rtl", "testbench")
        for item in json.loads(manifest.read_text(encoding="utf-8"))["source_closure"][category]
    }
    assert closure[edited] == "sha256:" + hashlib.sha256(original).hexdigest()
    assert coverage_sources(metadata, tmp_path) is None
    (tmp_path / edited).write_bytes(original)
    assert coverage_sources(metadata, tmp_path) is not None


@pytest.mark.parametrize(
    ("when", "edited", "builds"),
    [
        pytest.param("queue", "rtl/counter.sv", 0, id="queue-rtl"),
        pytest.param("compile", "rtl/counter.sv", 1, id="compile-rtl"),
        pytest.param("compile", "counter.core", 1, id="compile-core"),
        pytest.param("compile", "dep.core", 1, id="compile-dep-core"),
    ],
)
def test_source_edited_before_compile_refuses_the_run(tmp_path, monkeypatch, when, edited, builds):
    _drift_project(tmp_path, monkeypatch)
    queued: list[str] = []

    class EditWhileCompiling(NativeExecution):
        def build(self, request):
            if when == "compile":
                _append_comment(tmp_path / edited)
            return super().build(request)

    def edit_in_queue(boundary: str) -> None:
        if when == "queue" and boundary == "before:simulation_attempt" and not queued:
            queued.append(boundary)
            _append_comment(tmp_path / edited)

    execution = EditWhileCompiling()
    result = _coverage(tmp_path, execution, checkpoint=edit_in_queue)

    assert result.exit_code == 2, result.outcome.report_text
    assert execution.runs == [] and execution.builds == builds
    assert not list((tmp_path / "reports").rglob("coverage-record/coverage.json"))
    detail = result.outcome.detail["targets"]["sim_0"]
    assert detail["changed_source"] == edited
    assert (detail["simulation"], detail["passed"]) == ("not_run", None)
    assert detail["collection"] == "infrastructure_error"
    kind = "Target definition" if edited.endswith(".core") else "source"
    assert detail["error"].startswith(f"Coverage {kind} changed after Preflight")
    assert "Rerun" in detail["error"]
