"""``booley review [<sha>]``: discover findings in one commit and store the Review Run (#3272).

Every test drives the real entry point (``booley -C <project> review ...``) against a temporary
Git repository, the real export, the real Declared Reviews loader and the real Reviewer behind
the shared ``ScriptedAgent``, never a live model.
"""

from __future__ import annotations

import json
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from booley.harness import booley as cli
from booley.measurement import base as base_module
from booley.runtime import auth_token
from booley.runtime.runtime_context import RuntimeLocation
from booley.specialists.review_change import ReviewChangeError
from tests.conftest import FeatureFlagHelper
from tests.mcp_tools.reviewer_support import ScriptedAgent, install_agent, issue
from tests.review.test_declared_reviews import SIM_CORE_ID, write_project
from tests.runtime.test_commit_export import (
    add_gitlink,
    commit_all,
    git,
    make_submodule,
    new_repository,
    write,
)
from tests.sandbox_venue_fake import place

A_V1 = "module a(input logic x);\n  // v1\n  assign y = x;\nendmodule\n"
A_V2 = "module a(input logic x);\n  // v2 committed edit\n  assign y = x;\nendmodule\n"
SPEC = "# Spec\nSPEC-TEXT-V1: the output follows the input.\n"
TABLE = """\
[sim_core.review]
rtl = ["code_style"]
tb = ["quality"]
spec = "docs/spec.md"

[sim_fifo.review]
rtl = ["code_style"]
spec = "docs/spec.md"
"""
BUGS = '[sim_core.review]\nrtl = ["bugs"]\nresolve = "{resolve}"\n'


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A shell outside any Job; the export's scratch lives under the test's own directory."""
    for name in ("BOOLEY_RUN_ID", "_BOOLEY_CLI_INVOCATION_ORIGIN", "BOOLEY_DIR"):
        monkeypatch.delenv(name, raising=False)
    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_root))
    return scratch_root


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> ScriptedAgent:
    """The scripted Reviewer model, with every Agent CLI counted as signed in.

    The scripted agent stands in for the provider, and a Reviewer launch with no named
    default checks for a signed-in CLI before its first call, so host sign-ins may not
    decide these tests.
    """
    monkeypatch.setattr(  # boundary: the host's Agent CLI sign-ins
        auth_token, "cli_logged_in", lambda *_a, **_kw: True
    )
    return install_agent(monkeypatch, snapshot=True)


def review(monkeypatch: pytest.MonkeyPatch, project: Path, *arguments: str) -> int:
    """Run ``booley -C <project> review <arguments>`` in a Sandbox; return its exit status."""
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")  # no proxy restoration into os.environ
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")  # the Sandbox spec hand-off
    monkeypatch.setattr(cli, "_host_install_authority_error", lambda *_: None)
    # The parser reads the ambient Project's Feature Flags; dispatch reads the selected one's.
    monkeypatch.chdir(project)
    monkeypatch.setattr(sys, "argv", ["booley", "-C", str(project), "review", *arguments])
    try:
        return cli._dispatch_main()
    except SystemExit as exit_request:
        return int(exit_request.code or 0)


def project_on_main(tmp_path: Path, flags: FeatureFlagHelper | None, reviews: str) -> Path:
    """A committed Project (Targets ``sim_core``, ``sim_fifo``) on ``main``, then ``feature``."""
    root = write_project(tmp_path / "proj", reviews)
    write(root / ".gitignore", "rtl/gen/\n")
    write(root / "rtl" / "a.sv", A_V1)
    write(root / "docs" / "spec.md", SPEC)
    if flags is not None:
        flags.enable(root / ".booley", "reviewed-commits")
    git(root, "init", "-q", "-b", "main")
    commit_all(root, "baseline")
    git(root, "checkout", "-q", "-b", "feature")
    return root


def stored_runs(root: Path, commit: str | None = None) -> list[dict[str, Any]]:
    """Every stored Review Run of *commit* (of any commit by default), oldest first."""
    folder = root / ".booley" / "common" / "reviews"
    pattern = f"{commit or '*'}/*.json"
    return [json.loads(path.read_bytes()) for path in sorted(folder.glob(pattern))]


def stored_report(root: Path, commit: str, run: dict[str, Any]) -> str:
    """The Markdown report stored beside the JSON of *run*."""
    path = root / ".booley" / "common" / "reviews" / commit / f"{run['run_id']}.md"
    return path.read_text(encoding="utf-8")


def finding(origin: str = "introduced", **overrides: Any) -> dict[str, Any]:
    row = issue(
        **{"file": "rtl/a.sv", "line": 3, "ticket_clause": "Output follows input", **overrides}
    )
    row["origin"] = origin
    return row


def _capture_review_snapshot(params: Any) -> tuple[Path, str, str | None, bool]:
    cwd = Path(params.cwd)
    base_copy = cwd / ".booley-merge-base" / "rtl" / "a.sv"
    base_text = base_copy.read_text(encoding="utf-8") if base_copy.is_file() else None
    read_only = bool(
        base_copy.is_file() and (stat.S_IMODE(base_copy.stat().st_mode) & stat.S_IWRITE) == 0
    )
    return cwd, (cwd / "rtl" / "a.sv").read_text(encoding="utf-8"), base_text, read_only


def test_review_runs_needed_reviews_in_the_export_and_keeps_every_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC1, AC3, AC4, AC5, AC7: one call for two Targets, none for an unchanged role."""
    root = project_on_main(tmp_path, feature_flags, TABLE)
    base = git(root, "rev-parse", "main")
    write(root / "rtl" / "a.sv", A_V2)
    commit = commit_all(root, "Edit a")
    write(root / "rtl" / "a.sv", "module a; // UNCOMMITTED\nendmodule\n")
    seen: list[tuple[Path, str, str | None, bool]] = []
    agent.on_call = lambda params: seen.append(_capture_review_snapshot(params))

    assert review(monkeypatch, root) == 0

    assert len(agent.calls) == 1
    (cwd, text, base_text, base_read_only), prompt = seen[0], agent.calls[0].prompt
    assert (text, base_text, base_read_only) == (A_V2, A_V1, True)
    assert root.resolve() not in cwd.resolve().parents and cwd.resolve() != root.resolve()
    assert all(
        snippet in prompt
        for snippet in (
            "Edit a",
            "+  // v2 committed edit",
            "SPEC-TEXT-V1",
            "single-commit synthetic snapshot without Git history",
            "git diff",
            "git show",
            ".booley-merge-base/<path>",
        )
    )
    (run,) = stored_runs(root, commit)
    assert run["kind"] == "discovery"
    assert run["commit"] == commit
    assert run["base"]["commit"] == base
    assert run["base"]["choice"] == "merge-base with local main"
    assert run["changed_files"] == ["rtl/a.sv"]
    assert run["outcome"] == "pass"
    rtl, tb = run["reviews"]
    assert (rtl["role"], rtl["focus"], rtl["outcome"]) == ("rtl", "code_style", "pass")
    assert rtl["targets"] == [
        {"target": SIM_CORE_ID, "files": ["rtl/a.sv", "rtl/b.sv", "rtl/gen/c.sv"], "needed": True},
        {
            "target": "::sim_core:0#sim_fifo",
            "files": ["rtl/a.sv", "rtl/b.sv", "rtl/gen/c.sv"],
            "needed": True,
        },
    ]
    assert (tb["role"], tb["focus"], tb["outcome"]) == ("tb", "quality", "not-needed")
    assert (tb["introduced"], tb["pre_existing"]) == ([], [])
    assert (run["message"].strip(), run["rules_changed"]) == ("Edit a", [])
    assert "booley_commit" not in run
    shown = capsys.readouterr().out
    assert shown.startswith("Review Report\nReviewed\n")
    where = shown.splitlines()[-1]
    assert where.startswith("Review Run ") and where.endswith(f"{run['run_id']}.json")
    markdown = stored_report(root, commit, run)
    assert markdown.startswith("# Review Report\n")
    assert "## Reviews not needed\n\n- tb quality: no changed file" in markdown

    assert review(monkeypatch, root) == 0

    assert len(stored_runs(root, commit)) == 2
    assert run["run_id"] in {kept["run_id"] for kept in stored_runs(root, commit)}


