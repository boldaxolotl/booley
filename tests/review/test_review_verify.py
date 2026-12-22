"""``booley review --verify`` and ``--status``: re-check findings, ask if a commit is Reviewed (#3273).

Every test drives the real entry point against a temporary Git repository and the real
Reviewer, whose model is the shared ``ScriptedAgent``, never a live model.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from booley.harness.dashboard.reviewed_commit import read_review_status
from booley.measurement.base import Base
from booley.review.review_run import VerifyFacts, verify_document
from tests.conftest import FeatureFlagHelper
from tests.mcp_tools.reviewer_support import ScriptedAgent
from tests.review.test_review_command import (
    A_V2,
    BUGS,
    SPEC,
    _environment,  # noqa: F401 - the autouse fixture
    agent,  # noqa: F401 - the fixture
    finding,
    project_on_main,
    review,
    stored_runs,
)
from tests.runtime.test_commit_export import commit_all, git, write

SPECIFIED = BUGS + 'spec = "docs/spec.md"\n'
RESET, ENABLE, NAMING, PRE = "Reset value", "Enable polarity", "Naming nit", "Old problem"
DISCOVERED = [
    finding(summary=RESET, line=2),
    finding(summary=ENABLE, line=3),
    finding(summary=NAMING, line=4),
    finding("pre_existing", summary=PRE, line=1),
]
VERDICT_FILE = {"file": "rtl/a.sv", "line": 1, "reason": "the line now settles it"}
FIX_1 = "module a(input logic x);\n  // fix 1\n  assign y = x;\nendmodule\n"
FIX_2 = "module a(input logic x);\n  // fix 2\n  assign y = x;\nendmodule\n"


def verdict(finding_id: str, status: str, ruling: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"finding_id": finding_id, "verdict": status}
    if status == "fixed":
        entry["evidence"] = VERDICT_FILE
    if ruling is not None:
        entry["waiver_ruling"] = ruling
    return entry


def discovered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    answer: Any,
    reviews: str = BUGS.format(resolve="major"),
) -> tuple[Path, str, dict[str, Any]]:
    """A Project with one discovery run of its commit ``A``: ``(root, A, run)``."""
    root = project_on_main(tmp_path, flags, reviews)
    write(root / "rtl" / "a.sv", A_V2)
    first = commit_all(root, "Edit a")
    agent.answer(answer)
    review(monkeypatch, root)
    runs = stored_runs(root, first)
    return root, first, runs[0] if runs else {}


def with_older_field(root: Path, commit: str, run: dict[str, Any]) -> dict[str, Any]:
    """Rewrite the stored *run* with the separate Booley Directory commit it once recorded."""
    older = {**run, "booley_commit": "c" * 40}
    path = root / ".booley" / "common" / "reviews" / commit / f"{run['run_id']}.json"
    path.write_bytes(json.dumps(older).encode())
    return older


def ids_of(run: dict[str, Any]) -> dict[str, str]:
    """Each introduced finding's ID, by summary."""
    (rtl,) = run["reviews"]
    return {row["summary"]: row["finding_id"] for row in rtl["introduced"]}


def assert_waivers(
    waivers: list[dict[str, Any]],
    ids: dict[str, str],
    accepted: dict[str, bool | None],
    *,
    errored: bool,
) -> None:
    """Every proposal is recorded with its justification, the Reviewer's decision and ruling."""
    by_id = {w["finding_id"]: w for w in waivers}
    assert set(by_id) == {ids[summary] for summary in accepted}
    for summary, expected in accepted.items():
        assert by_id[ids[summary]]["accepted"] is expected
    assert by_id[ids[ENABLE]]["justification"] == "the output follows the input"
    assert by_id[ids[ENABLE]]["ruling"] == (None if errored else "the reason holds")


def commit_source(root: Path, text: str, message: str) -> str:
    """Commit only ``rtl/a.sv``: the stored Review Runs stay out of the branch."""
    write(root / "rtl" / "a.sv", text)
    git(root, "add", "rtl/a.sv")
    return commit_all(root, message, staged_only=True)


def stored_markdown(root: Path, commit: str, run: dict[str, Any]) -> str:
    """The Markdown report stored beside the JSON of *run*."""
    path = root / ".booley" / "common" / "reviews" / commit / f"{run['run_id']}.md"
    return path.read_text(encoding="utf-8")


