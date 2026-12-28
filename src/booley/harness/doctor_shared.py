"""What ``booley doctor`` and ``booley host doctor`` share.

The Reporter with its waivers, counts table and exit code, the check callback
types and ``warning_sink``, the run's layout and Booley Directory link
refusals, and the selection of the Project whose Sandbox a run inspects. The
checks stay with their commands, except a section both commands run, which has
its own module (``doctor_agent_credentials``).
"""

from __future__ import annotations

import argparse
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Severity
from booley.audit.doctor_waivers import (
    WAIVER_FILENAME,
    DoctorWaiverError,
    DoctorWaivers,
    DoctorWarning,
    load_doctor_waivers,
    warning,
)
from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths, old_layout_errors
from booley.core.booley_layout import OldBooleyLayoutError
from booley.core.host_shell import quote_arg, writable_first
from booley.harness import layout_core_paths, layout_preconditions
from booley.harness import terminal_status as ts
from booley.harness.setup import readiness
from booley.harness.setup.common import info
from booley.harness.setup.docker_image import DOCKER_IMAGE
from booley.harness.setup.readiness import ProjectAudit
from booley.presentation.colors import bold, bold_green, bold_red, dim, yellow
from booley.presentation.terminal_table import render_table, width_budget
from booley.runtime import runtime_context
from booley.runtime.project_repositories import git_ls_files, run_git

if TYPE_CHECKING:
    from booley.config.agent import DeclaredAgent
    from booley.harness import developer_probe, doctor_deep


Check = Callable[[str], None]
Fail = Callable[[str, str], None]
Warn = Callable[..., None]


def warning_sink(
    sink: Warn, check_id: str, *, subject: str | None = None, dedupe: str | None = None
) -> Warn:
    """Bind warning metadata while preserving simple callbacks used by checks."""

    def emit(message: str, fix: str = "") -> None:
        finding = warning(check_id, str(message), subject=subject, dedupe=dedupe)
        if fix:
            sink(finding, fix)
        else:
            sink(finding)

    return emit


def layout_refusal(project_root: Path) -> int | None:
    """Print the FAIL row for an unsupported layout and return 2, else ``None``.

    This checkout's own symlinked ``.booley`` is left to
    :func:`booley_dir_link_failure`, and an old layout to :func:`old_layout_failure`:
    they report it inside the run.
    """
    from booley.core.booley_dir import require_supported_layout
    from booley.core.booley_layout import BooleyLayoutError, SymlinkedBooleyDirError

    try:
        require_supported_layout(project_root)
    except SymlinkedBooleyDirError as exc:
        if not (project_root / BOOLEY_DIR_NAME).is_symlink():
            print(ts.status_line(ts.LineStatus.FAIL, str(exc)))
            return 2
    except OldBooleyLayoutError:
        return None
    except BooleyLayoutError as exc:
        print(ts.status_line(ts.LineStatus.FAIL, str(exc)))
        return 2
    return None


@dataclass(frozen=True)
class DoctorProfile:
    """Policy for one Doctor invocation."""

    agent_checks: bool = True
    agent_checks_only: bool = False
    deep: bool = False
    report_unused_waivers: bool = True

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> DoctorProfile:
        """Resolve CLI policy once at Doctor's boundary."""
        return cls(
            agent_checks=not getattr(args, "skip_agent_checks", False),
            agent_checks_only=bool(getattr(args, "agent_checks", False)),
            deep=bool(getattr(args, "deep", False)),
        )

    @property
    def records_health_evidence(self) -> bool:
        """Whether this complete profile may bless normal runtime health."""
        return self.agent_checks

    @property
    def live_checks(self) -> bool:
        """Whether this run may make agent calls."""
        return self.deep or self.agent_checks_only


@dataclass(frozen=True)
class DoctorRunResult:
    """Machine-readable outcome of one Doctor invocation."""

    counts: dict[str, int]
    findings: tuple[DiagnosticFinding, ...]
    exit_code: int
    health_evidence: bool = True
    deep_status: doctor_deep.DeepStatus | None = None

    @property
    def diagnostics(self) -> DiagnosticReport:
        """Shared typed findings after waiver and deduplication policy."""
        return DiagnosticReport(self.findings)

    @property
    def clean(self) -> bool:
        """True only when no active FAIL or WARN finding remains."""
        return self.diagnostics.health.clean


def section(title: str) -> None:
    """Start a Doctor section: a blank line, then its header."""
    print()
    print(ts.section_header(title))


@dataclass(frozen=True)
class AgentCallRecord:
    """One Booley-owned agent call made by Doctor; ``usage`` None means unknown."""

    label: str
    usage: developer_probe.ProbeUsage | None
    # What made the call fail (the provider's own error when known); None = it succeeded.
    error: BaseException | None = None