def test_review_older_commit_ignores_live_worktree_symlink_for_merge_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
) -> None:
    from tests.conftest import symlink_or_skip

    root = project_on_main(tmp_path, feature_flags, TABLE)
    write(root / "rtl" / "a.sv", A_V2)
    commit = commit_all(root, "Edit a")
    outside = tmp_path / "outside.sv"
    outside.write_text("// outside\n", encoding="utf-8", newline="\n")
    (root / "rtl" / "a.sv").unlink()
    symlink_or_skip(root / "rtl" / "a.sv", outside)
    seen: list[tuple[Path, str, str | None, bool]] = []
    agent.on_call = lambda params: seen.append(_capture_review_snapshot(params))

    assert review(monkeypatch, root, commit) == 0

    assert len(seen) == 1
    _cwd, text, base_text, base_read_only = seen[0]
    assert (text, base_text, base_read_only) == (A_V2, A_V1, True)


@pytest.mark.parametrize(
    ("answer", "resolve", "exit_code", "introduced", "pre_existing", "outcome"),
    [
        ([finding()], "major", 1, 1, 0, "open"),
        ([finding("pre_existing")], "major", 0, 0, 1, "pass"),
        ([finding(severity="MINOR")], "major", 0, 1, 0, "pass"),
        ([finding(file="rtl/b.sv", line=1)], "major", 0, 0, 0, "pass"),
        (RuntimeError("model unavailable"), "major", 2, 0, 0, "error"),
    ],
    ids=["introduced", "pre-existing", "below-resolve", "unchanged-file", "reviewer-error"],
)
def test_exit_code_follows_open_introduced_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
    answer: Any,
    resolve: str,
    exit_code: int,
    introduced: int,
    pre_existing: int,
    outcome: str,
) -> None:
    """AC6, AC7: exit 1 for an open introduced finding at or above resolve, 2 for an error."""
    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve=resolve))
    write(root / "rtl" / "a.sv", A_V2)
    commit = commit_all(root, "Edit a")
    agent.answer(answer if isinstance(answer, Exception) else {"issues": answer})

    assert review(monkeypatch, root, "--base", "main") == exit_code

    runs = stored_runs(root, commit)
    assert len(runs) == 1
    (rtl,) = runs[0]["reviews"]
    run = runs[0]
    assert (len(rtl["introduced"]), len(rtl["pre_existing"])) == (introduced, pre_existing)
    assert (rtl["outcome"], run["outcome"]) == (outcome, outcome)
    if introduced:
        assert rtl["introduced"][0]["file"] == "rtl/a.sv"
    shown = capsys.readouterr().out
    assert ("Needs you" in shown) == (exit_code == 1)
    assert ("Non-blocking: introduced" in shown) == (outcome == "pass" and introduced == 1)
    assert ("Non-blocking: pre-existing" in shown) == bool(pre_existing)


