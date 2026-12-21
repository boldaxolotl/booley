"""Public durable resume refusal diagnostics."""

import json
import os
import shlex
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.flows.builtin_cli import parse_request
from booley.flows.sim.execution import SimulationExecution
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record import recover_simulation_checkpoint
from booley.flows.sim.record.codec import canonical_json_bytes
from booley.flows.sim.record.model import SimulationRecordManifest
from booley.flows.sim.record.planning import finalize_manifest, manifest_digest
from booley.flows.sim.record.projection import SIMULATION_CHECKPOINT_SCHEMA
from booley.flows.sim.request import SimRequest
from booley.targets.domain import FuseSocError
from tests.adapter_call_support import adapter_call
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.conftest import require_symlinks
from tests.flows.sim.simulation_record_boundary import (
    PASS_PROCESS,
    Launch,
    run_simulation_record_sim,
)
from tests.flows.sim.simulation_record_test_support import prerequisite_documents
from tests.flows.sim.test_coverage_invocation import project


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _interrupted_simulation_record(
    root,
    monkeypatch,
    *,
    tests_toml='[sim_0]\ntests=["reset", "wrap"]\n',
    booley_toml: str | None = None,
    report_dir: Path | None = None,
):
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setattr("booley.flows.sim.flow.git_full_sha", lambda *_args: "a" * 40)
    monkeypatch.setattr("booley.flows.sim.record.resume.git_full_sha", lambda *_args: "a" * 40)
    project(root)
    core = root / "counter.core"
    core.write_text(
        core.read_text()
        .replace(
            "targets:\n",
            "parameters:\n  WIDTH: {datatype: int, paramtype: vlogparam, default: 1}\ntargets:\n",
        )
        .replace("    filesets: [rtl]", "    parameters: [WIDTH]\n    filesets: [rtl]")
    )
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "tests.toml").write_text(tests_toml, newline="\n")
    if booley_toml is not None:
        (data / "config" / "booley.toml").write_text(booley_toml, newline="\n")
    reports = report_dir or root / "reports"

    executions = []

    def interrupt_execution(_executor, _request):
        executions.append(_request.attempt_id)
        if _request.child_execution_id is None:  # a child lane's attempt is already published
            _executor.prepare_attempt(_request)
        raise KeyboardInterrupt("durable ordinary interruption")

    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.SimulationRecordExecutor.execute",
        interrupt_execution,
    )

    with pytest.raises(KeyboardInterrupt, match="durable ordinary interruption"):
        result = SimulateFlow().execute(
            SimRequest(target="sim_0", work_dir=root, report_dir=reports)
        )
        pytest.fail(str(result.outcome))
    sim_json = reports / "sim/1/targets/sim_0/simulation.json"
    assert recover_simulation_checkpoint(sim_json).interrupted_attempts
    assert (
        json.loads(sim_json.read_text(encoding="utf-8"))["checkpoint"]["planning_disclosures"][0][
            "generated_files"
        ][0]["path"]
        == "src/acme_demo_counter_1/rtl/counter.sv"
    )
    return reports, sim_json, executions


def _resume_until_execution(monkeypatch):
    """Make a resume that reaches execution raise instead of running."""

    def resumed(executor, request):
        if request.child_execution_id is None:  # a child lane's attempt is already published
            executor.prepare_attempt(request)
        raise KeyboardInterrupt("resume reached execution")

    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.SimulationRecordExecutor.execute", resumed
    )


_OWN_SECTION = '[sim_0]\ntests=["reset", "wrap"]\n'


