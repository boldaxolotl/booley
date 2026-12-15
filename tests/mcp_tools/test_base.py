"""Tests for McpTool base class: argparse, reports, console output, admission, exit codes."""

from __future__ import annotations

import argparse
import contextlib
import errno
import io
import json
import os
import sys
from pathlib import Path, PurePosixPath
from unittest import mock

import pytest

from booley.flows.endpoint_admission import AdmissionContext
from booley.flows.endpoint_diff import read_source_dirs_from_toml
from booley.flows.source_fingerprint import as_str_list
from booley.mcp.base import EXIT_ERROR, EXIT_FAILURE, EXIT_SUCCESS, McpTool, McpToolResult
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import (
    HOST_OOM_KILL_NOTE,
    OOM_KILL_NOTE,
    EndpointOutcome,
    normalize_completion_error,
)
from tests.adapter_call_support import adapter_call
from tests.flows.report_headline import assert_paired_headline


class ConcreteMcpTool(McpTool):
    """Minimal concrete endpoint for testing."""

    name = "test_endpoint"
    description = "A test endpoint"

    def __init__(self, *, code_modifying: bool = False):
        self.code_modifying = code_modifying
        super().__init__()

    def _add_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--extra", default="")

    def _run(self) -> McpToolResult:
        return McpToolResult(exit_code=EXIT_SUCCESS)


@pytest.fixture
def human_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare human invocation: no ``BOOLEY_*`` variables."""
    for name in [name for name in os.environ if name.startswith("BOOLEY_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def slots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project runtime whose slot store is under tmp_path; returns the slots root."""
    root = tmp_path / "slots"
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(root))
    monkeypatch.delenv("BOOLEY_SLOT_TIMEOUT_S", raising=False)
    return root


def test_documented_mcp_result_name_remains_source_compatible() -> None:
    assert McpToolResult is EndpointOutcome


def test_mcp_adapter_preserves_structured_pre_state_rejection(capsys) -> None:
    class RejectingMcpTool(ConcreteMcpTool):
        def _pre_state_gate(self) -> McpToolResult:
            return McpToolResult(
                exit_code=EXIT_ERROR,
                detail={"acceptance_effect": "rejected"},
                report_text="blocked before state",
            )

    result = RejectingMcpTool().execute_cli([])

    assert result.exit_code == EXIT_ERROR
    assert result.outcome.detail == {"acceptance_effect": "rejected"}
    assert result.outcome.report_text == "blocked before state"
    assert capsys.readouterr().err == "blocked before state\n"


def test_mcp_adapter_passes_neutral_outcome_to_extension_hooks() -> None:
    class NeutralOutcomeMcpTool(ConcreteMcpTool):
        finalized_label: str | None = None

        def _run(self) -> EndpointOutcome:
            return EndpointOutcome(report_text="ok", display_label="target demo · 2 tests")

        def _finalize_result(self, result: McpToolResult) -> None:
            self.finalized_label = result.display_label

    endpoint = NeutralOutcomeMcpTool()

    assert endpoint.main([]) == EXIT_SUCCESS
    assert endpoint.finalized_label == "target demo · 2 tests"


def test_report_failure_is_returned_on_the_final_outcome(tmp_path: Path) -> None:
    class RecoveringMcpTool(ConcreteMcpTool):
        writes = 0

        def _run(self) -> EndpointOutcome:
            return EndpointOutcome(detail={"nested": {"fact": "kept"}}, report_text="PASS")

        def write_report(self, result: EndpointOutcome) -> Path | None:
            self.writes += 1
            if self.writes == 1:
                reserved = self.reserve_invocation_dir()
                assert reserved is not None
                path = reserved / "report.json"
                raise OSError(errno.EIO, "injected publication failure", path)
            return super().write_report(result)

    endpoint = RecoveringMcpTool()
    result = endpoint.execute_cli(["--report-dir", str(tmp_path / "reports")])

    assert result.exit_code == EXIT_ERROR
    assert result.outcome.detail["nested"] == {"fact": "kept"}
    completion_error = result.outcome.detail["completion_error"]
    assert {key: completion_error[key] for key in ("operation", "type", "path")} == {
        "operation": "publish report.json",
        "type": "OSError",
        "path": str(tmp_path / "reports/test_endpoint/1/report.json"),
    }
    assert "injected publication failure" in completion_error["message"]
    report = json.loads(
        (tmp_path / "reports/test_endpoint/1/report.json").read_text(encoding="utf-8")
    )
    assert report["detail"] == result.outcome.detail
    assert not (tmp_path / "reports/test_endpoint/2").exists()


