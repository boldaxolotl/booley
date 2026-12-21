"""--deep fail-path self-test must run on the BUILTIN flow.

The QA-4/QA-5 fixture mechanism was gated `is_project_native`, so a builtin
project's conventional fail-path fixtures silently never ran. This was found
by the C910 re-port gate, where doctor --deep reported green without ever
proving the fail path. The gate is now backend-agnostic: only a disabled Flow
(enabled = false) skips.

Every test here is a whole deep Doctor run on the shared fixture Project; the
Flow launches are the answered boundary.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.core import doctor_selftest
from booley.harness import doctor_deep as deep
from tests.harness.doctor_host_support import serve_healthy_doctor_host
from tests.harness.doctor_run_support import (
    doctor_report_dir,
    git_init,
    run_doctor,
    script_flow,
    write_bad_overlay,
    write_project,
)


def _simulation_failure_report(target="sim_fast", test="smoke", variant=None):
    name = test + (f"+{variant}" if variant else "") + "@1" if test else None
    return {
        "$schema": "booley.simulation-report/v3",
        "flow": "sim",
        "exit_code": 1,
        "detail": {
            "records": {
                target: {
                    "complete": True,
                    "build_stage": [],
                    "test_run_total": 1,
                    "test_runs_truncated": False,
                    "observation_total": 1,
                    "observations_truncated": False,
                    "test_runs": [
                        {
                            "name": name,
                            "test": test,
                            "variant": variant,
                            "seed": 1,
                            "args": [],
                            "env": {},
                            "fingerprint": "sha256:" + "a" * 64,
                            "grade": "fail",
                        }
                    ],
                    "observations": [
                        {
                            "test": test,
                            "execution": "completed",
                            "failure_class": "design",
                            "functional": "fail",
                            "assertions": "clean",
                            "detail": {"reason": ""},
                        }
                    ],
                }
            }
        },
    }


def _write_sim_bad_report(cmd, *, project=None):
    # Host transports render container paths; use the owning Project when supplied.
    root = (
        doctor_report_dir(project.booley_dir, cmd)
        if project
        else Path(cmd[cmd.index("--report-dir") + 1])
    )
    target = cmd[cmd.index("--target") + 1]
    test = cmd[cmd.index("--test") + 1] if "--test" in cmd else None
    root.mkdir(parents=True, exist_ok=True)
    (root / "sim.json").write_text(json.dumps(_simulation_failure_report(target, test)))


def _evidence_mutations(report, simulation_record, observation):
    return {
        "incomplete": (simulation_record, "complete", False),
        "wrong-exit": (report, "exit_code", 0),
        "wrong-flow": (report, "flow", "lint"),
        "wrong-schema": (report, "$schema", "booley.simulation-report/v2"),
        "truncated": (simulation_record, "observations_truncated", True),
        "rows-truncated": (simulation_record, "test_runs_truncated", True),
        "wrong-count": (simulation_record, "test_run_total", 2),
        "wrong-observation-count": (simulation_record, "observation_total", 2),
        "bool-count": (simulation_record, "test_run_total", True),
        "mismatched-pair": (observation, "test", "other"),
        "timeout": (observation, "execution", "timed_out"),
        "crash": (observation, "execution", "crashed"),
        "infra": (observation, "failure_class", "infrastructure"),
        "inconclusive": (observation, "functional", "inconclusive"),
        "nonfailing-row": (simulation_record["test_runs"][0], "grade", "pass"),
        "build-stage": (simulation_record, "build_stage", [{"failure_class": "infrastructure"}]),
        "wrong-variant": (simulation_record["test_runs"][0], "variant", "other"),
        "wrong-name": (simulation_record["test_runs"][0], "name", "other@1"),
        "malformed-detail": (report, "detail", []),
        "malformed-row": (simulation_record, "test_runs", [42]),
        "malformed-observation": (simulation_record, "observations", [42]),
    }


def _evidence_case(kind):
    report = _simulation_failure_report()
    simulation_record = report["detail"]["records"]["sim_fast"]
    observation = simulation_record["observations"][0]
    changes = _evidence_mutations(report, simulation_record, observation)
    if kind in changes:
        owner, key, value = changes[kind]
        owner[key] = value
    elif kind == "missing-rows":
        del simulation_record["test_runs"]
    elif kind == "wrong-target":
        report["detail"]["records"]["other"] = report["detail"]["records"].pop("sim_fast")
    elif kind == "wrong-test":
        simulation_record["test_runs"][0]["test"] = observation["test"] = "other"
    elif kind == "build-failed":
        observation.update(
            execution="blocked_by_build",
            failure_class="design",
            functional="not_run",
            detail={"reason": "%Error: stale ports"},
        )
    elif kind == "unpaired-failures":
        second_row = dict(simulation_record["test_runs"][0], grade="pass")
        second_observation = dict(observation)
        observation["functional"] = "pass"
        simulation_record["test_runs"].append(second_row)
        simulation_record["observations"].append(second_observation)
        simulation_record.update(test_run_total=2, observation_total=2)
    elif kind == "dirty-assertions":
        observation.update(functional="pass", assertions="dirty")
    elif kind == "retired-records-field":
        report["detail"]["campaigns"] = report["detail"].pop("records")
    return report


def _setup(
    tmp_path,
    monkeypatch,
    *,
    tests='["smoke", "full"]',
    variants="",
    overlay=True,
    sim_enabled=True,
):
    """A healthy whole-run Project; *tests* is the `sim_fast` list `tests.toml` selects from."""
    git_init(tmp_path)
    booley_dir = write_project(tmp_path)
    serve_healthy_doctor_host(monkeypatch, tmp_path)
    if tests is not None:
        text = f"[sim_fast]\ntests = {tests}\n{variants}"
        (booley_dir / "config" / "tests.toml").write_text(text, encoding="utf-8")
    if overlay:
        write_bad_overlay(booley_dir)
    if not sim_enabled:
        config = booley_dir / "config" / "booley.toml"
        text = config.read_text(encoding="utf-8")
        config.write_text(
            text.replace("[flows.sim]", "[flows.sim]\nenabled = false"), encoding="utf-8"
        )
    return booley_dir


def _earlier_report_path(booley_dir):
    """The bad case's report that an ended earlier Doctor run left."""
    folder = booley_dir / "build/doctor/checks/sim.sim_fast+selftest-bad/0123456789ab"
    return folder / "flow-reports" / "sim.json"