@pytest.mark.parametrize(
    ("tests_toml", "areas"),
    [
        pytest.param(_OWN_SECTION + "# unrelated comment\n", None, id="unrelated-comment"),
        pytest.param('[sim_1]\ntests=["other"]\n' + _OWN_SECTION, None, id="other-target"),
        pytest.param(
            '[sim_0]\ntests=["reset", "wrap", "extra"]\n', ["test suite"], id="test-added"
        ),
        pytest.param(
            _OWN_SECTION + '[sim_0.variants.wrap]\ndefault = "short"\nshort = ["+n=1"]\n',
            ["test suite"],
            id="variant-added",
        ),
        pytest.param('[sim_0]\ntests=["wrap", "reset"]\n', ["test suite"], id="order-changed"),
        pytest.param(_OWN_SECTION + 'skip = ["wrap"]\n', ["test suite"], id="skip-added"),
        pytest.param(_OWN_SECTION + 'env = { FLAVOR = "b" }\n', ["test suite"], id="env-changed"),
    ],
)
def test_resume_compares_only_the_resumed_targets_tests(tmp_path, monkeypatch, tests_toml, areas):
    reports, manifest, executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    (tmp_path / ".booley/config/tests.toml").write_text(tests_toml, newline="\n")
    before = _snapshot(manifest.parent)
    _resume_until_execution(monkeypatch)
    request = SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
    refused = None  # the resume reached execution
    try:
        result = SimulateFlow().execute(request)
    except KeyboardInterrupt:
        pass
    else:
        assert result.exit_code == 2
        refused = result.outcome.detail["mismatches"]
    assert refused == areas
    if areas is not None:
        assert len(executions) == 1
        assert _snapshot(manifest.parent) == before


def test_resume_of_a_default_invocation_record_refuses_tests_added_to_its_target(
    tmp_path, monkeypatch
):
    reports, manifest, executions = _interrupted_simulation_record(
        tmp_path, monkeypatch, tests_toml="# no Tests for sim_0\n"
    )
    (tmp_path / ".booley/config/tests.toml").write_text('[sim_0]\ntests=["reset"]\n', newline="\n")
    before = _snapshot(manifest.parent)
    _resume_until_execution(monkeypatch)

    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
    )

    assert result.exit_code == 2
    assert result.outcome.detail["mismatches"] == ["test suite"]
    # --test cannot name the frozen unnamed run, so the refusal says how to repeat it.
    (command,) = [
        line.strip()
        for line in result.outcome.report_text.splitlines()
        if line.strip().startswith("booley flow sim --target sim_0")
    ]
    rerun = parse_request(SimulateFlow(), shlex.split(command)[3:])
    assert (rerun.test, rerun.seed) == (None, 1)
    assert "remove them from tests.toml first" in result.outcome.report_text
    assert len(executions) == 1
    assert _snapshot(manifest.parent) == before


def _prime_prior_refusal(root, reports, manifest, executions):
    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=root, report_dir=reports)
    )
    assert result.exit_code == 2
    assert len(executions) == 1


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("path", "content", "area", "tests"),
    [
        pytest.param(
            "rtl/counter.sv",
            "module counter; endmodule\n// change\n",
            "source closures",
            None,
            id="source",
        ),
        pytest.param(
            ".booley/config/tests.toml",
            '[sim_0]\ntests=["reset", "wrap", "extra"]\n',
            "test suite",
            ("reset@1", "wrap@1"),
            id="suite",
        ),
        pytest.param(
            ".booley/config/booley.toml",
            '[flows.sim]\nrun_cwd = "runs/{test}"\n',
            "other workload settings",
            None,
            id="other",
        ),
    ],
)
def test_public_resume_refusal_names_the_changed_area_and_a_new_run_command(
    tmp_path, monkeypatch, dry_run, path, content, area, tests
):
    reports, manifest, executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    (tmp_path / path).write_text(content, newline="\n")
    unchanged = reports if dry_run else manifest.parent
    before = _snapshot(unchanged)
    argv = ["--resume-from", str(manifest), "--work-dir", str(tmp_path)]
    argv += ["--report-dir", str(reports), *(["--dry-run"] if dry_run else [])]
    flow = adapter_call(SimulateFlow())
    plain = flow.execute(parse_request(flow, argv))
    assert plain.exit_code == 2
    areas = plain.outcome.detail["mismatches"]
    assert area in areas
    if area == "test suite":
        assert areas == ["test suite"]
    assert not any(entry.startswith("/") for entry in areas)
    assert not {"mismatch_summary", "derived_fingerprint_count"} & set(plain.outcome.detail)
    assert all(entry in plain.outcome.report_text for entry in areas)
    (command,) = [
        line.strip()
        for line in plain.outcome.report_text.splitlines()
        if line.strip().startswith("booley flow sim --target sim_0")
    ]
    rerun = parse_request(SimulateFlow(), shlex.split(command)[3:])
    assert rerun.test == tests
    assert ("whole default suite" in plain.outcome.report_text) is (tests is None)
    assert len(executions) == 1
    assert _snapshot(unchanged) == before