def test_persistent_report_failure_preserves_primary_diagnosis(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class FailingMcpTool(ConcreteMcpTool):
        writes = 0

        def _run(self) -> EndpointOutcome:
            return EndpointOutcome(detail={"fact": "kept"}, report_text="PASS")

        def write_report(self, result: EndpointOutcome) -> Path | None:
            self.writes += 1
            path = self.reserve_invocation_dir()
            assert path is not None
            raise OSError(errno.EIO, f"publication failure {self.writes}", path / "report.json")

    endpoint = FailingMcpTool()
    result = endpoint.execute_cli(["--report-dir", str(tmp_path / "reports")])

    assert result.exit_code == EXIT_ERROR
    assert endpoint.writes == 2
    assert result.outcome.detail["fact"] == "kept"
    assert "publication failure 1" in result.outcome.detail["completion_error"]["message"]
    assert "publication failure 2" in result.outcome.detail["completion_errors"][0]["message"]
    assert "Traceback" not in capsys.readouterr().err


def test_finalize_failure_propagates_without_persisting_replacement_result() -> None:
    class FinalizeFailingMcpTool(ConcreteMcpTool):
        def _finalize_result(self, result: McpToolResult) -> None:
            raise RuntimeError("finalization failed")

    with pytest.raises(RuntimeError, match="finalization failed"):
        FinalizeFailingMcpTool().main([])


def test_self_printed_verdict_gets_only_the_completion_suffix(capsys) -> None:
    class SelfPrintingPersistenceFailure(ConcreteMcpTool):
        def _run(self) -> McpToolResult:
            print("design failed")
            return McpToolResult(exit_code=EXIT_FAILURE, report_text="design failed")

        def write_report(self, result: EndpointOutcome) -> Path | None:
            raise OSError(errno.EIO, "persistence failed")

    result = SelfPrintingPersistenceFailure().execute_cli([])

    captured = capsys.readouterr()
    assert result.exit_code == EXIT_ERROR
    assert captured.out == "design failed\n"
    assert "design failed" not in captured.err
    assert captured.err.count("Completion failure (publish report.json)") == 1
    assert "completion_errors" not in result.outcome.detail


_HOST = f"{HOST_OOM_KILL_NOTE}: the host ran out of memory, so the Job is not retried."
_KILL = (
    f"{OOM_KILL_NOTE}: the Sandbox reached its [sandbox].memory limit and the OOM killer took "
    "make (build, Target demo); the next run reserves the raised memory estimate."
)


@pytest.mark.parametrize(
    ("printed", "report_text", "echoed"),
    [
        pytest.param("design failed", f"{_KILL}\ndesign failed", _KILL, id="oom-kill-lead"),
        pytest.param("design failed", f"{_HOST}\ndesign failed", _HOST, id="host-lead"),
        pytest.param(
            "design failed",
            f"{_HOST}\n{_KILL}\ndesign failed",
            f"{_HOST}\n{_KILL}",
            id="host-and-limit-lead",
        ),
        pytest.param(
            "", f"{_HOST}\ndesign failed", f"{_HOST}\ndesign failed", id="host-nothing-printed"
        ),
    ],
)
def test_self_printed_verdict_gets_only_the_appended_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], printed: str, report_text: str, echoed: str
) -> None:
    """A note added around a verdict the tool already printed is shown without the verdict."""

    class SelfPrinting(ConcreteMcpTool):
        def _run(self) -> McpToolResult:
            if printed:
                print(printed)
            return McpToolResult(exit_code=EXIT_FAILURE, report_text=report_text)

    assert SelfPrinting().main(["--report-dir", str(tmp_path)]) == EXIT_FAILURE

    captured = capsys.readouterr()
    assert captured.out == (f"{printed}\n" if printed else "")
    assert captured.err == f"{echoed}\n"


def test_console_failure_is_normalized_and_the_report_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BrokenConsole(io.StringIO):
        def write(self, text: str) -> int:
            raise OSError("console unavailable")

    class Failing(ConcreteMcpTool):
        def _run(self) -> McpToolResult:
            return McpToolResult(exit_code=EXIT_FAILURE, report_text="boom")

    with monkeypatch.context() as console:
        console.setattr(sys, "stderr", BrokenConsole())
        result = Failing().execute_cli(["--report-dir", str(tmp_path)])

    assert result.exit_code == EXIT_ERROR
    assert result.outcome.detail["completion_error"]["operation"] == "publish console diagnosis"
    report = json.loads((tmp_path / "test_endpoint.json").read_text(encoding="utf-8"))
    assert report["detail"]["completion_error"]["operation"] == "publish console diagnosis"


@pytest.mark.parametrize(
    ("opt_in", "mutates_args", "budget", "argv", "holder_deadlines"),
    [
        pytest.param(False, False, None, [], [None], id="memory-class"),
        # The MCP watchdog budget becomes the holder deadline with 2x headroom.
        pytest.param(False, False, "600", [], [1200.0], id="budget-600"),
        pytest.param(False, False, "soon", [], [None], id="budget-unparseable"),
        pytest.param(True, False, None, ["--dry-run"], [], id="opt-in-dry-run"),
        pytest.param(False, False, None, ["--dry-run"], [None], id="dry-run-without-opt-in"),
        pytest.param(True, True, None, ["--dry-run"], [], id="dry-run-mutated-in-run"),
    ],
)
def test_memory_admission_during_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slots: Path,
    opt_in: bool,
    mutates_args: bool,
    budget: str | None,
    argv: list[str],
    holder_deadlines: list[float | None],
) -> None:
    """A memory-class tool holds one slot while ``_run`` executes, unless it only previews."""
    if budget is not None:
        monkeypatch.setenv("BOOLEY_SLOT_TIMEOUT_S", budget)
    holders: list[tuple[int, float | None]] = []
    waiters: list[object] = []

    class Observing(ConcreteMcpTool):
        JOB_CLASS = job_slots.CLASS_MEMORY
        non_persisting_dry_run = opt_in

        def _add_args(self, parser: argparse.ArgumentParser) -> None:
            parser.add_argument("--dry-run", action="store_true")

        def _run(self) -> McpToolResult:
            if mutates_args:
                self.args.dry_run = False
            held, waiting = job_slots.SlotStore(slots).snapshot(job_slots.CLASS_MEMORY)
            holders.extend((ticket.pid, ticket.timeout_s) for ticket in held)
            waiters.extend(waiting)
            return McpToolResult(exit_code=EXIT_SUCCESS)

    reports = tmp_path / "reports"
    assert Observing().main([*argv, "--report-dir", str(reports)]) == EXIT_SUCCESS

    assert holders == [(os.getpid(), deadline) for deadline in holder_deadlines]
    assert waiters == []
    assert reports.exists() is not opt_in
    assert list((slots / job_slots.CLASS_MEMORY).glob("*.json")) == []


