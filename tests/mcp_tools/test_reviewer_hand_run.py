"""Hand-run Reviewer: inline spec text, opt-in failing exit, unscoped-file findings (issues #3269, #4052).

Every test drives a real Interactive Reviewer (no review state, no Goal recorder)
through its public run, with the model replaced by the shared scripted agent.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from booley.core.models import AgentResult
from booley.runtime.agents._backend_shared import recover_structured_output
from booley.runtime.endpoint_execution import EndpointOutcome
from booley.specialists.specialist import UnsupportedAgentOptionError
from tests.mcp_tools.reviewer_support import (
    ScriptedAgent,
    guide_of,
    install_agent,
    issue,
    open_findings,
    run_review,
)

BASE_ARGS = ["--scope", "rtl/dut.sv", "--category", "rtl", "--focus", "bugs"]
SPEC_ARGS = ["--scope", "rtl/dut.sv", "--category", "rtl", "--focus", "spec"]
TB_ARGS = ["--scope", "tb/tb.sv", "--category", "tb", "--focus", "quality"]
REPORTED = json.dumps({"issues": [issue(severity="CRITICAL")]})
EMPTY_EXAMPLE = 'A clean answer is:\n```json\n{"issues": []}\n```'


def rtl_args(focus: str) -> list[str]:
    """Arguments of an rtl review of ``rtl/dut.sv`` for *focus*."""
    return ["--scope", "rtl/dut.sv", "--category", "rtl", "--focus", focus]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project with RTL, testbench and firmware files."""
    for name in ("rtl/dut.sv", "tb/tb.sv", "fw/start.c"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// authored\n", encoding="utf-8", newline="\n")
    monkeypatch.delenv("BOOLEY_LOGS_DIR", raising=False)
    return tmp_path


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> ScriptedAgent:
    return install_agent(monkeypatch)


def review(project: Path, args: list[str]) -> EndpointOutcome:
    """Run one hand-run Reviewer invocation against *project*."""
    result, _ = run_review(["--work-dir", str(project), *args])
    return result


def test_spec_text_is_reviewed_and_reported(project: Path, agent: ScriptedAgent) -> None:
    text = "Reset drives q low.\nEnable is active high."
    agent.answer({"issues": [issue(category="spec")]})
    result = review(project, [*SPEC_ARGS, "--spec-text", text])
    assert result.exit_code == 0, result.report_text
    assert f"## Specification (source: inline text)\n\n{text}" in agent.calls[0].prompt
    assert f"Spec (inline text):\n{text}" in result.report_text


def test_spec_and_spec_text_together_is_a_usage_error(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run_review(["--work-dir", str(project), *SPEC_ARGS, "--spec", "s.md", "--spec-text", "x"])
    assert exit_info.value.code == 2
    assert "--spec-text: not allowed with argument --spec" in capsys.readouterr().err


def test_empty_spec_text_is_an_error(project: Path, agent: ScriptedAgent) -> None:
    result = review(project, [*SPEC_ARGS, "--spec-text", "  \n"])
    assert result.exit_code == 2
    assert "--spec-text must not be empty" in result.report_text
    assert agent.calls == []


def test_missing_spec_file_fails_while_same_words_as_spec_text_review(
    project: Path, agent: ScriptedAgent
) -> None:
    result = review(project, [*SPEC_ARGS, "--spec", "missing.md"])
    assert result.exit_code == 2
    assert str(project / "missing.md") in result.report_text
    assert agent.calls == []

    result = review(project, [*SPEC_ARGS, "--spec-text", "missing.md"])
    assert result.exit_code == 0, result.report_text
    assert "missing.md" in agent.calls[0].prompt


def test_completed_review_exits_zero_without_fail_on(project: Path, agent: ScriptedAgent) -> None:
    agent.answer({"issues": [issue()]})
    result = review(project, BASE_ARGS)
    assert result.exit_code == 0, result.report_text
    assert len(open_findings(result.detail)) == 1


@pytest.mark.parametrize(
    ("fail_on", "severity", "expected"),
    [
        ("major", "MAJOR", 1),
        ("major", "CRITICAL", 1),
        ("major", "MINOR", 0),
        ("critical", "CRITICAL", 1),
        ("critical", "MAJOR", 0),
        ("minor", "MINOR", 1),
    ],
)
def test_fail_on_threshold(
    project: Path, agent: ScriptedAgent, fail_on: str, severity: str, expected: int
) -> None:
    agent.answer({"issues": [issue(severity=severity)]})
    result = review(project, [*BASE_ARGS, "--fail-on", fail_on])
    assert result.exit_code == expected, result.report_text


@pytest.mark.parametrize("args", [BASE_ARGS, TB_ARGS], ids=["rtl", "tb"])
def test_unscoped_file_findings_are_filtered_as_source_scope(
    project: Path, agent: ScriptedAgent, args: list[str]
) -> None:
    """A finding in a file outside the review scope is audit evidence, never open (#4052)."""
    category = "quality" if args is TB_ARGS else "bugs"
    in_scope = args[1]
    (project / "sw").mkdir()
    (project / "sw/main.c").write_text("// authored\n", encoding="utf-8", newline="\n")
    unscoped = [project / "fw/start.c", project / "sw/main.c"]  # results use absolute paths
    agent.answer(
        {
            "issues": [
                *(
                    issue(file=str(path), summary="Stack never initialised", category=category)
                    for path in unscoped
                ),
                issue(severity="MINOR", file=in_scope, summary="Style nit", category=category),
            ]
        }
    )
    result = review(project, [*args, "--fail-on", "major"])
    assert result.exit_code == 0, result.report_text
    assert [row["file"] for row in open_findings(result.detail)] == [in_scope]
    assert [row["file"] for row in result.detail["issue_list"]] == [in_scope]
    assert sorted((row["file"], row["reason"]) for row in result.detail["filtered"]) == sorted(
        (str(path), "source_scope") for path in unscoped
    )
    assert "OUT OF SCOPE (firmware" not in result.report_text
    assert "outside explicit source scope" in result.report_text


def test_fw_scope_follows_scope_contract(project: Path, agent: ScriptedAgent) -> None:
    """``fw/`` has no scope special case: the ``.core`` roles and the scope contract decide."""
    (project / "design.core").write_text(
        "CAPI=2:\nname: ::fw:0\nfilesets:\n"
        "  rtl:\n    files: [rtl/dut.sv]\n"
        "  tb:\n    tags: [tb]\n    files: [tb/tb.sv]\n"
        "targets:\n  sim:\n    default_tool: verilator\n    filesets: [rtl, tb]\n",
        encoding="utf-8",
        newline="\n",
    )
    scope = "fw/start.c"
    result = review(project, ["--scope", scope, *TB_ARGS[2:]])
    assert result.exit_code == 0, result.report_text
    assert f"  - {scope}" in agent.calls[0].prompt
    assert "firmware" not in result.report_text.lower()

    agent.calls.clear()
    result = review(project, ["--scope", scope, *BASE_ARGS[2:]])
    assert result.exit_code == 2
    assert "Unsupported RTL source kind" in result.report_text
    assert "firmware" not in result.report_text.lower()
    assert agent.calls == []


# --- One call per focus: checklist and hunt guides together ---


@pytest.mark.parametrize(
    ("focus", "prefix"),
    [
        ("bugs", "bugs"),
        ("protocol", "protocol-cdc"),
        ("security", "security"),
        ("optimization", "optimization"),
    ],
    ids=["bugs", "protocol", "security", "optimization"],
)
def test_review_runs_checklist_and_hunt_in_one_call(
    project: Path, agent: ScriptedAgent, focus: str, prefix: str
) -> None:
    agent.answer({"issues": [issue(category=focus)]})
    result = review(project, rtl_args(focus))

    assert result.exit_code == 0, result.report_text
    assert len(agent.calls) == 1
    assert guide_of(agent.calls[0]) == f"{prefix}-checklist+{prefix}-hunt"
    assert len(result.detail["issue_list"]) == 1
    assert "guide_calls" not in result.detail


def test_duplicate_finding_id_keeps_first_open_for_counts_and_gating(
    project: Path, agent: ScriptedAgent
) -> None:
    args = [*BASE_ARGS, "--fail-on", "major"]
    first_open = issue(severity="MINOR", disposition="current")
    second_open = issue(severity="CRITICAL", disposition="current")
    agent.answer({"issues": [first_open, second_open]})
    result = review(project, args)
    assert result.exit_code == 0, result.report_text
    assert len(result.detail["issue_list"]) == 2
    assert result.detail["observation_count"] == 2
    assert result.detail["issues"] == 1
    assert result.detail["MINOR"] == 1
    assert result.detail["CRITICAL"] == 0
    assert result.detail["review_outcome"] == "corrective"


def test_advisory_duplicate_does_not_hide_an_open_finding(
    project: Path, agent: ScriptedAgent
) -> None:
    current = issue(severity="MAJOR", disposition="current")
    advisory = issue(severity="MAJOR", disposition="advisory")
    agent.answer({"issues": [current, advisory]})
    result = review(project, [*BASE_ARGS, "--fail-on", "major"])
    assert result.exit_code == 1, result.report_text
    assert len(result.detail["issue_list"]) == 2
    assert result.detail["issues"] == 1
    assert "INFO: preserved 1 advisory/historical observation(s)." in result.report_text


@pytest.mark.parametrize(
    ("args", "answer"), [(rtl_args("bugs"), {"issues": [{"severity": "BOGUS"}]})], ids=["bugs"]
)
def test_failed_review_call_is_not_retried(
    project: Path, agent: ScriptedAgent, args: list[str], answer: dict[str, Any]
) -> None:
    agent.answer(answer)
    result = review(project, args)
    assert result.exit_code == 2, result.report_text
    assert len(agent.calls) == 1
    assert "retrying" not in result.report_text


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("boom"), "no structured output"],
    ids=["raises", "no_structured_output"],
)
def test_failed_call_publishes_no_findings(
    project: Path, agent: ScriptedAgent, failure: Exception | str
) -> None:
    agent.answer([failure])
    result = review(project, BASE_ARGS)
    assert result.exit_code == 2, result.report_text
    assert result.detail["review_error"] is True
    assert "issue_list" not in result.detail