@pytest.mark.parametrize("removed", ["source", "suite"])
def test_missing_input_distinguishes_source_planning_error_from_suite_comparison(
    tmp_path, monkeypatch, removed
):
    reports, manifest, executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    if removed == "source":
        (tmp_path / "rtl/counter.sv").unlink()
    else:
        (tmp_path / ".booley/config/tests.toml").write_text('[sim_0]\ntests=["wrap"]\n')
    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports, dry_run=True)
    )
    assert result.exit_code == 2
    if removed == "source":
        assert result.outcome.report_text == (
            "Simulation Record resume preview failed: Project compile input is not a file: "
            f"{tmp_path / 'rtl/counter.sv'}"
        )
        assert "mismatches" not in result.outcome.detail
        assert "record workload mismatch" not in result.outcome.report_text
    else:
        assert result.outcome.detail["mismatches"] == ["test suite"]
    assert len(executions) == 1


def test_resume_refuses_a_planning_failure_before_its_dry_run(tmp_path, monkeypatch):
    reports, manifest, executions = _interrupted_simulation_record(tmp_path, monkeypatch)

    def fail_preview(*_args):
        raise FuseSocError("broken")

    # Private seam: manifest validation refuses a changed Project before planning can fail.
    monkeypatch.setattr(  # boundary: the planner is the failure under test; a real Project always plans
        SimulationExecution, "preview", fail_preview
    )
    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports, dry_run=True)
    )

    assert result.exit_code == 2
    assert result.outcome.report_text == "sim planning failed: sim_0: broken"
    assert result.outcome.detail["mode"] == "simulate"
    assert len(executions) == 1


def _planned_manifest(sim_json: Path) -> bytes:
    return canonical_json_bytes(recover_simulation_checkpoint(sim_json).plan.document)


def _rewrite_manifest(sim_json: Path, edit):
    """Rewrite the checkpoint's plan fields through *edit* and re-bind its digest."""
    document = json.loads(_planned_manifest(sim_json))
    document.pop("fingerprints")
    edit(document)
    rewritten = finalize_manifest(document)
    envelope = json.loads(sim_json.read_bytes())
    envelope["checkpoint"] |= rewritten.document | {"manifest_sha256": manifest_digest(rewritten)}
    sim_json.write_bytes(canonical_json_bytes(envelope))


def test_legacy_interrupted_simulation_record_new_source_mapping_refuses_before_attempt(
    tmp_path, monkeypatch
):
    reports, manifest, executions = _interrupted_simulation_record(tmp_path, monkeypatch)

    # Rewrite the planned manifest as an older planner wrote it: contract version 1 and no
    # source mapping on the generated files. The attempt directory stays as it was.
    def as_older_planner(document):
        for disclosure in document["planning_disclosures"]:
            disclosure["tool_provenance"]["contract_version"] = "1"
            for entry in disclosure["generated_files"]:
                entry.pop("source_path", None)

    _rewrite_manifest(manifest, as_older_planner)
    document = json.loads(_planned_manifest(manifest))
    assert document["$schema"] == SIMULATION_CHECKPOINT_SCHEMA
    assert "source_path" not in document["planning_disclosures"][0]["generated_files"][0]
    before = _snapshot(manifest.parent)
    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
    )
    assert result.exit_code == 2
    assert len(executions) == 1
    assert "planning disclosures" in result.outcome.detail["mismatches"]
    assert _snapshot(manifest.parent) == before