def test_common_args_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOLEY_SLUG", "my-ticket")

    args = ConcreteMcpTool().parse_args(["--target", "lite"])

    assert args.slug == "my-ticket"
    assert not hasattr(args, "state_file")
    assert args.target == "lite"


def test_legacy_config_flag_is_rejected():
    endpoint = ConcreteMcpTool()
    with pytest.raises(SystemExit):
        endpoint.parse_args(["--config", "lite"])


@pytest.mark.parametrize(
    ("logs_dir", "cli_dir", "expected"),
    [
        pytest.param(None, None, None, id="no-env"),
        pytest.param("logs", None, "logs/.runtime/mcp-tool-reports", id="logs-dir-env"),
        pytest.param("logs", "cli", "cli", id="cli-over-env"),
    ],
)
def test_report_dir_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    human_env: None,
    logs_dir: str | None,
    cli_dir: str | None,
    expected: str | None,
) -> None:
    if logs_dir is not None:
        monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / logs_dir))
        monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / logs_dir / ".runtime"))
    argv = [] if cli_dir is None else ["--report-dir", str(tmp_path / cli_dir)]

    args = ConcreteMcpTool().parse_args(argv)

    assert args.slug == ""
    assert args.report_dir == (None if expected is None else tmp_path / expected)


def test_reserved_invocation_dir_reused_by_report(tmp_path: Path):
    report_dir = tmp_path / "reports"
    endpoint = ConcreteMcpTool()
    endpoint.parse_args(["--report-dir", str(report_dir)])

    reserved = endpoint.reserve_invocation_dir()
    assert reserved == report_dir / "test_endpoint" / "1"
    (reserved / "request.json").write_text("{}", encoding="utf-8")

    report_path = endpoint.write_report(McpToolResult(exit_code=EXIT_SUCCESS))
    assert report_path == reserved / "report.json"
    assert (reserved / "request.json").exists()

    next_path = endpoint.write_report(McpToolResult(exit_code=EXIT_SUCCESS))
    assert next_path == report_dir / "test_endpoint" / "2" / "report.json"


def test_invocation_dir_retries_when_concurrent_writer_claims_number(tmp_path: Path):
    report_dir = tmp_path / "reports"
    endpoint = ConcreteMcpTool()
    endpoint.parse_args(["--report-dir", str(report_dir)])
    endpoint_dir = report_dir / endpoint.name
    endpoint_dir.mkdir(parents=True)
    (endpoint_dir / "1").mkdir()
    contested = endpoint_dir / "2"
    original_mkdir = Path.mkdir
    raced = False

    def racing_mkdir(path: Path, *args, **kwargs):
        nonlocal raced
        if path == contested and not raced:
            raced = True
            original_mkdir(path)
            raise FileExistsError(path)
        return original_mkdir(path, *args, **kwargs)

    with mock.patch.object(Path, "mkdir", racing_mkdir):
        reserved = endpoint.reserve_invocation_dir()

    assert raced
    assert reserved == endpoint_dir / "3"


def _git(repo: Path, *args: str) -> str:
    import subprocess

    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_code_modifying_tool_resets_nothing_and_keeps_change_statistics(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "rtl").mkdir()
    (repo / "rtl/top.v").write_bytes(b"module top;\nendmodule\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")

    class CommittingTool(ConcreteMcpTool):
        def _run(self) -> McpToolResult:
            (repo / "rtl/top.v").write_bytes(b"module top;\nwire a;\nwire b;\nendmodule\n")
            _git(repo, "commit", "-q", "-a", "-m", "change")
            return McpToolResult(exit_code=EXIT_SUCCESS)

    env = os.environ.copy()
    env["BOOLEY_LOGS_DIR"] = str(tmp_path / "logs")
    env["BOOLEY_RUNTIME_DIR"] = str(tmp_path / "runtime")
    endpoint = adapter_call(CommittingTool(code_modifying=True))
    with mock.patch.dict(os.environ, env):
        result = endpoint.execute_cli(["--work-dir", str(repo)])

    assert result.exit_code == EXIT_SUCCESS
    assert (result.outcome.lines_added, result.outcome.lines_removed) == (2, 0)