def agent_usage_summary(calls: list[AgentCallRecord]) -> str:
    """One-line token/cost summary of Doctor's agent-backed checks."""
    if not calls:
        return "Agent-backed checks: no agent call ran (0 tokens, $0.00)."
    known = [call.usage for call in calls if call.usage is not None]
    unknown = len(calls) - len(known)
    input_tokens = sum(usage.input_tokens for usage in known)
    cached_tokens = sum(usage.cached_tokens for usage in known)
    output_tokens = sum(usage.output_tokens for usage in known)
    cost_usd = sum(usage.cost_usd for usage in known)
    noun = "agent call" if len(calls) == 1 else "agent calls"
    cost = (
        f"cost ${cost_usd:.4f}"
        if cost_usd > 0 or not (input_tokens or output_tokens)
        else "cost not reported by the agent backend"
    )
    text = (
        f"Agent-backed checks: {len(calls)} {noun}, {input_tokens:,} input tokens "
        f"({cached_tokens:,} cached), {output_tokens:,} output tokens, {cost}"
    )
    if unknown:
        text += f"; usage unknown for {unknown} failed call{'s' if unknown != 1 else ''}"
    return text + "."


@dataclass
class Reporter:
    """Severity tiers, strongest to weakest.

    FAIL is the only tier that reddens the summary and sets a non-zero exit
    code. WARN means "working now, but here is a real failure mode you can
    act on". NOTE is the tier below that: a true observation about a healthy
    setup with nothing to fix (design scale, for instance). The split exists
    because a WARN nobody can act on trains people to ignore the WARNs that
    name a genuine trap -- keep this tier for facts, not for muting a check
    that still has a remedy.
    """

    counts: dict[str, int]
    waivers: DoctorWaivers
    profile: DoctorProfile
    verbose: bool = False
    concise: bool = False
    _reported_warning_keys: set[tuple[str, str | None, str]] | None = None
    findings: list[DiagnosticFinding] | None = None
    agent_calls: list[AgentCallRecord] | None = None
    display_overrides: dict[str, str] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        waivers: DoctorWaivers | None = None,
        *,
        profile: DoctorProfile | None = None,
        verbose: bool = False,
        concise: bool = False,
    ) -> Reporter:
        waiver_set = waivers or DoctorWaivers.empty(Path(WAIVER_FILENAME))
        return cls(
            counts={"pass": 0, "fail": 0, "warn": 0, "waived": 0, "note": 0, "skip": 0},
            waivers=waiver_set,
            profile=profile or DoctorProfile(),
            verbose=verbose,
            concise=concise,
            _reported_warning_keys=set(),
            findings=[],
            agent_calls=[],
        )

    def record_agent_call(self, record: AgentCallRecord) -> None:
        """Remember an agent call so the deep summary can report its spend."""
        assert self.agent_calls is not None
        self.agent_calls.append(record)

    def diagnostics(self, report: DiagnosticReport) -> None:
        """Render an owner's observations without reimplementing its decisions."""
        for index, finding in enumerate(report.findings, 1):
            if finding.severity is Severity.PASS:
                if finding.check_id is not None:
                    self.pass_(warning(finding.check_id, finding.message))
                else:
                    self.pass_(finding.message)
            elif finding.severity is Severity.NOTE:
                self.note_(finding.message, finding.fix)
            elif finding.severity is Severity.SKIP:
                self.skip_(finding.message)
            elif finding.severity is Severity.FAIL:
                self.fail_(
                    finding.message,
                    finding.fix,
                    check_id=finding.check_id,
                    subject=finding.subject,
                )
            elif finding.severity is Severity.WAIVED:
                self.waived_(finding)
            else:
                assert finding.check_id is not None
                self.warn_(
                    warning(
                        finding.check_id,
                        finding.message,
                        subject=finding.subject,
                        dedupe=finding.dedupe,
                    ),
                    finding.fix,
                )
            for detail in report.details:
                if detail.after_finding == index and (self.verbose or not detail.verbose_only):
                    info(detail.message)

    def pass_(self, msg: str) -> None:
        assert self.findings is not None
        self.findings.append(
            DiagnosticFinding(
                Severity.PASS,
                str(msg),
                check_id=msg.check_id if isinstance(msg, DoctorWarning) else None,
            )
        )
        if not self.concise:
            print(
                ts.status_line(ts.LineStatus.PASS, self.display_overrides.get(str(msg), str(msg)))
            )
        self.counts["pass"] += 1

    def note_(self, msg: str, fix: str = "") -> None:
        assert self.findings is not None
        self.findings.append(DiagnosticFinding(Severity.NOTE, str(msg), fix))
        print(ts.status_line(ts.LineStatus.NOTE, str(msg)))
        if fix:
            print(ts.hint_line(fix))
        self.counts["note"] += 1

    def warn_(self, msg: str, fix: str = "") -> None:
        if not isinstance(msg, DoctorWarning):
            raise TypeError("Doctor warnings must carry a stable check ID via warning()")
        key = (msg.check_id, msg.subject, msg.dedupe or str(msg))
        assert self._reported_warning_keys is not None
        if key in self._reported_warning_keys:
            return
        self._reported_warning_keys.add(key)
        suffix = warning_identity(msg)
        waiver = self.waivers.match(msg)
        if waiver is not None:
            self.waived_(
                DiagnosticFinding(
                    Severity.WAIVED, str(msg), waiver.reason, msg.check_id, msg.subject
                )
            )
            return
        assert self.findings is not None
        self.findings.append(
            DiagnosticFinding(Severity.WARN, str(msg), fix, msg.check_id, msg.subject)
        )
        print(
            ts.status_line(
                ts.LineStatus.WARN, self.display_overrides.get(str(msg), str(msg)), check_id=suffix
            )
        )
        if fix:
            print(ts.hint_line(fix))
        self.counts["warn"] += 1

    def waived_(self, finding: DiagnosticFinding) -> None:
        """Render an already-waived observation without making it active again."""
        assert self.findings is not None
        self.findings.append(finding)
        print(
            ts.status_line(
                ts.LineStatus.WAIVED,
                self.display_overrides.get(finding.message, finding.message),
                check_id=warning_identity(finding),
            )
        )
        print(ts.hint_line(f"reason: {finding.fix}"))
        self.counts["waived"] += 1

    def skip_(self, msg: str) -> None:
        assert self.findings is not None
        self.findings.append(DiagnosticFinding(Severity.SKIP, str(msg)))
        print(ts.status_line(ts.LineStatus.SKIP, str(msg)))
        self.counts["skip"] += 1

    def agent_check_enabled(self, description: str) -> bool:
        """Report a profile-disabled agent check and return whether to run it."""
        if self.profile.agent_checks:
            return True
        self.skip_(f"{description} skipped by --skip-agent-checks")
        return False

    def fail_(
        self, msg: str, fix: str = "", *, check_id: str | None = None, subject: str | None = None
    ) -> None:
        assert self.findings is not None
        self.findings.append(DiagnosticFinding(Severity.FAIL, str(msg), fix, check_id, subject))
        identity = warning_identity(self.findings[-1]) if check_id else ""
        shown = self.display_overrides.get(str(msg), str(msg))
        print(ts.status_line(ts.LineStatus.FAIL, shown, check_id=identity))
        if fix:
            print(ts.hint_line(fix))
        self.counts["fail"] += 1

    def finish(self) -> int:
        report_unused = self.verbose and self.profile.report_unused_waivers
        unused = self.waivers.unused() if report_unused else ()
        if self.waivers.expired or unused:
            # Own header, so these notes do not land under the last check section.
            section("Waivers")
        for item in self.waivers.expired:
            subject = f" subject={item.subject!r}" if item.subject is not None else ""
            self.note_(
                f"expired Doctor waiver ignored: {item.check}{subject} (expired {item.expires})"
            )
        for item in unused:
            subject = f" subject={item.subject!r}" if item.subject is not None else ""
            self.note_(f"Doctor waiver did not match an active warning: {item.check}{subject}")
        self._print_summary()
        if self.profile.live_checks:
            assert self.agent_calls is not None
            print(f"  {agent_usage_summary(self.agent_calls)}")
        self._print_verdict()
        assert self.findings is not None
        return DiagnosticReport(tuple(self.findings)).health.exit_code

    def _print_summary(self) -> None:
        """Print the closing problem table (FAIL then WARN) and the counts table."""
        assert self.findings is not None
        section("Summary")
        # FAIL rows first; the sort is stable, so each tier keeps report order.
        active = sorted(
            DiagnosticReport(tuple(self.findings)).active_findings,
            key=lambda finding: finding.severity is not Severity.FAIL,
        )
        budget = width_budget()
        if active:
            rows = [
                [
                    f"{ts.glyph(LINE_STATUS[finding.severity])} {finding.severity}",
                    " ".join(self.display_overrides.get(finding.message, finding.message).split()),
                    dim(warning_identity(finding)) if finding.check_id else "",
                ]
                for finding in active
            ]
            table = render_table(
                ("Status", "Check", "ID"), rows, max_widths={1: 72, 2: 48}, width=budget
            )
            print("\n".join(table))
        else:
            print(ts.status_line(ts.LineStatus.PASS, bold_green("no failures or warnings")))
        print()
        count_rows = [
            [f"{ts.glyph(LINE_STATUS[kind])} {label}", str(self.counts[kind])]
            for kind, label in COUNT_LABELS
        ]
        print("\n".join(render_table(("Status", "Count"), count_rows, width=budget)))

    def _print_verdict(self) -> None:
        """End the run with one bold line naming the outcome.

        It is the last line on screen, so the result does not blend into the
        check rows above it.
        """
        fails, warns = self.counts["fail"], self.counts["warn"]
        print()
        if fails:
            noun = "failure" if fails == 1 else "failures"
            print(bold_red(f"  ✗ {fails} {noun}. Fix every failure before using Booley."))
        elif warns:
            noun = "warning" if warns == 1 else "warnings"
            print(
                bold(
                    yellow(
                        f"  ! {warns} {noun}. Resolve or explicitly waive every warning"
                        " before calling setup clean."
                    )
                )
            )
        else:
            print(bold_green("  ✓ All clear. Booley is ready to use."))

    def result(self, exit_code: int) -> DoctorRunResult:
        """Freeze the accumulated findings after :meth:`finish`."""
        assert self.findings is not None
        return DoctorRunResult(
            dict(self.counts),
            tuple(self.findings),
            exit_code,
            health_evidence=self.profile.records_health_evidence,
        )