def test_a_manifest_with_prerequisites_is_refused(tmp_path, monkeypatch):
    reports, manifest, executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    raw = _planned_manifest(manifest)
    stored = SimulationRecordManifest(json.loads(raw))
    linked = Path("targets/sim_0@baseline/record/manifest.json")
    (reports / "sim/1" / linked).parent.mkdir(parents=True)
    (reports / "sim/1" / linked).write_bytes(raw)
    entries = prerequisite_documents(SimpleNamespace(manifest=stored), linked)
    _rewrite_manifest(manifest, lambda document: document.update(prerequisites=entries))
    before = _snapshot(manifest.parent)

    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
    )

    assert result.exit_code == 2
    assert "start a new run" in result.outcome.report_text
    assert len(executions) == 1
    assert _snapshot(manifest.parent) == before


def test_resume_dry_run_lists_the_test_runs_it_runs_again(tmp_path, monkeypatch):
    reports, manifest, _executions = _interrupted_simulation_record(tmp_path, monkeypatch)

    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports, dry_run=True)
    )

    assert result.exit_code == 0
    assert result.outcome.report_text.splitlines()[1:7] == [
        "completed: 0",
        "interrupted: 1",
        "  reset@1",
        "pending: 1",
        "  wrap@1",
        "mismatches: 0",
    ]
    assert not (reports / "sim/2").exists()


@pytest.mark.parametrize("mode", ["failure", "mismatch"])
def test_cli_resume_announces_validated_origin_before_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    _reports, manifest, _executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    destination = tmp_path / "destination reports"
    flow = adapter_call(SimulateFlow())
    witnessed: list[str] = []

    def before_execution(*_args):
        witnessed.append(capsys.readouterr().err)
        assert witnessed == [f"Simulation Record manifest: {manifest.resolve()}\n"]
        assert manifest.is_file()
        raise RuntimeError("resume executor unavailable")

    # Private seam: executing the first item is an observable point after the origin is
    # announced.
    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.SimulationRecordExecutor.execute",
        before_execution,
    )
    if mode == "mismatch":
        (tmp_path / "rtl/counter.sv").write_text("module counter; wire changed; endmodule\n")
    capsys.readouterr()
    result = flow.execute_cli(
        [
            "--quiet",
            "--work-dir",
            str(tmp_path),
            "--report-dir",
            str(destination),
            "--resume-from",
            str(manifest),
        ]
    )
    output = capsys.readouterr()
    assert result.exit_code == 2
    if mode == "mismatch":
        assert witnessed == []
        assert "Simulation Record manifest: " not in output.err
        assert "  manifest: " not in result.outcome.report_text
        assert "source closures" in result.outcome.report_text
        assert "booley flow sim --target sim_0" in result.outcome.report_text
        assert "source closures" in result.outcome.detail["mismatches"]
    else:
        assert len(witnessed) == 1
        assert f"  manifest: {manifest.resolve()}" in result.outcome.report_text
        assert (
            f"  report: {(destination / 'sim/1/report.json').resolve()}"
            in result.outcome.report_text
        )
        assert result.outcome.report_text.count("  manifest:") == 1


_RUN_CWD_TOML = '[flows.sim]\nrun_cwd = "runs/{}/{{attempt}}"\n'