def assert_sections(
    shown: str, scenario: str, ids: dict[str, str], fixed_line_shown: bool
) -> None:
    """The report prints Waivers, Needs you and Fixed in that order, each when it has lines."""
    expected = {
        "leaves-one-open": ["Waivers", "Needs you", "Fixed"],
        "clears-all": ["Waivers", "Fixed"],
        "reviewer-error": ["Waivers", "Needs you"],
    }[scenario]
    titles = [title for title in ("Waivers", "Needs you", "Fixed") if title in shown]
    assert titles == expected
    assert [shown.index(title) for title in titles] == sorted(shown.index(t) for t in titles)
    assert fixed_line_shown == (scenario != "reviewer-error")
    assert (f"blocking: {NAMING}" in shown) == (scenario != "clears-all")
    assert (f"blocking: {ENABLE}" in shown) == (scenario == "reviewer-error")
    assert (f"blocking: {RESET}" in shown) == (scenario == "reviewer-error")


@pytest.mark.parametrize(
    ("scenario", "exit_code", "statuses", "accepted", "status_exit"),
    [
        (
            "leaves-one-open",
            1,
            {RESET: "fixed", ENABLE: "waived", NAMING: "still_open"},
            {ENABLE: True, NAMING: False},
            1,
        ),
        ("clears-all", 0, {RESET: "fixed", ENABLE: "waived", NAMING: "fixed"}, {ENABLE: True}, 0),
        (
            "reviewer-error",
            2,
            {RESET: "current", ENABLE: "current", NAMING: "current"},
            {ENABLE: None, NAMING: None},
            1,
        ),
    ],
    ids=["leaves-one-open", "clears-all", "reviewer-error"],
)
def test_verify_rechecks_open_findings_and_links_its_discovery_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    scenario: str,
    exit_code: int,
    statuses: dict[str, str],
    accepted: dict[str, bool | None],
    status_exit: int,
) -> None:
    """AC1, AC3, AC4, AC5, AC6: each prior finding is fixed, waived or open; none is added."""
    root, first, run = discovered(
        tmp_path, monkeypatch, feature_flags, agent, {"issues": DISCOVERED}
    )
    ids = ids_of(with_older_field(root, first, run))
    write(root / "rtl" / "a.sv", FIX_1)
    first_fix = commit_all(root, "Fix 1")
    write(root / "rtl" / "a.sv", FIX_2)
    second_fix = commit_all(root, "Fix 2")
    write(root / "rtl" / "a.sv", "module a; // UNCOMMITTED\nendmodule\n")
    seen: list[str] = []
    agent.on_call = lambda params: seen.append(
        (Path(params.cwd) / "rtl" / "a.sv").read_text("utf-8")
    )
    answer: Any = {
        "verdicts": [
            verdict(ids[RESET], "fixed"),
            verdict(ids[ENABLE], "waived", "the reason holds"),
            verdict(ids[NAMING], "fixed" if scenario == "clears-all" else "still_open", "weak"),
            verdict("not-a-finding", "fixed"),
        ]
    }
    agent.answer([RuntimeError("down") if scenario == "reviewer-error" else answer])
    calls = len(agent.calls)
    capsys.readouterr()
    waive = ["--waive", ids[ENABLE], "the output follows the input"]
    if scenario != "clears-all":
        waive += ["--waive", ids[NAMING], "cosmetic"]

    assert review(monkeypatch, root, "--verify", *waive) == exit_code

    assert len(agent.calls) == calls + 1
    prompt = agent.calls[-1].prompt
    assert all(ids[summary] in prompt for summary in (RESET, ENABLE, NAMING))
    assert PRE not in prompt
    assert seen[-1] == FIX_2
    (verify,) = stored_runs(root, second_fix)
    assert (
        verify["kind"],
        "booley_commit" in verify,
        [e["read"] for e in verify["since_discovery"] if "rtl/" in e["path"]],
    ) == ("verify", False, ["re-checked"])
    assert verify["discovery"] == {"commit": first, "run_id": run["run_id"]}
    assert verify["commits"] == [first_fix, second_fix]
    assert verify["outcome"] == {0: "pass", 1: "open", 2: "error"}[exit_code]
    (rtl,) = verify["reviews"]
    assert {row["finding_id"] for row in rtl["introduced"]} == set(ids.values())
    assert {row["summary"]: row["status"] for row in rtl["introduced"]} == statuses
    assert_waivers(rtl["waivers"], ids, accepted, errored=exit_code == 2)
    out = capsys.readouterr()
    fixed = f"`{ids[RESET]}` rtl/a.sv:2 MAJOR fixed in `{first_fix[:12]}`, `{second_fix[:12]}`"
    assert_sections(out.out, scenario, ids, fixed in out.out)
    assert ("re-check failed" in out.err) == (exit_code == 2)
    assert "## Waivers" in stored_markdown(root, second_fix, verify)
    assert len(stored_runs(root, first)) == 1
    assert review(monkeypatch, root, "--status", second_fix) == status_exit
    assert ("not Reviewed" in capsys.readouterr().out) == bool(status_exit)