#: Severity -> the glyph status that marks it.
LINE_STATUS = {
    Severity.PASS: ts.LineStatus.PASS,
    Severity.WARN: ts.LineStatus.WARN,
    Severity.FAIL: ts.LineStatus.FAIL,
    Severity.SKIP: ts.LineStatus.SKIP,
    Severity.NOTE: ts.LineStatus.NOTE,
    Severity.WAIVED: ts.LineStatus.WAIVED,
}


#: Counts-table rows in display order: (counter key, label).
COUNT_LABELS = (
    (Severity.PASS, "passed"),
    (Severity.WARN, "warnings"),
    (Severity.WAIVED, "waived"),
    (Severity.NOTE, "notes"),
    (Severity.SKIP, "skipped"),
    (Severity.FAIL, "failed"),
)


def warning_identity(finding: DoctorWarning | DiagnosticFinding) -> str:
    subject = f":{finding.subject}" if finding.subject is not None else ""
    return f"{finding.check_id}{subject}"


def _load_waivers(project_root: Path) -> tuple[DoctorWaivers, str | None]:
    """Resolve and load project waivers without hiding config failures."""

    try:
        booley_dir = BooleyPaths.for_checkout(project_root).checkout_dir
    except FileNotFoundError:
        booley_dir = project_root / BOOLEY_DIR_NAME
    try:
        return load_doctor_waivers(booley_dir), None
    except DoctorWaiverError as exc:
        return DoctorWaivers.empty(booley_dir_parts.DOCTOR_WAIVERS_TOML.under(booley_dir)), str(
            exc
        )