def _deep_run(booley_dir, monkeypatch, on_bad=None, *, lint_bad_exit=1, lint_smoke=None):
    """Run a whole deep Doctor, answering each self-test launch by kind.

    A good case exits 0; the lint bad case exits *lint_bad_exit*; the sim bad case exits 1
    after ``on_bad(argv, report_path)`` (by default the accepted failure report). Returns the result and one ``(flow, kind, argv, prior)`` per
    launch, *prior* being whether an earlier run's sim report existed when it started.
    *lint_smoke(argv)* answers the lint deep check (a launch without the kind variable; it
    is recorded with kind None) instead of the healthy host fake.
    """
    earlier = _earlier_report_path(booley_dir)
    launches = []

    def answer(argv, env):
        kind = env.get(doctor_selftest.INTERNAL_KIND_ENV)
        flow = "sim" if "booley.flows.sim" in argv else "lint"
        if kind is None:
            if flow == "lint" and lint_smoke is not None:
                launches.append((flow, None, argv, earlier.exists()))
                return lint_smoke(argv)
            return None
        launches.append((flow, kind, argv, earlier.exists()))
        if kind == "bad" and flow == "sim":
            report = doctor_report_dir(booley_dir, argv) / "sim.json"
            report.parent.mkdir(parents=True, exist_ok=True)
            (on_bad or _accepted_report)(argv, report)
        if kind == "good":
            code = 0
        else:
            code = lint_bad_exit if flow == "lint" else 1
        return subprocess.CompletedProcess(argv, code, "", "")

    def _accepted_report(argv, _report):
        _write_sim_bad_report(argv, project=SimpleNamespace(booley_dir=booley_dir))

    script_flow(monkeypatch, "sim", answer)
    script_flow(monkeypatch, "lint", answer)
    result = run_doctor(booley_dir.parent, deep=True, record_clean=True)
    return result, launches


def _reasons(booley_dir):
    return deep.load_deep_record(booley_dir).reasons


def _sim_rows(result):
    return [
        (f.severity.value, f.check_id)
        for f in result.findings
        if "sim self-test" in f.message or "sim fail-path" in f.message
    ]


