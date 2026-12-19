"""Warning identities are required before findings reach a rendering caller."""

import importlib.util

import pytest

from booley.audit import eda_environment, host_environment
from booley.audit.diagnostic_results import (
    DiagnosticDetail,
    DiagnosticFinding,
    DiagnosticReport,
    Findings,
    Severity,
)


@pytest.mark.parametrize(
    ("severity", "check_id"),
    [
        (Severity.WARN, None),
        (Severity.WARN, ""),
        (Severity.WARN, "Text with spaces"),
        (Severity.WARN, "host."),
        (Severity.WAIVED, None),
    ],
)
def test_warning_cannot_be_constructed_without_stable_identity(severity, check_id):
    with pytest.raises(ValueError, match="stable check ID"):
        DiagnosticFinding(severity, "Actionable", check_id=check_id)


def test_only_fail_and_warn_findings_are_active():
    report = DiagnosticReport(
        (
            DiagnosticFinding(Severity.PASS, "fine"),
            DiagnosticFinding(Severity.FAIL, "broken"),
            DiagnosticFinding(Severity.WAIVED, "accepted", "reason", "test.waived"),
            DiagnosticFinding(Severity.WARN, "risky", "repair", "test.warn"),
            DiagnosticFinding(Severity.NOTE, "aside"),
            DiagnosticFinding(Severity.SKIP, "not run"),
        )
    )
    assert [f.message for f in report.active_findings] == ["broken", "risky"]
    assert (report.health.fail_count, report.health.warn_count) == (1, 1)
    assert not report.health.clean
    assert report.health.exit_code == 1


def test_detail_is_verbose_only_unless_marked() -> None:
    findings = Findings()
    findings.pass_("first")
    findings.detail("hidden unless verbose")
    findings.fail("second", "fix it", check_id="core.resolve", subject="sim_fast")
    findings.detail("always shown", verbose_only=False)

    report = findings.report()
    assert (report.findings[1].check_id, report.findings[1].subject) == (
        "core.resolve",
        "sim_fast",
    )
    assert report.details == (
        DiagnosticDetail(1, "hidden unless verbose", True),
        DiagnosticDetail(2, "always shown", False),
    )


def test_merge_reports_shifts_detail_offsets():
    """DiagnosticReport.merge shifts positive detail offsets without misattaching zero-offset details."""
    first = Findings()
    first.pass_("first pass", check_id="sandbox.runtime-marker")
    first.detail("after first")
    second = Findings()
    second.detail("leading detail")
    second.pass_("second pass")
    second.detail("after second")

    merged = DiagnosticReport.merge(first.report(), second.report())
    assert [f.message for f in merged.findings] == ["first pass", "second pass"]
    assert [(d.after_finding, d.message) for d in merged.details] == [
        (1, "after first"),
        (0, "leading detail"),
        (2, "after second"),
    ]


def test_findings_add_extend_and_failure_report() -> None:
    failure = DiagnosticReport.failure("broken config", "repair config")
    assert failure == DiagnosticReport(
        (DiagnosticFinding(Severity.FAIL, "broken config", "repair config"),)
    )

    first = Findings()
    first.add(DiagnosticFinding(Severity.PASS, "first pass"))
    first.detail("after first")

    second = Findings()
    second.detail("leading detail")
    second.warn("risky", "fix risky", check_id="config.ignored-key", subject="a.b")
    second.detail("after second")

    first.extend(second.report())
    first.extend(failure)
    combined = first.report()
    assert [f.message for f in combined.findings] == ["first pass", "risky", "broken config"]
    assert [(d.after_finding, d.message) for d in combined.details] == [
        (1, "after first"),
        (0, "leading detail"),
        (2, "after second"),
    ]


def test_duplicate_audit_finding_hierarchies_are_retired() -> None:
    assert importlib.util.find_spec("booley.audit.config_common") is None
    for name in ("EnvironmentSeverity", "EnvironmentFinding"):
        assert not hasattr(host_environment, name)
    for name in ("EdaFindingSeverity", "EdaEnvironmentFinding"):
        assert not hasattr(eda_environment, name)