def test_failure_reaches_stderr_once_and_the_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class Failing(ConcreteMcpTool):
        name = "failing_endpoint"

        def _run(self) -> McpToolResult:
            return McpToolResult(exit_code=EXIT_FAILURE, report_text="boom: the actual reason")

    report_dir = tmp_path / "reports"
    Failing().main(["--report-dir", str(report_dir)])

    assert capsys.readouterr().err.count("boom: the actual reason") == 1
    report = json.loads((report_dir / "failing_endpoint.json").read_text(encoding="utf-8"))
    assert report["report_text"] == "boom: the actual reason"


@pytest.mark.parametrize("announce", [False, True], ids=["silent", "announcing"])
def test_success_report_prints_only_when_announced(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], human_env: None, announce: bool
) -> None:
    """A PASS stays quiet unless the tool opts in, and an opted-in one prints it once."""

    class Passing(ConcreteMcpTool):
        announce_success_report = announce

        def _run(self) -> McpToolResult:
            return McpToolResult(exit_code=EXIT_SUCCESS, report_text="RESULT: PASS")

    assert Passing().main(["--report-dir", str(tmp_path)]) == EXIT_SUCCESS

    captured = capsys.readouterr()
    assert captured.out.count("RESULT: PASS") == int(announce)
    assert "RESULT: PASS" not in captured.err


def _emit(method: str, chunks: tuple[str, ...]) -> None:
    if method == "writelines":
        sys.stdout.writelines(chunks)
        return
    for chunk in chunks:
        if method == "buffer":
            sys.stdout.buffer.write(chunk.encode())
        else:
            sys.stdout.write(chunk)


_BLOCK = "[elab] FAIL\n\nRESULT: FAIL (0/1)"
_TABLE = "  Target   Area\n  top      1.0 kGE\n\nRESULT: PASS"


@pytest.mark.parametrize(
    ("method", "chunks", "report_text", "echoed"),
    [
        pytest.param("write", ("RESULT: FAIL\n",), "RESULT: FAIL", False, id="write"),
        pytest.param("writelines", ("RESULT: ", "FAIL\n"), "RESULT: FAIL", False, id="writelines"),
        # bwave's legacy-Windows fallback writes encoded bytes to sys.stdout.buffer.
        pytest.param("buffer", ("RESULT: FAIL\n",), "RESULT: FAIL", False, id="buffer"),
        pytest.param(
            "write",
            ("\x1b[1mTarget\x1b[0m   Status\n\x1b[32mRESULT: PASS\x1b[0m\n",),
            "Target   Status\nRESULT: PASS",
            False,
            id="ansi-styled",
        ),
        pytest.param("write", ("preamble\nBLOCKED\n",), "BLOCKED", False, id="whole-line"),
        # A short verdict must not match a streamed log line that only mentions it.
        pytest.param(
            "write", ("agent: the run is BLOCKED on a license\n",), "BLOCKED", True, id="mid-line"
        ),
        pytest.param("write", (f"noise\n{_TABLE}\n",), _TABLE, False, id="indented-block"),
        pytest.param(
            "write",
            ("subprocess output:\n    RESULT: FAIL\n",),
            "RESULT: FAIL",
            True,
            id="indented-echo",
        ),
        pytest.param("write", (f"noise\n{_BLOCK}\n",), _BLOCK, False, id="multi-line"),
        pytest.param("write", ("[lint] scanning\n",), "boom: the reason", True, id="unprinted"),
        # The witness drops old chunks, so its retained start is not a line start.
        pytest.param("write", ("x" * (1 << 20), "BLOCKED"), "BLOCKED", True, id="truncated-head"),
    ],
)
def test_printed_verdict_is_not_echoed_on_stderr(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    method: str,
    chunks: tuple[str, ...],
    report_text: str,
    echoed: bool,
) -> None:
    """A verdict ``_run`` already printed whole is not repeated; any other reaches stderr."""

    class Printing(ConcreteMcpTool):
        def _run(self) -> McpToolResult:
            _emit(method, chunks)
            return McpToolResult(exit_code=EXIT_FAILURE, report_text=report_text)

    before = sys.stdout
    assert Printing().main(["--report-dir", str(tmp_path)]) == EXIT_FAILURE

    assert sys.stdout is before
    captured = capsys.readouterr()
    assert captured.out == "".join(chunks)
    assert captured.err == (f"{report_text}\n" if echoed else "")


def _warning_admission(warning: str) -> contextlib.AbstractContextManager[object]:
    return contextlib.nullcontext(
        AdmissionContext(
            mode="unmanaged",
            slot_store=None,
            outer_token=None,
            role="test",
            execution_id=None,
            timeout_seconds=None,
            cancellation=lambda: False,
            memory_warning=warning,
        )
    )