@pytest.mark.parametrize(
    ("scenario", "fragment"),
    [
        ("no-discovery", "no discovery Review Run"),
        ("rewritten", "no discovery Review Run"),
        ("nothing-open", "has no open finding to verify"),
        ("errored-discovery", "failed; run a new discovery"),
        ("declared-changed", "the Declared Reviews changed"),
        ("spec-changed", "the Declared Reviews changed"),
        ("file-added", "the Declared Reviews changed"),
        ("spec-outside", "is not a file of the Project"),
        ("unknown-waiver", "--waive nope: not an open finding"),
        ("blank-justification", "the justification is empty"),
        ("duplicate-waiver", "proposed more than once"),
        ("waive-without-verify", "--waive needs --verify"),
        ("target-with-verify", "--target cannot be used with --verify"),
        ("base-with-status", "--base cannot be used with --status"),
        ("json-with-status", "--json cannot be used with --status"),
    ],
    ids=[
        "no-discovery",
        "rewritten",
        "nothing-open",
        "errored-discovery",
        "declared-changed",
        "spec-changed",
        "file-added",
        "spec-outside",
        "unknown-waiver",
        "blank-justification",
        "duplicate-waiver",
        "waive-without-verify",
        "target-with-verify",
        "base-with-status",
        "json-with-status",
    ],
)
def test_verify_refusals_exit_two_and_store_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    scenario: str,
    fragment: str,
) -> None:
    """AC2, AC3, AC6: a refusal exits 2, names its reason, stores nothing and calls no model."""
    reviews = SPECIFIED.format(resolve="major")
    answer: Any = {"issues": [] if scenario == "nothing-open" else DISCOVERED}
    if scenario == "errored-discovery":
        answer = RuntimeError("model unavailable")
    root, _first, run = discovered(tmp_path, monkeypatch, feature_flags, agent, answer, reviews)
    if scenario == "no-discovery":
        root = project_on_main(tmp_path / "other", feature_flags, reviews)
    ids = ids_of(run) if run and run["reviews"][0]["introduced"] else {RESET: "x"}
    first_id = ids.get(RESET, "x")
    write(root / "rtl" / "a.sv", FIX_1)
    changes = {
        "declared-changed": (
            root / ".booley" / "config" / "reviews.toml",
            reviews.replace("major", "minor"),
        ),
        "spec-changed": (root / "docs" / "spec.md", SPEC + "SPEC-TEXT-V2\n"),
        "file-added": (root / "rtl" / "d.sv", "module d;\nendmodule\n"),
    }
    if scenario in changes:
        write(*changes[scenario])
    if scenario == "file-added":
        core = (root / "sim.core").read_text("utf-8")
        write(root / "sim.core", core.replace("rtl/gen/c.sv]", "rtl/gen/c.sv, rtl/d.sv]"))
    if scenario == "spec-outside":
        if sys.platform == "win32":
            pytest.skip("needs symlinks")
        outside = tmp_path / "outside.md"
        outside.write_text(SPEC, encoding="utf-8")
        (root / "docs" / "spec.md").unlink()
        (root / "docs" / "spec.md").symlink_to(outside)
    if scenario == "rewritten":
        git(root, "commit", "-q", "--amend", "-m", "Rewritten")  # the discovery commit
    commit_all(root, "Fix")
    calls = len(agent.calls)
    arguments = {
        "unknown-waiver": ("--verify", "--waive", "nope", "reason"),
        "blank-justification": ("--verify", "--waive", first_id, "   "),
        "duplicate-waiver": ("--verify", "--waive", first_id, "a", "--waive", first_id, "b"),
        "waive-without-verify": ("--waive", first_id, "reason"),
        "target-with-verify": ("--verify", "--target", "sim_core"),
        "base-with-status": ("--status", "--base", "main"),
        "json-with-status": ("--status", "--json"),
    }.get(scenario, ("--verify",))
    capsys.readouterr()

    assert review(monkeypatch, root, *arguments) == 2

    assert fragment in capsys.readouterr().err
    assert len(agent.calls) == calls
    assert len(stored_runs(root)) == (0 if scenario == "no-discovery" else 1)