def test_a_submodule_pin_move_reviews_the_files_it_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
) -> None:
    """AC3 converse: a commit that only moves a pin reviews the Target's files inside it."""
    parent, _, _, _ = make_submodule(tmp_path)
    write(
        parent / "sim.core",
        "CAPI=2:\nname: ::sim_core:0\nfilesets:\n  rtl:\n    files: [sub/lib.v]\n"
        "    file_type: verilogSource\ntargets:\n  sim_core:\n    flow: sim\n"
        "    flow_options: {tool: verilator}\n    filesets: [rtl]\n    toplevel: lib\n",
    )
    write(parent / ".booley" / "config" / "booley.toml", "[project]\n")
    write(parent / ".booley" / "config" / "reviews.toml", BUGS.format(resolve="major"))
    feature_flags.enable(parent / ".booley", "reviewed-commits")
    commit_all(parent, "baseline")
    git(parent, "checkout", "-q", "-b", "feature")
    write(parent / "sub" / "lib.v", "module lib;\nendmodule\n")
    commit_all(parent / "sub", "move sub")
    commit = commit_all(parent, "bump sub")
    agent.answer({"issues": []})

    assert review(monkeypatch, parent) == 0

    prompt = agent.calls[0].prompt
    assert [call.prompt for call in agent.calls] == [prompt] * len(agent.calls), len(agent.calls)
    assert "sub/lib.v" in prompt
    assert "changed inside submodule sub" in prompt
    (run,) = stored_runs(parent, commit)
    assert run["changed_files"] == ["sub/lib.v"]