@pytest.mark.parametrize(
    ("exit_code", "report_text", "warning", "fail_write"),
    [
        pytest.param(
            EXIT_SUCCESS, _TABLE, "Memory warning: running alone", False, id="pass-memory-warning"
        ),
        pytest.param(
            EXIT_FAILURE,
            _TABLE,
            "Memory warning: line 1\nMemory warning: line 2",
            False,
            id="fail-multiline-memory-warning",
        ),
        pytest.param(
            EXIT_SUCCESS,
            _TABLE,
            "Memory warning: running alone",
            True,
            id="memory-warning-and-completion-failure",
        ),
        pytest.param(
            EXIT_FAILURE,
            f"{_KILL}\n{_TABLE}",
            "Memory warning: running alone",
            False,
            id="oom-kill-and-memory-warning",
        ),
    ],
)
def test_self_printed_verdict_deduplicates_memory_warning_and_completion_suffixes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    report_text: str,
    warning: str,
    fail_write: bool,
) -> None:
    """Self-printed Flow verdicts print once even when post-run suffixes are appended."""

    class SelfPrintingFlow(ConcreteMcpTool):
        endpoint_kind = "flow"

        def admission(self, prepared: object) -> contextlib.AbstractContextManager[object]:
            return _warning_admission(warning)

        def _run(self) -> McpToolResult:
            print(_TABLE)
            return McpToolResult(exit_code=exit_code, report_text=report_text)

        def write_report(self, result: EndpointOutcome) -> Path | None:
            if fail_write:
                raise OSError(errno.EIO, "persistence failed")
            return super().write_report(result)

    report_dir = tmp_path / "reports"
    result = SelfPrintingFlow().execute_cli(["--report-dir", str(report_dir)])
    captured = capsys.readouterr()

    assert result.outcome.detail["memory_admission_warning"] == warning
    if fail_write:
        assert result.exit_code == EXIT_ERROR
        assert captured.out == f"{_TABLE}\n"
        assert _TABLE not in captured.err
        assert captured.err.startswith(f"{warning}\nCompletion failure (publish report.json)")
        assert result.outcome.report_text.startswith(
            f"{_TABLE}\n{warning}\nCompletion failure (publish report.json)"
        )
        return
    assert result.exit_code == exit_code
    persisted = json.loads((report_dir / "test_endpoint.json").read_text(encoding="utf-8"))
    assert persisted["report_text"] == f"{report_text}\n{warning}"
    assert persisted["detail"]["memory_admission_warning"] == warning
    if exit_code == EXIT_SUCCESS:
        assert captured.out == f"{_TABLE}\n{warning}\n" and captured.err == ""
    else:
        expected_err = f"{_KILL}\n{warning}\n" if report_text.startswith(_KILL) else f"{warning}\n"
        assert captured.out == f"{_TABLE}\n" and captured.err == expected_err


def test_completion_failure_before_memory_warning_keeps_deduplication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A completion failure recorded before a memory warning still avoids reprinting the verdict."""
    warning = "Memory warning: running alone"

    class ReversedSuffixFlow(ConcreteMcpTool):
        endpoint_kind = "flow"

        def admission(self, prepared: object) -> contextlib.AbstractContextManager[object]:
            return _warning_admission(warning)

        def _run(self) -> McpToolResult:
            print(_TABLE)
            outcome = McpToolResult(exit_code=EXIT_SUCCESS, report_text=_TABLE)
            return normalize_completion_error(
                outcome, OSError(errno.EIO, "progress failed"), "publish progress"
            )

    result = ReversedSuffixFlow().execute_cli(["--report-dir", str(tmp_path / "reports")])
    captured = capsys.readouterr()

    assert (
        result.exit_code == EXIT_ERROR
        and captured.out == f"{_TABLE}\n"
        and _TABLE not in captured.err
    )
    assert captured.err.startswith(
        "Completion failure (publish progress): "
    ) and captured.err.endswith(f"\n{warning}\n")
    assert result.outcome.report_text.startswith(
        f"{_TABLE}\nCompletion failure (publish progress): "
    )
    assert result.outcome.report_text.endswith(f"\n{warning}")


def test_witness_reports_no_buffer_when_stdout_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``hasattr(sys.stdout, "buffer")`` keeps telling the truth during ``_run``."""

    class NoBuffer:
        def write(self, text: str) -> int:
            return len(text)

        def flush(self) -> None:
            pass

    seen: list[bool] = []

    class Probing(ConcreteMcpTool):
        def _run(self) -> McpToolResult:
            seen.append(hasattr(sys.stdout, "buffer"))
            return McpToolResult()

    monkeypatch.setattr(sys, "stdout", NoBuffer())
    Probing().main(["--report-dir", str(tmp_path)])

    assert seen == [False]


def test_reused_endpoint_does_not_reuse_an_old_stdout_witness(
    capsys: pytest.CaptureFixture[str], human_env: None
) -> None:
    class ReusedEndpoint(ConcreteMcpTool):
        name = "reused_endpoint"

        def __init__(self) -> None:
            super().__init__()
            self.reject_during_preparation = False

        def _pre_state_gate(self) -> McpToolResult | None:
            if self.reject_during_preparation:
                return McpToolResult(exit_code=EXIT_ERROR, report_text="same verdict")
            return None

        def _run(self) -> McpToolResult:
            print("same verdict")
            return McpToolResult(exit_code=EXIT_FAILURE, report_text="same verdict")

    endpoint = ReusedEndpoint()
    assert endpoint.main([]) == EXIT_FAILURE
    capsys.readouterr()
    endpoint.reject_during_preparation = True

    assert endpoint.main([]) == EXIT_ERROR

    captured = capsys.readouterr()
    assert captured.err == "same verdict\n"