def test_status_follows_the_stored_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC5, AC6: Reviewed means the latest run left nothing open."""
    cases: dict[str, tuple[Any, int, str]] = {
        "clean-discovery": ({"issues": []}, 0, "Reviewed (discovery Review Run"),
        "below-resolve": ({"issues": [finding(severity="MINOR")]}, 0, "Reviewed (discovery"),
        "open-discovery": ({"issues": DISCOVERED}, 1, "not Reviewed (latest discovery Review Run"),
        "errored-discovery": (RuntimeError("down"), 1, "not Reviewed"),
    }
    for index, (name, (answer, expected, line)) in enumerate(cases.items()):
        root, commit, _ = discovered(
            tmp_path / name,
            monkeypatch,
            feature_flags,
            agent,
            answer,
            BUGS.format(resolve="major"),
        )
        capsys.readouterr()
        assert review(monkeypatch, root, "--status", commit) == expected, name
        assert line in capsys.readouterr().out, index
        write(root / "rtl" / "a.sv", FIX_1)
        child = commit_all(root, "Fix")
        assert review(monkeypatch, root, "--status") == 1
        assert f"{child[:12]}: not Reviewed (no Review Run)" in capsys.readouterr().out
    assert review(monkeypatch, root, "--status", "no-such-revision") == 2
    assert "is not a commit of this Project" in capsys.readouterr().err


def test_the_latest_verify_run_decides_and_a_bad_run_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC4, AC5: a waive-only verify on the discovery commit clears it; a later one reopens."""
    root, first, run = discovered(
        tmp_path, monkeypatch, feature_flags, agent, {"issues": [finding(summary=RESET)]}
    )
    (finding_id,) = ids_of(run).values()
    cleared = {"verdicts": [verdict(finding_id, "fixed")]}
    reopened = {"verdicts": [verdict(finding_id, "still_open")]}
    agent.answer([cleared])
    capsys.readouterr()

    assert review(monkeypatch, root, "--verify", first, "--json") == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["commits"] == []
    assert printed["discovery"]["run_id"] == run["run_id"]
    assert review(monkeypatch, root, "--status", first) == 0
    agent.answer([reopened])
    assert review(monkeypatch, root, "--verify", first) == 1
    assert "latest verify Review Run" not in capsys.readouterr().out
    assert review(monkeypatch, root, "--status", first) == 1
    assert "latest verify Review Run" in capsys.readouterr().out
    assert [item["kind"] for item in stored_runs(root, first)] == ["discovery", "verify", "verify"]

    (root / ".booley" / "common" / "reviews" / first / "0-broken.json").write_text(
        "{", encoding="utf-8"
    )

    assert review(monkeypatch, root, "--status", first) == 2
    assert "0-broken.json cannot be read" in capsys.readouterr().err
    calls = len(agent.calls)
    assert review(monkeypatch, root, first) == 2
    assert "0-broken.json cannot be read" in capsys.readouterr().err
    assert len(agent.calls) == calls


def test_the_latest_review_run_of_a_commit_decides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#7928: open, clean, open is not Reviewed; a later passing run of either kind is."""
    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve="major"))
    commit = commit_source(root, A_V2, "Edit a")
    store = root / ".booley" / "common" / "reviews" / commit
    statuses: list[tuple[int, list[str], dict[str, Any], str]] = []

    def run_then_status(answer: Any, *arguments: str) -> dict[str, Any]:
        agent.answer(answer)
        review(monkeypatch, root, *arguments)
        shown = capsys.readouterr().out
        code = review(monkeypatch, root, "--status")
        latest = stored_runs(root, commit)[-1]
        statuses.append((code, capsys.readouterr().out.splitlines(), latest, shown))
        return latest

    first = run_then_status({"issues": [finding()]})
    second = run_then_status({"issues": []})
    third = run_then_status({"issues": [finding()]})
    (finding_id,) = ids_of(third).values()
    verified = run_then_status([{"verdicts": [verdict(finding_id, "fixed")]}], "--verify")
    run_then_status({"issues": [finding()]})
    run_then_status({"issues": []})

    assert [code for code, *_ in statuses] == [1, 0, 1, 0, 1, 0]
    for code, lines, run, _ in statuses:
        named = f"{run['kind']} Review Run {run['run_id']}"
        said = f"Reviewed ({named})" if code == 0 else f"not Reviewed (latest {named} is open)"
        assert lines[0] == f"{commit[:12]}: {said}"
        report = Path(lines[1].removeprefix("Review Report: "))
        assert report.resolve() == (store / f"{run['run_id']}.md").resolve()
    earlier = (
        f"earlier discovery Review Runs of `{commit[:12]}`: "
        f"{first['run_id']} (open), {second['run_id']} (pass)"
    )
    assert earlier in statuses[2][3]  # the terminal report of the third run
    assert earlier in stored_markdown(root, commit, third)
    assert earlier in stored_markdown(root, commit, verified)  # its verify report too