_KINDS = [
    "behavioral",
    "dirty-assertions",
    "build-failed",
    "malformed",
    "scalar",
    "incomplete",
    "wrong-exit",
    "wrong-flow",
    "wrong-schema",
    "truncated",
    "rows-truncated",
    "wrong-count",
    "wrong-observation-count",
    "bool-count",
    "mismatched-pair",
    "timeout",
    "crash",
    "infra",
    "inconclusive",
    "nonfailing-row",
    "build-stage",
    "missing-rows",
    "wrong-target",
    "wrong-test",
    "wrong-variant",
    "wrong-name",
    "malformed-detail",
    "malformed-row",
    "malformed-observation",
    "unpaired-failures",
    "retired-records-field",
    "stale",
    "missing-waived",
]
_ACCEPTED = {"behavioral", "dirty-assertions"}
_UNVALIDATED = ("warn", "flow.selftest-evidence-unvalidated")


@pytest.mark.parametrize("kind", _KINDS)
def test_sim_bad_case_requires_its_own_behavioral_failure(tmp_path, monkeypatch, capsys, kind):
    """The bad case passes only on its own selected behavioral failure, never a stale report."""
    booley_dir = _setup(tmp_path, monkeypatch)
    earlier = _earlier_report_path(booley_dir)
    earlier.parent.mkdir(parents=True)
    earlier.write_text(json.dumps(_simulation_failure_report()))
    if kind == "missing-waived":
        (booley_dir / "config" / "doctor-waivers.toml").write_text(
            'version=1\n[[waiver]]\ncheck="flow.selftest-evidence-unvalidated"\n'
            'reason="Reviewed exclusion"\npermanent=true\n'
        )

    def on_bad(_argv, path):
        if kind in {"stale", "missing-waived"}:
            return  # the Flow leaves no report behind
        text = (
            "{"
            if kind == "malformed"
            else json.dumps(42 if kind == "scalar" else _evidence_case(kind))
        )
        path.write_text(text)

    result, launches = _deep_run(booley_dir, monkeypatch, on_bad)
    launches = [launch for launch in launches if launch[0] == "sim"]

    good = ("pass", None)
    bad = {
        "build-failed": ("warn", "flow.selftest-overlay-build-failed"),
        "behavioral": ("pass", None),
        "dirty-assertions": ("pass", None),
        "missing-waived": ("waived", "flow.selftest-evidence-unvalidated"),
    }.get(kind, _UNVALIDATED)
    rows = _sim_rows(result)
    assert rows[0] == good
    assert rows[1:] == [bad]
    assert [(flow, case) for flow, case, _argv, _prior in launches] == [
        ("sim", "good"),
        ("sim", "bad"),
    ]
    # The earlier run's report is gone before the bad case runs.
    assert [prior for _flow, case, _argv, prior in launches if case == "bad"] == [False]
    # Graded without a FAIL, after its Simulation Record was read: no folder is left.
    [bad_argv] = [argv for _flow, case, argv, _prior in launches if case == "bad"]
    assert not doctor_report_dir(booley_dir, bad_argv).parent.parent.exists()
    assert ("sim.selftest.bad" in _reasons(booley_dir)) is (kind not in _ACCEPTED)
    assert result.counts["waived"] == int(kind == "missing-waived")
    if kind == "build-failed":
        output = capsys.readouterr().out
        assert str((booley_dir / "config" / "selftest/sim/bad-overlay").resolve()) in output
        assert "%Error: stale ports" in output
    if kind == "behavioral":
        tests = [argv[argv.index("--test") + 1] for _flow, _kind, argv, _prior in launches]
        assert tests == ["smoke", "smoke"]


@pytest.mark.parametrize("test", [None, "discovered_cocotb"], ids=["no-test", "discovered-test"])
def test_sim_bad_case_accepts_the_unselected_test_identity(tmp_path, monkeypatch, test):
    """Without a selected Test the bad case grades whichever Test the Flow discovered."""
    booley_dir = _setup(tmp_path, monkeypatch, tests=None)

    def on_bad(_argv, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_simulation_failure_report(test=test)))

    result, launches = _deep_run(booley_dir, monkeypatch, on_bad)
    launches = [launch for launch in launches if launch[0] == "sim"]

    assert _sim_rows(result) == [("pass", None), ("pass", None)]
    assert all("--test" not in argv for _flow, _kind, argv, _prior in launches)
    assert "sim.selftest.bad" not in _reasons(booley_dir)


_DEFAULT_VARIANT = '[sim_fast.variants.hello_world]\ndefault = "plain"\nplain = []\n'