def create_reporter(
    project_root: Path, *, profile: DoctorProfile, verbose: bool, concise: bool
) -> Reporter:
    waivers, waiver_error = _load_waivers(project_root)
    reporter = Reporter.create(waivers, profile=profile, verbose=verbose, concise=concise)
    if waiver_error:
        reporter.fail_(
            f"Doctor waiver file invalid: {waiver_error}", f"fix or remove {waivers.path}"
        )
    return reporter


def booley_dir_link_failure(
    project_root: Path, profile: DoctorProfile, *, verbose: bool, concise: bool
) -> DoctorRunResult | None:
    """Report a symlinked Booley Directory entry as the only finding.

    Every later check would follow the link, so Doctor stops after this FAIL.
    """
    from booley.core.booley_layout import SymlinkedBooleyDirError

    entry = project_root / BOOLEY_DIR_NAME
    if not entry.is_symlink():
        return None
    exc = SymlinkedBooleyDirError(entry)
    waivers = DoctorWaivers.empty(booley_dir_parts.DOCTOR_WAIVERS_TOML.under(entry))
    reporter = Reporter.create(waivers, profile=profile, verbose=verbose, concise=concise)
    reporter.fail_(exc.detail, exc.remedy, check_id="project.booley-dir-link")
    return reporter.result(reporter.finish())


def _layout_clause(error: OldBooleyLayoutError) -> str:
    if error.linked_worktree_rebase:
        return (
            f"{error.booley_dir} is in a linked worktree on a pre-move branch; "
            "old Booley Config paths remain: " + ", ".join(error.remaining)
        )
    parts: list[str] = []
    if error.remaining:
        parts.append("old paths remain: " + ", ".join(error.remaining))
    if error.ambiguous_waiver_dirs:
        parts.append(
            "ambiguous [coverage.waivers] directory: " + ", ".join(error.ambiguous_waiver_dirs)
        )
    if error.moved:
        moved = ", ".join(f"{folder}/" for folder in error.moved)
        return f"{error.booley_dir} is half-moved: {moved} exists but " + "; ".join(parts)
    return (
        f"{error.booley_dir} has the old Booley Directory layout: Booley state is "
        "still at the paths an earlier Booley used: " + "; ".join(parts)
    )


def _is_common(error: OldBooleyLayoutError, old: str) -> bool:
    return error.destination(old).booley_class is booley_dir_parts.BooleyDirClass.COMMON


