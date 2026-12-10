"""The MCP server inspection owner grades a running server's catalog without Doctor.

Every assertion reads the returned ``DiagnosticReport``: severity, message, fix,
check ID and the details with their verbosity. The owner module is imported inside
a helper, as the sibling owner tests do.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest

from booley.audit.diagnostic_results import DiagnosticReport, Severity

_ALL_TOOLS = ["bwave", "lint", "mutation", "reviewer", "sim", "synth"]
_ADVISORY_ID = "interactive.mcp-tool-advisory-missing"


def _owner() -> Any:
    """The MCP server inspection owner module, imported where used."""
    return importlib.import_module("booley.mcp.server_inspection")


def _grade(
    tmp_path: Path,
    tools: list[str] | None = None,
    booley_toml: dict[str, Any] | None = None,
    *,
    fpga_covered: bool = False,
    **overrides: object,
) -> DiagnosticReport:
    """Grade a healthy catalog listing *tools*, with *overrides* applied, under *booley_toml*."""
    owner = _owner()
    main = tmp_path / ".booley"
    catalog: dict[str, object] = {
        "tools": _ALL_TOOLS if tools is None else tools,
        "errors": [],
        "logs_dir": str(main / "job_logs" / "s1"),
        "logs_dir_writable": True,
    }
    catalog.update(overrides)
    request = owner.RunningMcpServerGradingRequest(
        booley_toml=booley_toml or {}, fpga_covered=fpga_covered, main_booley_dir=main
    )
    return owner.grade_running_mcp_server(request, catalog)


def _summary(report: DiagnosticReport) -> list[tuple[Severity, str]]:
    return [(finding.severity, finding.message) for finding in report.findings]


def test_malformed_payload_fails(tmp_path):
    for tools, errors in ((None, []), ([1], []), ([], "x")):
        report = _owner().grade_running_mcp_server(
            _owner().RunningMcpServerGradingRequest(
                booley_toml={}, fpga_covered=False, main_booley_dir=tmp_path
            ),
            {"tools": tools, "errors": errors},
        )

        assert _summary(report) == [(Severity.FAIL, "MCP server probe returned malformed payload")]
        assert report.findings[0].fix == "rebuild sandbox image"


def test_missing_required_endpoint_fails(tmp_path):
    report = _grade(tmp_path, ["bwave", "lint", "sim"])

    assert _summary(report) == [(Severity.FAIL, "MCP missing required endpoint(s): synth")]
    assert report.findings[0].fix == "fix [flows.<name>].enabled or reinstall Booley"
    # A disabled Flow is not required; B-Wave always is.
    toml = {"flows": {"synth": {"enabled": False}}}
    assert _summary(_grade(tmp_path, ["lint", "sim"], toml)) == [
        (Severity.FAIL, "MCP missing required endpoint(s): bwave")
    ]


def test_missing_advisory_endpoint_warns_with_unchanged_check_id(tmp_path):
    report = _grade(tmp_path, ["bwave", "lint", "sim", "synth", "reviewer"])

    assert _summary(report) == [
        (Severity.PASS, "MCP server exposes 5 MCP tool(s)"),
        (Severity.WARN, "MCP missing documented interactive endpoint(s): mutation"),
    ]
    warning = report.findings[1]
    assert (warning.check_id, warning.fix) == (_ADVISORY_ID, "")
    assert report.health.exit_code == 0


def test_fpga_endpoint_required_only_when_covered_and_enabled(tmp_path):
    expected = [(Severity.FAIL, "MCP missing required endpoint(s): fpga")]

    assert _summary(_grade(tmp_path, fpga_covered=True)) == expected
    assert _summary(_grade(tmp_path, fpga_covered=False))[0][0] is Severity.PASS
    off = {"flows": {"fpga": {"enabled": False}}}
    assert _summary(_grade(tmp_path, None, off, fpga_covered=True))[0][0] is Severity.PASS
    covered = _grade(tmp_path, [*_ALL_TOOLS, "fpga"], fpga_covered=True)
    assert _summary(covered)[0][0] is Severity.PASS


def test_explicit_opt_out_drops_advisory_endpoint(tmp_path):
    tools = ["bwave", "lint", "sim", "synth"]

    both = _grade(tmp_path, tools)
    reviewer_off = _grade(tmp_path, tools, {"specialists": {"reviewer": {"enabled": False}}})
    mutation_off = _grade(tmp_path, tools, {"flows": {"mutation": {"enabled": False}}})
    both_off = _grade(
        tmp_path,
        tools,
        {
            "specialists": {"reviewer": {"enabled": False}},
            "flows": {"mutation": {"enabled": False}},
        },
    )
    odd_table = _grade(tmp_path, tools, {"specialists": "not a table"})

    assert both.findings[1].message.endswith("mutation, reviewer")
    assert reviewer_off.findings[1].message.endswith("endpoint(s): mutation")
    assert mutation_off.findings[1].message.endswith("endpoint(s): reviewer")
    assert [f.severity for f in both_off.findings] == [Severity.PASS]
    assert odd_table.findings[1].message.endswith("mutation, reviewer")


def test_healthy_catalog_passes_and_lists_tools_verbose_only(tmp_path):
    report = _grade(tmp_path)

    assert _summary(report) == [(Severity.PASS, "MCP server exposes 6 MCP tool(s)")]
    assert report.health.clean
    assert [(d.message, d.verbose_only, d.after_finding) for d in report.details] == [
        ("    bwave, lint, mutation, reviewer, sim, synth", True, 1)
    ]


def _running_catalog(main: Path, case: str) -> object:
    """The catalog route's reply for *case*, against the Main Booley Directory *main*."""
    logs = str(main / "job_logs" / "s1")
    healthy: dict[str, object] = {
        "tools": _ALL_TOOLS,
        "errors": [],
        "logs_dir": logs,
        "logs_dir_ok": True,
        "logs_dir_writable": True,
    }
    if case == "job-logs-symlink-escapes":
        outside = main.parent / "elsewhere"
        outside.mkdir()
        try:
            (main / "job_logs").symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are unavailable on this host")
    overrides: dict[str, dict[str, object]] = {
        "missing-required": {"tools": [t for t in _ALL_TOOLS if t != "sim"]},
        "missing-advisory": {"tools": [t for t in _ALL_TOOLS if t != "reviewer"]},
        "discovery-errors": {"errors": ["boom"]},
        # The server's own substring flag would accept another checkout's `.booley`.
        "logs-outside-main": {
            "logs_dir": str(main.parent / "other" / ".booley" / "job_logs" / "s1")
        },
        "logs-unwritable": {"logs_dir_writable": False},
        "job-logs-symlink-escapes": {},
        "linked-worktree-logs": {"logs_dir": str(main / "job_logs" / "s1-abcd1234")},
        "logs-dir-invalid": {"logs_dir": "\x00"},
    }
    if case == "logs-writable-unreported":
        return {key: value for key, value in healthy.items() if key != "logs_dir_writable"}
    if case in overrides:
        return {**healthy, **overrides[case]}
    return {"no-catalog-none": None, "no-catalog-list": []}[case]