def test_unsupported_option_is_reported_as_the_error(project: Path, agent: ScriptedAgent) -> None:
    agent.answer(UnsupportedAgentOptionError("output_format is not supported here"))
    result = review(project, BASE_ARGS)
    assert result.exit_code == 2
    assert "output_format is not supported here" in result.report_text


@pytest.mark.parametrize(
    ("text", "exit_code"),
    [(f"{REPORTED}\n{EMPTY_EXAMPLE}", 2), (f"Checked {{each}} block.\n{EMPTY_EXAMPLE}", 0)],
    ids=["findings_beside_an_empty_example", "only_an_empty_list"],
)
def test_text_fallback_never_hides_reported_findings(
    project: Path, agent: ScriptedAgent, text: str, exit_code: int
) -> None:
    structured, fallback = recover_structured_output([text], provider="Claude")
    agent.answer(AgentResult(output=text, structured=structured, structured_fallback=fallback))
    result = review(project, [*BASE_ARGS, "--fail-on", "major"])
    assert result.exit_code == exit_code, result.report_text


@pytest.mark.parametrize(
    ("args", "category", "guide"),
    [
        (SPEC_ARGS, "spec", "spec-hunt"),
        (rtl_args("code_style"), "code_style", "code_style-checklist"),
        (rtl_args("bugs"), "bugs", "bugs-checklist+bugs-hunt"),
    ],
    ids=["spec", "code_style", "bugs"],
)
def test_review_makes_one_call_and_one_transcript(
    project: Path, agent: ScriptedAgent, args: list[str], category: str, guide: str
) -> None:
    extra = ["--spec-text", "Reset drives q low."] if category == "spec" else []
    transcripts = project / "transcripts"
    agent.answer({"issues": [issue(file=args[1], category=category)]})
    result = review(project, [*args, *extra, "--transcript-dir", str(transcripts)])
    assert result.exit_code == 0, result.report_text
    assert len(agent.calls) == 1
    (call,) = agent.calls
    assert guide_of(call) == guide
    assert call.transcript_path == transcripts / "reviewer.jsonl"
    assert "guide_calls" not in result.detail
    assert len(result.detail["issue_list"]) == 1


