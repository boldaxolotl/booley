"""Lossless observations shared by diagnostic owners, without presentation policy."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum


class Severity(StrEnum):
    """Diagnostic severity, including warnings waived by a reporting caller."""

    PASS = "pass"
    NOTE = "note"
    WARN = "warn"
    SKIP = "skip"
    FAIL = "fail"
    WAIVED = "waived"


_ACTIVE_SEVERITIES = frozenset({Severity.FAIL, Severity.WARN})


@dataclass(frozen=True, slots=True)
class DiagnosticFinding:
    """An observation; every warning has a durable, prose-independent identity."""

    severity: Severity
    message: str
    fix: str = ""
    check_id: str | None = None
    subject: str | None = None
    dedupe: str | None = None

    def __post_init__(self) -> None:
        if self.severity in {Severity.WARN, Severity.WAIVED} and self.check_id is None:
            raise ValueError("diagnostic warnings require a stable check ID")
        if (
            self.check_id is not None
            and re.fullmatch(r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*", self.check_id) is None
        ):
            raise ValueError("diagnostic warnings require a stable check ID")
        if self.subject is not None and not self.subject.strip():
            raise ValueError("diagnostic subject must not be empty")


@dataclass(frozen=True, slots=True)
class DiagnosticDetail:
    """Uncounted text following one finding in the ordered report.

    ``verbose_only`` is a display hint for the reporting caller: the default
    marks text shown only in verbose output, ``False`` marks text the caller
    shows whatever its verbosity (a failure's output excerpt).
    """

    after_finding: int
    message: str
    verbose_only: bool = True


@dataclass(frozen=True, slots=True)
class DiagnosticReport:
    """Ordered observations and uncounted details, verbose-only unless marked."""

    findings: tuple[DiagnosticFinding, ...] = ()
    details: tuple[DiagnosticDetail, ...] = ()

    @property
    def active_findings(self) -> tuple[DiagnosticFinding, ...]:
        """FAIL and WARN observations: the only ones that make health unclean."""
        return tuple(f for f in self.findings if f.severity in _ACTIVE_SEVERITIES)

    @property
    def health(self) -> HealthAssessment:
        """Interpret machinery observations after the caller applies waivers."""
        active = self.active_findings
        return HealthAssessment(
            sum(f.severity is Severity.FAIL for f in active),
            sum(f.severity is Severity.WARN for f in active),
        )

    @classmethod
    def failure(cls, message: str, fix: str) -> DiagnosticReport:
        """Build a single-finding FAIL report."""
        return cls((DiagnosticFinding(Severity.FAIL, message, fix),))

    @classmethod
    def merge(cls, *reports: DiagnosticReport) -> DiagnosticReport:
        """Combine ordered diagnostic reports while preserving detail finding offsets."""
        merged = Findings()
        for report in reports:
            merged.extend(report)
        return merged.report()


@dataclass(frozen=True, slots=True)
class HealthAssessment:
    """Active diagnostic issues; warnings prevent clean health but not exit zero."""

    fail_count: int = 0
    warn_count: int = 0

    @property
    def clean(self) -> bool:
        return self.fail_count == 0 and self.warn_count == 0

    @property
    def exit_code(self) -> int:
        return int(self.fail_count > 0)


@dataclass
class Findings:
    """Internal accumulation shared by owners; callers consume frozen reports."""

    _findings: list[DiagnosticFinding] = field(default_factory=list)
    _details: list[DiagnosticDetail] = field(default_factory=list)

    def add(self, finding: DiagnosticFinding) -> None:
        self._findings.append(finding)

    def extend(self, report: DiagnosticReport) -> None:
        base = len(self._findings)
        self._findings.extend(report.findings)
        self._details.extend(
            replace(
                detail,
                after_finding=detail.after_finding + base if detail.after_finding > 0 else 0,
            )
            for detail in report.details
        )

    def pass_(self, message: str, *, check_id: str | None = None) -> None:
        self._findings.append(DiagnosticFinding(Severity.PASS, message, check_id=check_id))

    def note(self, message: str, fix: str = "") -> None:
        self._findings.append(DiagnosticFinding(Severity.NOTE, message, fix))

    def skip(self, message: str) -> None:
        self._findings.append(DiagnosticFinding(Severity.SKIP, message))

    def fail(
        self, message: str, fix: str, *, check_id: str | None = None, subject: str | None = None
    ) -> None:
        self._findings.append(DiagnosticFinding(Severity.FAIL, message, fix, check_id, subject))

    def warn(
        self,
        message: str,
        fix: str = "",
        *,
        check_id: str,
        subject: str | None = None,
        dedupe: str | None = None,
    ) -> None:
        self._findings.append(
            DiagnosticFinding(Severity.WARN, message, fix, check_id, subject, dedupe)
        )

    def detail(self, message: str, *, verbose_only: bool = True) -> None:
        self._details.append(DiagnosticDetail(len(self._findings), message, verbose_only))

    def report(self) -> DiagnosticReport:
        return DiagnosticReport(tuple(self._findings), tuple(self._details))
