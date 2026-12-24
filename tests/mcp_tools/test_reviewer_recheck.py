"""Reviewer ``--recheck``: judge an earlier review's open findings against the current sources (#4522).

Every test drives a real Reviewer with only the model call mocked: a mocked full review
writes the input evidence file, then a mocked re-check reads it.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from booley.config.agent import AgentSettings, set_agent_settings
from booley.core.booley_dir import BooleyPaths
from booley.core.models import AgentCallParams
from booley.mcp._endpoint_dispatch import params_to_argv
from booley.mcp.base import McpToolResult
from booley.runtime.agents._policy import model_unavailable_error
from booley.specialists.reviewer import ReviewerSpecialist
from tests.adapter_call_support import adapter_call
from tests.agent_call_fake import install_agent
from tests.runtime.test_commit_export import commit_all, git

BASE_ARGS = ["--scope", "rtl/dut.sv", "--category", "rtl", "--focus", "bugs"]
RESET = "Wrong reset value"
ENABLE = "Enable polarity inverted"
NAMING = "Signal naming nit"
EXPECTED_V1_SHA256 = "ffb755063822f837b8852a5ec152396793e0a6c18b24e7ae1eced65b36441b0f"
V2_BYTES = b"// fixed v2\n"
EXPECTED_V2_SHA256 = "a0a965befc8e16819363503029aa081d8920b7176c14a164c8d02a88848bc5dc"
V3_BYTES = b"// fixed v3\n"
EXPECTED_V3_SHA256 = "6fb6d693a373c54d07fd379c978683d7c7871e985e7c76317eed7cf67a491934"


def finding(
    summary: str,
    severity: str = "MAJOR",
    disposition: str = "current",
    file: str = "rtl/dut.sv",
    line: int = 3,
    category: str = "bugs",
) -> dict[str, Any]:
    return {
        "severity": severity,
        "confidence": "HIGH",
        "category": category,
        "file": file,
        "line": line,
        "summary": summary,
        "kind": "code_defect",
        "disposition": disposition,
        "ticket_clause": "Reset clears output",
        "fix_suggestion": f"Fix: {summary}",
    }


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proj"
    for name in ("rtl/dut.sv", "rtl/other.sv"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"".join(b"// line %d\n" % n for n in range(1, 11)))
    monkeypatch.delenv("BOOLEY_LOGS_DIR", raising=False)
    return root


def _reviewer(root: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], output: str) -> Any:
    reviewer = adapter_call(ReviewerSpecialist())
    reviewer.parse_args(["--work-dir", str(root), *args])
    invoke = MagicMock(
        side_effect=lambda params: SimpleNamespace(
            output=output,
            # As a backend does: structured output only when the call asks for a schema.
            structured=json.loads(output) if params.output_format else None,
            structured_fallback=False,
        )
    )
    monkeypatch.setattr(reviewer, "_invoke_agent", invoke)
    return reviewer, invoke


def run_tool(
    root: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], payload: dict[str, Any]
) -> tuple[McpToolResult, MagicMock]:
    reviewer, invoke = _reviewer(root, monkeypatch, args, json.dumps(payload))
    return reviewer._run(), invoke


def full_review(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    issues: list[dict[str, Any]],
    args: list[str] | None = None,
) -> tuple[Path, dict[str, str]]:
    """Run a full review; returns its evidence file and each summary's finding ID."""
    result, _ = run_tool(root, monkeypatch, args or BASE_ARGS, {"issues": issues})
    assert result.exit_code == 0, result.report_text
    ids = {row["summary"]: row["finding_id"] for row in result.detail["issue_list"]}
    return Path(result.detail["audit_evidence"]), ids


def verdict(
    finding_id: str, status: str, file: str = "rtl/dut.sv", line: int = 3
) -> dict[str, Any]:
    entry: dict[str, Any] = {"finding_id": finding_id, "verdict": status}
    if status == "fixed":
        entry["evidence"] = {"file": file, "line": line, "reason": "Reset now clears q"}
    return entry


def recheck(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    evidence: Path,
    verdicts: list[dict[str, Any]],
    *extra: str,
    **payload: Any,
) -> tuple[McpToolResult, MagicMock]:
    return run_tool(
        root, monkeypatch, ["--recheck", str(evidence), *extra], {"verdicts": verdicts, **payload}
    )


def statuses(result: McpToolResult) -> dict[str, str]:
    return {row["summary"]: row["status"] for row in result.detail["issue_list"]}


def blocks_section(result: McpToolResult, title: str) -> list[dict[str, Any]]:
    """The stored blocks of the section named *title*."""
    assert result.report_blocks is not None
    (section,) = [item for item in result.report_blocks["sections"] if item["title"] == title]
    return section["blocks"]


