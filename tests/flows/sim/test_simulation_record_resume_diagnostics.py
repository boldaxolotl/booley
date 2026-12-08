"""Public durable resume refusal diagnostics and immutable attempt evidence."""

import json
import os
import shlex
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.flows.builtin_cli import parse_request
from booley.flows.sim.execution import SimulationExecution
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record.codec import canonical_json_bytes, decode_simulation_record_manifest
from booley.flows.sim.record.planning import finalize_manifest, manifest_digest
from booley.flows.sim.request import SimRequest
from booley.fusesoc import fusesoc_registry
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
    data.mkdir()
    (data / "tests.toml").write_text(tests_toml, newline="\n")
    if booley_toml is not None:
        (data / "booley.toml").write_text(booley_toml, newline="\n")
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
    record_dir = sim_json.parent / "record"
    assert list(record_dir.rglob("attempt.json"))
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


def test_resume_accepts_attempts_recorded_with_the_diagnostic_policy(tmp_path, monkeypatch):
    reports, manifest, _executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    old = sorted(manifest.parent.rglob("attempt.json"))
    for path in old:  # the policy shape every Booley before this change wrote
        document = json.loads(path.read_bytes())
        document["policy"]["diagnostic"] = True
        path.write_bytes(canonical_json_bytes(document))
    before = {path: path.read_bytes() for path in old}

    _resume_until_execution(monkeypatch)
    with pytest.raises(KeyboardInterrupt, match="resume reached execution"):
        SimulateFlow().execute(
            SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
        )

    assert {path: path.read_bytes() for path in old} == before
    new = [path for path in manifest.parent.rglob("attempt.json") if path not in before]
    assert new
    assert all("diagnostic" not in json.loads(path.read_bytes())["policy"] for path in new)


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
    (tmp_path / ".booley/tests.toml").write_text(tests_toml, newline="\n")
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
    (tmp_path / ".booley/tests.toml").write_text('[sim_0]\ntests=["reset"]\n', newline="\n")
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
            ".booley/tests.toml",
            '[sim_0]\ntests=["reset", "wrap", "extra"]\n',
            "test suite",
            ("reset@1", "wrap@1"),
            id="suite",
        ),
        pytest.param(
            ".booley/booley.toml",
            '[flows.sim]\npre_sim_build_access = "legacy-per-test"\n',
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
    results = []
    for extra in ([], ["--verbose"]):
        flow = SimulateFlow()
        results.append(flow.execute(parse_request(flow, [*argv, *extra])))

    plain, verbose = results
    assert plain.exit_code == verbose.exit_code == 2
    # Each real resume publishes its own invocation, named only on the report.json line.
    first, second = (
        [line for line in r.outcome.report_text.splitlines() if "report.json" not in line]
        for r in results
    )
    assert first == second
    assert plain.outcome.detail == verbose.outcome.detail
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
        (tmp_path / ".booley/tests.toml").write_text('[sim_0]\ntests=["wrap"]\n')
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
        raise fusesoc_registry.FuseSocError("broken")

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


def _rewrite_manifest(sim_json: Path, edit):
    """Rewrite the planned manifest through *edit* and re-bind checkpoint and interrupted attempts."""
    manifest = sim_json.parent / "record" / "manifest.json"
    document = json.loads(manifest.read_bytes())
    document.pop("fingerprints")
    edit(document)
    rewritten = finalize_manifest(document)
    manifest.write_bytes(rewritten.canonical_bytes())
    digest = manifest_digest(rewritten)
    # Keep simulation.json checkpoint in sync with the rewritten manifest.
    envelope = json.loads(sim_json.read_bytes())
    old_cp = envelope["checkpoint"]
    old_by_id = {item["work_item_id"]: item for item in old_cp["work_items"]}
    new_cp = {**json.loads(rewritten.canonical_bytes()), "$schema": old_cp["$schema"]}
    new_cp["manifest_sha256"] = digest
    new_cp["checkout_root"] = old_cp["checkout_root"]
    new_cp["coverage_reference"] = old_cp["coverage_reference"]
    new_cp["work_items"] = [
        item
        | {
            k: old_by_id.get(item["work_item_id"], {}).get(
                k, "pending" if k == "state" else (0 if k == "attempt_count" else None)
            )
            for k in ("state", "attempt_count", "active_attempt", "result")
        }
        for item in new_cp["work_items"]
    ]
    envelope["checkpoint"] = new_cp
    sim_json.write_bytes(canonical_json_bytes(envelope))
    # The interrupted attempt names the manifest it started under; re-bind it to the rewrite.
    for attempt in manifest.parent.rglob("attempt.json"):
        record = json.loads(attempt.read_bytes())
        record["manifest_sha256"] = digest
        record["workload_sha256"] = rewritten.document["fingerprints"]["workload_sha256"]
        attempt.write_bytes(canonical_json_bytes(record))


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
    document = json.loads((manifest.parent / "record" / "manifest.json").read_bytes())
    assert document["$schema"] == "booley.simulation-record-manifest/v1"
    assert "source_path" not in document["planning_disclosures"][0]["generated_files"][0]
    before = _snapshot(manifest.parent)
    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
    )
    assert result.exit_code == 2
    assert len(executions) == 1
    assert "planning disclosures" in result.outcome.detail["mismatches"]
    assert _snapshot(manifest.parent) == before