SUB_CORE = (
    "CAPI=2:\nname: ::sim_core:0\nfilesets:\n  rtl:\n    files: [{path}]\n"
    "    file_type: verilogSource\ntargets:\n  sim_core:\n    flow: sim\n"
    "    flow_options: {{tool: verilator}}\n    filesets: [rtl]\n    toplevel: lib\n"
)


def moved_submodule_project(
    tmp_path: Path, feature_flags: FeatureFlagHelper, path: str, *, nested: bool
) -> tuple[Path, str]:
    """A project whose Target lists *path* inside a submodule, and a commit moving that pin."""
    parent, _, _, _ = make_submodule(tmp_path)
    write(parent / "sim.core", SUB_CORE.format(path=path))
    write(parent / ".booley" / "config" / "booley.toml", "[project]\n")
    write(parent / ".booley" / "config" / "reviews.toml", BUGS.format(resolve="major"))
    feature_flags.enable(parent / ".booley", "reviewed-commits")
    commit_all(parent, "baseline")
    git(parent, "checkout", "-q", "-b", "feature")
    if nested:
        write(parent / "sub" / "inner" / "deep.v", "module lib;\nendmodule\n")
        commit_all(parent / "sub" / "inner", "move inner")
        commit_all(parent / "sub", "bump inner")
    else:
        write(parent / "sub" / "lib.v", "module lib;\nendmodule\n")
        commit_all(parent / "sub", "move sub")
    return parent, commit_all(parent, "bump sub")


def test_a_nested_submodule_pin_move_reviews_the_files_beneath_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
) -> None:
    """A nested pin is one changed path: every declared file under it counts as changed."""
    parent, commit = moved_submodule_project(
        tmp_path, feature_flags, "sub/inner/deep.v", nested=True
    )
    agent.answer({"issues": []})

    assert review(monkeypatch, parent) == 0

    assert "sub/inner/deep.v" in agent.calls[0].prompt
    (run,) = stored_runs(parent, commit)
    assert "sub/inner/deep.v" in run["changed_files"]


def test_a_submodule_with_unknown_changes_reviews_every_declared_file_under_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
) -> None:
    """The Base's pin missing from the submodule must not read as "nothing changed"."""
    parent, commit = moved_submodule_project(tmp_path, feature_flags, "sub/lib.v", nested=False)
    # No public entry point leaves the old pin out of an exportable submodule.
    monkeypatch.setattr(base_module, "_submodule_files", lambda *_: None)
    agent.answer({"issues": []})

    assert review(monkeypatch, parent) == 0

    (run,) = stored_runs(parent, commit)
    assert run["changed_files"] == ["sub", "sub/lib.v"]
    assert len(agent.calls) >= 1


def test_a_failure_before_the_model_call_is_an_error_result_and_the_run_is_stored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
) -> None:
    """AC6: a review that raises is an error result and the run is still stored."""
    root = project_on_main(tmp_path, feature_flags, TABLE)
    write(root / "rtl" / "a.sv", A_V2)
    commit = commit_all(root, "Edit a")

    def fail(*_: Any) -> Any:
        raise ReviewChangeError("`git diff` failed")

    monkeypatch.setattr("booley.harness.review_command.committed_review_change", fail)

    assert review(monkeypatch, root) == 2

    (run,) = stored_runs(root, commit)
    assert {r["outcome"] for r in run["reviews"]} == {"error", "not-needed"}
    assert run["outcome"] == "error"
    assert agent.calls == []


BUGS_ONLY = '[sim_core.review]\nrtl = ["bugs"]\n'