def two_findings(project: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    return full_review(
        project,
        monkeypatch,
        [finding(RESET), finding(ENABLE, "MINOR", line=5), finding(NAMING, "MINOR", "advisory")],
    )


def test_recheck_sends_only_open_findings_and_reports_each_verdict(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    result, invoke = recheck(
        project,
        monkeypatch,
        evidence,
        [verdict(ids[RESET], "fixed"), verdict(ids[ENABLE], "still_open")],
    )

    assert result.exit_code == 0, result.report_text
    invoke.assert_called_once()
    prompt = invoke.call_args.args[0].prompt
    assert ids[RESET] in prompt
    assert ids[ENABLE] in prompt
    assert ids[NAMING] not in prompt
    assert NAMING not in prompt
    assert "Fix: Wrong reset value" in prompt
    assert "Reset clears output" in prompt
    assert statuses(result) == {RESET: "fixed", ENABLE: "still_open", NAMING: "advisory"}
    assert f"{RESET} (ID: {ids[RESET]}) — fixed" in result.report_text
    assert f"{ENABLE} (ID: {ids[ENABLE]}) — still open" in result.report_text
    assert result.report_text.endswith(f"Reviewer evidence: {result.detail['audit_evidence']}")
    assert Path(result.detail["audit_evidence"]) != evidence
    assert result.detail["recheck_of"] == str(evidence)
    assert result.detail["issues"] == 1


def test_recheck_reports_no_new_findings_from_extra_entries(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    result, _ = recheck(
        project,
        monkeypatch,
        evidence,
        [
            verdict(ids[RESET], "fixed"),
            verdict("0123456789abcdef", "still_open"),
            "not an object",
            verdict(ids[ENABLE], "maybe"),
            verdict(ids[RESET], "still_open"),
            verdict(ids[ENABLE], "still_open"),
        ],
        issues=[finding("Brand new problem")],
    )

    assert sorted(row["finding_id"] for row in result.detail["issue_list"]) == sorted(ids.values())
    assert "Brand new problem" not in result.report_text
    assert statuses(result) == {RESET: "fixed", ENABLE: "still_open", NAMING: "advisory"}
    assert sorted(row["reason"] for row in result.detail["rejected"]) == [
        "duplicate_verdict",
        "invalid_verdict",
        "unknown_finding",
        "unknown_finding",
    ]


NO_EVIDENCE = [
    None,
    {"file": "rtl/dut.sv", "line": 3},
    {"file": "rtl/missing.sv", "line": 3, "reason": "moved"},
    {"file": "rtl/dut.sv", "line": 999, "reason": "past the end"},
    {"file": "rtl/dut.sv", "line": 0, "reason": "not a line"},
    {"file": "rtl/dut.sv", "line": True, "reason": "bool is not a line"},
    {"file": "../outside.sv", "line": 1, "reason": "outside the work directory"},
    {"file": "rtl", "line": 1, "reason": "a directory"},
    "rtl/dut.sv:3",
    {"file": "rtl/dut\0.sv", "line": 1, "reason": "a NUL byte"},
]


def test_fixed_without_current_source_evidence_is_still_open(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project.parent / "outside.sv").write_text("// outside\n")
    path, ids = full_review(project, monkeypatch, [finding(RESET)])
    for evidence in NO_EVIDENCE:
        claim: dict[str, Any] = {"finding_id": ids[RESET], "verdict": "fixed"}
        if evidence is not None:
            claim["evidence"] = evidence
        result, _ = recheck(project, monkeypatch, path, [claim])

        assert statuses(result) == {RESET: "still_open"}, evidence
        assert "recheck_evidence" not in result.detail["issue_list"][0], evidence
        assert [row["reason"] for row in result.detail["rejected"]] == [
            "fixed_without_evidence"
        ], evidence
        assert "still open" in result.report_text, evidence


def test_fixed_with_evidence_keeps_the_citation(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, ids = full_review(project, monkeypatch, [finding(RESET)])
    result, _ = recheck(
        project, monkeypatch, path, [verdict(ids[RESET], "fixed", "rtl/other.sv", 10)]
    )

    record = result.detail["issue_list"][0]
    assert record["status"] == "fixed"
    assert record["recheck_evidence"] == {
        "file": "rtl/other.sv",
        "line": 10,
        "reason": "Reset now clears q",
    }
    assert result.detail["rejected"] == []


def test_omitted_finding_is_cant_tell(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    result, _ = recheck(project, monkeypatch, evidence, [verdict(ids[RESET], "fixed")])

    assert statuses(result)[ENABLE] == "cant_tell"
    assert f"{ENABLE} (ID: {ids[ENABLE]}) — can't tell" in result.report_text
    assert [row["reason"] for row in result.detail["rejected"]] == ["omitted_finding"]
    assert result.detail["issues"] == 1


def test_output_without_a_verdicts_wrapper_is_a_specialist_error(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, _ = two_findings(project, monkeypatch)
    reviewer, _ = _reviewer(project, monkeypatch, ["--recheck", str(evidence)], "All fixed.")
    result = reviewer._run()

    assert result.exit_code == 2
    assert "no verdicts JSON" in result.report_text
    assert result.detail["review_error"] is True
    assert result.detail["recheck_sample"]["scope_hashes"] == {"rtl/dut.sv": EXPECTED_V1_SHA256}
    assert result.detail["recheck_of"] == str(evidence)
    assert Path(result.detail["audit_evidence"]).is_file()


def test_provider_failure_is_a_specialist_error(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, _ = two_findings(project, monkeypatch)
    reviewer, invoke = _reviewer(project, monkeypatch, ["--recheck", str(evidence)], "")
    invoke.side_effect = RuntimeError("provider down")
    result = reviewer._run()

    assert result.exit_code == 2
    assert "provider down" in result.report_text


FAIL_ON_CASES = [
    ("major", "MAJOR", "fixed", 0),
    ("major", "MAJOR", "still_open", 1),
    ("major", "MAJOR", "cant_tell", 1),
    ("major", "MINOR", "still_open", 0),
    ("minor", "MINOR", "cant_tell", 1),
]


def test_fail_on_counts_only_still_open_and_cant_tell(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for fail_on, severity, status, expected in FAIL_ON_CASES:
        path, ids = full_review(
            project,
            monkeypatch,
            [finding(RESET, severity), finding(NAMING, "CRITICAL", "advisory")],
        )
        verdicts = [] if status == "cant_tell" else [verdict(ids[RESET], status)]
        result, _ = recheck(project, monkeypatch, path, verdicts, "--fail-on", fail_on)

        assert result.exit_code == expected, (fail_on, severity, status, result.report_text)


def test_recheck_without_fail_on_exits_zero(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, ids = full_review(project, monkeypatch, [finding(RESET, "CRITICAL")])
    result, _ = recheck(project, monkeypatch, path, [verdict(ids[RESET], "still_open")])

    assert result.exit_code == 0, result.report_text


def _edit(mutate: Callable[[dict[str, Any]], Any]) -> Callable[[Path], None]:
    def apply(path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        mutate(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    return apply


def _no_open(data: dict[str, Any]) -> None:
    for row in data["detail"]["issue_list"]:
        row["status"] = "fixed"


def _rg_rec(
    severity: str = "MAJOR", reason: str = "ok", actor: str = "reviewer", original: str = "MAJOR"
) -> dict[str, Any]:
    return {"original_severity": original, "severity": severity, "reason": reason, "actor": actor}


UNUSABLE = {
    "missing": (lambda p: p.unlink(), "evidence file not found"),
    "directory": (lambda p: (p.unlink(), p.mkdir()), "evidence file not found"),
    "not-json": (lambda p: p.write_text("{nope", encoding="utf-8"), "is not JSON"),
    "not-utf8": (lambda p: p.write_bytes(b"\xff\xfe\x00"), "is not JSON"),
    "array": (lambda p: p.write_text("[]", encoding="utf-8"), "is not a Reviewer evidence file"),
    "detail-version": (
        _edit(lambda d: d["detail"].update(review_detail_version=3)),
        "has detail version 3",
    ),
    "contract-version": (
        _edit(lambda d: d["detail"]["contract"].update(version=3)),
        "has contract version 3",
    ),
    "no-issue-list": (_edit(lambda d: d["detail"].pop("issue_list")), "has no findings list"),
    "bad-finding": (
        _edit(lambda d: d["detail"]["issue_list"].__setitem__(0, "x")),
        "finding 1 is malformed",
    ),
    "bad-severity": (
        _edit(lambda d: d["detail"]["issue_list"][0].update(severity="HUGE")),
        "finding 1 is malformed",
    ),
    "bad-fields": (
        _edit(lambda d: d["detail"]["issue_list"][0].pop("file")),
        "finding 1 is malformed",
    ),
    "bad-category": (
        _edit(lambda d: d["detail"]["contract"].update(category="sw")),
        "no usable review contract",
    ),
    "bad-focus": (
        _edit(lambda d: d["detail"]["contract"].update(focus="quality")),
        "no usable review contract",
    ),
    "empty-scope": (
        _edit(lambda d: d["detail"]["contract"].update(scope=[])),
        "no usable review contract",
    ),
    "no-open-findings": (_edit(_no_open), "has no open findings"),
    "bad-regrade-actor": (
        _edit(lambda d: d["detail"]["issue_list"][0].update(regrade=_rg_rec(actor="developer"))),
        "finding 1 is malformed",
    ),
    "bad-regrade-severity-mismatch": (
        _edit(lambda d: d["detail"]["issue_list"][0].update(regrade=_rg_rec(severity="MINOR"))),
        "finding 1 is malformed",
    ),
    "bad-regrade-blank-reason": (
        _edit(lambda d: d["detail"]["issue_list"][0].update(regrade=_rg_rec(reason="   "))),
        "finding 1 is malformed",
    ),
}


def test_unusable_evidence_file_is_refused(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for case, (damage, message) in UNUSABLE.items():
        path, _ = full_review(project, monkeypatch, [finding(RESET)])
        damage(path)
        result, invoke = recheck(project, monkeypatch, path, [])

        assert result.exit_code == 2, case
        assert message in result.report_text, case
        assert str(path) in result.report_text, case
        invoke.assert_not_called()


CONFLICTS = [
    (["--scope", "rtl/dut.sv"], "--scope"),
    (["--base", "HEAD"], "--base"),
    (["--category", "rtl"], "--category"),
    (["--focus", "bugs"], "--focus"),
    (["--spec", "spec.md"], "--spec"),
    (["--spec-text", "text"], "--spec-text"),
    (["--steer", "look at reset"], "--steer"),
    (["--scope", "rtl/dut.sv", "--steer", "x"], "--scope, --steer"),
]


def test_recheck_refuses_review_options(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, _ = full_review(project, monkeypatch, [finding(RESET)])
    for flags, named in CONFLICTS:
        result, invoke = recheck(project, monkeypatch, path, [], *flags)

        assert result.exit_code == 2, named
        assert (
            f"--recheck takes category, focus and scope from the evidence file; remove {named}"
            in result.report_text
        )
        invoke.assert_not_called()


def test_recheck_evidence_feeds_a_later_recheck(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    first, _ = recheck(
        project,
        monkeypatch,
        evidence,
        [verdict(ids[RESET], "fixed"), verdict(ids[ENABLE], "still_open")],
    )
    second_input = Path(first.detail["audit_evidence"])
    second, invoke = recheck(
        project, monkeypatch, second_input, [verdict(ids[ENABLE], "fixed", line=5)]
    )

    assert second.exit_code == 0, second.report_text
    prompt = invoke.call_args.args[0].prompt
    assert ids[ENABLE] in prompt
    assert ids[RESET] not in prompt
    assert statuses(second) == {RESET: "fixed", ENABLE: "fixed", NAMING: "advisory"}
    assert sorted(row["finding_id"] for row in second.detail["issue_list"]) == sorted(ids.values())
    carried = next(r for r in second.detail["issue_list"] if r["summary"] == RESET)
    assert carried["recheck_evidence"]["file"] == "rtl/dut.sv"
    assert second.detail["contract"]["category"] == "rtl"
    assert second.detail["contract"]["focus"] == "bugs"
    assert second.detail["contract"]["scope"] == ["rtl/dut.sv"]
    assert second.detail["recheck_of"] == str(second_input)
    assert second.detail["issues"] == 0


def test_recheck_dry_run_lists_findings_without_calling_the_model(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    before = sorted(evidence.parent.iterdir())
    result, invoke = recheck(project, monkeypatch, evidence, [], "--dry-run")

    assert result.exit_code == 0, result.report_text
    invoke.assert_not_called()
    assert result.detail["mode"] == "dry_run"
    assert ids[RESET] in result.report_text
    assert ids[ENABLE] in result.report_text
    assert sorted(result.detail["open_finding_ids"]) == sorted([ids[RESET], ids[ENABLE]])
    assert result.detail["carried_over"] == 1
    assert result.detail["category"] == "rtl"
    assert result.detail["focus"] == "bugs"
    assert result.detail["scope"] == ["rtl/dut.sv"]
    assert sorted(evidence.parent.iterdir()) == before


def test_recheck_grants_only_scope_files_that_still_exist(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(project.parent))
    path, ids = full_review(
        project,
        monkeypatch,
        [finding(RESET), finding(ENABLE, file="rtl/other.sv")],
        ["--scope", "rtl/dut.sv,rtl/other.sv", "--category", "rtl", "--focus", "bugs"],
    )
    (project / "rtl/other.sv").unlink()
    granted: list[tuple[Any, ...]] = []

    @contextlib.contextmanager
    def recording(params: Any, _access: Any, category: Any = None, **kwargs: Any) -> Iterator[Any]:
        granted.append((category, kwargs["scope"]))
        yield params, None

    monkeypatch.setattr("booley.specialists.specialist.isolated_agent_workspace", recording)
    install_agent(monkeypatch, {"verdicts": [verdict(ids[RESET], "fixed")]})
    reviewer = adapter_call(ReviewerSpecialist())
    reviewer.parse_args(["--work-dir", str(project), "--recheck", str(path)])
    result = reviewer._run()

    assert result.exit_code == 0, result.report_text
    assert granted == [("rtl", ("rtl/dut.sv",))]
    assert statuses(result) == {RESET: "fixed", ENABLE: "cant_tell"}
    assert result.detail["contract"]["scope"] == ["rtl/dut.sv", "rtl/other.sv"]
    assert result.detail["recheck_sample"] == {
        "scope_hashes": {"rtl/dut.sv": EXPECTED_V1_SHA256},
        "removed_scope": ["rtl/other.sv"],
        "head_sha": None,
    }


def test_removed_scope_file_is_named_in_the_prompt(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, _ = full_review(
        project,
        monkeypatch,
        [finding(RESET), finding(ENABLE, file="rtl/other.sv")],
        ["--scope", "rtl/dut.sv,rtl/other.sv", "--category", "rtl", "--focus", "bugs"],
    )
    (project / "rtl/other.sv").unlink()
    _, invoke = recheck(project, monkeypatch, path, [])

    prompt = invoke.call_args.args[0].prompt
    assert "removed since the review: rtl/other.sv" in prompt
    assert "  - rtl/dut.sv" in prompt


def test_spec_recheck_carries_the_reviewed_inline_spec(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "Reset drives q low.\nEnable is active high."
    path, ids = full_review(
        project,
        monkeypatch,
        [finding(RESET, category="spec")],
        ["--scope", "rtl/dut.sv", "--category", "rtl", "--focus", "spec", "--spec-text", text],
    )
    _, invoke = recheck(project, monkeypatch, path, [verdict(ids[RESET], "fixed")])

    assert f"## Specification (source: inline text)\n\n{text}" in invoke.call_args.args[0].prompt


def test_spec_recheck_reads_the_current_spec_file(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = project / "spec.md"
    spec.write_text("Original requirement.\n", encoding="utf-8")
    path, ids = full_review(
        project,
        monkeypatch,
        [finding(RESET, category="spec")],
        ["--scope", "rtl/dut.sv", "--category", "rtl", "--focus", "spec", "--spec", str(spec)],
    )
    spec.write_text("Amended requirement.\n", encoding="utf-8")
    _, invoke = recheck(project, monkeypatch, path, [verdict(ids[RESET], "fixed")])
    assert "Amended requirement." in invoke.call_args.args[0].prompt

    spec.unlink()
    _, invoke = recheck(project, monkeypatch, path, [verdict(ids[RESET], "fixed")])
    assert "## Specification" not in invoke.call_args.args[0].prompt


def test_mcp_recheck_argument_runs_the_same_recheck(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    argv = params_to_argv({"recheck": str(evidence), "fail_on": "major"})
    reviewer, _ = _reviewer(
        project,
        monkeypatch,
        argv,
        json.dumps(
            {"verdicts": [verdict(ids[RESET], "fixed"), verdict(ids[ENABLE], "still_open")]}
        ),
    )
    result = reviewer._run()

    assert statuses(result) == {RESET: "fixed", ENABLE: "still_open", NAMING: "advisory"}
    assert result.exit_code == 0  # the open finding is MINOR, below major


def test_recheck_reads_only_the_given_file_and_writes_only_its_evidence(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    elsewhere = project.parent / "elsewhere" / "kept.json"
    elsewhere.parent.mkdir()
    evidence.replace(elsewhere)
    booley_dir = BooleyPaths.from_ambient(project).common_dir
    assert not list((booley_dir / "common" / "reviewer-evidence").glob("*.json"))
    before = {p for p in booley_dir.rglob("*") if p.is_file()}

    result, _ = recheck(
        project,
        monkeypatch,
        elsewhere,
        [waived(ids[RESET]), verdict(ids[ENABLE], "fixed", line=5)],
        "--waive",
        ids[RESET],
        "Chosen by the integration",
    )

    assert result.exit_code == 0, result.report_text
    assert statuses(result)[RESET] == "waived"
    after = {p for p in booley_dir.rglob("*") if p.is_file()}
    assert after - before == {Path(result.detail["audit_evidence"])}
    assert before - after == set()
    assert elsewhere.exists()


def test_recheck_reports_an_open_finding_that_shares_its_id_with_an_advisory_one(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = full_review(
        project, monkeypatch, [finding(RESET), finding(RESET, disposition="advisory")]
    )
    result, _ = recheck(project, monkeypatch, evidence, [verdict(ids[RESET], "still_open")])

    assert result.exit_code == 0, result.report_text
    assert result.report_text.count(ids[RESET]) == 1
    assert [row["status"] for row in result.detail["issue_list"]] == ["still_open", "advisory"]


# --- --waive on a re-check (#4523) ---

WHY = "The reset value is chosen by the integration"


def waived(finding_id: str, ruling: str = "The reason holds.") -> dict[str, Any]:
    return {"finding_id": finding_id, "verdict": "waived", "waiver_ruling": ruling}


def test_waive_without_recheck_is_refused(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, invoke = run_tool(
        project, monkeypatch, [*BASE_ARGS, "--waive", "0123456789abcdef", WHY], {"issues": []}
    )

    assert result.exit_code == 2
    assert "--waive needs --recheck" in result.report_text
    invoke.assert_not_called()


def test_invalid_waiver_proposal_is_refused(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    cases = {
        "unknown": (["--waive", "0123456789abcdef", WHY], "0123456789abcdef"),
        "advisory": (["--waive", ids[NAMING], WHY], ids[NAMING]),
        "repeated": (["--waive", ids[RESET], WHY, "--waive", ids[RESET], "Again"], ids[RESET]),
        "blank": (["--waive", ids[RESET], "  "], ids[RESET]),
    }
    for case, (flags, named) in cases.items():
        result, invoke = recheck(project, monkeypatch, evidence, [], *flags)

        assert result.exit_code == 2, case
        assert f"--waive {named}" in result.report_text, case
        invoke.assert_not_called()
    result, invoke = recheck(
        project, monkeypatch, evidence, [], "--waive", "0123456789abcdef", WHY, "--dry-run"
    )
    assert result.exit_code == 2
    invoke.assert_not_called()


def test_accepted_waiver_is_waived_excluded_from_fail_on_and_listed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    result, invoke = recheck(
        project,
        monkeypatch,
        evidence,
        [waived(ids[RESET]), verdict(ids[ENABLE], "still_open")],
        "--waive",
        ids[RESET],
        WHY,
        "--fail-on",
        "major",
    )

    assert result.exit_code == 0, result.report_text
    prompt = invoke.call_args.args[0].prompt
    assert f"waiver proposal: {WHY}" in prompt
    assert '"waived"' in prompt
    assert statuses(result) == {RESET: "waived", ENABLE: "still_open", NAMING: "advisory"}
    record = next(r for r in result.detail["issue_list"] if r["summary"] == RESET)
    assert record["justification"] == WHY
    assert record["waiver_ruling"] == "The reason holds."
    assert result.detail["issues"] == 1
    assert f"{RESET} (ID: {ids[RESET]}) — waived" in result.report_text
    assert "ACCEPTED WAIVERS" in result.report_text
    assert (
        f"[MAJOR] rtl/dut.sv:3 — {RESET} (ID: {ids[RESET]}) — reason: {WHY}" in result.report_text
    )
    assert "RESULT: 0 fixed, 1 waived, 1 still open or can't tell" in result.report_text
    (table,) = blocks_section(result, "Findings")
    # A waived MAJOR is not warned about; the still open MINOR is.
    assert [(row[0], row[-1]) for row in table["rows"]] == [
        ("MAJOR", "waived"),
        ("MINOR", "still_open"),
        ("MINOR", "advisory"),
    ]
    assert table["tones"] == [None, "warn", None]


def test_refused_waiver_is_judged_as_usual_and_reported(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    ruling = "The cited reset is still wrong."
    result, _ = recheck(
        project,
        monkeypatch,
        evidence,
        [
            {**verdict(ids[RESET], "still_open"), "waiver_ruling": ruling},
            verdict(ids[ENABLE], "fixed", line=5),
        ],
        "--waive",
        ids[RESET],
        WHY,
        "--waive",
        ids[ENABLE],
        "Not needed",
        "--fail-on",
        "major",
    )

    assert result.exit_code == 1, result.report_text
    assert statuses(result) == {RESET: "still_open", ENABLE: "fixed", NAMING: "advisory"}
    assert f"still open — waiver refused: {ruling}" in result.report_text
    assert "fixed — waiver refused: the Reviewer gave no reason" in result.report_text
    assert "ACCEPTED WAIVERS" not in result.report_text
    assert result.detail["refused_waivers"] == [
        {"finding_id": ids[RESET], "justification": WHY, "ruling": ruling},
        {"finding_id": ids[ENABLE], "justification": "Not needed", "ruling": ""},
    ]
    assert all("justification" not in row for row in result.detail["issue_list"])
    (table,) = blocks_section(result, "Findings")
    assert [(row[0], row[-1]) for row in table["rows"]] == [
        ("MAJOR", "still_open"),
        ("MINOR", "advisory"),
        ("MINOR", "fixed"),
    ]
    assert table["tones"] == ["warn", None, "met"]
    assert blocks_section(result, "Refused Waivers") == [
        {"text": f"{ids[RESET]}: {ruling}", "tone": "warn"},
        {"text": f"{ids[ENABLE]}: —", "tone": "warn"},
    ]


def test_unsolicited_waived_verdict_is_still_open(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    for extra in ([], ["--waive", ids[ENABLE], WHY]):
        result, _ = recheck(
            project,
            monkeypatch,
            evidence,
            [waived(ids[RESET]), verdict(ids[ENABLE], "still_open")],
            *extra,
        )

        assert statuses(result)[RESET] == "still_open", extra
        assert [row["reason"] for row in result.detail["rejected"]] == ["unsolicited_waiver"]
        assert "ACCEPTED WAIVERS" not in result.report_text


def test_waived_finding_carries_over_without_rejudging(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    first, _ = recheck(
        project,
        monkeypatch,
        evidence,
        [waived(ids[RESET]), verdict(ids[ENABLE], "still_open")],
        "--waive",
        ids[RESET],
        WHY,
    )
    second, invoke = recheck(
        project,
        monkeypatch,
        Path(first.detail["audit_evidence"]),
        [verdict(ids[ENABLE], "fixed", line=5)],
    )

    assert second.exit_code == 0, second.report_text
    assert ids[RESET] not in invoke.call_args.args[0].prompt
    assert statuses(second)[RESET] == "waived"
    assert (
        next(r for r in second.detail["issue_list"] if r["summary"] == RESET)["justification"]
        == WHY
    )
    assert "ACCEPTED WAIVERS" in second.report_text
    assert f"(ID: {ids[RESET]}) — reason: {WHY}" in second.report_text

    third, invoke = recheck(project, monkeypatch, Path(second.detail["audit_evidence"]), [])

    assert third.exit_code == 0, third.report_text
    invoke.assert_not_called()
    assert statuses(third) == {RESET: "waived", ENABLE: "fixed", NAMING: "advisory"}
    assert f"(ID: {ids[RESET]}) — reason: {WHY}" in third.report_text
    assert Path(third.detail["audit_evidence"]).is_file()


def test_mcp_waive_argument_runs_the_same_waiver(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence, ids = two_findings(project, monkeypatch)
    argv = params_to_argv({"recheck": str(evidence), "waive": [[ids[RESET], WHY]]})
    reviewer, _ = _reviewer(
        project,
        monkeypatch,
        argv,
        json.dumps({"verdicts": [waived(ids[RESET]), verdict(ids[ENABLE], "still_open")]}),
    )
    result = reviewer._run()

    assert statuses(result)[RESET] == "waived"
    assert "ACCEPTED WAIVERS" in result.report_text


def test_recheck_records_sampled_scope_hashes_and_head_sha(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(project, "init", "-q", "-b", "main")
    commit_all(project, "initial")
    evidence, ids = two_findings(project, monkeypatch)
    initial_detail = json.loads(evidence.read_text(encoding="utf-8"))["detail"]
    original_contract = initial_detail["contract"]
    assert "recheck_sample" not in initial_detail

    (project / "rtl/dut.sv").write_bytes(V2_BYTES)
    head_v2 = commit_all(project, "fix reset")
    first, _ = recheck(
        project,
        monkeypatch,
        evidence,
        [verdict(ids[RESET], "fixed", line=1), verdict(ids[ENABLE], "still_open")],
    )
    assert first.exit_code == 0, first.report_text
    first_evidence = Path(first.detail["audit_evidence"])
    first_detail = json.loads(first_evidence.read_text(encoding="utf-8"))["detail"]
    assert first_detail["contract"] == original_contract
    assert first_detail["recheck_of"] == str(evidence)
    assert first_detail["recheck_sample"] == {
        "scope_hashes": {"rtl/dut.sv": EXPECTED_V2_SHA256},
        "removed_scope": [],
        "head_sha": head_v2,
    }

    (project / "rtl/dut.sv").write_bytes(V3_BYTES)
    second, _ = recheck(
        project, monkeypatch, first_evidence, [verdict(ids[ENABLE], "fixed", line=1)]
    )
    assert second.exit_code == 0, second.report_text
    assert second.detail["contract"] == original_contract
    assert second.detail["recheck_of"] == str(first_evidence)
    assert second.detail["recheck_sample"] == {
        "scope_hashes": {"rtl/dut.sv": EXPECTED_V3_SHA256},
        "removed_scope": [],
        "head_sha": head_v2,
    }


def test_recheck_hashes_immutable_snapshot_after_fallback(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "dut.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:dut:1.0\nfilesets:\n  rtl:\n    files: [rtl/dut.sv]\n"
        b"targets:\n  default:\n    filesets: [rtl]\n"
    )
    git(project, "init", "-q", "-b", "main")
    commit_all(project, "initial")
    evidence, ids = full_review(project, monkeypatch, [finding(RESET)])
    original_contract = json.loads(evidence.read_text(encoding="utf-8"))["detail"]["contract"]
    (project / "rtl/dut.sv").write_bytes(V2_BYTES)
    head_v2 = commit_all(project, "v2")

    seen_bytes: list[bytes] = []
    first_model = f"claude-refused-recheck-{uuid.uuid4().hex[:8]}"

    def respond(params: AgentCallParams) -> dict[str, Any]:
        if params.model == first_model:
            (project / "rtl/dut.sv").write_bytes(V3_BYTES)
            raise model_unavailable_error(params.model, "claude", "refused")
        seen_bytes.append((Path(params.cwd) / "rtl/dut.sv").read_bytes())
        (project / "rtl/dut.sv").write_bytes(b"// mutated after snapshot\n")
        return {"verdicts": [verdict(ids[RESET], "fixed", line=1)]}

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    install_agent(monkeypatch, respond)
    set_agent_settings(
        AgentSettings(
            default_cli="claude",
            auth={"claude": "api_key"},
            specialist_models={"reviewer": (first_model, "claude-opus-5-5")},
        )
    )
    try:
        reviewer = adapter_call(ReviewerSpecialist())
        reviewer.parse_args(["--work-dir", str(project), "--recheck", str(evidence)])
        result = reviewer._run()
    finally:
        set_agent_settings(None)

    assert result.exit_code == 0, result.report_text
    assert seen_bytes == [V3_BYTES]
    persisted = json.loads(Path(result.detail["audit_evidence"]).read_text(encoding="utf-8"))
    assert persisted["detail"]["contract"] == original_contract
    assert persisted["detail"]["recheck_of"] == str(evidence)
    assert persisted["detail"]["recheck_sample"] == {
        "scope_hashes": {"rtl/dut.sv": EXPECTED_V3_SHA256},
        "removed_scope": [],
        "head_sha": head_v2,
    }


def test_recheck_rejects_scope_path_escaping_work_dir(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project.parent / "outside.sv").write_bytes(b"// outside workspace\n")
    evidence, _ = full_review(project, monkeypatch, [finding(RESET)])
    payload = json.loads(evidence.read_text(encoding="utf-8"))
    payload["detail"]["contract"]["scope"] = ["../outside.sv"]
    evidence.write_text(json.dumps(payload), encoding="utf-8")

    result, _ = recheck(project, monkeypatch, evidence, [])

    assert result.exit_code == 2
    assert "escapes" in result.report_text
    assert "recheck_sample" not in result.detail


def test_regrade_updates_fail_on_records_metadata_and_chains(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2, AC4, AC5, AC7, AC8: re-grade updates --fail-on, preserves metadata, and chains."""
    evidence, ids = full_review(
        project, monkeypatch, [finding(RESET, "MAJOR", line=3), finding(ENABLE, "MAJOR", line=5)]
    )
    fid = ids[RESET]
    r1_arg = {"severity": "minor", "reason": "bounded by handshake", "actor": "developer"}
    first, invoke = recheck(
        project,
        monkeypatch,
        evidence,
        [{**verdict(fid, "still_open"), "regrade": r1_arg}, verdict(ids[ENABLE], "fixed", line=5)],
        "--fail-on",
        "major",
    )
    assert first.exit_code == 0, first.report_text
    invoke.assert_called_once()
    params = invoke.call_args.args[0]
    assert "regrade" in params.prompt
    assert "waiver proposal or source comment never decides severity" in params.system_prompt
    row = next(r for r in first.detail["issue_list"] if r["finding_id"] == fid)
    assert (row["status"], row["severity"], first.detail["MAJOR"], first.detail["MINOR"]) == (
        "still_open",
        "MINOR",
        0,
        1,
    )
    assert row["regrade"] == _rg_rec("MINOR", "bounded by handshake")
    assert "RE-GRADES (user-visible):" in first.report_text
    assert (
        f"  [MAJOR → MINOR] rtl/dut.sv:3 — {RESET} (ID: {fid}) — reason: bounded by handshake"
        in first.report_text
    )
    assert "(earlier re-check)" not in first.report_text and "(restored)" not in first.report_text
    (moves,) = blocks_section(first, "Re-grades")
    assert moves["headers"] == ["Finding ID", "Reason", "Severity"]
    assert moves["rows"] == [[fid, "bounded by handshake", "MAJOR → MINOR"]]
    assert moves["tones"] == ["warn"]

    r2_arg = {"severity": "CRITICAL", "reason": "corrupts bus on reset"}
    second, invoke2 = recheck(
        project,
        monkeypatch,
        Path(first.detail["audit_evidence"]),
        [{**verdict(fid, "still_open"), "regrade": r2_arg}],
        "--fail-on",
        "critical",
    )
    assert second.exit_code == 1, second.report_text
    invoke2.assert_called_once()
    assert "- original_severity: MAJOR" in invoke2.call_args.args[0].prompt
    row2 = next(r for r in second.detail["issue_list"] if r["finding_id"] == fid)
    assert (row2["severity"], row2["regrade"]) == (
        "CRITICAL",
        _rg_rec("CRITICAL", "corrupts bus on reset"),
    )
    assert (
        f"  [MAJOR → CRITICAL] rtl/dut.sv:3 — {RESET} (ID: {fid}) — reason: corrupts bus on reset"
        in second.report_text
    )

    third, _ = recheck(
        project,
        monkeypatch,
        Path(second.detail["audit_evidence"]),
        [verdict(fid, "still_open")],
        "--fail-on",
        "critical",
    )
    assert third.exit_code == 1
    assert (
        f"  [MAJOR → CRITICAL] rtl/dut.sv:3 — {RESET} (ID: {fid}) — "
        "reason: corrupts bus on reset (earlier re-check)" in third.report_text
    )

    r4_arg = {"severity": "MAJOR", "reason": "mitigated to single cycle"}
    fourth, _ = recheck(
        project,
        monkeypatch,
        Path(third.detail["audit_evidence"]),
        [{**verdict(fid, "still_open"), "regrade": r4_arg}],
        "--fail-on",
        "major",
    )
    assert fourth.exit_code == 1
    row4 = next(r for r in fourth.detail["issue_list"] if r["finding_id"] == fid)
    assert row4["regrade"] == _rg_rec("MAJOR", "mitigated to single cycle")
    assert (
        f"  [MAJOR → MAJOR (restored)] rtl/dut.sv:3 — {RESET} (ID: {fid}) — "
        "reason: mitigated to single cycle" in fourth.report_text
    )
    (moves4,) = blocks_section(fourth, "Re-grades")
    assert moves4["rows"] == [[fid, "mitigated to single cycle", "MAJOR → MAJOR (restored)"]]


_FIXED_EV = {"file": "rtl/dut.sv", "line": 3, "reason": "fixed"}
_OK_RG = {"severity": "MINOR", "reason": "no"}
MALFORMED_REGRADES: list[tuple[str, dict[str, Any], bool, str]] = [
    (
        "missing-reason",
        {"verdict": "still_open", "regrade": {"severity": "MINOR"}},
        False,
        "invalid_regrade",
    ),
    (
        "blank-reason",
        {"verdict": "still_open", "regrade": {"severity": "MINOR", "reason": "  "}},
        False,
        "invalid_regrade",
    ),
    (
        "non-str-reason",
        {"verdict": "still_open", "regrade": {"severity": "MINOR", "reason": 1}},
        False,
        "invalid_regrade",
    ),
    (
        "bad-sev",
        {"verdict": "still_open", "regrade": {"severity": "BLOCKER", "reason": "x"}},
        False,
        "invalid_regrade",
    ),
    ("no-sev", {"verdict": "still_open", "regrade": {"reason": "x"}}, False, "invalid_regrade"),
    (
        "same-sev",
        {"verdict": "still_open", "regrade": {"severity": "MAJOR", "reason": "x"}},
        False,
        "invalid_regrade",
    ),
    ("non-obj", {"verdict": "still_open", "regrade": "MINOR"}, False, "invalid_regrade"),
    (
        "on-fixed",
        {"verdict": "fixed", "evidence": _FIXED_EV, "regrade": _OK_RG},
        False,
        "regrade_not_still_open",
    ),
    (
        "on-waived",
        {"verdict": "waived", "waiver_ruling": "ok", "regrade": _OK_RG},
        True,
        "regrade_not_still_open",
    ),
    ("on-cant-tell", {"verdict": "cant_tell", "regrade": _OK_RG}, False, "regrade_not_still_open"),
]


def test_malformed_regrade_is_rejected_and_keeps_original_severity(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: malformed re-grades are recorded in rejected, keep original severity, and stay open."""
    path, ids = full_review(project, monkeypatch, [finding(RESET, "MAJOR")])
    fid = ids[RESET]
    for case, entry, waive, expected_reason in MALFORMED_REGRADES:
        extra = ["--waive", fid, "by design"] if waive else []
        result, _ = recheck(
            project,
            monkeypatch,
            path,
            [{"finding_id": fid, **entry}],
            "--fail-on",
            "major",
            *extra,
        )
        record = result.detail["issue_list"][0]
        assert (result.exit_code, record["status"], record["severity"], "regrade" in record) == (
            1,
            "still_open",
            "MAJOR",
            False,
        ), case
        assert [row["reason"] for row in result.detail["rejected"]] == [expected_reason], case


def test_developer_agent_supplied_severity_is_rejected() -> None:
    """AC6: all four Developer Agent input surfaces reject a supplied severity."""
    from jsonschema import Draft202012Validator

    from booley.harness.booley import _build_parser
    from booley.mcp.catalog import utility_tool_def
    from booley.mcp.flow_adapter import flow_schema

    rev_val = Draft202012Validator(utility_tool_def("booley_review")["schema"])
    assert list(rev_val.iter_errors({"verify": True, "severity": "MINOR"}))
    assert list(
        rev_val.iter_errors(
            {
                "verify": True,
                "waive": [{"finding_id": "f1", "justification": "ok", "severity": "MINOR"}],
            }
        )
    )
    spec_val = Draft202012Validator(flow_schema(ReviewerSpecialist()))
    assert list(spec_val.iter_errors({"recheck": "e.json", "severity": "MINOR"}))
    assert list(spec_val.iter_errors({"recheck": "e.json", "waive": [["f1", "ok", "MINOR"]]}))
    cli = _build_parser(frozenset({"reviewed-commits"}))
    for parser, argv in (
        (cli, ["review", "--verify", "--severity", "MINOR"]),
        (cli, ["review", "--verify", "--regrade", "MINOR"]),
        (ReviewerSpecialist(), ["--recheck", "e.json", "--severity", "MINOR"]),
        (ReviewerSpecialist(), ["--recheck", "e.json", "--regrade", "MINOR"]),
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2


def test_reviewer_and_recheck_pass_configured_codex_effort(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.agents._composition import set_backend_config

    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (project / ".booley" / "config" / "booley.toml").write_bytes(
        b'[models]\nreviewer = "gpt-6.1-sol"\ncodex_effort = "medium"\n'
    )
    monkeypatch.setenv("BOOLEY_DIR", str(project / ".booley"))
    monkeypatch.delenv("BOOLEY_GATEWAY_EFFORT", raising=False)
    set_agent_settings(None)
    set_backend_config(None)
    try:
        rev_res, rev_invoke = run_tool(
            project, monkeypatch, BASE_ARGS, {"issues": [finding(RESET)]}
        )
        assert rev_res.exit_code == 0, rev_res.report_text
        assert rev_invoke.call_args.args[0].reasoning_effort == "medium"
        evidence = Path(rev_res.detail["audit_evidence"])
        fid = rev_res.detail["issue_list"][0]["finding_id"]
        rec_res, rec_invoke = recheck(project, monkeypatch, evidence, [verdict(fid, "fixed")])
        assert rec_res.exit_code == 0, rec_res.report_text
        assert rec_invoke.call_args.args[0].reasoning_effort == "medium"
    finally:
        set_agent_settings(None)
        set_backend_config(None)