# --- TB quality: language checklists and one hunt call (issue #4021) ---

TB_LANGUAGE_SCOPES = {
    "hdl": ("tb/tb.sv", ["hdl-checklist"]),
    "cocotb": ("tb/test.py", ["cocotb-checklist"]),
    "cpp": ("tb/main.cpp", ["c-cpp-checklist"]),
    "all": (
        "tb/main.cpp,tb/test.py,tb/tb.sv",
        ["c-cpp-checklist", "hdl-checklist", "cocotb-checklist"],
    ),
}
TB_STYLE_MARKER = "Project style rule 4021"
_HEADING = re.compile(r"^## Review guide — .*$", flags=re.MULTILINE)


def tb_scope_args(scope: str) -> list[str]:
    return ["--scope", scope, *TB_ARGS[2:]]


def tb_project(root: Path) -> Path:
    for name in ("tb/test.py", "tb/main.cpp"):
        (root / name).write_text("// authored\n", encoding="utf-8", newline="\n")
    overlay = root / ".booley" / "config" / "tb_style_guide.md"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(TB_STYLE_MARKER, encoding="utf-8", newline="\n")
    return root


def write_sim_contract(project: Path) -> None:
    """A project simulation contract with custom sentinels and trace file."""
    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (project / ".booley" / "config" / "booley.toml").write_text(
        "[flows.sim]\n"
        'pass_sentinels = ["ALL TESTS OK"]\n'
        'fail_sentinels = ["TESTS BROKEN"]\n'
        'trace_files = ["waves.vcd"]\n',
        encoding="utf-8",
        newline="\n",
    )


