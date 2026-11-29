"""The measurement round trip on real Git repositories, with ``booley measure`` scripted."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from tests.git_command_fake import REAL_RUN, GitCommandFake
from tests.git_support import commit_files, git, repository

from booley.dev_support.demo_contract_codec import load_contract

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from release_validation import measure_round_trip as trip

CONTRACT = ROOT / ".github/contracts/picorv32-demo.toml"
METRICS = {"lint_core": {"lint": {"errors_max": 0, "track": ["warnings"]}}}
PIN_METRICS = "[lint_pin.lint]\nerrors_max = 0\n"
ALREADY = "abcdef123456 is already Measured by run r-1; showing it (--again measures it again)"


def _completed(code: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["booley", "measure"], code, stdout, stderr)


def _document(
    sha: str,
    *,
    status: str = "completed",
    target: str = "lint_core",
    key: str = "errors_max",
    value: object = 0,
    verdict: str = "met",
    with_table: bool = True,
) -> dict[str, Any]:
    results = [{"key": key, "bound": 0, "value": value, "verdict": verdict, "detail": None}]
    tables = [{"identity": f"::x:0#{target}", "flow": "lint", "results": results}]
    return {
        "status": status,
        "run_id": "r-1",
        "commit": {"sha": sha},
        "tables": tables if with_table else [],
    }


# The second demo measure: the report of the already Measured Commit.
_AGAIN = _completed(0, "Measurement Report\n1 of 1 enforced met\n", ALREADY)


@dataclass
class _Run:
    """One ``booley measure`` call and what its Project showed at that moment."""

    command: list[str]
    project: Path
    env: dict[str, str]
    metrics: str
    pin: str = ""  # the submodule commit the Project's HEAD records
    live: str = ""  # the commit checked out in the submodule's tree


class _Booley:
    """A scripted ``booley measure``; Git still runs for real.

    Each call gets the next reply. ``None`` answers with a Measured run of the checked-out
    commit.
    """

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *replies: subprocess.CompletedProcess[str] | None
    ) -> None:
        self.replies = list(replies)
        self.runs: list[_Run] = []
        GitCommandFake.install(monkeypatch).others = self.answer

    def answer(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[0] == "git":
            return REAL_RUN(command, **kwargs)
        project = Path(kwargs["cwd"])
        env = kwargs["env"]
        metrics = (Path(env["BOOLEY_DIR"]) / "metrics.toml").read_text(encoding="utf-8")
        run = _Run(command, project, env, metrics)
        if (project / ".gitmodules").is_file():
            run.pin = git(project, "rev-parse", "HEAD:rtl")
            run.live = git(project / "rtl", "rev-parse", "HEAD")
        self.runs.append(run)
        reply = self.replies[len(self.runs) - 1]
        if reply is not None:
            return reply
        return _completed(0, json.dumps(_document(git(project, "rev-parse", "HEAD"))))


def _demo_sources(root: Path) -> tuple[Path, Path]:
    """The demo source checkout and its Booley Directory."""
    source, state = repository(root / "source"), repository(root / "state")
    commit_files(source, {"README": "x\n"})
    commit_files(state, {"booley.toml": "[project]\n"})
    return source, state


def _demo_leg(root: Path, source: Path, state: Path) -> dict[str, Any]:
    workspace = root / "workspace"
    workspace.mkdir()
    return trip.demo_leg(source, state, METRICS, workspace)


def test_demo_round_trip_commits_contract_metrics_and_requires_a_measured_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, source_state = _demo_sources(tmp_path)
    heads = [git(path, "rev-parse", "HEAD") for path in (source, source_state)]
    booley = _Booley(monkeypatch, None, _AGAIN)

    evidence = _demo_leg(tmp_path, source, source_state)

    clone = tmp_path / "workspace" / "demo"
    state = clone / ".booley"
    committed = git(state, "show", "HEAD:metrics.toml")
    assert committed == trip.render_metrics(METRICS).strip()
    assert "[lint_core.lint]" in committed and "errors_max = 0" in committed
    assert evidence == {
        "commit": git(clone, "rev-parse", "HEAD"),
        "booley_directory_commit": git(state, "rev-parse", "HEAD"),
        "run_id": "r-1",
        "verdict": "1 of 1 enforced met",
        "exit_code": 0,
        "measured": True,
    }
    measure = [sys.executable, "-m", "booley.harness.booley", "measure"]
    assert [run.command for run in booley.runs] == [[*measure, "--json"], measure]
    for run in booley.runs:
        assert (run.project, run.env["BOOLEY_DIR"], run.env["NO_COLOR"]) == (
            clone,
            str(state),
            "1",
        )
    # The caller's checkouts are only cloned.
    assert [git(path, "rev-parse", "HEAD") for path in (source, source_state)] == heads
    assert not (source_state / "metrics.toml").exists()
    assert "/.booley" in (clone / ".git/info/exclude").read_text(encoding="utf-8")


def test_demo_round_trip_commits_even_when_the_demo_declares_the_same_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, state = _demo_sources(tmp_path)
    before = commit_files(state, {"metrics.toml": trip.render_metrics(METRICS)})
    _Booley(monkeypatch, None, _AGAIN)

    evidence = _demo_leg(tmp_path, source, state)

    assert evidence["booley_directory_commit"] != before


_OTHER_SHA = "0" * 40
_FAILED = r"(?s)exited {}\nstdout:\nreport on stdout\nstderr:\nreason on stderr"


def _first(**changes: Any) -> subprocess.CompletedProcess[str]:
    return _completed(0, json.dumps(_document(_OTHER_SHA, **changes)))


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [
        *(
            pytest.param(
                _completed(code, "report on stdout", "reason on stderr"),
                _AGAIN,
                _FAILED.format(code),
                id=f"exit-{code}",
            )
            for code in (1, 2)
        ),
        pytest.param(_first(status="stopped"), _AGAIN, "not Measured", id="stopped"),
        pytest.param(_first(verdict="unmet"), _AGAIN, "not Measured", id="unmet"),
        pytest.param(_first(), _AGAIN, "measured '0000", id="other-commit"),
        pytest.param(_completed(0, "not json"), _AGAIN, "unreadable run document", id="not-json"),
        pytest.param(_completed(0, "[]"), _AGAIN, "not an object", id="not-an-object"),
        pytest.param(None, _completed(1, "", "unmet"), r"second measure.*exited 1", id="again-1"),
        pytest.param(
            None,
            _completed(0, "Measurement Report\nok\n", "ran again"),
            "not a Measured Commit",
            id="measured-again",
        ),
        pytest.param(None, _completed(0, "", ALREADY), "no verdict line", id="no-output"),
        pytest.param(
            None,
            _completed(0, "Measurement Report\n \n", ALREADY),
            "no verdict line",
            id="blank-verdict",
        ),
    ],
)
def test_demo_round_trip_fails_without_two_measured_reports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: subprocess.CompletedProcess[str] | None,
    second: subprocess.CompletedProcess[str],
    message: str,
) -> None:
    source, state = _demo_sources(tmp_path)
    _Booley(monkeypatch, first, second)

    with pytest.raises(trip.RoundTripError, match=message):
        _demo_leg(tmp_path, source, state)


def _good() -> subprocess.CompletedProcess[str]:
    return _completed(0, json.dumps(_document("a" * 40, target="lint_pin")))


def _bad(code: int = 1, **changes: Any) -> subprocess.CompletedProcess[str]:
    """The bad pin's run; *changes* override ``_document``'s arguments."""
    arguments: dict[str, Any] = {"target": "lint_pin", "value": 1, "verdict": "unmet"}
    return _completed(code, json.dumps(_document("b" * 40, **(arguments | changes))))


def test_submodule_leg_measures_the_pin_while_the_live_tree_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    booley = _Booley(monkeypatch, _good(), _bad())

    evidence = trip.submodule_leg(tmp_path)

    project = tmp_path / "project"
    for run in booley.runs:
        assert (run.command[-2:], run.project) == (["measure", "--json"], project)
        assert (run.env["BOOLEY_DIR"], run.metrics) == (str(project / ".booley"), PIN_METRICS)
    first, second = booley.runs
    assert first.pin != first.live  # the live tree is ahead of the pin
    assert (second.pin, second.live) == (first.live, first.pin)  # the pin moved, the tree did not
    assert evidence == {
        "pinned": first.pin,
        "live": first.live,
        "exit_code": 0,
        "measured": True,
        "bad_pin": {"exit_code": 1, "errors": 1, "verdict": "unmet"},
    }
    # The pinned commit is the clean RTL; the other holds the lint error.
    ip = tmp_path / "ip"
    assert "undeclared_net" not in git(ip, "show", f"{first.pin}:pin.sv")
    assert "undeclared_net" in git(ip, "show", f"{first.live}:pin.sv")
    assert "default_nettype none" in git(ip, "show", f"{first.live}:pin.sv")


_NO_LINT_TABLE = "did not complete a lint_pin lint table"


@pytest.mark.parametrize(
    ("replies", "message"),
    [
        pytest.param((_good(), _good()), r"pin at the bad RTL.*exited 0", id="bad-pin-passes"),
        pytest.param((_bad(), _bad()), "pin at the clean RTL", id="clean-pin-unmet"),
        *(
            pytest.param((_good(), reply), message, id=name)
            for name, reply, message in [
                ("exit-2", _bad(code=2), "exited 2"),
                ("exit-130", _bad(code=130), "exited 130"),
                ("no-tables", _bad(with_table=False), _NO_LINT_TABLE),
                ("stopped", _bad(status="stopped"), "did not complete"),
                ("other-target", _bad(target="other"), _NO_LINT_TABLE),
                ("no-errors-result", _bad(key="x", verdict="met"), "no errors_max result"),
                ("zero-errors", _bad(value=0), "errors=0"),
                ("error-verdict", _bad(verdict="error"), "verdict is 'error'"),
                ("not-json", _completed(1, "not json"), "unreadable run document"),
            ]
        ),
    ],
)
def test_submodule_leg_requires_the_pin_to_decide_the_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: tuple[subprocess.CompletedProcess[str], ...],
    message: str,
) -> None:
    _Booley(monkeypatch, *replies)

    with pytest.raises(trip.RoundTripError, match=message):
        trip.submodule_leg(tmp_path)


def _cli(tmp_path: Path, project: Path, state: Path, image_digest: str) -> list[str]:
    arguments = {
        "--project": project,
        "--project-state": state,
        "--contract": CONTRACT,
        "--image-digest": image_digest,
        "--evidence": tmp_path / "out" / "measurement.json",
    }
    return [str(word) for pair in arguments.items() for word in pair]


def test_main_runs_both_legs_and_writes_the_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source, state = _demo_sources(tmp_path)
    booley = _Booley(monkeypatch, None, _AGAIN, _good(), _bad())

    assert trip.main(_cli(tmp_path, source, state, "sha256:x")) == 0

    written = tmp_path / "out" / "measurement.json"
    evidence = json.loads(written.read_text(encoding="utf-8"))
    assert (evidence["schema"], evidence["image_digest"]) == (1, "sha256:x")
    assert evidence["demo"]["verdict"] == "1 of 1 enforced met"
    assert evidence["submodule"]["bad_pin"] == {"exit_code": 1, "errors": 1, "verdict": "unmet"}
    assert [path.name for path in written.parent.iterdir()] == ["measurement.json"]
    assert "passed" in capsys.readouterr().out
    demo_run, _, pin_run, _ = booley.runs
    assert demo_run.metrics == trip.render_metrics(load_contract(CONTRACT).target_metrics)
    assert pin_run.metrics == PIN_METRICS
    assert pin_run.project.parent.name == "submodule-leg"
    workspace = demo_run.project.parent
    assert workspace.name == "demo-leg" and not workspace.exists()


def test_main_fails_without_writing_evidence_when_the_round_trip_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source, state = _demo_sources(tmp_path)
    _Booley(monkeypatch, _completed(1, "", "unmet"))

    assert trip.main(_cli(tmp_path, source, state, "sha256:x")) == 1
    assert "exited 1" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_main_refuses_a_blank_image_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    booley = _Booley(monkeypatch)

    assert trip.main(_cli(tmp_path, tmp_path, tmp_path, " ")) == 2
    assert "must not be blank" in capsys.readouterr().err
    assert booley.runs == []


def test_git_failure_names_the_command(tmp_path: Path) -> None:
    missing = tmp_path / "missing"

    with pytest.raises(trip.RoundTripError, match=r"git clone --quiet .* failed"):
        _demo_leg(tmp_path, missing, missing)