@pytest.mark.parametrize(
    ("planned_default", "resumed_toml", "resumed_default", "run_parent"),
    [
        pytest.param(
            "runs/{attempt}",
            None,
            ".booley/build/sim-runs/{record}/{test}/{attempt}",
            "runs",
            id="default-changed",
        ),
        pytest.param(
            ".booley/build/sim-runs/{record}/{test}/{attempt}",
            None,
            "runs/{attempt}",
            ".booley/build/sim-runs",
            id="default-restored",
        ),
        pytest.param(
            "runs/{attempt}",
            _RUN_CWD_TOML.format("b"),
            "runs/{attempt}",
            None,
            id="configured-changed",
        ),
    ],
)
def test_resume_plans_with_the_recorded_run_directory_unless_run_cwd_is_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    planned_default: str,
    resumed_toml: str | None,
    resumed_default: str,
    run_parent: str | None,
) -> None:
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "tracked.txt").write_text("x", encoding="utf-8")
    commit_all(tmp_path)
    # Simulate a release that changes the default Run View template.
    default = [planned_default]
    configured = resumed_toml is not None
    if not configured:
        require_symlinks(tmp_path)
        monkeypatch.setattr(
            "booley.flows.sim.record.flow_planning.own_run_cwd",  # boundary: simulate a release changing the default template
            lambda _root: default[0],
        )
    flow, targets = SimulateFlow(), {"sim": ["t0", "t1"]}
    files = {".booley/config/booley.toml": _RUN_CWD_TOML.format("a")} if configured else {}

    def interrupt(launch: Launch):
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("interrupted at t1")
        return PASS_PROCESS

    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(
            tmp_path, monkeypatch, targets, interrupt, flow=flow, files=files
        )
    (manifest,) = (tmp_path / "reports").rglob("simulation.json")
    if resumed_toml is not None:
        (tmp_path / ".booley/config/booley.toml").write_text(
            resumed_toml, encoding="utf-8", newline="\n"
        )
    default[0] = resumed_default
    resumed = run_simulation_record_sim(
        tmp_path, monkeypatch, targets, PASS_PROCESS, flow=flow, resume_from=manifest
    )

    if run_parent is None:
        assert resumed.result.exit_code == 2
        assert resumed.launched == []
        assert "record workload mismatch: work items, other workload settings changed" in (
            resumed.result.outcome.report_text
        )
    else:
        assert resumed.result.exit_code == 0, resumed.result.outcome.report_text
        assert resumed.launched == [("sim", ("t1",))]
        run_cwd = Path(resumed.launches[0].work.run_cwd)
        expected = (tmp_path / run_parent).resolve()
        assert run_cwd.is_relative_to(expected)


@pytest.mark.parametrize(
    ("run_cwd", "keep_run_cwd"),
    [(None, True), ("tests/work", True), ("tests/work", False)],
    ids=["own", "literal", "literal-removed-on-resume"],
)
def test_resume_keeps_the_run_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cwd: str | None, keep_run_cwd: bool
) -> None:
    require_symlinks(tmp_path)
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "tests/work").mkdir(parents=True)
    (tmp_path / "tests/work/tracked.txt").write_text("x", encoding="utf-8")
    commit_all(tmp_path)
    cwd_line = f'[flows.sim]\nrun_cwd = "{run_cwd}"\n' if run_cwd else ""
    flow, targets = SimulateFlow(), {"sim": ["t0", "t1"]}
    files = {".booley/config/booley.toml": cwd_line}

    def interrupt(launch: Launch):
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("interrupted at t1")
        return PASS_PROCESS

    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(
            tmp_path, monkeypatch, targets, interrupt, flow=flow, files=files
        )
    (manifest,) = (tmp_path / "reports").rglob("simulation.json")
    resumed_toml = cwd_line if keep_run_cwd else ""
    (tmp_path / ".booley/config/booley.toml").write_text(
        resumed_toml, encoding="utf-8", newline="\n"
    )
    sim_runs = tmp_path / ".booley/build/sim-runs"
    planned = json.loads(manifest.read_text(encoding="utf-8"))["checkpoint"]["workload"]["run_cwd"]
    assert planned["kind"] == "own"
    assert planned.get("cwd") == run_cwd
    assert not any(
        path.is_dir() for path in sim_runs.glob("*/*/*")
    )  # cancelling removed the interrupted attempt's directory
    resumed = run_simulation_record_sim(
        tmp_path, monkeypatch, targets, PASS_PROCESS, flow=flow, resume_from=manifest
    )

    assert resumed.result.exit_code == 0, resumed.result.outcome.report_text
    assert resumed.launched == [("sim", ("t1",))]
    resumed_in = Path(resumed.launches[0].work.run_cwd)
    assert resumed_in.is_relative_to(sim_runs.resolve())
    assert resumed_in.as_posix().endswith(run_cwd or "")
    kept = [path.resolve() for path in sim_runs.glob("*/*/*") if path.is_dir()]
    assert kept == []