def test_a_requested_base_never_makes_a_reviewed_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#7927: a `--base` that empties the change is stored but never decides the commit."""
    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve="major"))
    write(root / "rtl" / "a.sv", A_V2)
    risky = commit_all(root, "Edit a")
    write(root / "docs" / "notes.md", "notes\n")
    tip = commit_all(root, "Add notes")
    capsys.readouterr()

    assert review(monkeypatch, root, "--base", "HEAD~1") == 0

    (run,) = stored_runs(root, tip)
    assert run["base"]["requested"] == risky
    line = f"Not Reviewed: requested Base {risky[:12]}"
    assert line in capsys.readouterr().out
    assert line in stored_markdown(root, tip, run)
    assert agent.calls == []
    assert review(monkeypatch, root, "--status") == 1
    shown = capsys.readouterr().out
    assert (
        f"{tip[:12]}: not Reviewed (no Review Run against the default Base; latest discovery "
        f"Review Run {run['run_id']} used requested Base {risky[:12]})"
    ) in shown
    assert "Review Report:" not in shown

    agent.answer([{"issues": [finding(summary=RESET, line=2)]}])
    assert review(monkeypatch, root) == 1
    (default,) = [r for r in stored_runs(root, tip) if r["base"]["requested"] is None]
    for _ in range(2):
        capsys.readouterr()
        assert review(monkeypatch, root, "--status") == 1
        named = f"latest discovery Review Run {default['run_id']} is open"
        assert named in capsys.readouterr().out
        assert review(monkeypatch, root, "--base", "HEAD~1") == 0


def test_verify_pairs_only_runs_of_the_same_kind_of_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#7927: requested and default Base chains stay separate, even at the same sha."""
    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve="major"))
    write(root / "rtl" / "a.sv", A_V2)
    commit = commit_all(root, "Edit a")
    answer: Any = {"issues": [finding(summary=RESET, line=2)]}
    agent.answer([answer])
    assert review(monkeypatch, root, "--base", "main") == 1
    (requested,) = stored_runs(root, commit)
    calls = len(agent.calls)
    capsys.readouterr()

    assert review(monkeypatch, root, "--verify") == 2

    assert "against the default Base" in capsys.readouterr().err
    assert len(agent.calls) == calls
    assert stored_runs(root, commit) == [requested]

    agent.answer([answer])
    assert review(monkeypatch, root) == 1
    (default,) = [r for r in stored_runs(root, commit) if r["run_id"] != requested["run_id"]]
    for arguments, discovery in ((("--base", "main"), requested), ((), default)):
        still: Any = {"verdicts": [verdict(ids_of(discovery)[RESET], "still_open", "weak")]}
        agent.answer([still])
        known = {r["run_id"] for r in stored_runs(root, commit)}
        assert review(monkeypatch, root, "--verify", *arguments) == 1
        (verified,) = [r for r in stored_runs(root, commit) if r["run_id"] not in known]
        assert verified["discovery"]["run_id"] == discovery["run_id"]


def test_a_requested_base_verify_stays_apart_from_the_default_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#7927: a requested verify skips default runs, and a clean one is not Reviewed."""
    answer: Any = {"issues": [finding(summary=RESET, line=2)]}
    root, commit, default = discovered(tmp_path, monkeypatch, feature_flags, agent, [answer])
    capsys.readouterr()

    assert review(monkeypatch, root, "--verify", "--base", "main") == 2

    assert "against requested Base" in capsys.readouterr().err
    assert stored_runs(root, commit) == [default]

    agent.answer([answer])
    assert review(monkeypatch, root, "--base", "main") == 1
    (requested,) = [r for r in stored_runs(root, commit) if r != default]
    fixed: Any = {"verdicts": [verdict(ids_of(requested)[RESET], "fixed")]}
    agent.answer([fixed])
    capsys.readouterr()
    assert review(monkeypatch, root, "--verify", "--base", "main") == 0
    assert "Not Reviewed: requested Base" in capsys.readouterr().out
    assert review(monkeypatch, root, "--status") == 1
    assert default["run_id"] in capsys.readouterr().out


def test_the_run_stored_last_decides_when_runs_overlap() -> None:
    """#7928: the run that started first but finished last is the latest one."""
    from booley.review.review_run import deciding_run

    base = {"commit": "b" * 40, "requested": None}
    slow = {"run_id": "1-slow", "finished_at": "2026-12-19T00:02:00Z", "outcome": "open"}
    quick = {"run_id": "2-quick", "finished_at": "2026-12-19T00:01:00Z", "outcome": "pass"}
    slow["base"] = quick["base"] = base

    decided = deciding_run([(Path("1-slow.json"), slow), (Path("2-quick.json"), quick)])

    assert decided == (Path("1-slow.json"), slow, False)
    assert deciding_run([]) is None
    # #7936: a pass run counts only when it records its review coverage, and none was lost.
    lone = (Path("2-quick.json"), quick)
    assert deciding_run([lone]) == (*lone, False)
    quick["lost_coverage"] = []
    assert deciding_run([lone]) == (*lone, True)
    quick["lost_coverage"] = [{"path": "rtl/a.sv"}]
    assert deciding_run([lone]) == (*lone, False)