@pytest.mark.parametrize(
    ("case", "areas"),
    [
        ("registered-unchanged", None),
        ("registered-comment", ["test suite"]),
        ("unnamed-tests-added", ["test suite"]),
    ],
)
def test_legacy_record_resumes_only_against_an_unchanged_suite(tmp_path, monkeypatch, case, areas):
    unnamed = case == "unnamed-tests-added"
    reports, manifest, executions = _interrupted_simulation_record(
        tmp_path, monkeypatch, **({"tests_toml": "# no Tests for sim_0\n"} if unnamed else {})
    )
    _rewrite_manifest(manifest, lambda document: document["required_suite"].pop("target_tests"))
    path = tmp_path / ".booley/tests.toml"
    if unnamed:
        path.write_text('[sim_0]\ntests=["reset"]\n', newline="\n")
    elif case == "registered-comment":
        path.write_text(path.read_text() + "# comment\n", newline="\n")
    before = _snapshot(manifest.parent)
    _resume_until_execution(monkeypatch)
    request = SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
    if areas is None:
        with pytest.raises(KeyboardInterrupt, match="resume reached execution"):
            SimulateFlow().execute(request)
        return
    result = SimulateFlow().execute(request)
    assert result.exit_code == 2
    assert result.outcome.detail["mismatches"] == areas
    assert len(executions) == 1
    assert _snapshot(manifest.parent) == before


def test_a_manifest_with_prerequisites_is_refused(tmp_path, monkeypatch):
    reports, manifest, executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    record_manifest = manifest.parent / "record" / "manifest.json"
    stored = decode_simulation_record_manifest(record_manifest.read_bytes())
    linked = Path("targets/sim_0@baseline/record/manifest.json")
    (reports / "sim/1" / linked).parent.mkdir(parents=True)
    (reports / "sim/1" / linked).write_bytes(record_manifest.read_bytes())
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


_WORK_DIR_NOTICE = "booley: --work-dir is deprecated; use --project instead (removal after one compatibility release)\n"


@pytest.mark.parametrize("mode", ["failure", "mismatch"])
def test_cli_resume_announces_validated_origin_before_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    _reports, manifest, _executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    destination = tmp_path / "destination reports"
    flow = SimulateFlow()
    witnessed: list[str] = []

    def before_execution(*_args):
        witnessed.append(capsys.readouterr().err)
        assert witnessed == [
            _WORK_DIR_NOTICE + f"Simulation Record manifest: {manifest.resolve()}\n"
        ]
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
            ".booley/.runtime/sim-runs/{record}/{test}/{attempt}",
            "runs",
            id="default-changed",
        ),
        pytest.param(
            ".booley/.runtime/sim-runs/{record}/{test}/{attempt}",
            None,
            "runs/{attempt}",
            ".booley/.runtime/sim-runs",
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
    files = {".booley/booley.toml": _RUN_CWD_TOML.format("a")} if configured else {}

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
        (tmp_path / ".booley/booley.toml").write_text(resumed_toml, encoding="utf-8", newline="\n")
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
    files = {".booley/booley.toml": cwd_line}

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
    (tmp_path / ".booley/booley.toml").write_text(resumed_toml, encoding="utf-8", newline="\n")
    sim_runs = tmp_path / ".booley/.runtime/sim-runs"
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
    assert kept == ([] if run_cwd else [resumed_in])  # nothing is kept when run_cwd is set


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
            files={".booley/booley.toml": toml},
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