@pytest.mark.parametrize(
    ("declared", "variants", "selector", "variant", "accepted"),
    [
        ("cocotb_test", "", "cocotb_test", None, True),
        ("hello_world", "", "hello_world", "fast", False),
        ("hello_world", _DEFAULT_VARIANT, "hello_world+plain", "plain", True),
    ],
    ids=["test", "variant-not-selected", "default-variant"],
)
def test_sim_bad_case_grades_the_selected_test_and_variant(
    tmp_path, monkeypatch, declared, variants, selector, variant, accepted
):
    """The bad case is graded on the run carrying the selected Test and its Variant."""
    booley_dir = _setup(tmp_path, monkeypatch, tests=json.dumps([declared]), variants=variants)

    def on_bad(_argv, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_simulation_failure_report(test=declared, variant=variant)))

    result, launches = _deep_run(booley_dir, monkeypatch, on_bad)
    launches = [launch for launch in launches if launch[0] == "sim"]

    assert [argv[argv.index("--test") + 1] for _f, _k, argv, _p in launches] == [selector] * 2
    assert _sim_rows(result)[1:] == [("pass", None) if accepted else _UNVALIDATED]
    assert ("sim.selftest.bad" in _reasons(booley_dir)) is not accepted


_SIM_FIXTURE_HINTS = {
    "sim": (".booley/config/selftest/sim/bad-overlay/", "Footprint:"),
    "sim-waived": (".booley/config/selftest/sim/bad-overlay/",),
    "sim-disabled": (),
}


@pytest.mark.parametrize("case", list(_SIM_FIXTURE_HINTS))
def test_missing_fail_path_fixture_warns_and_keeps_deep_due(tmp_path, monkeypatch, case):
    """A waiver stops the warning counting, but the self-tests still cannot run (#4248)."""
    booley_dir = _setup(tmp_path, monkeypatch, overlay=False, sim_enabled=case != "sim-disabled")
    if case.endswith("waived"):
        (booley_dir / "config" / "doctor-waivers.toml").write_text(
            'version=1\n[[waiver]]\ncheck="flow.fail-path-unvalidated"\n'
            'reason="Reviewed exclusion"\npermanent=true\n'
        )

    result, launches = _deep_run(booley_dir, monkeypatch)

    assert not [launch for launch in launches if launch[0] == "sim"]
    reasons = _reasons(booley_dir)
    warnings = [f for f in result.findings if f.check_id == "flow.fail-path-unvalidated"]
    if case == "sim-disabled":
        assert warnings == []
        assert not _sim_rows(result)
        assert not [reason for reason in reasons if reason.startswith("sim.selftest")]
        return
    (warning,) = warnings
    assert warning.message.startswith("sim fail-path unvalidated")
    assert warning.severity.value == ("waived" if case.endswith("waived") else "warn")
    for text in (
        "The setup agent authors the known-bad fixture.",
        "deep Doctor stays due until sim has its known-bad fixture",
        *_SIM_FIXTURE_HINTS[case],
    ):
        assert text in warning.message
    assert {"sim.selftest.good", "sim.selftest.bad"} <= set(reasons)