@pytest.mark.parametrize("language", list(TB_LANGUAGE_SCOPES))
def test_tb_quality_runs_language_checklists_and_hunt_in_one_call(
    project: Path, agent: ScriptedAgent, language: str
) -> None:
    scope, checklists = TB_LANGUAGE_SCOPES[language]
    tb_project(project)
    first_file = scope.split(",")[0]
    agent.answer({"issues": [issue(file=first_file, category="quality")]})
    result = review(project, tb_scope_args(scope))

    assert result.exit_code == 0, result.report_text
    assert len(agent.calls) == 1
    system = agent.calls[0].system_prompt or ""
    assert _HEADING.findall(system) == [
        f"## Review guide — quality ({name})" for name in (*checklists, "tb-hunt")
    ]
    assert TB_STYLE_MARKER in system
    assert ("Canonical style guide for SystemVerilog" in system) == (language != "cpp")
    assert "guide_calls" not in result.detail


def test_tb_hunt_guide_defers_to_the_project_simulation_contract(
    project: Path, agent: ScriptedAgent
) -> None:
    """The hunt guide yields its sentinel and trace defaults to the project's configuration."""
    write_sim_contract(project)
    demand = issue(
        file="tb/tb.sv", summary="Testbench never prints [SIM_RESULT]", category="quality"
    )
    agent.answer({"issues": [demand]})
    result = review(project, TB_ARGS)
    (call,) = agent.calls
    guide = (call.system_prompt or "").split("## Review guide — quality (tb-hunt)")[1]
    contract = [line for line in guide.splitlines() if "Project Simulation Contract" in line]
    assert any("configured pass and fail sentinels" in line for line in contract)
    assert any("replace this guide's defaults" in line for line in contract)
    assert "never a finding" in guide
    assert "ALL TESTS OK" in call.prompt
    assert "waves.vcd" in call.prompt
    # What the hunt reports about the contract stays a model judgment: nothing is filtered.
    assert [row["summary"] for row in result.detail["issue_list"]] == [demand["summary"]]
    assert result.detail["filtered"] == []