@pytest.mark.parametrize("slug", ["my-ticket", ""], ids=["slug", "no-slug"])
def test_report_names_the_tool_and_the_slug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, human_env: None, slug: str
) -> None:
    if slug:
        monkeypatch.setenv("BOOLEY_SLUG", slug)
    endpoint = ConcreteMcpTool()
    endpoint.parse_args(["--report-dir", str(tmp_path / "reports")])

    path = endpoint.write_report(McpToolResult(exit_code=0, detail={"warnings": 0}))

    assert path is not None
    data = json.loads(path.read_text(encoding="utf-8"))
    assert (data["mcp_tool"], data["slug"]) == ("test_endpoint", slug)
    assert "criterion_key" not in data and "criterion_met" not in data


def test_report_retry_reuses_reserved_invocation_after_atomic_failure(tmp_path: Path) -> None:
    report_dir = tmp_path / "reports"
    endpoint = ConcreteMcpTool()
    endpoint.parse_args(["--report-dir", str(report_dir)])
    reserved = endpoint.reserve_invocation_dir()
    assert reserved is not None
    report_path = reserved / "report.json"
    original_replace = Path.replace
    failed = False

    def fail_numbered_once(source: Path, destination: Path) -> Path:
        nonlocal failed
        if destination == report_path and not failed:
            failed = True
            raise OSError("injected report publication failure")
        return original_replace(source, destination)

    with (
        mock.patch.object(Path, "replace", fail_numbered_once),
        pytest.raises(OSError, match="injected report publication failure"),
    ):
        endpoint.write_report(McpToolResult(exit_code=EXIT_SUCCESS))

    path = endpoint.write_report(McpToolResult(exit_code=EXIT_ERROR))

    assert path == report_path
    assert json.loads(path.read_text(encoding="utf-8"))["exit_code"] == EXIT_ERROR
    assert not (report_dir / endpoint.name / "2").exists()


def test_exception_returns_actionable_durable_error(tmp_path: Path, capsys, caplog):
    report_dir = tmp_path / "reports"

    class FailingMcpTool(ConcreteMcpTool):
        def _run(self):
            raise ValueError("boom")

    endpoint = FailingMcpTool()
    caplog.set_level("DEBUG")
    exit_code = endpoint.main(["--report-dir", str(report_dir)])
    assert exit_code == EXIT_ERROR
    output = capsys.readouterr()
    assert output.out == ""
    assert "Traceback" not in output.err
    assert output.err.count("test_endpoint failed: ValueError: boom") == 1

    flat = json.loads((report_dir / "test_endpoint.json").read_text())
    numbered = json.loads((report_dir / "test_endpoint/1/report.json").read_text())
    assert flat["report_text"] == numbered["report_text"]
    assert "test_endpoint failed: ValueError: boom" in flat["report_text"]
    diagnostic = Path(flat["report_text"].rsplit(". Diagnostic: ", 1)[1])
    assert diagnostic.is_file()
    assert report_dir / "test_endpoint/1" not in diagnostic.parents
    assert "Traceback" in diagnostic.read_text(encoding="utf-8")
    assert any(record.exc_info for record in caplog.records if record.levelname == "DEBUG")


def test_exception_report_is_bounded_and_single_line(tmp_path: Path):
    report_dir = tmp_path / "reports"
    long_message = "first line\nsecond line " + "x" * 2_000

    class FailingMcpTool(ConcreteMcpTool):
        def _run(self):
            raise ValueError(long_message)

    result = FailingMcpTool().execute_cli(["--report-dir", str(report_dir)])

    assert result.exit_code == EXIT_ERROR
    diagnosis = result.outcome.report_text.split(". Diagnostic: ", 1)[0]
    assert "ValueError: first line second line" in diagnosis
    assert "\n" not in diagnosis
    assert len(diagnosis) < 1_100
    diagnostic = Path(result.outcome.report_text.rsplit(". Diagnostic: ", 1)[1])
    assert long_message in diagnostic.read_text(encoding="utf-8")


class _BoomMcpTool(ConcreteMcpTool):
    def _run(self) -> McpToolResult:
        raise ValueError("boom")