@pytest.mark.parametrize("run_cwd", [None, "tests/work"], ids=["unset", "literal"])
def test_resume_keeps_shared_run_directory_frozen_by_symlink_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cwd: str | None
) -> None:
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "tests/work").mkdir(parents=True)
    (tmp_path / "tests/work/tracked.txt").write_bytes(b"x\n")
    commit_all(tmp_path)
    toml = f'[flows.sim]\nrun_cwd = "{run_cwd}"\n' if run_cwd else ""
    flow, targets, real_symlink = SimulateFlow(), {"sim": ["t0", "t1"]}, os.symlink

    def fail_symlink(*_args: object, **_kwargs: object) -> None:
        raise OSError("operation not supported")

    def interrupt(launch: Launch):
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("interrupted at t1")
        return PASS_PROCESS

    monkeypatch.setattr(os, "symlink", fail_symlink)
    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(
            tmp_path,
            monkeypatch,
            targets,
            interrupt,
            flow=flow,
            files={".booley/config/booley.toml": toml},
        )
    (manifest,) = (tmp_path / "reports").rglob("simulation.json")
    assert json.loads(manifest.read_bytes())["checkpoint"]["workload"]["run_cwd"] == {
        "configured": run_cwd or ".",
        "kind": "literal",
        "placeholders": [],
    }
    symlink_calls: list[Path] = []

    def spy_symlink(src: str | Path, dst: str | Path, *args: Any, **kwargs: Any) -> None:
        symlink_calls.append(Path(dst))
        real_symlink(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "symlink", spy_symlink)
    resumed = run_simulation_record_sim(
        tmp_path, monkeypatch, targets, PASS_PROCESS, flow=flow, resume_from=manifest
    )

    assert resumed.result.exit_code == 0, resumed.result.outcome.report_text
    assert resumed.launched == [("sim", ("t1",))]
    assert (
        Path(resumed.launches[0].work.run_cwd).resolve() == (tmp_path / (run_cwd or ".")).resolve()
    )
    assert symlink_calls == []
    assert "warning:" not in resumed.result.outcome.report_text
    assert "warnings" not in resumed.result.outcome.detail["records"]["sim"]


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _rewrite(path: Path, document: object) -> None:
    """Rewrite a sealed document in place; the resume check reads it back."""
    path.chmod(0o600)
    path.write_text(json.dumps(document), encoding="utf-8", newline="\n")


class _PinnedRecord:
    """The paths of an interrupted record whose first Test Run finished on its pinned build."""

    def __init__(self, root: Path, sim_json: Path) -> None:
        self.sim_json = sim_json
        (self.build_result,) = (sim_json.parent / "record").glob(
            "build-variants/*/attempts/*/build-result.json"
        )
        self.generation = _read(self.build_result)["build_generation"]["generation"]
        (self.build_root,) = root.glob(f".booley/build/edalize/sim/*/g/{self.generation}/build")

    def checkpoint(self) -> dict[str, Any]:
        return _read(self.sim_json)

    def first_result(self, document: dict[str, Any]) -> dict[str, Any]:
        return document["checkpoint"]["work_item_states"][0]["result"]