def _is_source_tied(error: OldBooleyLayoutError, old: str) -> bool:
    return error.destination(old).booley_class is booley_dir_parts.BooleyDirClass.SOURCE_TIED


def _is_versioned(error: OldBooleyLayoutError, old: str) -> bool:
    return error.destination(old).booley_class is booley_dir_parts.BooleyDirClass.VERSIONED


def _common_steps(error: OldBooleyLayoutError) -> list[str]:
    """Steps that keep the old Common paths of *error*: move each one, or merge it by hand."""
    directory = error.booley_dir
    moves = [
        old for old in error.remaining if _is_common(error, old) and old not in error.collisions
    ]
    steps: list[str] = []
    common = booley_dir_parts.COMMON_FOLDER.under(directory)
    if moves and not (common / ".gitignore").is_file():
        steps.append(f"Create `{common}` holding a file `.gitignore` whose only line is `*`.")
    for old in moves:
        new = error.destination(old).under(directory)
        steps.append(
            f"Move `{directory / old}` to `{new}`, creating its parent folders "
            "(Common Booley State; keep it)."
        )
    for old in error.collisions:
        if not _is_common(error, old):
            continue
        new = error.destination(old).under(directory)
        source = directory / old
        if not source.is_symlink() and new.resolve().is_relative_to(source.resolve()):
            steps.append(
                f"`{new}` reaches `{source}` through a link, so both hold the same Common "
                f"Booley State and deleting `{source}` would delete it: delete nothing, remove "
                f"the link on the way to `{new}`, then move `{source}` to `{new}`."
            )
            continue
        steps.append(
            f"Both `{source}` and `{new}` hold Common Booley State: merge them by "
            f"hand, keeping every Measurement Run and Review Run, then delete `{source}`."
        )
    return steps