def test_exception_diagnostic_failure_does_not_mask_report(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    # A file where the diagnostic directory belongs makes the real write fail.
    (reports / ".endpoint-errors").write_bytes(b"not a directory")

    result = _BoomMcpTool().execute_cli(["--report-dir", str(reports)])

    assert result.exit_code == EXIT_ERROR
    assert result.outcome.report_text == "test_endpoint failed: ValueError: boom"


@pytest.mark.parametrize(
    ("resolver", "where"),
    [("resolver", "transcripts"), ("default", "reports"), ("resolver-raises", "reports")],
)
def test_exception_diagnostic_location(tmp_path: Path, resolver: str, where: str) -> None:
    class Resolving(_BoomMcpTool):
        def _add_args(self, parser: argparse.ArgumentParser) -> None:
            parser.add_argument("--transcript-dir", type=Path)

        def transcript_path(self) -> Path | None:
            if resolver == "resolver":
                return self.args.transcript_dir / "run.jsonl"
            if resolver == "resolver-raises":
                raise OSError("unavailable")
            return super().transcript_path()

    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    result = Resolving().execute_cli(
        ["--report-dir", str(tmp_path / "reports"), "--transcript-dir", str(transcripts)]
    )

    diagnostic = Path(result.outcome.report_text.rsplit(". Diagnostic: ", 1)[1])
    assert diagnostic.is_file()
    assert diagnostic.resolve().is_relative_to((tmp_path / where).resolve())


def test_non_persisting_dry_run_exception_creates_no_artifacts(tmp_path: Path):
    report_dir = tmp_path / "reports"
    transcript_dir = tmp_path / "transcripts"

    class FailingDryRunMcpTool(ConcreteMcpTool):
        non_persisting_dry_run = True

        def _add_args(self, parser: argparse.ArgumentParser) -> None:
            parser.add_argument("--dry-run", action="store_true")
            parser.add_argument("--transcript-dir", type=Path)

        def transcript_path(self):
            self.args.transcript_dir.mkdir(parents=True, exist_ok=True)
            return self.args.transcript_dir / "dry-run.jsonl"

        def _run(self):
            raise ValueError("boom")

    result = FailingDryRunMcpTool().execute_cli(
        ["--dry-run", "--report-dir", str(report_dir), "--transcript-dir", str(transcript_dir)]
    )

    assert result.exit_code == EXIT_ERROR
    assert result.outcome.report_text == "test_endpoint failed: ValueError: boom"
    assert not report_dir.exists()
    assert not transcript_dir.exists()


class MemoryMcpTool(ConcreteMcpTool):
    """ConcreteMcpTool classed as memory class: participates in slot-store admission."""

    JOB_CLASS = job_slots.CLASS_MEMORY


def test_unclassed_endpoint_skips_slot_store(tmp_path: Path, slots: Path) -> None:
    """JOB_CLASS=None (the default) means no admission and no claim files."""
    assert adapter_call(ConcreteMcpTool()).main(["--work-dir", str(tmp_path)]) == EXIT_SUCCESS
    assert not slots.exists()


def test_no_runtime_skips_slot_store(monkeypatch, tmp_path: Path):
    """A classed endpoint with no resolvable project (bare human invocation
    outside a project) runs unguarded — admission needs a slot store."""
    monkeypatch.delenv("BOOLEY_SLOTS_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_LOGS_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    # No .booley above tmp_path, so project discovery fails and
    # slots_dir() returns None.
    monkeypatch.chdir(tmp_path)

    endpoint = adapter_call(MemoryMcpTool())
    assert endpoint.main(["--work-dir", str(tmp_path)]) == EXIT_SUCCESS


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # A bare string would otherwise iterate character by character.
        ("rtl", ["rtl"]),
        (["a", 1, "b"], ["a", "b"]),
        ([], ["rtl"]),
        (42, ["rtl"]),
    ],
)
def test_as_str_list(value: object, expected: list[str]) -> None:
    assert as_str_list(value, ["rtl"]) == expected


def test_core_drives_source_dirs(tmp_path: Path):
    # A .core whose filesets place RTL under hdl/ and TB under verif/ drives
    # the (rtl_dirs, tb_dirs) result — parent dir of each declared file.
    (tmp_path / "design.core").write_text(
        "CAPI=2:\n"
        "name: ::demo\n"
        "filesets:\n"
        "  rtl: {files: [hdl/mod.sv]}\n"
        "  tb: {files: [verif/tb.sv], tags: [tb]}\n"
        "targets:\n"
        "  sim: {filesets: [rtl, tb], toplevel: tb}\n",
        encoding="utf-8",
    )
    rtl, tb = read_source_dirs_from_toml(tmp_path)
    assert rtl == ["hdl"]
    assert tb == ["verif"]


def test_no_core_returns_none(tmp_path: Path):
    # No .core authored under work_dir → None (caller falls back to defaults).
    assert read_source_dirs_from_toml(tmp_path) is None


# `booley session enter -- ... --report-dir /tmp/rep` reached the container as
# `C:/Users/.../Temp/rep` (MSYS rewrites POSIX argv). Linux reads that as a relative
# path, so the reports landed in a junk `C:` directory inside the user's repo.
_MANGLED = "C:/Users/someone/AppData/Local/Temp/rep-lint"


def _parse_report_dir(value: str, *, as_posix: bool = False) -> argparse.Namespace:
    """Parse ``--report-dir``, optionally with the POSIX pathlib flavour of the container.

    The mangled path is only wrong where the tool runs, in the Linux container;
    pinning the flavour tests that guard on a Windows host too.
    """
    # Built outside the patch: ``--work-dir``'s default needs a concrete ``Path.cwd()``.
    endpoint = ConcreteMcpTool()
    argv = ["--report-dir", value]
    if not as_posix:
        return endpoint.parse_args(argv)
    with mock.patch("booley.flows.endpoint_cli.Path", PurePosixPath):
        return endpoint.parse_args(argv)