def _mutate_missing_generation(record: _PinnedRecord) -> None:
    record.build_root.parent.rename(record.build_root.parent.with_name("moved"))


def _mutate_rekeyed_generation(record: _PinnedRecord) -> None:
    manifest = record.build_root / ".booley-build-manifest.json"
    manifest.chmod(0o600)
    manifest.write_bytes(manifest.read_bytes() + b" ")


def _mutate_tampered_generation(record: _PinnedRecord) -> None:
    image = record.build_root / "Vtop"
    image.chmod(0o600)
    image.write_bytes(b"tampered image")


def _mutate_pre_pinning_record(record: _PinnedRecord) -> None:
    built = _read(record.build_result)
    del built["build_generation"]
    _rewrite(record.build_result, built)
    document = record.checkpoint()
    document["checkpoint"]["build_generations"] = {}
    del record.first_result(document)["build_generation"]
    record.sim_json.write_text(json.dumps(document), encoding="utf-8", newline="\n")


def _mutate_result_without_generation(record: _PinnedRecord) -> None:
    document = record.checkpoint()
    del record.first_result(document)["build_generation"]
    record.sim_json.write_text(json.dumps(document), encoding="utf-8", newline="\n")


def _mutate_result_on_other_generation(record: _PinnedRecord) -> None:
    document = record.checkpoint()
    record.first_result(document)["build_generation"]["generation"] = "fedcba9876543210"
    record.sim_json.write_text(json.dumps(document), encoding="utf-8", newline="\n")


def _mutate_checkpoint_generation_differs(record: _PinnedRecord) -> None:
    document = record.checkpoint()
    (variant,) = document["checkpoint"]["build_generations"]
    document["checkpoint"]["build_generations"][variant]["generation"] = "fedcba9876543210"
    record.sim_json.write_text(json.dumps(document), encoding="utf-8", newline="\n")


def _mutate_build_record_missing(record: _PinnedRecord) -> None:
    shutil.rmtree(record.build_result.parent)


def _mutate_built_twice(record: _PinnedRecord) -> None:
    attempt = record.build_result.parent
    shutil.copytree(attempt, attempt.with_name("0002-copy"))


_RESUME_REFUSALS = {
    "missing-generation": (_mutate_missing_generation, "is missing", False),
    "rekeyed-generation": (
        _mutate_rekeyed_generation,
        "has a different build identity key",
        False,
    ),
    "tampered-generation": (_mutate_tampered_generation, "pinned build artifact changed", False),
    "pre-pinning-record": (_mutate_pre_pinning_record, "records no build generation", False),
    "result-without-generation": (
        _mutate_result_without_generation,
        "finished results record no build generation",
        False,
    ),
    "result-on-other-generation": (
        _mutate_result_on_other_generation,
        "ran on a different build generation",
        False,
    ),
    "checkpoint-generation-differs": (
        _mutate_checkpoint_generation_differs,
        "records a different build generation",
        False,
    ),
    "build-record-missing": (_mutate_build_record_missing, "no longer holds", False),
    "built-twice": (_mutate_built_twice, "multiple settled shared builds", False),
    "dry-run-missing-generation": (_mutate_missing_generation, "is missing", True),
    "dry-run-result-on-other-generation": (
        _mutate_result_on_other_generation,
        "ran on a different build generation",
        True,
    ),
}