@pytest.mark.parametrize(
    ("reviews", "scenario", "arguments", "fragment"),
    [
        ('[sim_core.review]\nrtl = ["nonsense"]\n', "feature", (), "[sim_core.review] rtl"),
        (
            '[sim_core.review]\nrtl = ["bugs"]\nspec = "docs/missing.md"\n',
            "feature",
            (),
            "missing.md",
        ),
        (BUGS_ONLY, "main", (), "pass --base <sha>"),
        (BUGS_ONLY, "feature", ("--", "no-such-revision"), "is not a commit of this Project"),
        (BUGS_ONLY, "feature", ("--", "--exec=x"), "is not a commit of this Project"),
        (BUGS_ONLY, "feature", ("--base", "no-such-base"), "--base 'no-such-base' cannot be used"),
        (BUGS_ONLY, "feature", ("--target", "no-such-target"), "no-such-target"),
        (BUGS_ONLY, "unversioned", (), "rules must be versioned"),
        (BUGS_ONLY, "hook", (), "post-setup hook failed (rc=3)"),
        (BUGS_ONLY, "gitlink", (), "submodule objects missing for libs/core"),
    ],
    ids=[
        "unknown-focus",
        "missing-spec-file",
        "no-base",
        "unknown-revision",
        "option-as-revision",
        "unknown-base",
        "unknown-target",
        "unversioned-rules",
        "failing-hook",
        "unexportable-commit",
    ],
)
def test_refusals_exit_two_and_store_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
    reviews: str,
    scenario: str,
    arguments: tuple[str, ...],
    fragment: str,
) -> None:
    """AC6: a refusal before any Reviewer call exits 2 and leaves no Review Run."""
    root = project_on_main(tmp_path, feature_flags, reviews)
    if scenario == "main":
        git(root, "checkout", "-q", "main")
    else:
        write(root / "rtl" / "a.sv", A_V2)
    if scenario == "unversioned":
        git(root, "add", "-A", "-f")
        git(root, "rm", "-q", "-r", "--cached", ".booley")
    if scenario == "hook":
        write(root / ".booley" / "config" / "hooks" / "post-setup.py", "import sys\nsys.exit(3)\n")
    if scenario == "gitlink":
        add_gitlink(root, "libs/core")
    if scenario != "main":
        commit_all(root, "Edit a", staged_only=scenario in {"unversioned", "gitlink"})

    assert review(monkeypatch, root, *arguments) == 2

    assert fragment in capsys.readouterr().err
    assert not (root / ".booley" / "common" / "reviews").exists()
    assert agent.calls == []


def test_an_unwritable_store_exits_two_without_a_misleading_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Review Run that cannot be written is a failure, not a pass."""
    root = project_on_main(tmp_path, feature_flags, BUGS_ONLY)
    write(root / "rtl" / "a.sv", A_V2)
    commit_all(root, "Edit a")
    write(root / ".booley" / "common" / "reviews", "a file where the folder belongs\n")

    assert review(monkeypatch, root) == 2

    captured = capsys.readouterr()
    assert "ERROR: review failed" in captured.err
    assert captured.out == ""


def test_base_is_normalized_like_measure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
) -> None:
    """AC2: ``--base`` on another branch becomes its merge-base with the reviewed commit."""
    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve="major"))
    main = git(root, "rev-parse", "main")
    git(root, "checkout", "-q", "-b", "side", "main")
    write(root / "rtl" / "b.sv", "module b;\nendmodule\n")
    side = commit_all(root, "side work")
    git(root, "checkout", "-q", "feature")
    write(root / "rtl" / "a.sv", A_V2)
    commit = commit_all(root, "Edit a")
    agent.answer({"issues": []})

    assert review(monkeypatch, root, "--base", side) == 0

    (run,) = stored_runs(root, commit)
    assert run["base"] == {
        "commit": main,
        "choice": "--base, replaced by its merge-base with the measured commit",
        "requested": side,
        "no_base": None,
    }
    assert run["changed_files"] == ["rtl/a.sv"]


def test_target_run_is_not_stored_and_json_prints_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC5, AC6: ``--target`` stores nothing; a commit no review covers exits 0."""
    root = project_on_main(tmp_path, feature_flags, TABLE)
    write(root / "rtl" / "a.sv", A_V2)
    commit_all(root, "Edit a")

    assert review(monkeypatch, root, "--target", "sim_core", "--json") == 0

    printed = json.loads(capsys.readouterr().out)
    assert printed["kind"] == "discovery"
    assert [item["role"] for item in printed["reviews"]] == ["rtl", "tb"]
    assert [item["target"] for item in printed["reviews"][0]["targets"]] == [SIM_CORE_ID]
    assert not (root / ".booley" / "common" / "reviews").exists()

    git(root, "checkout", "-q", "-b", "docs", "main")
    write(root / "docs" / "spec.md", SPEC + "more\n")
    docs_only = commit_all(root, "Edit the spec")
    agent.calls.clear()

    assert review(monkeypatch, root) == 0

    shown = capsys.readouterr().out
    assert "nothing to review" in shown
    assert "rules changed since the Base: docs/spec.md" in shown
    assert agent.calls == []
    (docs_run,) = stored_runs(root, docs_only)
    assert (docs_run["outcome"], docs_run["rules_changed"]) == (
        "nothing-to-review",
        ["docs/spec.md"],
    )