def test_the_report_chains_earlier_verify_runs_of_ancestors_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
) -> None:
    """AC4: the report of a fix lists the waivers of its ancestors' verify runs, not a sibling's."""
    root, _first, run = discovered(
        tmp_path, monkeypatch, feature_flags, agent, {"issues": [finding(summary=RESET, line=2)]}
    )
    finding_id = ids_of(run)[RESET]
    refused: Any = {"verdicts": [verdict(finding_id, "still_open", "weak")]}
    agent.answer([refused])
    assert review(monkeypatch, root, "--verify", "--waive", finding_id, "first reason") == 1
    git(root, "checkout", "-q", "-b", "side")
    sibling = commit_source(root, FIX_1, "Side work")
    agent.answer([refused])
    assert review(monkeypatch, root, "--verify", "--waive", finding_id, "sibling reason") == 1
    git(root, "checkout", "-q", "feature")
    fix = commit_source(root, FIX_2, "Fix on the feature branch")
    agent.answer([{"verdicts": [verdict(finding_id, "fixed")]}])

    assert review(monkeypatch, root, "--verify") == 0

    (stored,) = stored_runs(root, fix)
    report = stored_markdown(root, fix, stored)
    assert "first reason" in report.split("## Waivers")[1]
    assert "sibling reason" not in report
    assert f"fixed in `{fix[:12]}`:" in report
    assert sibling[:12] not in report


def test_review_and_verify_store_in_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
) -> None:
    import shutil

    from booley.harness.review_command import ReviewRequest, run_review
    from booley.harness.review_support import load_live_settings

    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve="major"))
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-q", "-b", "wt-feature", str(linked), "main")
    write(linked / ".booley" / "config" / "reviews.toml", BUGS.format(resolve="minor"))
    write(linked / "rtl" / "a.sv", A_V2)
    commit = commit_all(linked, "Linked edit")

    agent.answer({"issues": [finding(summary=RESET)]})
    assert run_review(linked, ReviewRequest(commit, None, None, False)) == 1
    (disc,) = stored_runs(root, commit)
    assert disc["reviews"][0]["resolve"] == "minor"
    assert not (linked / ".booley" / "common" / "reviews").exists()

    shutil.rmtree(linked / ".booley")
    fid = ids_of(disc)[RESET]
    steps = (
        (ReviewRequest(commit, None, None, False), {"issues": [finding(summary=RESET)]}, 1),
        (
            ReviewRequest(commit, None, None, False, verify=True),
            [{"verdicts": [verdict(fid, "fixed")]}],
            0,
        ),
        (ReviewRequest(commit, None, None, False, status=True), None, 0),
    )
    for req, ans, code in steps:
        monkeypatch.setenv("BOOLEY_DIR", str(root / ".booley"))
        load_live_settings(linked)
        if ans is not None:
            agent.answer(ans)
        assert run_review(linked, req) == code
    assert [r["kind"] for r in stored_runs(root, commit)] == ["discovery", "discovery", "verify"]


@pytest.mark.parametrize(
    ("resolve", "new_severity", "reason", "expected_exit", "expected_outcome"),
    [
        ("major", "MINOR", "bounded by handshake", 0, "pass"),
        ("critical", "CRITICAL", "corrupts bus on reset", 1, "open"),
    ],
    ids=["downgrade-makes-reviewed", "upgrade-blocks-critical"],
)
def test_verify_regrade_updates_blocking_and_reports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811 - pytest fixture parameter shadows imported fixture
    capsys: pytest.CaptureFixture[str],
    resolve: str,
    new_severity: str,
    reason: str,
    expected_exit: int,
    expected_outcome: str,
) -> None:
    """AC1, AC4, AC5, AC7, AC8: verify re-grade updates blocking, metadata, and reports in one call."""
    root, _first, run = discovered(
        tmp_path,
        monkeypatch,
        feature_flags,
        agent,
        {"issues": [finding(summary=RESET, severity="MAJOR", line=2)]},
        BUGS.format(resolve=resolve),
    )
    fid = ids_of(run)[RESET]
    write(root / "fw" / "fix.c", "x\n")
    git(root, "add", "fw/fix.c")
    child = commit_source(root, FIX_1, "Fix 1")
    agent.answer(
        [
            {
                "verdicts": [
                    {
                        **verdict(fid, "still_open"),
                        "regrade": {"severity": new_severity, "reason": reason},
                    }
                ]
            }
        ]
    )
    calls = len(agent.calls)
    capsys.readouterr()

    assert review(monkeypatch, root, "--verify") == expected_exit
    assert len(agent.calls) == calls + 1
    (stored,) = stored_runs(root, child)
    (row,) = stored["reviews"][0]["introduced"]
    assert (stored["outcome"], row["finding_id"], row["status"], row["severity"]) == (
        expected_outcome,
        fid,
        "still_open",
        new_severity,
    )
    assert row["regrade"] == {
        "original_severity": "MAJOR",
        "severity": new_severity,
        "reason": reason,
        "actor": "reviewer",
    }
    report = stored_markdown(root, child, stored)
    assert "changed since discovery, no Declared Review covers: fw/fix.c" in report
    assert "## Re-grades" in report
    assert "## Changed files no Declared Review covers\n\n" in report
    uncovered = report.split("## Changed files no Declared Review covers\n\n", 1)[1]
    assert uncovered.split("\n\n## ")[0].splitlines() == ["- fw/fix.c"]
    assert (
        f"`{fid}` rtl/a.sv:2 MAJOR → {new_severity} re-graded: {RESET}; "
        f"reason: {reason}; verify Review Run {stored['run_id']}"
    ) in report
    assert ("**Reviewed**" in report) == (expected_exit == 0)
    assert ("## Needs you" in report) == bool(expected_exit)
    assert ("## Non-blocking: introduced" in report) == (expected_exit == 0)
    capsys.readouterr()
    assert review(monkeypatch, root, "--status", child) == expected_exit
    assert ("not Reviewed" in capsys.readouterr().out) == bool(expected_exit)