@pytest.mark.parametrize(
    ("tool", "legacy", "bad_exit"),
    [
        ("verilator", None, 1),
        ("verible", None, 1),
        ("verilator", ", booley: {doctor_selftest: true}", 1),
        ("verilator", "", 1),
        ("verilator", None, 0),
    ],
    ids=["verilator", "verible", "legacy-target", "legacy-unmarked", "false-pass"],
)
def test_lint_selftest_runs_the_built_in_fixture(tmp_path, monkeypatch, tool, legacy, bad_exit):
    """Lint needs no Project fixture: the bad case is Booley's, in the Target's tool family."""
    booley_dir = _setup(tmp_path, monkeypatch)
    core = tmp_path / "unit.core"
    text = core.read_text(encoding="utf-8")
    assert "tool: verilator" in text
    if tool == "verible":
        head, lint = text.split("  lint_fast:", 1)
        core.write_text(
            head + "  lint_fast:" + lint.replace("tool: verilator", "tool: verible", 1),
            encoding="utf-8",
        )
    if legacy is not None:
        (tmp_path / "doctor-selftest.core").write_text(
            "CAPI=2:\nname: booley::doctor-selftest:0\ntargets:\n  lint_selftest_bad:\n"
            "    flow: lint\n"
            f"    flow_options: {{tool: verilator{legacy}}}\n",
            encoding="utf-8",
        )

    result, launches = _deep_run(booley_dir, monkeypatch, lint_bad_exit=bad_exit)

    lint = [
        (kind, argv[argv.index("--target") + 1])
        for flow, kind, argv, _ in launches
        if flow == "lint"
    ]
    # The deep check's run is the good proof: only the fixture launches a self-test.
    assert lint == [
        (doctor_selftest.LINT_FIXTURE_KIND, doctor_selftest.LINT_FIXTURE_SELECTORS[tool])
    ]
    notes = [
        f.message
        for f in result.findings
        if f.severity.value == "note" and "lint_selftest_bad" in f.message
    ]
    assert len(notes) == int(legacy is not None)
    assert all("remove" in note for note in notes)
    assert not [
        f
        for f in result.findings
        if f.check_id == "flow.fail-path-unvalidated" and f.subject == "lint"
    ]
    if bad_exit == 0:
        (failure,) = [f for f in result.findings if f.check_id == "flow.selftest"]
        assert (failure.severity.value, failure.subject) == ("fail", "lint:bad")
        assert "FALSE-PASSED (exit 0)" in failure.message
        assert "flow.selftest" in _reasons(booley_dir)
        return
    rows = [
        (f.severity.value, f.message) for f in result.findings if "lint self-test" in f.message
    ]
    assert [row for row in rows if row[0] != "note"] == [
        ("pass", "lint self-test good case 'lint_fast' passes"),
        (
            "pass",
            f"lint self-test bad case 'built-in fixture ({tool})' correctly graded a failure",
        ),
    ]
    assert not [reason for reason in _reasons(booley_dir) if reason.startswith("lint.selftest")]


@pytest.mark.parametrize("case", ["exit-1", "timeout", "other-target"])
def test_lint_good_case_grades_the_deep_check_run(tmp_path, monkeypatch, capsys, case):
    """The deep check's lint run is the good proof unless it did not complete on the same Target."""
    booley_dir = _setup(tmp_path, monkeypatch)
    core = tmp_path / "unit.core"

    def smoke(argv):
        if case == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        if case == "other-target":
            core.write_text(core.read_text(encoding="utf-8").replace("lint_fast", "lint_next"))
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 1, "RESULT: WARN (2 warnings)\n", "")

    result, launches = _deep_run(booley_dir, monkeypatch, lint_smoke=smoke)

    lint = [
        (kind, argv[argv.index("--target") + 1])
        for flow, kind, argv, _ in launches
        if flow == "lint"
    ]
    good = [
        f for f in result.findings if f.check_id == "flow.selftest" and f.subject == "lint:good"
    ]
    if case == "exit-1":
        assert lint == [
            (None, "lint_fast"),
            (
                doctor_selftest.LINT_FIXTURE_KIND,
                doctor_selftest.LINT_FIXTURE_SELECTORS["verilator"],
            ),
        ]
        (smoke_row,) = [f for f in result.findings if "ran end-to-end" in f.message]
        assert smoke_row.severity.value == "pass"
        (failure,) = good
        assert failure.severity.value == "fail"
        assert failure.message == "lint self-test good case 'lint_fast' did not pass (exit 1)"
        smoke_dir = doctor_report_dir(booley_dir, launches[0][2])
        assert failure.fix.endswith(f"; see {smoke_dir}")
        assert smoke_dir.is_dir()
        assert "RESULT: WARN (2 warnings)" in capsys.readouterr().out
        return
    assert not good
    assert "lint.selftest.good" not in _reasons(booley_dir)
    target = "lint_fast" if case == "timeout" else "lint_next"
    assert [(kind, name) for kind, name in lint[:2]] == [(None, "lint_fast"), ("good", target)]


def test_lint_target_without_a_tool_family_skips_the_self_test(tmp_path, monkeypatch):
    """No fixture matches the Target's tool, so nothing runs and deep checks stay due."""
    booley_dir = _setup(tmp_path, monkeypatch)
    core = tmp_path / "unit.core"
    head, lint = core.read_text(encoding="utf-8").split("  lint_fast:", 1)
    core.write_text(
        head + "  lint_fast:" + lint.replace("tool: verilator", "tool: icarus", 1),
        encoding="utf-8",
    )

    result, launches = _deep_run(booley_dir, monkeypatch)

    assert not [launch for launch in launches if launch[0] == "lint"]
    assert [f for f in result.findings if f.severity.value == "fail" and "lint_fast" in f.message]
    assert {"lint.selftest.good", "lint.selftest.bad"} <= set(_reasons(booley_dir))