def test_drive_lettered_report_dir_is_rejected_under_posix_paths(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        _parse_report_dir(_MANGLED, as_posix=True)
    err = capsys.readouterr().err
    assert "MSYS_NO_PATHCONV" in err
    assert "C:" in err


@pytest.mark.parametrize(
    ("value", "as_posix"),
    [
        pytest.param("/tmp/rep-lint", True, id="posix-container-path"),
        pytest.param("reports/lint", False, id="relative"),
        pytest.param("/tmp/rep-lint", False, id="absolute"),
        pytest.param("C/reports", False, id="letter-named-dir"),
        pytest.param(
            _MANGLED,
            False,
            id="windows-host-path",
            marks=pytest.mark.skipif(
                not Path(_MANGLED).is_absolute(), reason="C:/... is a host path only on Windows"
            ),
        ),
    ],
)
def test_report_dir_values_that_stay_valid(value: str, as_posix: bool) -> None:
    flavour = PurePosixPath if as_posix else Path
    assert _parse_report_dir(value, as_posix=as_posix).report_dir == flavour(value)


@pytest.mark.parametrize("run_id", ["sim-20260716T120000-1", None], ids=["set", "unset"])
def test_run_id_from_env_lands_in_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_id: str | None
) -> None:
    # The MCP dispatch exports BOOLEY_RUN_ID so polls can match reports by identity.
    monkeypatch.delenv("BOOLEY_RUN_ID", raising=False)
    if run_id is not None:
        monkeypatch.setenv("BOOLEY_RUN_ID", run_id)
    endpoint = ConcreteMcpTool()
    endpoint.parse_args(["--report-dir", str(tmp_path / "reports")])

    path = endpoint.write_report(McpToolResult(exit_code=EXIT_SUCCESS))

    assert path is not None
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data.get("run_id", "absent") == (run_id or "absent")


def test_target_help_override_reaches_the_cli_help(capsys: pytest.CaptureFixture[str]) -> None:
    class SimSubLoopMcpTool(ConcreteMcpTool):
        name = "sub_loop"
        target_help = "Target(s) the sim sub-loop drives. REQUIRED."

    with pytest.raises(SystemExit):
        SimSubLoopMcpTool().parse_args(["--help"])

    assert "sim sub-loop drives" in capsys.readouterr().out


@pytest.mark.parametrize("with_report_dir", [False, True], ids=["no-report-dir", "report-dir"])
def test_no_report_dir_warning(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    human_env: None,
    monkeypatch: pytest.MonkeyPatch,
    with_report_dir: bool,
) -> None:
    """A run that persists no verdict says so once, on one channel."""
    reports = tmp_path / "reports"
    argv = ["--report-dir", str(reports)] if with_report_dir else []
    caplog.set_level("WARNING")
    monkeypatch.chdir(tmp_path)

    assert ConcreteMcpTool().main(argv) == EXIT_SUCCESS

    warnings = [line for line in capsys.readouterr().err.splitlines() if "no --report-dir" in line]
    assert len(warnings) == int(not with_report_dir)
    assert all("test_endpoint" in line for line in warnings)
    assert not [record for record in caplog.records if "report-dir" in record.getMessage()]
    assert (reports / "test_endpoint.json").exists() is with_report_dir


def test_custom_endpoint_report_and_completion_carry_no_criterion(tmp_path):
    class EvaluatingTool(ConcreteMcpTool):
        def _run(self):
            self.set_criterion("actual", True)
            return McpToolResult(exit_code=EXIT_SUCCESS)

    tool = adapter_call(EvaluatingTool())
    reports = tmp_path / "reports"
    result = tool.execute_cli(["--work-dir", str(tmp_path), "--report-dir", str(reports)])
    assert result.exit_code == 0
    assert_paired_headline(reports, tool.name)
    flat = json.loads((reports / f"{tool.name}.json").read_text())
    assert "criterion_key" not in flat and "criterion_met" not in flat


def test_report_schema_follows_endpoint_kind(tmp_path: Path) -> None:
    """Each endpoint kind writes its own schema, whatever the endpoint is named."""
    from booley.flows.lint.flow import LintFlow
    from booley.specialists.reviewer import ReviewerSpecialist
    from tests.flows.test_flow_base import EchoFlow

    class SimNamedFlow(EchoFlow):
        name = "sim"

    class SimNamedTool(ConcreteMcpTool):
        name = "sim"

    cases = {
        "specialist": (ReviewerSpecialist(), []),
        "custom": (SimNamedFlow(), ["--target", "t"]),
        "lint": (LintFlow(), ["--target", "chosen"]),
        "local-sim": (SimNamedTool(), []),
        "local-other": (ConcreteMcpTool(), []),
    }
    documents = {}
    for key, (endpoint, argv) in cases.items():
        adapter_call(endpoint).parse_args(
            [*argv, "--work-dir", str(tmp_path), "--report-dir", str(tmp_path / key)]
        )
        path = endpoint.write_report(McpToolResult())
        documents[key] = json.loads(path.read_text(encoding="utf-8"))

    assert {key: document.get("$schema") for key, document in documents.items()} == {
        "specialist": "booley.specialist-report/v1",
        "custom": "booley.flow-report/v1",
        "lint": "booley.flow-report/v1",
        "local-sim": None,
        "local-other": None,
    }
    # A Project-local endpoint named ``sim`` is not the Simulation Flow.
    assert documents["local-sim"].keys() == documents["local-other"].keys()