def test_review_is_absent_while_its_flag_is_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """ADR 0095: without ``reviewed-commits`` enabled the command does not exist."""
    root = new_repository(tmp_path / "proj")
    write(root / ".booley" / "config" / "booley.toml", "[project]\n")
    commit_all(root, "baseline")

    assert review(monkeypatch, root) == 2

    assert "invalid choice: 'review'" in capsys.readouterr().err
    assert agent.calls == []


_UNCOVERED = "Changed files no Declared Review covers"
_NONE_DECLARED = "Not Reviewed: nothing to review: no Declared Review"
_UNTOUCHED = f"{_NONE_DECLARED} has a changed file since the Base"


@pytest.mark.parametrize(
    ("declared", "changes", "state", "uncovered"),
    [
        (False, {"rtl/a.sv": A_V2}, _NONE_DECLARED, ["rtl/a.sv"]),
        (
            True,
            {"rtl/new_block.sv": A_V2, "fw/boot.c": "x\n"},
            _UNTOUCHED,
            ["fw/boot.c", "rtl/new_block.sv"],
        ),
        (True, {"rtl/a.sv": A_V2, "fw/boot.c": "x\n"}, "Reviewed", ["fw/boot.c"]),
        (True, {"fw/old.c": None}, _UNTOUCHED, ["fw/old.c"]),
    ],
    ids=["no-reviews-toml", "uncovered-files", "one-review-passed", "only-a-deletion"],
)
def test_only_a_run_that_reviewed_something_makes_a_reviewed_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
    declared: bool,
    changes: dict[str, str | None],
    state: str,
    uncovered: list[str],
) -> None:
    """#7935: a run that called no Reviewer is not Reviewed; every report names uncovered files."""
    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve="major"))
    if not declared:
        git(root, "rm", "-q", ".booley/config/reviews.toml")
        git(root, "branch", "-f", "main", commit_all(root, "No reviews", staged_only=True))
    for name, text in changes.items():
        if text is None:  # deleted by the commit: put it on main first
            write(root / name, "x\n")
            git(root, "add", name)
            git(root, "branch", "-f", "main", commit_all(root, "Old", staged_only=True))
            git(root, "rm", "-q", name)
        else:
            write(root / name, text)
            git(root, "add", "-f", name)
    sha = commit_all(root, "Change", staged_only=True)
    agent.answer({"issues": []})

    assert review(monkeypatch, root) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[lines.index("Review Report") + 1] == state
    listed = lines[lines.index(_UNCOVERED) + 1 :]
    assert listed[: len(uncovered)] == [f"  {name}" for name in uncovered]
    assert listed[len(uncovered)] == ""
    (run,) = stored_runs(root)
    assert f"**{state}**" in stored_report(root, sha, run)
    reviewed = state == "Reviewed"
    assert bool(agent.calls) == reviewed
    assert review(monkeypatch, root, "--status") == (0 if reviewed else 1)
    said = capsys.readouterr().out
    if reviewed:
        assert said.startswith(f"{sha[:12]}: Reviewed (discovery Review Run")
    else:
        assert said == f"{sha[:12]}: not Reviewed (nothing to review)\n"


_ENTRY = '[[sim_core.review.paths]]\npaths = ["{glob}"]\nrtl = ["{focus}"]\n'
_NARROW_BASE = '[sim_core.review]\ntb = ["quality"]\n' + _ENTRY.format(
    glob="rtl/*.sv", focus="bugs"
)
_LOST_BUGS = "rtl/a.sv lost rtl bugs, resolve major"
_REDUCED = "Not Reviewed: review coverage reduced"