def commit_paths(root: Path, message: str, *paths: str) -> str:
    """Commit only *paths*: the stored Review Runs stay out of the branch."""
    git(root, "add", "-f", *paths)
    return commit_all(root, message, staged_only=True)


def fixed_source(name: str, round_: int) -> str:
    """A new version of one HDL file."""
    return f"module {name}; // fix {round_}\nendmodule\n"


def fix_after_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    case: str,
) -> tuple[Path, str, list[dict[str, Any]], list[str]]:
    """Discovery, then one fix commit and the answer of its re-check.

    Returns ``(root, fix commit, verdicts, --waive arguments)``.
    """
    waived = case == "waived-other-file"
    reviews = BUGS.format(resolve="major") + 'tb = ["quality"]\n'
    root = project_on_main(tmp_path, flags, reviews)
    write(root / "rtl" / "a.sv", A_V2)
    paths, answer = ["rtl/a.sv"], [finding(summary=RESET)]
    if waived:
        write(root / "rtl" / "b.sv", fixed_source("b", 0))
        paths.append("rtl/b.sv")
        answer.append(finding(summary=ENABLE, file="./rtl/b.sv", line=1))
    first = commit_paths(root, "Edit", *paths)
    agent.answer({"issues": answer})
    review(monkeypatch, root)
    (run,) = stored_runs(root, first)
    ids = {row["summary"]: row["finding_id"] for row in run["reviews"][0]["introduced"]}

    changed = {"rtl/a.sv": "a", "rtl/b.sv": "b"}
    if case == "covered-files":
        changed["tb/tb.sv"] = "tb"
    for path, name in changed.items():
        write(root / path, fixed_source(name, 1))
    fix = commit_paths(root, "Fix finding", *changed)
    verdicts = [verdict(ids[RESET], "fixed")]
    waive: list[str] = []
    if waived:
        verdicts.append(verdict(ids[ENABLE], "waived", "the reason holds"))
        waive = ["--waive", ids[ENABLE], "intended"]
    agent.answer([{"verdicts": verdicts}])
    return root, fix, verdicts, waive


def assert_reviewed_until_the_run_forgets_its_changes(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fix: str
) -> None:
    """A run stored by an earlier release does not say what its fix commits changed."""
    assert review(monkeypatch, root, "--status") == 0
    reviewed = read_review_status(root)
    assert reviewed is not None
    assert reviewed.text.startswith(f"Reviewed {fix[:7]}")
    (verify,) = stored_runs(root, fix)
    older = {k: v for k, v in verify.items() if k != "since_discovery"}
    store = root / ".booley" / "common" / "reviews" / fix
    (store / f"{verify['run_id']}.json").write_bytes(json.dumps(older).encode())
    capsys.readouterr()

    assert review(monkeypatch, root, "--status") == 1

    said = capsys.readouterr().out
    assert "does not record what its fix commits changed" in said
    assert "Review Report:" not in said
    assert read_review_status(root) is None