_LOG_FAIL = [(Severity.FAIL, "MCP interactive log setup failed")]


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("missing-required", [(Severity.FAIL, "MCP missing required endpoint(s): sim")]),
        (
            "missing-advisory",
            [
                (Severity.PASS, "MCP server exposes 5 MCP tool(s)"),
                (Severity.WARN, "MCP missing documented interactive endpoint(s): reviewer"),
            ],
        ),
        ("discovery-errors", [(Severity.FAIL, "MCP tool discovery reported 1 error(s)")]),
        ("logs-outside-main", _LOG_FAIL),
        ("logs-unwritable", _LOG_FAIL),
        ("job-logs-symlink-escapes", _LOG_FAIL),
        ("linked-worktree-logs", [(Severity.PASS, "MCP server exposes 6 MCP tool(s)")]),
        (
            "no-catalog-none",
            [(Severity.FAIL, "Sandbox MCP server did not report its MCP tool list")],
        ),
        (
            "no-catalog-list",
            [(Severity.FAIL, "Sandbox MCP server did not report its MCP tool list")],
        ),
        ("logs-writable-unreported", _LOG_FAIL),
        ("logs-dir-invalid", _LOG_FAIL),
    ],
)
def test_running_server_catalog_is_graded_by_the_probe_rules(tmp_path, case, expected):
    owner = _owner()
    main = tmp_path / "rtl" / ".booley"
    main.mkdir(parents=True)
    catalog = _running_catalog(main, case)

    report = owner.grade_running_mcp_server(
        owner.RunningMcpServerGradingRequest(
            booley_toml={}, fpga_covered=False, main_booley_dir=main
        ),
        catalog,
    )

    assert _summary(report) == expected
    fixes = {
        "discovery-errors": "boom",
        "logs-outside-main": "check .booley mount and permissions",
        "no-catalog-none": "reopen the Sandbox so its MCP server restarts on this Booley version",
    }
    if case in fixes:
        assert report.findings[0].fix == fixes[case]
    if case == "missing-advisory":
        assert report.findings[1].check_id == _ADVISORY_ID
    if case == "linked-worktree-logs":
        assert [(d.message, d.verbose_only) for d in report.details] == [
            ("    bwave, lint, mutation, reviewer, sim, synth", True)
        ]