@pytest.mark.skipif(os.name == "nt", reason="the mutations need POSIX write bits")
@pytest.mark.parametrize("scenario", list(_RESUME_REFUSALS))
def test_resume_refuses_when_the_pinned_build_cannot_be_reused(
    tmp_path, monkeypatch, scenario
) -> None:
    mutate, expected, dry_run = _RESUME_REFUSALS[scenario]
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "tracked.txt").write_bytes(b"x\n")
    commit_all(tmp_path)
    flow, targets = SimulateFlow(), {"sim": ["t0", "t1"]}

    def interrupt(launch: Launch):
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("stop on second test")
        return PASS_PROCESS

    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(tmp_path, monkeypatch, targets, interrupt, flow=flow)
    (sim_json,) = (tmp_path / "reports").rglob("simulation.json")
    record = _PinnedRecord(tmp_path, sim_json)
    mutate(record)
    frozen = sim_json.read_bytes()
    builds = len(list((sim_json.parent / "record").rglob("build-result.json")))

    resumed = run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        targets,
        PASS_PROCESS,
        flow=flow,
        resume_from=sim_json,
        dry_run=dry_run,
    )

    report = resumed.result.outcome.report_text
    assert resumed.result.exit_code == 2, report
    assert expected in report
    assert "Start a new run instead" in report
    assert "booley flow sim --target sim" in report
    assert resumed.launches == []
    assert sim_json.read_bytes() == frozen
    assert len(list((sim_json.parent / "record").rglob("build-result.json"))) == builds


@pytest.mark.skipif(os.name == "nt", reason="the mutations need POSIX write bits")
@pytest.mark.parametrize("dry_run", [False, True])
def test_resume_reports_a_changed_suite_before_a_missing_pinned_build(
    tmp_path, monkeypatch, dry_run
) -> None:
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "tracked.txt").write_bytes(b"x\n")
    commit_all(tmp_path)
    flow, targets = SimulateFlow(), {"sim": ["t0", "t1"]}

    def interrupt(launch: Launch):
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("stop on second test")
        return PASS_PROCESS

    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(tmp_path, monkeypatch, targets, interrupt, flow=flow)
    (sim_json,) = (tmp_path / "reports").rglob("simulation.json")
    _mutate_missing_generation(_PinnedRecord(tmp_path, sim_json))

    resumed = run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"sim": ["t0", "t1", "t2"]},
        PASS_PROCESS,
        flow=flow,
        resume_from=sim_json,
        dry_run=dry_run,
    )

    report = resumed.result.outcome.report_text
    assert resumed.result.exit_code == 2, report
    assert "test suite" in report
    assert "is missing" not in report


def _unit_resume_inputs(states: list[str]) -> tuple[Any, Any]:
    """A manifest and checkpoint recovery of one variant whose work items have *states*."""
    items = [
        {"work_item_id": f"w{index}", "build_variant_id": "v"} for index, _ in enumerate(states)
    ]
    recovery_items = [
        SimpleNamespace(work_item_id=f"w{index}", state=state, result={"bundle_id": None})
        for index, state in enumerate(states)
    ]
    manifest = SimpleNamespace(document={"work_items": items})
    return manifest, SimpleNamespace(items=recovery_items, document={})


@pytest.mark.parametrize(
    ("states", "recovered"),
    [
        (["complete", "pending"], None),  # never built: the resume builds it once
        (
            ["complete", "pending"],
            SimpleNamespace(bundle=None),
        ),  # a design failure launches nothing
        (["complete", "complete"], None),  # nothing left to launch
    ],
    ids=["never-built", "design-failure", "finished"],
)
def test_resume_accepts_variants_with_no_build_to_reuse(states, recovered) -> None:
    from booley.flows.sim.execution.record_executor import verify_resumed_builds

    manifest, recovery = _unit_resume_inputs(states)
    asked: list[str] = []

    def recover(variant: str, invocation: object) -> Any:
        asked.append(variant)
        return recovered

    store = SimpleNamespace(recover_shared_build=recover)
    verify_resumed_builds(store, manifest, recovery, pinned_root=lambda _generation: Path())  # type: ignore[arg-type]
    assert asked == ([] if states == ["complete", "complete"] else ["v"])