@pytest.mark.parametrize(
    ("before", "after", "state", "lines", "now"),
    [
        (BUGS.format(resolve="major"), "", _REDUCED, [_LOST_BUGS], [None]),
        (
            _NARROW_BASE,
            '[sim_core.review]\ntb = ["quality"]\n' + _ENTRY.format(glob="rtl/b.sv", focus="bugs"),
            _REDUCED,
            [_LOST_BUGS],
            [None],
        ),
        (
            BUGS.format(resolve="major"),
            BUGS.format(resolve="major") + 'exclude = ["rtl/a.sv"]\n',
            _REDUCED,
            [_LOST_BUGS],
            [None],
        ),
        (
            BUGS.format(resolve="major"),
            BUGS.format(resolve="critical"),
            _REDUCED,
            [f"{_LOST_BUGS}; now resolve critical"],
            ["critical"],
        ),
        (
            BUGS.format(resolve="major"),
            BUGS.format(resolve="major").replace('"bugs"', '"bugs", "code_style"'),
            "Reviewed",
            [],
            [],
        ),
        (BUGS.format(resolve="major"), BUGS.format(resolve="minor"), "Reviewed", [], []),
        (
            BUGS.format(resolve="major") + _ENTRY.format(glob="rtl/b.sv", focus="security"),
            BUGS.format(resolve="major"),
            "Reviewed",
            [],
            [],
        ),
        (
            '[sim_core.review]\nrtl = "bugs"\n',
            BUGS.format(resolve="major"),
            "Reviewed",
            ["the Base could not be compared: reviews.toml has 1 load error"],
            [],
        ),
    ],
    ids=[
        "reviews-toml-emptied",
        "path-entry-narrowed",
        "exclude-narrowed",
        "resolve-loosened",
        "review-added",
        "resolve-tightened",
        "unchanged-file-lost",
        "base-unreadable",
    ],
)
def test_a_commit_that_reduces_the_coverage_of_its_changed_files_is_not_reviewed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
    before: str,
    after: str,
    state: str,
    lines: list[str],
    now: list[str | None],
) -> None:
    """#7936: a changed file that lost a Declared Review it had at the Base is never Reviewed."""
    root = project_on_main(tmp_path, feature_flags, before)
    write(root / "rtl" / "a.sv", A_V2)
    write(root / ".booley" / "config" / "reviews.toml", after)
    git(root, "add", "-f", "rtl/a.sv", ".booley/config/reviews.toml")
    sha = commit_all(root, "Change", staged_only=True)
    agent.answer({"issues": []})

    assert review(monkeypatch, root) == 0

    shown = capsys.readouterr().out.splitlines()
    assert shown[shown.index("Review Report") + 1] == state
    listed = shown[shown.index("Review coverage") + 1 :] if lines else []
    assert listed[: len(lines)] == [f"  {line}" for line in lines]
    (run,) = stored_runs(root)
    assert [entry["now"] for entry in run["lost_coverage"]] == now
    assert f"**{state}**" in stored_report(root, sha, run)
    reviewed = state == "Reviewed"
    assert review(monkeypatch, root, "--status") == (0 if reviewed else 1)
    said = capsys.readouterr().out
    if reviewed:
        assert said.startswith(f"{sha[:12]}: Reviewed (discovery Review Run")
    else:
        assert said.startswith(f"{sha[:12]}: not Reviewed (review coverage reduced)\n")


def test_a_commit_that_drops_a_changed_file_from_its_fileset_is_not_reviewed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags: FeatureFlagHelper,
    agent: ScriptedAgent,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#7936: the Base resolves against its own export, so a core-file edit counts too."""
    root = project_on_main(tmp_path, feature_flags, BUGS.format(resolve="major"))
    core = (root / "sim.core").read_bytes().replace(b"[rtl/a.sv, ", b"[")
    (root / "sim.core").write_bytes(core)
    write(root / "rtl" / "a.sv", A_V2)
    sha = commit_all(root, "Change")
    agent.answer({"issues": []})

    assert review(monkeypatch, root) == 0

    shown = capsys.readouterr().out.splitlines()
    assert shown[shown.index("Review coverage") + 1] == f"  {_LOST_BUGS}"
    assert f"**{_REDUCED}**" in stored_report(root, sha, stored_runs(root)[0])