def _tracked_config_paths(directory: Path, moves: list[str]) -> set[str] | None:
    """Which *moves* are Git-tracked in *directory*; ``None`` when Git could not answer."""
    if not moves:
        return set()
    probe = run_git(directory, "rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0:
        return set() if "not a git repository" in probe.stderr.lower() else None
    if probe.stdout.strip().lower() != "true":
        return set()
    keys = [old.rstrip("/") for old in moves]
    listed = git_ls_files(directory, ["--cached"], keys)
    if listed is None:
        return None
    return {
        old
        for old, key in zip(moves, keys, strict=True)
        if any(entry == key or entry.startswith(f"{key}/") for entry in listed)
    }


def _relative_config_symlinks(directory: Path, moves: list[str]) -> list[Path]:
    """Relative symlinks in *moves* whose targets shift when moved one directory deeper."""
    found: list[Path] = []
    for old in moves:
        src = directory / old.rstrip("/")
        candidates = [src] if src.is_symlink() else list(src.rglob("*")) if src.is_dir() else []
        for candidate in candidates:
            if not candidate.is_symlink():
                continue
            try:
                target = candidate.readlink()
            except OSError:
                continue
            if not target.is_absolute():
                found.append(candidate)
    return found


def _destination_ancestor_issue(booley_dir: Path, dst: Path) -> tuple[Path, str] | None:
    """Return ``(ancestor, kind)`` if an ancestor of *dst* inside *booley_dir* is unsafe."""
    current = booley_dir
    for part in dst.relative_to(booley_dir).parts[:-1]:
        current = current / part
        if current.is_symlink():
            return current, "symlink"
        if current.exists() and not current.is_dir():
            return current, "non-directory"
    return None


def _blocked_ancestor_step(src: Path, dst: Path, ancestor: Path, kind: str) -> str:
    """Human step when a destination ancestor is a symlink or non-directory."""
    if kind == "symlink" and not src.is_symlink() and dst.resolve().is_relative_to(src.resolve()):
        return (
            f"`{dst}` reaches `{src}` through a link, so both hold the same Booley "
            f"Config and deleting `{src}` would delete it: delete nothing, remove "
            f"the link on the way to `{dst}`, then move `{src}` to `{dst}`."
        )
    if kind == "symlink":
        return (
            f"Remove or replace the symlink `{ancestor}` with a real directory before moving "
            f"`{src}` to `{dst}` (Booley Config and coverage waivers cannot live below a symlink)."
        )
    return (
        f"`{ancestor}` is not a directory, so `{src}` cannot move to `{dst}`: "
        f"remove or rename `{ancestor}` by hand, then move `{src}` to `{dst}`."
    )


def _config_move_steps(error: OldBooleyLayoutError, moves: list[str]) -> list[str]:
    """Steps for non-colliding Booley Config moves, guarding unsafe destination ancestors."""
    directory = error.booley_dir
    safe_moves: list[str] = []
    blocked_steps: list[str] = []
    for old in moves:
        src = directory / old.rstrip("/")
        dst = error.destination(old).under(directory)
        issue = _destination_ancestor_issue(directory, dst)
        if issue is not None:
            blocked_steps.append(_blocked_ancestor_step(src, dst, issue[0], issue[1]))
        else:
            safe_moves.append(old)
    steps: list[str] = []
    missing_parents = dict.fromkeys(
        parent
        for old in safe_moves
        if not (parent := error.destination(old).under(directory).parent).is_dir()
    )
    for parent in missing_parents:
        steps.append(f"Create `{parent}`.")
    tracked = _tracked_config_paths(directory, safe_moves)
    git_dir = quote_arg(str(directory))
    for old in safe_moves:
        src = directory / old.rstrip("/")
        dst = error.destination(old).under(directory)
        git_mv = f"git -C {git_dir} mv {quote_arg(str(src))} {quote_arg(str(dst))}"
        if tracked is None:
            steps.append(
                f"Move `{src}` to `{dst}` with `{git_mv}` "
                "if tracked, or move it without overwriting existing files if untracked "
                "(Booley Config)."
            )
        elif old in tracked:
            steps.append(f"Run `{git_mv}` (Booley Config; staged without committing).")
        else:
            steps.append(
                f"Move `{src}` to `{dst}` without overwriting existing files "
                "(untracked Booley Config)."
            )
    steps.extend(blocked_steps)
    return steps


def _config_collision_steps(error: OldBooleyLayoutError, collisions: list[str]) -> list[str]:
    """Hand-merge steps for old Booley Config paths whose target in ``config/`` already exists."""
    directory = error.booley_dir
    steps: list[str] = []
    for old in collisions:
        src = directory / old.rstrip("/")
        new = error.destination(old).under(directory)
        issue = _destination_ancestor_issue(directory, new)
        if issue is not None:
            steps.append(_blocked_ancestor_step(src, new, issue[0], issue[1]))
            continue
        if not src.is_symlink() and new.resolve().is_relative_to(src.resolve()):
            steps.append(
                f"`{new}` reaches `{src}` through a link, so both hold the same Booley "
                f"Config and deleting `{src}` would delete it: delete nothing, remove "
                f"the link on the way to `{new}`, then move `{src}` to `{new}`."
            )
            continue
        steps.append(
            f"Both `{src}` and `{new}` hold Booley Config: merge them by hand "
            f"without overwriting `{new}`, then remove `{src}` (`git rm` if tracked)."
        )
    return steps


def _ambiguous_waiver_steps(directory: Path, ambiguous: tuple[str, ...]) -> list[str]:
    """Manual resolution steps for ``config``-prefixed or reserved waiver directory values."""
    steps: list[str] = []
    for item in ambiguous:
        if item.startswith("config/"):
            subpath = item.removeprefix("config/")
            steps.append(
                f'`[coverage.waivers].directory = "{item}"` now resolves under `config/`: '
                f'either update it to `"{subpath}"` (keeping `{directory / "config" / subpath}`) '
                f"or move `{directory / 'config' / subpath}` to "
                f"`{directory / 'config' / 'config' / subpath}`."
            )
        else:
            steps.append(
                "Update `[coverage.waivers].directory` in `booley.toml` to a dedicated waiver "
                f"subdirectory under `config/` instead of `{item}` (do not move `{item}/` "
                "wholesale)."
            )
    return steps


def _core_escape_steps(directory: Path) -> list[str]:
    """Per-file steps naming `.core` files whose relative fileset paths escape `config/cores/`."""
    audit = layout_core_paths.escaping_core_files(directory)
    steps: list[str] = []
    if audit.escaping:
        listed = ", ".join(f"`{path}`" for path in audit.escaping)
        steps.append(
            "Update relative fileset paths that escape `config/cores/` in these `.core` file(s) "
            "by hand (moving into `config/cores/` adds one parent directory; Booley never "
            f"rewrites `.core` contents): {listed}."
        )
    if audit.unreadable:
        listed = ", ".join(f"`{path}` ({detail})" for path, detail in audit.unreadable)
        steps.append(
            "Inspect these unreadable or malformed `.core` path(s) by hand for relative fileset "
            f"paths that escape `config/cores/` (Booley never rewrites `.core` contents): {listed}."
        )
    return steps


def _nested_non_config_waiver_paths(error: OldBooleyLayoutError) -> set[str]:
    """Dynamic Config moves nested inside a remaining Build or Common path."""
    non_config = [
        PurePosixPath(old.rstrip("/")) for old in error.remaining if not _is_versioned(error, old)
    ]
    if not non_config:
        return set()
    return {
        old
        for old in error.remaining
        if _is_versioned(error, old)
        and old not in booley_dir_parts.MOVED_BOOLEY_DIR_PATHS
        and any(PurePosixPath(old.rstrip("/")).is_relative_to(parent) for parent in non_config)
    }


def _nested_waiver_steps(error: OldBooleyLayoutError) -> list[str]:
    """Relocate dynamic waiver subdirs before their parent Build/Common folder is moved/deleted."""
    nested = [old for old in error.remaining if old in _nested_non_config_waiver_paths(error)]
    if not nested:
        return []
    moves = [old for old in nested if old not in error.collisions]
    collisions = [old for old in nested if old in error.collisions]
    return [*_config_move_steps(error, moves), *_config_collision_steps(error, collisions)]


def _config_steps(error: OldBooleyLayoutError) -> list[str]:
    """Steps that move old Booley Config paths into ``config/`` or ask for a hand merge."""
    directory = error.booley_dir
    handled_early = _nested_non_config_waiver_paths(error)
    config_remaining = [
        old for old in error.remaining if _is_versioned(error, old) and old not in handled_early
    ]
    if not config_remaining and not handled_early and not error.ambiguous_waiver_dirs:
        return []
    moves = [old for old in config_remaining if old not in error.collisions]
    collisions = [
        old for old in error.collisions if _is_versioned(error, old) and old not in handled_early
    ]
    config_dir = booley_dir_parts.CONFIG_FOLDER.under(directory)
    steps = _config_move_steps(error, moves)
    rel_links = _relative_config_symlinks(directory, moves)
    if rel_links:
        listed = ", ".join(f"`{link}`" for link in rel_links)
        steps.append(
            f"Retarget relative symlink(s) after moving them into `{config_dir}` "
            f"(moving one directory deeper shifts relative targets): {listed}."
        )
    steps.extend(_config_collision_steps(error, collisions))
    steps.extend(_ambiguous_waiver_steps(directory, error.ambiguous_waiver_dirs))
    steps.extend(_core_escape_steps(directory))
    steps.append(
        "Switch any `post-setup` hook scripts that count parent directories to "
        "`BOOLEY_PROJECT_ROOT` (Custom Flow and custom MCP tool scripts under "
        "`.booley/config/mcp_tools/` use `self.args.work_dir` or `BOOLEY_DIR`), "
        "update affected `.core` fileset paths (Booley never rewrites file contents), "
        "and run `booley init` on the host to repair untracked root "
        "`AGENTS.md`/`CLAUDE.md` links (or update tracked root guidance symlinks by hand)."
    )
    return steps


_SLOTS_FOLDER = Path("slots")
_EARLIER_JOB_SLOTS = Path("runtime") / "jobs" / _SLOTS_FOLDER


def _slot_roots(booley_dir: Path) -> list[Path]:
    """Where an earlier or the current layout keeps Job admission claims."""
    return [
        booley_dir / _EARLIER_JOB_SLOTS,
        booley_dir_parts.JOB_SLOTS.under(booley_dir) / _SLOTS_FOLDER,
    ]


def _numbered(steps: list[str]) -> str:
    return "\n".join(f"{number}. {step}" for number, step in enumerate(steps, 1))


def _job_step(jobs: layout_preconditions.RunningJobs) -> list[str]:
    if not jobs.names:
        return []
    return [f"These Jobs of this Project may still run: {', '.join(jobs.names)}. {jobs.stop}"]


def _worktree_steps(errors: list[OldBooleyLayoutError]) -> list[str]:
    """Steps for each Git worktree registered under a path a step moves, or why none are known."""
    steps: list[str] = []
    for error in errors:
        try:
            entries = layout_preconditions.moving_worktrees(
                error.booley_dir, (*error.remaining, *error.collisions)
            )
        except (OSError, subprocess.SubprocessError) as exc:
            steps.append(
                f"Doctor could not list the Git worktrees of {error.booley_dir} ({exc}): remove "
                "each one inside a path a step below moves or merges with "
                f"{writable_first('<path>')}`git worktree remove <path>` "
                "before that step."
            )
            continue
        steps.extend(layout_preconditions.worktree_steps(entries, error.booley_dir, moved=False))
    return steps


def _layout_steps(errors: list[OldBooleyLayoutError], project_root: Path) -> str:
    """The numbered steps that make an old or half-moved layout current.

    Running Jobs and registered worktrees under a moving path come first, as they
    are found. Build Booley State is rebuilt, so its steps delete it. Common Booley
    State is kept: its steps move it into ``common/``, or ask for a merge by hand
    when its new path is already present, so nothing is ever moved over existing state.
    """
    roots = [root for error in errors for root in _slot_roots(error.booley_dir)]
    steps = _job_step(layout_preconditions.running_jobs(roots, project_root))
    steps.extend(_worktree_steps(errors))
    for error in errors:
        if not error.linked_worktree_rebase:
            steps.extend(_nested_waiver_steps(error))
    for error in errors:
        steps.extend(
            f"Delete `{error.booley_dir / old}` (Build Booley State; Booley now keeps it at "
            f"{error.destination(old).pattern})."
            for old in error.remaining
            if _is_source_tied(error, old)
        )
    for error in errors:
        if not error.linked_worktree_rebase:
            steps.extend(_common_steps(error))
    for error in errors:
        if not error.linked_worktree_rebase:
            steps.extend(_config_steps(error))
    for error in errors:
        if error.linked_worktree_rebase:
            steps.append(
                f"In linked worktree `{error.booley_dir.parent}`, rebase this branch onto "
                "the migrated `main` instead of moving Booley Config here (moving it locally "
                "creates rename/rename conflicts on merge)."
            )
    steps.append("Rerun Doctor.")
    return _numbered(steps)


def _moved_layout_failure(project_root: Path) -> tuple[str, str] | None:
    """The message and steps for a current layout that still has a Job or old worktree."""
    try:
        common = BooleyPaths.from_ambient(project_root).common_dir
    except (OSError, ValueError, RuntimeError):
        return None
    jobs = layout_preconditions.running_jobs(_slot_roots(common)[-1:], project_root)
    try:
        entries = layout_preconditions.moving_worktrees(
            common, booley_dir_parts.MOVED_BOOLEY_DIR_PATHS
        )
    except (OSError, subprocess.SubprocessError):
        entries = ()
    if not jobs.names and not entries:
        return None
    found: list[str] = []
    if jobs.names:
        found.append(
            f"{common} still has a Job of an earlier Booley running: {', '.join(jobs.names)}"
        )
    if entries:
        paths = ", ".join(str(entry.path) for entry in entries)
        found.append(
            f"{common} still registers Git worktrees at paths an earlier Booley used: {paths}"
        )
    steps = [
        *_job_step(jobs),
        *layout_preconditions.worktree_steps(entries, common, moved=True),
        "Rerun Doctor.",
    ]
    return "; ".join(found), _numbered(steps)


def old_layout_failure(
    project_root: Path, profile: DoctorProfile, *, verbose: bool, concise: bool
) -> DoctorRunResult | None:
    """Report Booley state left at an earlier version's paths as the only finding.

    A current layout still fails while a Job of an earlier Booley runs or Git
    registers a worktree at an old path. Every other command refuses an old
    layout, so Doctor stops after this FAIL, reads no waiver file and writes nothing.
    """
    errors = old_layout_errors(project_root)
    if errors:
        found = (
            "; ".join(_layout_clause(error) for error in errors),
            _layout_steps(errors, project_root),
        )
        directory = errors[0].booley_dir
    elif (moved := _moved_layout_failure(project_root)) is not None:
        found, directory = moved, BooleyPaths.from_ambient(project_root).common_dir
    else:
        return None
    waivers = DoctorWaivers.empty(booley_dir_parts.DOCTOR_WAIVERS_TOML.under(directory))
    reporter = Reporter.create(waivers, profile=profile, verbose=verbose, concise=concise)
    reporter.fail_(*found, check_id="project.layout")
    return reporter.result(reporter.finish())


def note_linked_worktree(project_root: Path, reporter: Reporter) -> None:
    """Say where the Sandbox checks look and where a `booley init` remedy runs."""
    main = runtime_context.linked_worktree_owner(project_root)
    if main is not None:
        reporter.note_(
            f"this is a linked worktree of {main}: the Sandbox checks inspect that "
            "checkout's Sandbox, and a remedy that names booley init runs there"
        )


def sandbox_project(project: ProjectAudit | None, reporter: Reporter) -> ProjectAudit | None:
    """The Project whose Sandbox this run inspects: the main checkout's (ADR 0082)."""
    if project is None:
        return None
    main = runtime_context.linked_worktree_owner(project.project_root)
    if main is None:
        return project
    sandbox = readiness.load_project(main).project
    if sandbox is None:
        command = (
            "booley doctor" if runtime_context.inside_session_runtime() else "booley host doctor"
        )
        reporter.fail_(
            f"Sandbox checks skipped - the main checkout {main} has no valid project config",
            f"run `{command}` in {main}",
        )
    return sandbox


def sandbox_image(project: ProjectAudit | None) -> str:
    """Return configured sandbox image, falling back to the base image."""
    if project is None:
        return DOCKER_IMAGE
    from booley.config.sandbox import project_sandbox_image

    return project_sandbox_image(project.project_root)


def declared_agent(project: ProjectAudit | None) -> DeclaredAgent | None:
    """The project's ``[agent]`` shape, or ``None`` when absent or invalid.

    Fail-soft (Decision 12): an invalid table degrades to ``None`` here;
    :func:`_validate_agent_table` already FAILed on it upstream.
    """
    from booley.config.agent import BackendConfigError, parse_agent_section

    agent_section = project.booley_toml.get("agent") if project is not None else None
    if not isinstance(agent_section, dict):
        return None
    try:
        # A retired ``auth = "auto"`` is read, not refused, so Doctor can name its fix.
        return parse_agent_section(agent_section, keep_retired_auth=True)
    except BackendConfigError:
        return None