@pytest.mark.parametrize("case", ["covered-files", "earlier-fix-commit", "waived-other-file"])
def test_verify_names_the_files_fix_commits_changed_that_no_review_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    """#7925: a covered file changed after discovery and not re-checked blocks Reviewed."""
    root, fix, verdicts, waive = fix_after_discovery(
        tmp_path, monkeypatch, feature_flags, agent, case
    )
    capsys.readouterr()

    exit_code = review(monkeypatch, root, "--verify", *waive)

    shown = capsys.readouterr().out
    if case == "waived-other-file":
        assert "changed since discovery, re-checked: rtl/a.sv, rtl/b.sv" in shown
        assert exit_code == 0
        assert_reviewed_until_the_run_forgets_its_changes(root, monkeypatch, capsys, fix)
        return
    unread = "rtl/b.sv, tb/tb.sv" if case == "covered-files" else "rtl/b.sv"
    blocked = f"fix commits changed files no review read: {unread}"
    assert exit_code == 1
    assert shown.splitlines()[1] == f"Not Reviewed: {blocked}"
    assert "changed since discovery, re-checked: rtl/a.sv" in shown
    assert f"changed since discovery, unreviewed: {unread}" in shown
    assert stored_runs(root, fix)[0]["outcome"] == "unreviewed-changes"
    if case == "earlier-fix-commit":
        write(root / "rtl" / "a.sv", fixed_source("a", 2))
        fix = commit_paths(root, "Fix again", "rtl/a.sv")
        agent.answer([{"verdicts": verdicts}])
        assert review(monkeypatch, root, "--verify") == 1
        assert f"Not Reviewed: {blocked}" in capsys.readouterr().out
    assert review(monkeypatch, root, "--status") == 1
    assert f"{fix[:12]}: not Reviewed ({blocked})" in capsys.readouterr().out
    assert read_review_status(root) is None


@pytest.mark.parametrize(
    "written",
    [
        "/gone/booley-review-x1/checkout/rtl/a.sv",
        "C:\\gone\\booley-specialist-ro-x1\\workspace\\rtl\\a.sv",
        "rtl\\a.sv",
    ],
    ids=["absolute", "windows-absolute", "backslashes"],
)
def test_a_finding_file_counts_only_for_the_path_it_names(written: str) -> None:
    """#7925: the Reviewer's spelling is re-checked; no other path it ends with or in is."""
    row = {"file": written, "status": "current"}
    discovery = {"commit": "a" * 40, "run_id": "1", "reviews": [{"introduced": [row]}]}
    facts = VerifyFacts(
        "2",
        "",
        "",
        "c" * 40,
        Base("b" * 40, "merge-base with local main", None, None),
        discovery,
        (),
        (),
        "",
        (),
        (),
        since_discovery=("a.sv", "checkout/rtl/a.sv", "rtl/a.sv"),
        covered=frozenset({"a.sv", "checkout/rtl/a.sv", "rtl/a.sv"}),
        lost_coverage=(),
        base_error=None,
    )

    document = verify_document(facts)

    assert document["since_discovery"] == [
        {"path": "a.sv", "read": "unreviewed"},
        {"path": "checkout/rtl/a.sv", "read": "unreviewed"},
        {"path": "rtl/a.sv", "read": "re-checked"},
    ]
    assert document["outcome"] == "unreviewed-changes"


def test_a_verify_run_keeps_lost_coverage_from_making_a_reviewed_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#7936: a commit whose rules loosen the review of a changed file is not Reviewed."""
    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve="major"))
    write(root / "rtl" / "a.sv", A_V2)
    write(root / ".booley" / "config" / "reviews.toml", BUGS.format(resolve="critical"))
    first = commit_paths(root, "Edit", "rtl/a.sv", ".booley/config/reviews.toml")
    agent.answer({"issues": [finding(summary=RESET, severity="critical")]})
    assert review(monkeypatch, root) == 1
    (run,) = stored_runs(root, first)
    fix = commit_source(root, FIX_1, "Fix")
    agent.answer([{"verdicts": [verdict(ids_of(run)[RESET], "fixed")]}])
    capsys.readouterr()

    assert review(monkeypatch, root, "--verify") == 0

    shown = capsys.readouterr().out
    assert shown.splitlines()[1] == "Not Reviewed: review coverage reduced"
    assert "rtl/a.sv lost rtl bugs, resolve major; now resolve critical" in shown
    assert review(monkeypatch, root, "--status") == 1
    said = capsys.readouterr().out
    assert said.startswith(f"{fix[:12]}: not Reviewed (review coverage reduced)\nReview Report:")
    assert read_review_status(root) is None
    (stored,) = stored_runs(root, fix)
    older = {k: v for k, v in stored.items() if k != "lost_coverage"}
    store = root / ".booley" / "common" / "reviews" / fix
    (store / f"{stored['run_id']}.json").write_bytes(json.dumps(older).encode())
    assert review(monkeypatch, root, "--status") == 1
    assert "does not record review coverage; run booley review --verify again" in (
        capsys.readouterr().out
    )
