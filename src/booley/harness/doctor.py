"""booley doctor - setup and environment health checks.

The default doctor run is the final setup audit: host/container health,
strict project config parsing, guidance-file presence, Flow selection, and
Flow dry-runs. ``--deep`` adds real first-Target EDA smoke checks.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import json
import mmap
import os
import re
import shutil
import socket
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from time import time as wall_clock
from typing import TYPE_CHECKING, Any
from urllib.parse import SplitResult, urlsplit

import booley
from booley.agent_workspace.isolation import get_category_dirs
from booley.agent_workspace.legacy_stashes import legacy_stash_manifests
from booley.audit import (
    core_tree_inspection,
    design_size,
    eda_environment,
    host_environment,
    resource_policy,
    target_matrix,
)
from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Findings, Severity
from booley.audit.doctor_waivers import (
    WAIVER_FILENAME,
    DoctorWaiverError,
    DoctorWaivers,
    DoctorWarning,
    load_doctor_waivers,
    warning,
)
from booley.audit.output_excerpt import output_excerpt_lines
from booley.config import flow_knobs
from booley.config.feature_flags import (
    SANDBOX_LOGIN_FLAG,
    FeatureConfigError,
    directory_features,
    feature_enabled,
    parse_enabled_features,
    readable_features,
)
from booley.config.gateway import (
    GATEWAY_AUTH,
    GATEWAY_EFFORT_ENV,
    GATEWAY_MODEL_ENV,
    HIDDEN_GATEWAY_ENV,
    GatewayConfigError,
    gateway_model_pin_from_env,
    gateway_settings_from_env,
)
from booley.config.jobs import SeatCapError, parse_seat_caps, seat_cap_fix
from booley.config.project_config import lookup_target_section, normalize_tests_toml
from booley.core import docker_cli
from booley.core.booley_dir_parts import (
    RETIRED_GOALS_DIR,
    RETIRED_GOALSETS_DIR,
    RETIRED_TICKETS_DIR,
)
from booley.core.booley_layout import DOCTOR_TMP_DIR
from booley.core.boundary import (
    BoundaryError,
    as_dict,
    require_dict,
    require_int,
    require_list,
    require_str,
    require_str_value,
)
from booley.core.host_shell import quote_arg
from booley.core.sandbox_layout import CHROME_VERSION_RECORD, T3_BROWSER_VERSION_RECORD, WORK_DIR
from booley.flows import execution, runtime_reality, target_test_plan_inspection
from booley.flows.base import DEFAULT_TIMEOUT_S
from booley.flows.fpga import vivado_startup
from booley.flows.invocation import default_timeout_ms
from booley.flows.sim.backends import cocotb_target_checks
from booley.flows.sim.config import (
    LITERAL_RUN_CWD_REMEDY,
    parse_run_cwd_template,
    resolve_run_cwd,
    resolve_sim_build_timeout_ms,
    resolve_sim_timeout_ms,
    resolve_trace_files,
)
from booley.flows.target_test_plan_inspection import TargetTestPlanInspectionRequest
from booley.flows.test_runs import parse_test_selector
from booley.fusesoc import fusesoc_registry, selftest_overlay
from booley.fusesoc.stealth_cores import STATE_CORES_SUBDIR
from booley.harness import (
    doctor_deep,
    egress_probes,
    host_diagnostics,
    image_lifecycle,
    sandbox_git_identity,
    upgrade_cli,
    upgrade_review,
)
from booley.harness import doctor_sim_dump as sim_dump
from booley.harness import terminal_status as ts
from booley.harness.setup import readiness
from booley.harness.setup.common import info
from booley.harness.setup.docker_image import DOCKER_IMAGE, FLAVOR_IMAGES
from booley.harness.setup.readiness import ProjectAudit
from booley.mcp import server_inspection
from booley.presentation.colors import bold, bold_green, bold_red, dim, yellow
from booley.presentation.terminal_table import render_table, width_budget
from booley.runtime import (
    auth_token,
    bundled_extensions,
    core_repository_hygiene,
    core_resolution,
    doctor_stamp,
    health,
    image_identity,
    incontainer_setup,
    inspection,
    project_repositories,
    runtime_context,
    session_runtime,
    t3_inspection,
)
from booley.runtime import devcontainer as dc
from booley.runtime import handles as handle_maps
from booley.runtime import host_docker as idk
from booley.runtime import project_image as pi
from booley.runtime.agent_errors import ModelUnavailableError
from booley.runtime.booley_dir import (
    BOOLEY_DIR_NAME,
    contains,
    is_main_checkout,
    own_booley_dir,
    own_booley_dir_repo_path,
    resolve_authoritative_booley_dir,
    resolve_checkout_booley_dir,
    resolve_common_booley_dir,
    sandbox_booley_dir,
)
from booley.runtime.checkout_role import SourceCheckoutProjectError
from booley.runtime.gateway_token import GatewayTokenCommandError, run_token_command
from booley.runtime.image_lifecycle import ImageLifecycleError, ProjectImageScope
from booley.runtime.image_lifecycle import Intent as ImageLifecycleIntent
from booley.runtime.image_lifecycle import Status as ImageLifecycleStatus
from booley.runtime.image_provenance import ImageProvenanceError, is_local_image_id
from booley.runtime.platform_paths import run_captured_bounded
from booley.runtime.project_discovery import sandbox_mount_path
from booley.runtime.project_gitignore import is_common_state_pattern, missing_gitignore_patterns
from booley.runtime.resource_history import DOCTOR_RUN_ENV
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS, Attachment, unknown_sandbox_steps
from booley.runtime.session_issuance import SANDBOX_IMAGE_ID_ENV
from booley.runtime.timefmt import format_clock, format_duration, format_human_datetime
from booley.runtime.worktree_evidence import untracked_common_paths
from booley.runtime.worktree_snapshot import unclassified_paths
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import (
    LINT_EDA_TOOL_FAMILIES,
    FuseSocError,
    TargetHandle,
    TargetInspection,
    TargetRef,
    flow_can_drive,
)
from booley.targets.flow_names import config_section
from booley.targets.selection import TargetSectionConflictError

if TYPE_CHECKING:
    from booley.config.agent import AgentSettings, DeclaredAgent
    from booley.config.agent_app import AgentAppChoice
    from booley.harness import developer_probe
    from booley.runtime.worktrees import WorktreeEntry
    from booley.targets.domain import TargetInput

_DRY_RUN_TIMEOUT_S = 60
_DEEP_TIMEOUTS_S = {
    "sim": 900,
    "lint": 300,
    "synth": 1800,
    "fpga": default_timeout_ms("fpga") // 1000,
}
# The synthesis and FPGA Flows' timeouts are inner, per-work-unit boundaries.
# Doctor owns an outer subprocess that must leave time for configure work,
# process-tree cleanup, boundary interpretation, and the eager terminal report
# write after that inner boundary expires.
_IMPLEMENTATION_DEEP_FINALIZE_MARGIN_S = 180
_SIM_DEEP_FINALIZE_MARGIN_S = 30

# The three core Flow tables remain required project configuration. FPGA is an
# optional axis: plain and deep Doctor cover it only when it is configured or
# selected by Target metadata (see _fpga_doctor_applicable).
_REQUIRED_FLOW_TABLES = ("sim", "lint", "synth")
_PLAIN_DOCTOR_FLOWS = (*_REQUIRED_FLOW_TABLES, "fpga")
_DEEP_DOCTOR_FLOWS = _PLAIN_DOCTOR_FLOWS
# --deep fail-path self-test conventions. Simulation runs its normal smoke test
# against a project-owned bad overlay; lint uses a conventional known-bad
# ``.core`` Target. See _run_selftest_checks (QA-4/QA-5).
_SELFTEST_FLOWS = ("sim", "lint")
_LINT_SELFTEST_BAD_TARGET = "lint_selftest_bad"


_PROJECT_CONTEXT_ENV = frozenset(
    {
        "BOOLEY_AGENT_ROLE",
        "BOOLEY_CONTROL_PROJECT_ROOT",
        "BOOLEY_EXECUTION_ID",
        "BOOLEY_LOGS_DIR",
        "BOOLEY_PAIRED_PROJECT_REPOSITORY",
        "BOOLEY_RUNTIME_DIR",
        "BOOLEY_SLUG",
        "BOOLEY_TICKET_FILE",
        "BOOLEY_TICKET_SLUG",
        "BOOLEY_TICKET_TYPE",
        "BOOLEY_WORKTREE",
    }
)
#: Per-Flow footprint note appended to the "fail-path unvalidated" advisory.
#: Adding a selftest is a *project-footprint* decision — a known-bad fixture
#: is a broken artifact living in someone's repo — and no doc said so, which is
#: why the fpu port hand-proved its fail paths instead (F-20). Name the cost and
#: the cheaper alternative where one exists.
_SELFTEST_FOOTPRINT_NOTE = {
    # Simulation overlays are project-owned fixtures but framework-owned
    # behavior: no Doctor-only shell belongs in booley.toml.
    "sim": (
        "Footprint: mirror only the broken staged file(s) beneath "
        ".booley/selftest/sim/bad-overlay/; Doctor applies that overlay "
        "only to its bad run."
    ),
    # lint has no pre_run_commands hook, so its bad Target resolves through a
    # dedicated tracked .core. ``doctor_selftest`` metadata keeps the broken
    # Target out of the public Target surface while Doctor can still resolve it.
    "lint": (
        "Footprint: lint's conventional 'lint_selftest_bad' must live in a "
        "dedicated tracked .core with booley.doctor_selftest metadata, alongside "
        "a small known-bad source file. Booley hides it from ordinary Target "
        "listings and selection. If that footprint is unacceptable, prove the "
        "fail path by hand and record the decision; this stays a WARN, never a FAIL."
    ),
}
# Flow exit-code contract (mirror booley.dev_support.base EXIT_SUCCESS/EXIT_FAILURE):
# 0 = pass, 1 = graded design failure (fail/elab_error), 2 = infra/contract error.
_TOOL_EXIT_PASS = 0
_TOOL_EXIT_DESIGN_FAIL = 1
# HDL source suffixes used by Doctor's interface-port scan. Design sizing owns its own
# source classification in :mod:`booley.audit.design_size`.
_HDL_SUFFIXES = frozenset({".v", ".sv", ".vh", ".svh"})
_CONTAINER_CLI = "doc" + "ker"
Check = Callable[[str], None]
Fail = Callable[[str, str], None]
Warn = Callable[..., None]
FailWithId = Callable[..., None]
Diagnostics = Callable[[DiagnosticReport], None]


@dataclass(frozen=True)
class _SandboxVenue:
    """Which Sandbox serves a checkout on the host, and where the checkout is inside it."""

    sandbox_root: Path
    work_dir: str | None
    booley_dir: str | None
    skip: str | None


def _sandbox_venue(checkout: Path) -> _SandboxVenue:
    """Place *checkout* in the Sandbox that serves it, or say why its checks skip."""
    main = runtime_context.linked_worktree_owner(checkout)
    if main is None:
        return _SandboxVenue(checkout, WORK_DIR, dc.BOOLEY_DIR_TARGET, None)
    local = resolve_checkout_booley_dir(checkout).resolve()
    if not local.is_relative_to(checkout.resolve()):
        reason = (
            f"linked worktree {checkout} has no Booley Directory of its own; "
            "run `booley worktree prepare` in it"
        )
        return _SandboxVenue(main, None, None, reason)
    data = resolve_authoritative_booley_dir(main)
    work_dir = sandbox_mount_path(main.resolve(), data, checkout.resolve())
    booley_dir = sandbox_mount_path(main.resolve(), data, local)
    if work_dir is None or booley_dir is None:
        reason = (
            f"linked worktree {checkout} is outside the issued Sandbox mounts; "
            f"run `booley doctor` from the Project Root {main}"
        )
        return _SandboxVenue(main, None, None, reason)
    return _SandboxVenue(main, work_dir, booley_dir, None)


@dataclass
class _DoctorFlowRuntime:
    """Lazy, reusable entry into the issued Sandbox that serves this checkout."""

    project_root: Path
    docker_exe: str | None
    container_name: str | None = None
    startup_error: session_runtime.SessionError | None = None

    @property
    def inside(self) -> bool:
        return runtime_context.inside_session_runtime()

    @property
    def available(self) -> bool:
        return self.inside or self.docker_exe is not None

    @functools.cached_property
    def venue(self) -> _SandboxVenue:
        return _sandbox_venue(self.project_root)

    @property
    def sandbox_root(self) -> Path:
        """The Project Root whose Sandbox this run observes and repairs."""
        return self.project_root if self.inside else self.venue.sandbox_root

    def host_paths(self) -> tuple[str, str]:
        """Return the checkout's and its Booley Directory's paths inside the Sandbox."""
        venue = self.venue
        if venue.work_dir is None or venue.booley_dir is None:
            raise session_runtime.SandboxEntrySkippedError(venue.skip)
        return venue.work_dir, venue.booley_dir

    def command(self, inner: list[str], *, env: Mapping[str, str] | None = None) -> list[str]:
        if self.inside:
            return inner
        if self.docker_exe is None:
            raise session_runtime.SessionError("Docker is not available on this host")
        if self.startup_error is not None:
            raise self.startup_error
        work_dir, _booley_dir = self.host_paths()
        if self.container_name is None:
            try:
                self.container_name = session_runtime.up_without_recovery(self.sandbox_root)
            except session_runtime.SessionError as exc:
                self.startup_error = exc
                raise
        argv = session_runtime.exec_argv(
            self.container_name, inner, tty=False, env=env, cwd=work_dir
        )
        argv[0] = self.docker_exe
        return argv


class _CoreAuditInputs:
    """Reuse Target source partitions within one core-audit run."""

    def __init__(self, catalog: TargetCatalog, refs: dict[str, TargetHandle]) -> None:
        self.catalog = catalog
        self.refs = refs
        self._inspections: dict[str, TargetInspection] = {}

    def inspection_for(self, name: str) -> TargetInspection:
        """Return one Target inspection, reading it once per audit."""
        if name not in self._inspections:
            self._inspections[name] = self.catalog.inspect(self.refs[name])
        return self._inspections[name]

    def sources_for(self, name: str) -> fusesoc_registry.CoreSources:
        """Return one Target partition, reading it once per audit."""
        return self.inspection_for(name).sources


def _warning_sink(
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


@dataclass(frozen=True)
class _DoctorProfile:
    """Policy for one Doctor invocation."""

    agent_checks: bool = True
    deep: bool = False

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> _DoctorProfile:
        """Resolve CLI policy once at Doctor's boundary."""
        return cls(
            agent_checks=not getattr(args, "skip_agent_checks", False),
            deep=bool(getattr(args, "deep", False)),
        )

    @property
    def records_health_evidence(self) -> bool:
        """Whether this complete profile may bless normal runtime health."""
        return self.agent_checks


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


def _section(title: str) -> None:
    """Start a Doctor section: a blank line, then its header."""
    print()
    print(ts.section_header(title))


def _announce_long_check(label: str, expectation: str) -> None:
    """Print a start line before a long deep check and flush.

    Progress, not a finding: it is not counted. The flush matters because Doctor
    output is often redirected to a file or pipe, where block buffering would
    hide the line until the check had already finished.
    """
    print(ts.status_line(ts.LineStatus.RUNNING, f"{label} ({expectation})"), flush=True)


@dataclass(frozen=True)
class _AgentCallRecord:
    """One Booley-owned agent call made by Doctor; ``usage`` None means unknown."""

    label: str
    usage: developer_probe.ProbeUsage | None
    # What made the call fail (the provider's own error when known); None = it succeeded.
    error: BaseException | None = None


def _agent_usage_summary(calls: list[_AgentCallRecord]) -> str:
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
class _Reporter:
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
    profile: _DoctorProfile
    verbose: bool = False
    concise: bool = False
    _reported_warning_keys: set[tuple[str, str | None, str]] | None = None
    findings: list[DiagnosticFinding] | None = None
    agent_calls: list[_AgentCallRecord] | None = None
    display_overrides: dict[str, str] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        waivers: DoctorWaivers | None = None,
        *,
        profile: _DoctorProfile | None = None,
        verbose: bool = False,
        concise: bool = False,
    ) -> _Reporter:
        waiver_set = waivers or DoctorWaivers.empty(Path(WAIVER_FILENAME))
        return cls(
            counts={"pass": 0, "fail": 0, "warn": 0, "waived": 0, "note": 0, "skip": 0},
            waivers=waiver_set,
            profile=profile or _DoctorProfile(),
            verbose=verbose,
            concise=concise,
            _reported_warning_keys=set(),
            findings=[],
            agent_calls=[],
        )

    def record_agent_call(self, record: _AgentCallRecord) -> None:
        """Remember an agent call so the deep summary can report its spend."""
        assert self.agent_calls is not None
        self.agent_calls.append(record)

    def diagnostics(self, report: DiagnosticReport) -> None:
        """Render an owner's observations without reimplementing its decisions."""
        for index, finding in enumerate(report.findings, 1):
            if finding.severity is Severity.PASS:
                self.pass_(finding.message)
            elif finding.severity is Severity.NOTE:
                self.note_(finding.message, finding.fix)
            elif finding.severity is Severity.SKIP:
                self.skip_(finding.message)
            elif finding.severity is Severity.FAIL:
                self.fail_(finding.message, finding.fix)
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
        suffix = _warning_identity(msg)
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
                check_id=_warning_identity(finding),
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
        identity = _warning_identity(self.findings[-1]) if check_id else ""
        shown = self.display_overrides.get(str(msg), str(msg))
        print(ts.status_line(ts.LineStatus.FAIL, shown, check_id=identity))
        if fix:
            print(ts.hint_line(fix))
        self.counts["fail"] += 1

    def finish(self) -> int:
        unused = self.waivers.unused() if self.verbose else ()
        if self.waivers.expired or unused:
            # Own header, so these notes do not land under the last check section.
            _section("Waivers")
        for item in self.waivers.expired:
            subject = f" subject={item.subject!r}" if item.subject is not None else ""
            self.note_(
                f"expired Doctor waiver ignored: {item.check}{subject} (expired {item.expires})"
            )
        for item in unused:
            subject = f" subject={item.subject!r}" if item.subject is not None else ""
            self.note_(f"Doctor waiver did not match an active warning: {item.check}{subject}")
        self._print_summary()
        if self.profile.deep:
            assert self.agent_calls is not None
            print(f"  {_agent_usage_summary(self.agent_calls)}")
        self._print_verdict()
        assert self.findings is not None
        return DiagnosticReport(tuple(self.findings)).health.exit_code

    def _print_summary(self) -> None:
        """Print the closing problem table (FAIL then WARN) and the counts table."""
        assert self.findings is not None
        _section("Summary")
        # FAIL rows first; the sort is stable, so each tier keeps report order.
        active = sorted(
            DiagnosticReport(tuple(self.findings)).active_findings,
            key=lambda finding: finding.severity is not Severity.FAIL,
        )
        budget = width_budget()
        if active:
            rows = [
                [
                    f"{ts.glyph(_LINE_STATUS[finding.severity])} {finding.severity}",
                    " ".join(self.display_overrides.get(finding.message, finding.message).split()),
                    dim(_warning_identity(finding)) if finding.check_id else "",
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
            [f"{ts.glyph(_LINE_STATUS[kind])} {label}", str(self.counts[kind])]
            for kind, label in _COUNT_LABELS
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
_LINE_STATUS = {
    Severity.PASS: ts.LineStatus.PASS,
    Severity.WARN: ts.LineStatus.WARN,
    Severity.FAIL: ts.LineStatus.FAIL,
    Severity.SKIP: ts.LineStatus.SKIP,
    Severity.NOTE: ts.LineStatus.NOTE,
    Severity.WAIVED: ts.LineStatus.WAIVED,
}

#: Counts-table rows in display order: (counter key, label).
_COUNT_LABELS = (
    (Severity.PASS, "passed"),
    (Severity.WARN, "warnings"),
    (Severity.WAIVED, "waived"),
    (Severity.NOTE, "notes"),
    (Severity.SKIP, "skipped"),
    (Severity.FAIL, "failed"),
)


def _warning_identity(finding: DoctorWarning | DiagnosticFinding) -> str:
    subject = f":{finding.subject}" if finding.subject is not None else ""
    return f"{finding.check_id}{subject}"


def _load_waivers(project_root: Path) -> tuple[DoctorWaivers, str | None]:
    """Resolve and load project waivers without hiding config failures."""

    try:
        booley_dir = resolve_checkout_booley_dir(project_root)
    except FileNotFoundError:
        booley_dir = project_root / BOOLEY_DIR_NAME
    try:
        return load_doctor_waivers(booley_dir), None
    except DoctorWaiverError as exc:
        return DoctorWaivers.empty(booley_dir / WAIVER_FILENAME), str(exc)


def _create_reporter(
    project_root: Path, *, profile: _DoctorProfile, verbose: bool, concise: bool
) -> _Reporter:
    waivers, waiver_error = _load_waivers(project_root)
    reporter = _Reporter.create(waivers, profile=profile, verbose=verbose, concise=concise)
    if waiver_error:
        reporter.fail_(
            f"Doctor waiver file invalid: {waiver_error}", f"fix or remove {waivers.path}"
        )
    return reporter


def _booley_dir_pin_failure(
    project_root: Path, profile: _DoctorProfile, *, verbose: bool, concise: bool
) -> DoctorRunResult | None:
    """Report an untrusted linked Booley Directory entry as the only finding.

    Every later check would follow the link, so Doctor stops after this FAIL.
    """
    from booley.core.booley_dir_pin import BooleyDirPinError, require_pinned_entry

    try:
        require_pinned_entry(project_root)
    except BooleyDirPinError as exc:
        waivers = DoctorWaivers.empty(project_root / BOOLEY_DIR_NAME / WAIVER_FILENAME)
        reporter = _Reporter.create(waivers, profile=profile, verbose=verbose, concise=concise)
        reporter.fail_(exc.detail, exc.remedy, check_id="project.booley-dir-pin")
        return reporter.result(reporter.finish())
    return None


def record_manual_result(
    project_root: Path, result: DoctorRunResult, *, started_at: str | None = None
) -> dict[str, Any] | None:
    """Make a manual in-Sandbox Doctor result current for interactive reporting.

    *started_at* (RFC 3339) is when the run began; see ``health.publish_result``.
    """
    if not result.health_evidence:
        return None
    transcript = "\n".join(
        f"{finding.severity.value.upper()}: {finding.message}" for finding in result.findings
    )
    try:
        return health.publish_result(
            project_root,
            trigger="manual-doctor",
            duration_s=0,
            diagnostics=result.diagnostics,
            transcript=transcript + "\n",
            deep_status=result.deep_status.to_document() if result.deep_status else None,
            started_at=started_at,
        )
    except OSError:
        # No resolvable Project or unwritable state: there is nowhere to record it.
        return None


def run_doctor(args: argparse.Namespace, project_root: Path) -> int:
    """Run setup health checks."""
    from booley.core.booley_layout import (
        BooleyLayoutError,
        require_current_layout,
        validate_environment,
    )

    try:
        validate_environment()
        require_current_layout(project_root)
    except BooleyLayoutError as exc:
        print(ts.status_line(ts.LineStatus.FAIL, str(exc)))
        return 2
    started_at = health.run_start_stamp()
    # Common Booley State describes the main checkout: a worktree's findings
    # would pass for the Project's (#5959).
    publish = is_main_checkout(project_root)
    result = run_doctor_result(args, project_root, record_clean=publish)
    if publish and runtime_context.inside_session_runtime():
        # Advisory publication must never change the manual result.
        with contextlib.suppress(Exception):
            record_manual_result(project_root, result, started_at=started_at)
    return result.exit_code


def run_doctor_result(
    args: argparse.Namespace,
    project_root: Path,
    *,
    record_clean: bool = True,
    progress: Check | None = None,
) -> DoctorRunResult:
    """Run Doctor and return its structured result.

    Doctor repairs nothing: manual and automatic runs report the same findings
    and leave the Project's files as they are.
    """
    _section("Booley Doctor")
    info(f"version: {booley.__version__}")

    verbose = getattr(args, "verbose", False)
    concise = getattr(args, "concise", False)
    deep = getattr(args, "deep", False)
    profile = _DoctorProfile.from_args(args)
    pin_failure = _booley_dir_pin_failure(project_root, profile, verbose=verbose, concise=concise)
    if pin_failure is not None:
        return pin_failure
    reporter = _create_reporter(project_root, profile=profile, verbose=verbose, concise=concise)
    _note_linked_worktree(project_root, reporter)
    report_progress = progress or (lambda _message: None)
    report_progress("host/project checks")
    docker_exe, project = _run_project_phase(project_root, reporter)
    flow_runtime = _DoctorFlowRuntime(project_root, docker_exe) if project is not None else None
    if flow_runtime is not None:
        _check_sandbox_recovery(flow_runtime, reporter)
    _run_runtime_phase(project, docker_exe, verbose, reporter, report_progress)
    _run_flow_and_core_phase(project, flow_runtime, reporter, report_progress)

    summary = None
    if deep:
        summary = _run_deep_phase(project, flow_runtime, reporter)

    result = reporter.result(reporter.finish())
    if project is not None and result.clean and result.health_evidence and record_clean:
        doctor_stamp.record_clean_run(project.common_booley_dir, project_root, deep=deep)
    sandbox_root = project_root if flow_runtime is None else flow_runtime.sandbox_root
    return _report_deep_currency(
        project_root, sandbox_root, project, result, summary, record_clean
    )


def _note_linked_worktree(project_root: Path, reporter: _Reporter) -> None:
    """Say where the Sandbox checks look and where a `booley init` remedy runs."""
    main = runtime_context.linked_worktree_owner(project_root)
    if main is not None:
        reporter.note_(
            f"this is a linked worktree of {main}: the Sandbox checks inspect that "
            "checkout's Sandbox, and a remedy that names booley init runs there"
        )


def _sandbox_project(project: ProjectAudit | None, reporter: _Reporter) -> ProjectAudit | None:
    """The Project whose Sandbox this run inspects: the main checkout's (ADR 0082)."""
    if project is None:
        return None
    main = runtime_context.linked_worktree_owner(project.project_root)
    if main is None:
        return project
    sandbox = readiness.load_project(main).project
    if sandbox is None:
        reporter.fail_(
            f"Sandbox checks skipped - the main checkout {main} has no valid project config",
            f"run `booley doctor` in {main}",
        )
    return sandbox


def _check_sandbox_recovery(flow_runtime: _DoctorFlowRuntime, reporter: _Reporter) -> None:
    """Warn, before any Sandbox entry, when a lifecycle command must complete recovery."""
    if flow_runtime.inside:
        return
    try:
        pending = session_runtime.recovery_pending()
    except session_runtime.SessionError as exc:
        flow_runtime.startup_error = exc
        return
    if pending:
        flow_runtime.startup_error = session_runtime.RecoveryPendingError()
        reporter.warn_(
            warning(
                "host.sandbox-recovery-pending",
                f"{flow_runtime.startup_error}; Doctor skips the checks that need the Sandbox",
            ),
            "run `booley session up`, which completes the recovery, then rerun `booley doctor`",
        )


def _report_deep_currency(
    project_root: Path,
    sandbox_root: Path,
    project: ProjectAudit | None,
    result: DoctorRunResult,
    summary: doctor_deep.DeepAttemptSummary | None,
    persist: bool,
) -> DoctorRunResult:
    """Save completed deep evidence, then report the persisted policy result."""
    if summary is not None and persist:
        try:
            booley_dir = (
                project.common_booley_dir if project else resolve_common_booley_dir(project_root)
            )
        except (FileNotFoundError, OSError):
            booley_dir = None
        if booley_dir is not None:
            blockers = tuple(
                finding
                for finding in result.diagnostics.active_findings
                if not (
                    finding.severity == Severity.WARN
                    and finding.check_id == "upgrade.review-pending"
                )
            )
            attempt = summary.attempt(
                version=booley.__version__,
                clean=not blockers,
                # A blocker without a check ID still gets named, so it is never hidden.
                blocking_checks=tuple(
                    f.check_id
                    or (
                        "unidentified-failure"
                        if f.severity == Severity.FAIL
                        else "unidentified-warning"
                    )
                    for f in blockers
                ),
            )
            if not doctor_deep.record_deep_attempt(booley_dir, attempt):
                info("deep result was not saved")
    if summary is not None and not persist:
        # The status line below is the Project's record, not this run's.
        info("deep result was not saved: only a run in the main checkout records it")
    status = observe_deep_status(project_root, sandbox_root=sandbox_root)
    info(status.render())
    return replace(result, deep_status=status)


def observe_deep_status(
    project_root: Path, *, container: str | None = None, sandbox_root: Path | None = None
) -> doctor_deep.DeepStatus:
    """Read and report currency without starting checks or modifying evidence."""
    record = None
    with contextlib.suppress(FileNotFoundError, OSError):
        record = doctor_deep.load_deep_record(resolve_common_booley_dir(project_root))
    image_id, version = _observe_sandbox_identity(sandbox_root or project_root, container)
    return doctor_deep.evaluate_deep_status(record, version=version, image_id=image_id)


# Prints the issued image variable and the package version from inside a Sandbox.
_IDENTITY_PROBE = (
    f"import os, booley; print(os.environ.get({SANDBOX_IMAGE_ID_ENV!r}, '')); "
    "print(booley.__version__)"
)
_VERSION_PATTERN = re.compile(r"[A-Za-z0-9_.+-]{1,128}")


def _observe_sandbox_identity(
    project_root: Path, container: str | None
) -> tuple[str | None, str | None]:
    """Return the active Sandbox Image ID and Booley version; ``None`` when unknown."""
    if runtime_context.inside_session_runtime():
        image_id = os.environ.get(SANDBOX_IMAGE_ID_ENV, "")
        return (image_id if is_local_image_id(image_id) else None), booley.__version__
    if container is None:
        try:
            selected = session_runtime.resolve_running_sandbox(project_root)
        except session_runtime.SessionError:
            return None, None
        if selected is None:
            return None, None
        container = selected.container_id
    argv = session_runtime.exec_argv(
        container, ["python3", "-I", "-c", _IDENTITY_PROBE], tty=False
    )
    try:
        # exec_argv keeps stdin open (-i); never forward the caller's stdin into the probe.
        result = run_captured_bounded(argv, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None, None
    lines = result.stdout.splitlines() if result.returncode == 0 else []
    if len(lines) != 2:
        return None, None
    image_id, version = lines
    return (
        image_id if is_local_image_id(image_id) else None,
        version if _VERSION_PATTERN.fullmatch(version) else None,
    )


def _run_project_phase(
    project_root: Path, reporter: _Reporter
) -> tuple[str | None, ProjectAudit | None]:
    """Run host, config, Git, and leftover-directory checks."""
    _section("Host checks")
    host = host_diagnostics.inspect_host(project_root)
    reporter.diagnostics(host.report)
    docker_exe = host.docker_exe
    loaded = readiness.load_project(project_root)
    reporter.diagnostics(loaded.report)
    booley_dir, project = loaded.booley_dir, loaded.project
    # Upgrade-review records are Common Booley State, read from main.
    common_dir = resolve_common_booley_dir(project_root) if booley_dir is not None else None
    _check_upgrade_review(common_dir, reporter)
    _check_legacy_source_stashes(project_root, reporter)
    _check_goal_leftovers(common_dir, booley_dir, reporter)
    _check_job_logs_leftover(common_dir, reporter)
    _check_booley_dir_link(project_root, reporter)
    if project is None:
        reporter.skip_("project setup audit skipped - no valid project config")
    else:
        reporter.diagnostics(readiness.check_guidance(project))
        _check_project_data_destination_branch(project.project_root, reporter)
    _check_worktree_booley_pairing(project_root, reporter)
    _check_paired_checkout_leftovers(project_root, reporter)
    _check_common_state_in_worktrees(project_root, reporter)
    _check_worktree_prune_guard(project_root, reporter.pass_, reporter.skip_, reporter.fail_)
    reporter.diagnostics(
        readiness.inspect_line_endings(
            readiness.LineEndingInspectionRequest(project_root, booley_dir)
        )
    )
    if project is not None:
        _check_worktree_core_shadow_guard(
            project.booley_dir, reporter.pass_, reporter.warn_, project_root=project.project_root
        )
        reporter.diagnostics(readiness.check_stealth_cores(project))
    return docker_exe, project


def _check_legacy_source_stashes(project_root: Path, reporter: _Reporter) -> None:
    """Warn about interrupted old runs without changing any Project sources."""
    for manifest in legacy_stash_manifests(project_root):
        reporter.warn_(
            warning(
                "workspace.legacy-source-stash",
                f"An older run left a source stash record at {manifest}",
                subject=str(manifest),
            ),
            "Recovery is manual, in this Sandbox, before a Sandbox rebuild or temp "
            "cleanup: (1) back up the worktree, including untracked files; (2) open "
            "the record: each `moved` pair lists the original path, then its copy "
            "under `stash_dir`; (3) if the stash directory has mode 000, run "
            "`chmod u+rwx <stash-dir>`; (4) copy back only missing files and never "
            "overwrite one that exists; (5) delete the stash and its record",
        )


def _check_project_data_destination_branch(project_root: Path, reporter: _Reporter) -> None:
    """Report whether implicit paired routing has a local Booley Directory destination."""
    project_repo = project_repositories.resolve_inner_project_repo(project_root)
    if project_repo is None:
        try:
            candidate = resolve_checkout_booley_dir(project_root).resolve()
        except (FileNotFoundError, OSError):
            candidate = None
        if candidate is not None and (candidate / ".git").is_dir():
            probe = project_repositories.run_git(candidate, "rev-parse", "--show-toplevel")
            _warn_project_data_branch_unreadable(
                candidate, "standalone repository discovery", probe, reporter
            )
            return
        reporter.skip_("Booley Directory branch alignment skipped - no standalone repository")
        return
    outer_branch = _outer_branch_for_project_data(project_root, project_repo, reporter)
    if outer_branch is None:
        return
    expected_ref = f"refs/heads/{outer_branch}"
    project_head = project_repositories.run_git(project_repo, "symbolic-ref", "--quiet", "HEAD")
    if project_head.returncode == 0 and project_head.stdout.strip() == expected_ref:
        reporter.pass_(
            f"Booley Directory destination branch matches outer branch {outer_branch!r}"
        )
        return
    expected = project_repositories.run_git(
        project_repo, "rev-parse", "--verify", "--quiet", f"{expected_ref}^{{commit}}"
    )
    if expected.returncode == 0:
        reporter.pass_(f"Booley Directory destination branch {outer_branch!r} exists")
        return
    if expected.returncode != 1 or (expected.stderr or expected.stdout).strip():
        _warn_project_data_branch_unreadable(
            project_repo, f"local branch probe for {expected_ref}", expected, reporter
        )
    elif project_head.returncode != 0 and (project_head.stderr or project_head.stdout).strip():
        _warn_project_data_branch_unreadable(project_repo, "symbolic HEAD", project_head, reporter)
    else:
        _warn_missing_project_data_branch(project_repo, outer_branch, project_head, reporter)


def _check_worktree_booley_pairing(project_root: Path, reporter: _Reporter) -> None:
    """Warn when a linked worktree holds a plain copy of a Versioned Booley Directory.

    ``booley worktree prepare`` gives such a worktree a Paired Checkout. A copy
    made by hand looks healthy, but it records no paired revision, and measurements of
    its commits read the copy's live files instead of versioned ones.
    """
    from booley.core.booley_layout import BooleyLayoutError
    from booley.runtime.directory_migration_git import primary_checkout

    local = own_booley_dir(project_root)
    is_copy = local.is_dir() and not local.is_symlink() and not (local / ".git").exists()
    if not (project_root / ".git").is_file() or not is_copy:
        return
    try:
        primary = primary_checkout(project_root)
    except (BooleyLayoutError, OSError, subprocess.TimeoutExpired):
        return  # Git layout problems are reported by the Git state checks.
    versioned = own_booley_dir(primary)
    if primary == project_root.resolve() or not project_repositories.is_standalone_git_repository(
        versioned
    ):
        return  # A Snapshot of a non-versioned Booley Directory is the expected layout.
    _warning_sink(reporter.warn_, "project-data.worktree-unpaired", subject="project-data")(
        f"{local} is a plain copy, not a Paired Checkout of the Versioned Booley Directory "
        f"{versioned}; measurements will not use its committed revisions",
        f"save any work in {local}, move it out of the worktree, then run "
        f"`booley worktree prepare` in {project_root}",
    )


def _check_paired_checkout_leftovers(project_root: Path, reporter: _Reporter) -> None:
    """Warn about what deleted Paired Checkouts leave in the Booley Directory's repository.

    These are registrations whose folders are gone and ``booley-worktree/*`` branches
    with no registered worktree. ``booley worktree prepare`` prunes the former and
    deletes a branch once all its commits are on the Booley Directory's branch, so a
    branch still listed may hold work to merge or discard.
    """
    from booley.core.booley_dir import resolve_main_checkout_root
    from booley.core.booley_layout import BooleyLayoutError
    from booley.runtime.project_worktree_pairing import (
        ProjectPairingError,
        kept_paired_branches,
        project_pairing_source,
        prunable_registrations,
    )
    from booley.runtime.worktree_setup import has_absolute_missing_link

    try:
        source = project_pairing_source(resolve_main_checkout_root(project_root))
        if source is None:
            return
        branches = kept_paired_branches(source)
        prunable = prunable_registrations(source)
        absolute_missing = has_absolute_missing_link(source)
    except (ProjectPairingError, BooleyLayoutError, OSError):
        return  # Git layout problems are reported by the Git state checks.
    _warn_deleted_paired_checkouts(source, prunable, absolute_missing, reporter)
    repository = f"git -C {quote_arg(str(source))}"
    for branch in branches:
        _warning_sink(reporter.warn_, "project-data.worktree-branch-kept", subject=branch)(
            f"{branch} in {source} has no worktree",
            f"merge it with `{repository} merge {quote_arg(branch)}` or delete it with "
            f"`{repository} branch -D {quote_arg(branch)}`",
        )


def _warn_deleted_paired_checkouts(
    source: Path, prunable: list[WorktreeEntry], absolute_missing: bool, reporter: _Reporter
) -> None:
    """Warn about each ``booley-worktree/*`` registration whose folder is gone.

    On the host, absolute links to Sandbox paths make live checkouts look deleted,
    so the check runs there only when *source* asks Git for relative links and no
    missing checkout is linked by an absolute path (*absolute_missing*).
    """
    from booley.runtime.worktree_setup import relative_paths_policy

    if not runtime_context.inside_session_runtime() and (
        absolute_missing or not relative_paths_policy(source)
    ):
        reporter.skip_(
            "deleted Paired Checkouts not checked on the host - the Booley Directory's "
            "repository may link live Sandbox checkouts by absolute paths; "
            "run Doctor in the Sandbox"
        )
        return
    prune = f"`git -C {quote_arg(str(source))} worktree prune`"
    fix = f"drop the registration with {prune}"
    cut_short = [str(entry.path) for entry in prunable if entry.path.exists()]
    if cut_short:
        fix = (
            f"first remove each of {', '.join(cut_short)} or restore its .git file, because "
            f"{prune} would drop that registration and its index too; then {fix}"
        )
    for entry in prunable:
        branch = (entry.branch or "").removeprefix("refs/heads/")
        if branch.startswith("booley-worktree/") and not entry.path.exists():
            _warning_sink(reporter.warn_, "project-data.worktree-prunable", subject=branch)(
                f"{entry.path} is gone but still registered in {source}, "
                f"so {branch} counts as checked out",
                fix,
            )


_COMMON_STATE_CHECK_ID = "project-data.common-state-in-worktree"
_COMMON_STATE_PATHS_SHOWN = 5


def _check_common_state_in_worktrees(project_root: Path, reporter: _Reporter) -> None:
    """Warn when a linked worktree's Booley Directory holds untracked Common Booley State.

    Common Booley State lives once per Project, in the Main Booley Directory;
    a copy in a worktree is never read and goes stale. Older Snapshots copied
    it. Paths Git tracks there arrive by checkout and are not reported.
    """
    from booley.core.booley_layout import BooleyLayoutError
    from booley.runtime.directory_migration_git import primary_checkout
    from booley.runtime.worktrees import list_worktrees

    try:
        main_dir = resolve_common_booley_dir(project_root).resolve()
        # Git lists the primary checkout first; only linked worktrees can hold stale copies.
        linked = list_worktrees(primary_checkout(project_root))[1:]
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() or f"git exited {exc.returncode}"
        reporter.skip_(
            f"Common Booley State in worktrees skipped - cannot list worktrees: {detail}"
        )
        return
    except (
        BooleyLayoutError,
        OSError,
        subprocess.TimeoutExpired,
        SourceCheckoutProjectError,
    ) as exc:
        reporter.skip_(f"Common Booley State in worktrees skipped - cannot list worktrees: {exc}")
        return
    scanned = 0
    warned = False
    for entry in linked:
        try:
            booley_dir = own_booley_dir(entry.path)
        except BooleyLayoutError:
            continue  # A retired layout in that worktree is not this scan's finding.
        if (
            not booley_dir.is_relative_to(entry.path)
            or booley_dir.is_symlink()
            or not booley_dir.is_dir()
            or booley_dir.resolve() == main_dir
        ):
            continue
        try:
            untracked = untracked_common_paths(entry.path, booley_dir)
        except FileNotFoundError:
            continue  # A baseline worktree removed while scanning.
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip() or f"git exited {exc.returncode}"
            reporter.skip_(f"Common Booley State in {booley_dir} skipped - {detail}")
            continue
        except (OSError, ValueError) as exc:
            reporter.skip_(f"Common Booley State in {booley_dir} skipped - {exc}")
            continue
        scanned += 1
        if untracked:
            warned = True
            _warn_common_state_in_worktree(booley_dir, untracked, reporter)
    if not warned:
        reporter.pass_(f"no Common Booley State in {scanned} worktree Booley Directories")


def _warn_common_state_in_worktree(
    booley_dir: Path, untracked: list[str], reporter: _Reporter
) -> None:
    shown = ", ".join(untracked[:_COMMON_STATE_PATHS_SHOWN])
    hidden = len(untracked) - _COMMON_STATE_PATHS_SHOWN
    if hidden > 0:
        shown += f", and {hidden} more"
    _warning_sink(reporter.warn_, _COMMON_STATE_CHECK_ID, subject=str(booley_dir))(
        f"{booley_dir} holds Common Booley State ({shown}); Booley reads it from the Main "
        "Booley Directory, so these copies are stale",
        f"save anything you still need from these paths, then delete them from {booley_dir}; "
        "remove a Git worktree under worktrees/ or .baseline-wt-* with `git worktree remove`, "
        "not by deleting its directory",
    )


def _warn_missing_project_data_branch(
    project_repo: Path,
    outer_branch: str,
    project_head: subprocess.CompletedProcess[str],
    reporter: _Reporter,
) -> None:
    message = (
        f"Booley Directory's repository {project_repo} has no local branch {outer_branch!r}; "
        "implicit Paired Checkout routing will fail"
    )
    command = f"git -C {quote_arg(str(project_repo))} switch -c {quote_arg(outer_branch)}"
    fix = (
        f"commit or otherwise clean changes to the Booley Directory, then run `{command}` and rerun "
        "Doctor; if branch names intentionally differ, set project_destination_ref explicitly"
    )
    if project_head.stdout.strip() == "refs/heads/master" and outer_branch == "main":
        fix += "; to replace legacy master instead, a Human may choose `git branch -m main`"
    _warning_sink(
        reporter.warn_, "project-data.destination-branch-missing", subject="project-data"
    )(message, fix)


def _warn_project_data_branch_unreadable(
    project_repo: Path, probe: str, result: subprocess.CompletedProcess[str], reporter: _Reporter
) -> None:
    """Report a failed Git probe without misclassifying it as branch absence."""
    detail = (result.stderr or result.stdout).strip() or f"Git exited {result.returncode}"
    _warning_sink(
        reporter.warn_, "project-data.destination-branch-unreadable", subject="project-data"
    )(
        f"could not inspect {probe} for Booley Directory's repository {project_repo}: {detail}",
        f"inspect Git health at {project_repo} before relying on implicit paired routing",
    )


def _outer_branch_for_project_data(
    project_root: Path, project_repo: Path, reporter: _Reporter
) -> str | None:
    """Return the attached outer branch while distinguishing Git failure from detach."""
    branch = project_repositories.inspect_symbolic_branch(project_root)
    if branch.branch is not None:
        return branch.branch
    if branch.detail:
        _warn_project_data_branch_unreadable(
            project_repo, "outer symbolic HEAD", branch.result, reporter
        )
    else:
        reporter.skip_(
            "Booley Directory branch alignment skipped - outer checkout has detached HEAD"
        )
    return None


_GOAL_LEFTOVER_DIRECTORIES = (RETIRED_GOALS_DIR, RETIRED_GOALSETS_DIR)


def _check_goal_leftovers(
    main_booley_dir: Path | None, checkout_booley_dir: Path | None, reporter: _Reporter
) -> None:
    """Warn about ``goals/`` and ``goalsets/`` directories an earlier version left behind.

    Goal Mode was removed and nothing reads them; Doctor only looks, and nothing
    deletes them.
    """
    seen: set[Path] = set()
    for booley_dir in (main_booley_dir, checkout_booley_dir):
        if booley_dir is None:
            continue
        for name in _GOAL_LEFTOVER_DIRECTORIES:
            leftover = booley_dir / name
            if leftover in seen or not leftover.is_dir():
                continue
            seen.add(leftover)
            _warning_sink(reporter.warn_, "goals.leftover", subject=str(leftover))(
                f"{leftover} is left over from Goal Mode, which was removed; "
                "Booley no longer reads it",
                "delete it when you no longer need its records",
            )


# The Main Booley Directory child that held session and Standalone Job logs before `job_logs/`.
_RETIRED_JOB_LOGS_DIR_NAME = ".interactive_logs"


def _check_job_logs_leftover(main_booley_dir: Path | None, reporter: _Reporter) -> None:
    """Warn about the old session-logs directory an earlier version left behind.

    Logs now go to ``job_logs/`` and nothing reads the old directory; Doctor only
    looks, and nothing deletes or moves it.
    """
    if main_booley_dir is None:
        return
    leftover = main_booley_dir / _RETIRED_JOB_LOGS_DIR_NAME
    if not leftover.is_dir():
        return
    command = (
        f"Remove-Item -LiteralPath {quote_arg(str(leftover))} -Recurse -Force"
        if os.name == "nt"
        else f"rm -rf {quote_arg(str(leftover))}"
    )
    _warning_sink(reporter.warn_, "job-logs.leftover", subject=str(leftover))(
        f"{leftover} holds session logs from an earlier Booley version; Booley no longer reads it",
        f"delete it: `{command}`",
    )


def _check_booley_dir_link(project_root: Path, reporter: _Reporter) -> None:
    """Warn that a symlinked Booley Directory entry is deprecated (#6372)."""
    entry = project_root / BOOLEY_DIR_NAME
    if not entry.is_symlink():
        return
    _warning_sink(reporter.warn_, "project.booley-dir-link")(
        f"{entry} is a symlink to {os.path.realpath(entry)}; a symlinked "
        f"{BOOLEY_DIR_NAME} is deprecated and a coming minor release refuses it",
        "on the host, remove the link; move its target to .booley at the Project Root, or, "
        "if the target is its own Git repository, clone that repository there as a "
        "Versioned Booley Directory; rerun `booley init`; then recreate a running Sandbox",
    )


def _check_upgrade_review(booley_dir: Path | None, reporter: _Reporter) -> None:
    """Observe the running version and render its durable review status."""
    if booley_dir is None:
        return
    status = upgrade_review.observe(booley_dir)
    presentation = upgrade_cli.status_presentation(status)
    if presentation.doctor_check_id is None:
        reporter.pass_(presentation.summary)
        return
    assert presentation.action is not None
    _warning_sink(reporter.warn_, presentation.doctor_check_id)(
        presentation.summary, presentation.action
    )


def _run_runtime_phase(
    project: ProjectAudit | None,
    docker_exe: str | None,
    verbose: bool,
    reporter: _Reporter,
    progress: Check,
) -> None:
    """Run runtime-location, container, MCP, and Project checks."""
    progress("Sandbox/auth checks")
    checkout = None if project is None else project.project_root
    sandbox = _sandbox_project(project, reporter)
    sandbox_image = _sandbox_image(sandbox)
    if project is not None:
        request = readiness.WorktreePortabilityRequest(
            project=project,
            docker_exe=docker_exe,
            sandbox_image=sandbox_image,
            inside_runtime=runtime_context.inside_session_runtime(),
        )
        reporter.diagnostics(readiness.inspect_worktree_portability(request))
    _check_runtime_location(
        docker_exe,
        sandbox_image,
        reporter.pass_,
        reporter.warn_,
        reporter.skip_,
        reporter.fail_,
        checkout=checkout,
    )
    _check_sandbox_memory(sandbox, reporter.pass_, reporter.warn_, reporter.skip_, reporter.note_)
    _check_sandbox_swap(
        sandbox, docker_exe, sandbox_image, reporter.pass_, reporter.warn_, reporter.skip_
    )
    _check_seat_caps(sandbox, reporter.pass_, reporter.fail_)
    _run_container_checks(
        sandbox,
        docker_exe,
        sandbox_image,
        verbose,
        reporter.pass_,
        reporter.warn_,
        reporter.skip_,
        reporter.fail_,
        checkout=project,
    )
    _run_mcp_checks(project, sandbox, docker_exe, sandbox_image, reporter)
    # Before the Flow phase, which can start a stopped Sandbox.
    _run_t3_code_checks(sandbox, docker_exe, sandbox_image, reporter, checkout=checkout)
    progress("Project checks")
    _run_project_checks(project, reporter, sandbox=sandbox)


def _run_t3_code_checks(
    project: ProjectAudit | None,
    docker_exe: str | None,
    image: str,
    reporter: _Reporter,
    *,
    checkout: Path | None,
) -> None:
    """Check the pinned T3 Code install, its preview browser, its server and the host relay."""
    _section("T3 Code checks")
    remedy = functools.partial(_image_stale_remedy, project, checkout)
    records = ["cat", T3_BROWSER_VERSION_RECORD, CHROME_VERSION_RECORD]
    if runtime_context.inside_session_runtime():
        reporter.diagnostics(t3_inspection.inspect_install(["t3", "--version"], remedy))
        reporter.diagnostics(t3_inspection.inspect_preview_browser(records, remedy))
        reporter.diagnostics(t3_inspection.inspect_ui_in_sandbox())
    elif project is None:
        reporter.skip_("T3 Code checks skipped - project config invalid")
    elif docker_exe is None:
        reporter.skip_("T3 Code checks skipped - no Docker/Podman runtime found on this host")
    else:
        if _docker_image_exists_by_name(image):
            command = [docker_exe, "run", "--rm", image, "t3", "--version"]
            reporter.diagnostics(t3_inspection.inspect_install(command, remedy))
            command = [docker_exe, "run", "--rm", image, *records]
            reporter.diagnostics(t3_inspection.inspect_preview_browser(command, remedy))
        else:
            reporter.skip_("T3 Code version check skipped - Sandbox Image missing")
        reporter.diagnostics(t3_inspection.inspect_ui(project.project_root))


def _run_flow_and_core_phase(
    project: ProjectAudit | None,
    flow_runtime: _DoctorFlowRuntime | None,
    reporter: _Reporter,
    progress: Check,
) -> None:
    """Run Flow dry-runs and the authored FuseSoC core audit."""
    progress("Flow dry-runs")
    _section("Booley Flow setup checks")
    if project is None:
        reporter.skip_("Flow dry-runs skipped - project config invalid")
    else:
        assert flow_runtime is not None
        _run_flow_audit(
            project,
            flow_runtime,
            reporter.pass_,
            reporter.note_,
            reporter.warn_,
            reporter.skip_,
            reporter.fail_,
            _diagnostics=reporter.diagnostics,
        )
    progress("FuseSoC .core audit")
    _section("FuseSoC .core checks")
    if project is None:
        reporter.skip_(".core audit skipped - project config invalid")
    else:
        _run_core_audit(
            project,
            reporter.pass_,
            reporter.warn_,
            reporter.skip_,
            reporter.fail_,
            _diagnostics=reporter.diagnostics,
            _note=reporter.note_,
        )


def _run_deep_phase(
    project: ProjectAudit | None, flow_runtime: _DoctorFlowRuntime | None, reporter: _Reporter
) -> doctor_deep.DeepAttemptSummary:
    _section("Deep checks")
    if project is None:
        reporter.skip_("deep checks skipped - project config invalid")
        return doctor_deep.DeepAttemptSummary(("project-config",))
    assert flow_runtime is not None
    tracker = doctor_deep.DeepCheckTracker()
    image_id, sandbox_version = _observe_sandbox_identity(
        flow_runtime.sandbox_root, flow_runtime.container_name
    )
    _track_developer_probe(project, reporter, tracker)
    _run_deep_checks(
        project,
        flow_runtime,
        reporter.pass_,
        reporter.warn_,
        reporter.skip_,
        reporter.fail_,
        _diagnostics=reporter.diagnostics,
        completeness=tracker,
    )
    _run_core_resolution(project, flow_runtime, reporter, tracker)
    issues = _deep_identity_reasons(image_id, sandbox_version)
    if not reporter.profile.records_health_evidence:
        tracker.require("agent-checks")
    return doctor_deep.DeepAttemptSummary(tracker.missing, issues, image_id)


def _run_core_resolution(
    project: ProjectAudit,
    flow_runtime: _DoctorFlowRuntime,
    reporter: _Reporter,
    tracker: doctor_deep.DeepCheckTracker,
) -> None:
    """Deep: resolve each Doctor-selected Target in the Sandbox; track completion.

    The owner grades resolvability; Doctor keeps one completeness identifier per
    selected Target, required before the owner runs so a skip stays incomplete.
    """
    selected = _project_target_matrix(project).seed_targets
    if not selected:
        return
    identifiers = {
        selector: f"core.resolve.{hashlib.sha256(selector.encode()).hexdigest()[:16]}"
        for selector in selected
    }
    for identifier in identifiers.values():
        tracker.require(identifier)
    result = core_resolution.inspect_core_resolution(
        core_resolution.CoreResolutionRequest(
            project.project_root, tuple(selected), flow_runtime.available, flow_runtime.command
        )
    )
    reporter.diagnostics(result.report)
    for selector in result.completed:
        tracker.completed(identifiers[selector], True)


def _track_developer_probe(
    project: ProjectAudit, reporter: _Reporter, tracker: doctor_deep.DeepCheckTracker
) -> None:
    """Measure the agent before EDA children can contaminate its RSS observation.

    Then probe every other resolved model for provider access (``model-access``).
    """
    tracker.require("developer-probe")
    tracker.require("model-access")
    if reporter.agent_check_enabled("Specialist provider authorization and memory probe"):
        record = _run_developer_probe(
            project, reporter.pass_, reporter.skip_, reporter.fail_, completeness=tracker
        )
        if record is not None:
            reporter.record_agent_call(record)
        _run_model_access_probes(project, reporter, tracker, record)


def _deep_identity_reasons(image_id: str | None, sandbox_version: str | None) -> tuple[str, ...]:
    """Name what the start-of-phase identity observation cannot qualify."""
    reasons: list[str] = []
    if image_id is None:
        reasons.append("image-identity-unavailable")
    if sandbox_version is None:
        reasons.append("sandbox-version-unavailable")
    elif sandbox_version != booley.__version__:
        reasons.append("booley-version-mismatch")
    return tuple(reasons)


def _sandbox_image(project: ProjectAudit | None) -> str:
    """Return configured sandbox image, falling back to the base image."""
    if project is None:
        return DOCKER_IMAGE
    from booley.config.sandbox import project_sandbox_image

    return project_sandbox_image(project.project_root)


def _docker_image_exists_by_name(image: str) -> bool:
    """Return whether *image* is available locally."""
    if image == DOCKER_IMAGE:
        return idk.image_exists(image)
    docker_exe = shutil.which(_CONTAINER_CLI)
    if not docker_exe:
        return False
    return idk.image_exists(image, executable=docker_exe, timeout=10)


def _image_env(docker_exe: str, image: str) -> list[Any]:
    """Return the env entries baked into *image*; Docker CLI failures pass through."""
    return docker_cli.inspect_value(
        idk.runner(docker_exe),
        "image",
        image,
        timeout=10,
        template="{{json .Config.Env}}",
        require=require_list,
    )


def _image_env_value(docker_exe: str, image: str, key: str) -> str | None:
    """Return the baked value of env var *key* in *image*, or None if unset.

    Reads ``.Config.Env`` via ``docker image inspect`` (same source as the runtime
    marker check). None also covers every "can't tell" case — inspect failure,
    missing image, malformed output.
    """
    try:
        env_list = _image_env(docker_exe, image)
    except (docker_cli.InspectError, subprocess.SubprocessError, FileNotFoundError):
        return None
    prefix = f"{key}="
    for entry in env_list:
        if isinstance(entry, str) and entry.startswith(prefix):
            return entry[len(prefix) :]
    return None


def _check_worktree_prune_guard(
    project_root: Path, _pass: Check, _skip: Check, _fail: Fail
) -> None:
    """Keep automatic pruning disabled for legacy and fallback worktrees."""
    from booley.harness.setup.git_hooks import (
        WORKTREE_PRUNE_KEY,
        WORKTREE_PRUNE_VALUE,
        worktree_policy_repositories,
    )

    try:
        probe = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if probe.returncode != 0:
            _skip("worktree prune guard: Project Root is not a git repo")
            return
    except (FileNotFoundError, subprocess.SubprocessError):
        _skip("worktree prune guard: git unavailable")
        return

    repositories = worktree_policy_repositories(project_root)
    wrong: list[tuple[Path, str | None]] = []
    try:
        for repository in repositories:
            got = subprocess.run(
                ["git", "-C", str(repository), "config", "--get", WORKTREE_PRUNE_KEY],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            value = got.stdout.strip() if got.returncode == 0 else None
            if value != WORKTREE_PRUNE_VALUE:
                wrong.append((repository, value))
    except (FileNotFoundError, subprocess.SubprocessError):
        _skip("worktree prune guard: git unavailable")
        return

    if not wrong:
        _pass(
            f"{WORKTREE_PRUNE_KEY}={WORKTREE_PRUNE_VALUE} "
            f"in {len(repositories)} worktree repository/repositories"
        )
        return
    repository, value = wrong[0]
    detail = f"set to {value!r}" if value else "unset"
    _fail(
        f"{WORKTREE_PRUNE_KEY} is {detail} — a host-side `git gc` can prune "
        f"legacy or fallback worktree registrations in {repository}",
        f"git -C {quote_arg(str(repository))} config {WORKTREE_PRUNE_KEY} {WORKTREE_PRUNE_VALUE}",
    )


def _check_worktree_core_shadow_guard(
    booley_dir: Path, _pass: Check, _warn: Check, *, project_root: Path
) -> None:
    """Ensure ``.booley/FUSESOC_IGNORE`` keeps worktree cores out of scan.

    Goal / baseline git worktrees under ``.booley/`` are full
    checkouts carrying COPIES of the project's ``.core`` files (same VLNV). A
    stale copy shadows the source at the Project Root in FuseSoC's recursive
    ``--cores-root`` scan — silently building the worktree's RTL, not ``/work``'s.
    ``booley init`` and ``booley worktree prepare`` drop the marker that suppresses
    this; catch a project that predates the fix (or whose marker was removed),
    escalating the message when a live shadowing ``.core`` is already present.
    """
    from booley.runtime.worktree_paths import worktree_state_dir

    _warn = _warning_sink(_warn, "fusesoc.worktree-core-shadow")
    marker = booley_dir / "FUSESOC_IGNORE"
    if marker.is_file():
        _pass(
            "FUSESOC_IGNORE present (worktree .core copies can't shadow source at the Project Root)"
        )
        return
    # Marker absent — is there an actual stale worktree .core to shadow right now?
    # Authored stealth cores (.booley/cores/, ADR 0036) are sources, not
    # shadow threats — they are scanned deliberately and must not be counted.
    stealth_root = booley_dir / STATE_CORES_SUBDIR
    init = runtime_context.booley_init_hint(
        code=True, checkout=runtime_context.booley_dir_init_checkout(booley_dir, project_root)
    )
    worktrees = worktree_state_dir(project_root, booley_dir=booley_dir) / "worktrees"
    shadow_cores = [
        p
        for sub in (worktrees, booley_dir)
        if sub.is_dir()
        for p in sub.rglob("*.core")
        if not p.is_relative_to(stealth_root)
    ]
    if shadow_cores:
        _warn(
            f".booley/FUSESOC_IGNORE missing and {len(shadow_cores)} "
            "worktree .core copy/copies can shadow the source at the Project Root in "
            f"FuseSoC's --cores-root scan; run {init} to add the marker"
        )
    else:
        _warn(
            ".booley/FUSESOC_IGNORE missing; a future worktree's "
            f".core could shadow the source at the Project Root — run {init}"
        )


# ---------------------------------------------------------------------------
# ADR 0087 Sandbox memory + ADR 0028 runtime detection health
# ---------------------------------------------------------------------------


# Both runtime-marker failures share one fix: the marker is baked by
# the sandbox image build, and the derived-image drift gotcha means the base
# rebuild alone silently leaves per-project images stale.
def _runtime_marker_fix(checkout: Path | None) -> str:
    """The recreate steps for an image without the marker, as read from *checkout*."""
    return (
        "the image predates the Sandbox runtime marker; recreate the Sandbox: "
        f"{unknown_sandbox_steps(checkout)}"
    )


_HAND_WRITTEN_MARKER_FIX = (
    "set BOOLEY_CONTAINER=1 in this Sandbox's devcontainer spec (containerEnv), "
    "then rebuild the Sandbox"
)


def _licensed_tools_in_use(project: ProjectAudit) -> tuple[str, ...]:
    """The licensed EDA tools Booley would run for *project*: Vivado, when it provisions it.

    Booley provisions Vivado when the FPGA Flow is enabled and ``[eda.vivado]``
    is declared; a Project that asks Doctor to cover the FPGA axis also uses it.
    """
    eda = project.booley_toml.get("eda")
    declared = isinstance(eda, dict) and "vivado" in eda
    if _flow_enabled(project, "fpga") and (declared or _fpga_doctor_applicable(project)):
        return ("vivado",)
    return ()


def _check_seat_caps(project: ProjectAudit | None, _pass: Check, _fail: Fail) -> None:
    """ADR 0087: every licensed EDA tool in use needs a Seat Cap.

    Only the user knows how many licence seats they own, so this never writes a
    value: a missing Seat Cap FAILs with the entry to add. A malformed
    ``[jobs.seats]`` is the schema audit's finding, not a second one here.
    """
    if project is None:
        return
    try:
        caps = parse_seat_caps(project.booley_toml)
    except SeatCapError:
        return
    for tool in _licensed_tools_in_use(project):
        if tool in caps:
            _pass(f"Seat Cap: {tool} = {caps[tool]}")
        else:
            _fail(
                f"{tool} has no Seat Cap: every licensed EDA tool the Project uses needs one",
                f"add {seat_cap_fix(tool)} to booley.toml; only you know how many seats you own",
            )


def _check_sandbox_memory(
    project: ProjectAudit | None, _pass: Check, _warn: Warn, _skip: Check, _note: Warn
) -> None:
    """ADR 0087: ``[sandbox].memory`` sizes the Memory Budget Jobs are admitted against.

    Unset, the budget falls back to the installed memory, which an agent and the
    Jobs then share, so Doctor WARNs. Outside the Sandbox it reads configuration
    only; inside, it also compares it with the live limit the Memory Budget reads.
    """
    unset_warn = _warning_sink(_warn, "sandbox.memory-unset")
    if project is None:
        _skip("sandbox memory skipped - no valid project config")
        return
    mem_str = resource_policy.configured_sandbox_memory(project.booley_toml)
    if not mem_str:
        unset_warn(
            "[sandbox].memory is unset: the Memory Budget falls back to installed memory",
            'set [sandbox] memory = "<size>" (booley resources shows Job peaks)',
        )
        return
    limit = resource_policy.parse_memory_limit(mem_str)
    if limit is None:
        unset_warn(
            f"[sandbox] memory = {mem_str!r} is unparseable: the Memory Budget "
            "falls back to installed memory",
            'set [sandbox] memory to a size such as "16g"',
        )
        return
    if runtime_context.inside_session_runtime():
        _check_live_sandbox_memory(
            mem_str, limit, _pass, _warning_sink(_warn, "sandbox.memory-drift"), _note
        )
        return
    _pass(f"[sandbox].memory = {resource_policy.format_memory(limit)}: the Memory Budget limit")


_MEMORY_DRIFT_FIX = f"recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}"


def _check_live_sandbox_memory(
    mem_str: str, configured: int, _pass: Check, _warn: Warn, _note: Warn
) -> None:
    """Compare ``[sandbox].memory`` with the limit the running Sandbox has.

    The kernel stores the limit in whole pages, so the comparison is in pages. A
    Sandbox Booley did not create never gets the setting applied, so there a
    difference is a NOTE with no recreate advice.
    """
    live = resource_policy.cgroup_memory_limit_bytes()
    if live is not None and live // mmap.PAGESIZE == configured // mmap.PAGESIZE:
        _pass(
            f"[sandbox].memory = {resource_policy.format_memory(live)}: "
            "the Sandbox's memory limit, which sizes the Memory Budget"
        )
    elif runtime_context.in_hand_written_sandbox():
        own = (
            "uses installed memory"
            if live is None
            else f"uses this Sandbox's own memory limit of {resource_policy.format_memory(live)}, set by its devcontainer spec"
        )
        _note(
            f"[sandbox] memory = {mem_str!r} cannot be applied in this Sandbox, which Booley "
            f"did not create: the Memory Budget {own}"
        )
    elif live is None:
        _warn(
            f"[sandbox] memory = {mem_str!r} is not in effect: the Sandbox has no readable "
            "memory limit, so the Memory Budget falls back to installed memory",
            _MEMORY_DRIFT_FIX,
        )
    else:
        _warn(
            f"[sandbox] memory = {mem_str!r} is not in effect: the Sandbox's memory limit is "
            f"still {resource_policy.format_memory(live)}, and the Memory Budget comes from it",
            _MEMORY_DRIFT_FIX,
        )


_PROC_MEMINFO = Path("/proc/meminfo")


def _read_host_memory(
    docker_exe: str | None, sandbox_image: str
) -> tuple[resource_policy.HostMemory | None, str]:
    """The Docker host's memory and swap, or ``None`` and why it cannot be read.

    Inside the Sandbox ``/proc/meminfo`` is the Docker host's already; outside, a
    short probe container of the Sandbox Image reads it.
    """
    if runtime_context.inside_session_runtime():
        try:
            text = _PROC_MEMINFO.read_text(encoding="utf-8")
            return resource_policy.parse_meminfo(text), ""
        except (OSError, ValueError) as exc:
            return None, f"cannot read /proc/meminfo: {exc}"
    if docker_exe is None:
        return None, "Docker is not available"
    try:
        return pi.probe_docker_host_memory(sandbox_image), ""
    except pi.DockerImageError as exc:
        return None, str(exc)


def _swap_setting_problem(booley_toml: Mapping[str, object]) -> tuple[str, str] | None:
    """The warning and fix for a ``[sandbox].swap`` that is not a parseable size string."""
    raw = (as_dict(booley_toml.get("sandbox"), default={}) or {}).get("swap")
    if raw is None:
        return None
    if not isinstance(raw, str):
        return (
            f"[sandbox] swap = {raw!r} is not a string: the default swap limit applies",
            'set [sandbox] swap to a quoted size such as "4g", or "0" for no swap',
        )
    if raw.strip() and resource_policy.parse_memory_limit(raw.strip()) is None:
        return (
            f"[sandbox] swap = {raw.strip()!r} is unparseable: the default swap limit applies",
            'set [sandbox] swap to a size such as "4g", or "0" for no swap',
        )
    return None


def _check_sandbox_swap(
    project: ProjectAudit | None,
    docker_exe: str | None,
    sandbox_image: str,
    _pass: Check,
    _warn: Warn,
    _skip: Check,
) -> None:
    """ADR 0087: warn when ``[sandbox].swap`` asks for swap the Docker host cannot back.

    Checks the allowance issuance writes (``memory_swap_limit``), so a current
    Sandbox specification and this check agree; a stale one is the drift WARN.
    """
    _warn = _warning_sink(_warn, "sandbox.swap-unbacked")
    if project is None:
        _skip("sandbox swap skipped - no valid project config")
        return
    mem_str = resource_policy.configured_sandbox_memory(project.booley_toml)
    memory = resource_policy.parse_memory_limit(mem_str)
    if memory is None:
        _skip("sandbox swap skipped - no swap limit without a parseable [sandbox].memory")
        return
    problem = _swap_setting_problem(project.booley_toml)
    if problem is not None:
        _warn(*problem)
        return
    if runtime_context.in_hand_written_sandbox():
        _skip(
            "sandbox swap skipped - Booley did not create this Sandbox, so [sandbox].swap is not applied here"
        )
        return
    swap_str = resource_policy.configured_sandbox_swap(project.booley_toml)
    host, why = _read_host_memory(docker_exe, sandbox_image)
    if host is None:
        _skip(f"sandbox swap skipped - the Docker host's swap is unknown: {why}")
        return
    swap = resource_policy.sandbox_swap_bytes(mem_str, swap_str, host.swap_bytes) or 0
    fmt = resource_policy.format_memory
    if swap > host.swap_bytes:
        _warn(
            f"[sandbox].swap = {fmt(swap)} is more than the {fmt(host.swap_bytes)} of swap "
            "the Docker host has",
            'lower [sandbox].swap ("0" disables swap) or add host swap, '
            "then run `booley session refresh`",
        )
    elif memory + swap > host.memory_bytes + host.swap_bytes:
        _warn(
            f"[sandbox].memory + swap = {fmt(memory + swap)} is more than the "
            f"{fmt(host.memory_bytes + host.swap_bytes)} of memory plus swap the Docker host has",
            "lower [sandbox].memory or [sandbox].swap, then run `booley session refresh`",
        )
    else:
        _pass(f"[sandbox].swap: the Sandbox may swap up to {fmt(swap)} beyond its memory")


def _check_runtime_location(
    docker_exe: str | None,
    sandbox_image: str,
    _pass: Check,
    _warn: Check,
    _skip: Check,
    _fail: Fail,
    *,
    checkout: Path | None,
) -> None:
    """ADR 0028: runtime detection must be authoritative on both sides.

    In-container, ``BOOLEY_CONTAINER=1`` (baked by the sandbox image) is the
    contract — detection through the ``/.dockerenv`` fallback still works but
    means a stale pre-ADR-0028 image; and the shared slot store every process
    arbitrates admission through must be writable. Host-side, verify the
    sandbox image bakes the marker so the container sessions it spawns detect
    correctly. ``BOOLEY_CONTAINER=0`` in a container declares it a Booley host.
    """
    _warn = _warning_sink(_warn, "sandbox.runtime-marker")

    from booley.core import sandbox_detection
    from booley.runtime import runtime_context

    if not runtime_context.inside_session_runtime():
        if os.environ.get("BOOLEY_CONTAINER") == "0" and sandbox_detection.container_marker_file():
            _pass(
                warning(
                    "sandbox.runtime-marker",
                    "BOOLEY_CONTAINER=0 set: this container counts as a Booley host "
                    "(explicit override)",
                )
            )
        _check_host_agent_session(_pass)
        _check_image_bakes_runtime_marker(
            docker_exe, sandbox_image, _pass, _warn, _skip, checkout=checkout
        )
        return

    if os.environ.get("BOOLEY_CONTAINER") == "1":
        _pass("BOOLEY_CONTAINER=1 set (authoritative runtime detection)")
    else:
        _warn(
            "container detected only via the /.dockerenv fallback — "
            f"BOOLEY_CONTAINER=1 is missing; "
            f"{_HAND_WRITTEN_MARKER_FIX if runtime_context.in_hand_written_sandbox() else _runtime_marker_fix(None)}"
        )
    _check_slot_store_writable(_pass, _fail)


def _check_host_agent_session(_pass: Check) -> None:
    """Host agents are expected for Project Setup; explain the Sandbox boundary."""
    from booley.runtime import runtime_context

    app = runtime_context.agent_session_app()
    if app is None:
        message = "host shell — Booley Flows live in the Sandbox"
    else:
        message = (
            f"{app} is running on the HOST, as expected for host-side Project Setup. "
            "The Booley MCP server, booley_status, and Booley Flows (sim, lint, synth) "
            "exist only inside the Sandbox. For Interactive work, run `booley session up`, "
            "open the pairing link it prints and work in a T3 Code thread"
        )
    _pass(warning("session.agent-on-host", message))


def _check_slot_store_writable(_pass: Check, _fail: Fail) -> None:
    """The shared admission store (ADR 0028 Decision 4) must accept claims."""
    from booley.runtime import job_slots

    root = job_slots.slots_dir()
    if root is None:
        _fail(
            "Memory Reservation store root unresolvable (no Booley Directory) — Job admission cannot arbitrate",
            "run doctor from the project workspace or set BOOLEY_DIR",
        )
        return
    probe = root / f".doctor-write-probe-{os.getpid()}"
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        _fail(
            f"Memory Reservation store root not writable: {root} ({exc})",
            f"fix ownership/permissions on {root}",
        )
        return
    _pass(f"Memory Reservation store root writable: {root}")


def _check_image_bakes_runtime_marker(
    docker_exe: str | None,
    sandbox_image: str,
    _pass: Check,
    _warn: Check,
    _skip: Check,
    *,
    checkout: Path | None,
) -> None:
    """Host-side runtime check: the image must bake the marker."""
    _warn = _warning_sink(_warn, "sandbox.runtime-marker", subject=sandbox_image)
    if not docker_exe:
        _skip("sandbox image runtime marker check skipped - container runtime unavailable")
        return
    try:
        env_list = _image_env(docker_exe, sandbox_image)
    except (subprocess.SubprocessError, FileNotFoundError):
        _skip("sandbox image runtime marker check skipped - image inspect failed")
        return
    except docker_cli.InspectError as exc:
        if exc.result is not None:
            _skip(
                f"sandbox image runtime marker check skipped - image {sandbox_image} not present"
            )
            return
        env_list = []  # an unreadable environment bakes no marker
    if "BOOLEY_CONTAINER=1" in env_list:
        _pass(f"{sandbox_image} bakes BOOLEY_CONTAINER=1 (runtime marker)")
    else:
        _warn(
            f"{sandbox_image} does not bake BOOLEY_CONTAINER=1 — {_runtime_marker_fix(checkout)}"
        )


# Shown wherever a Claude session cannot grade the gateway it was deliberately kept from.
_HIDDEN_GATEWAY_NOTE = (
    "Codex gateway settings are hidden from Claude sessions; "
    "run `booley doctor` in a T3 Code thread's terminal to check them "
    "(from a host shell: `booley session enter -- booley doctor`)"
)


def _gateway_hidden_here() -> bool:
    """Whether this process is a Claude session with the gateway settings scrubbed."""
    return os.environ.get(HIDDEN_GATEWAY_ENV) == "1"


def _probe_runs_on_hidden_gateway(project: ProjectAudit) -> bool:
    """Whether the internal model's Agent CLI is Codex on the gateway, hidden from this session."""
    from booley.config.agent import BackendConfigError, load_agent_settings

    if not _gateway_hidden_here():
        return False
    try:
        settings = load_agent_settings(project.project_root, booley_dir=project.booley_dir)
        cli = settings.cli_for_model_id(settings.internal_model())
    except (
        ValueError,
        OSError,
        BackendConfigError,
    ):  # an unreadable config is graded by its own check
        return False
    return cli == auth_token.APP_CODEX and settings.auth_for(cli) == GATEWAY_AUTH


def _run_developer_probe(
    project: ProjectAudit,
    _pass: Check,
    _skip: Check,
    _fail: Fail,
    *,
    completeness: doctor_deep.DeepCheckTracker | None = None,
) -> _AgentCallRecord | None:
    """ADR 0028 Decision 12: measure the provider CLI's peak RSS.

    ``--deep``-only and in-container-only: the number that matters is the
    agent CLI's footprint *inside* the Sandbox. Fail-soft for probe LIMITATIONS (no process accounting, no RSS
    reading, hit usage cap) — those degrade to a SKIP. But a failure of the agent CALL itself (auth, dead
    backend) is a real project defect — other agent calls would fail
    for the same reason — and is reported as a FAIL, not hidden in a SKIP
    (the 2026-07-23 expired-creds incident sailed through a green doctor
    exactly this way). Doctor must never crash on the probe.

    Returns a record of the agent call (with its spend, or None usage when
    unknown) or None when no agent call was attempted.
    """
    from booley.harness import developer_probe
    from booley.runtime import runtime_context

    if not runtime_context.inside_session_runtime():
        _skip(
            "Specialist provider memory probe: runs in-container (it measures the provider CLI footprint)"
        )
        return None
    _announce_long_check(
        "provider-backed check: Specialist provider memory and authorization probe",
        "one internal-model provider turn; usually seconds, times out after "
        f"{format_duration(developer_probe.PROBE_TIMEOUT_S)}",
    )
    try:
        measurement = developer_probe.measure_developer_rss(project.project_root)
    except Exception as exc:  # noqa: BLE001 — fail-soft by contract (Decision 12); SKIP, never crash
        record = (
            _AgentCallRecord("agent probe", getattr(exc, "usage", None), exc.__cause__ or exc)
            if getattr(exc, "agent_called", False)
            else None
        )
        if record is not None and isinstance(record.error, ModelUnavailableError):
            _fail(str(record.error), _MODEL_REFUSAL_FIX)
            return record
        if getattr(exc, "agent_failure", False):
            if _probe_runs_on_hidden_gateway(project):
                _skip(_HIDDEN_GATEWAY_NOTE)  # this session cannot reach the gateway by design
            else:
                _fail(
                    f"Specialist provider probe could not complete a trivial call — every "
                    f"Specialist using this provider will fail the same way at launch: {exc}",
                    "check agent auth at THIS Sandbox location (booley auth, or claude login + "
                    "container recreate); see the harness log for the provider's error",
                )
            return record
        _skip(f"Specialist provider memory probe skipped - {exc}")
        return record
    record = _AgentCallRecord("agent probe", measurement.usage)
    bound = "" if measurement.exact else " (upper bound)"
    _pass(
        "provider CLI peak RSS measured: "
        f"{resource_policy.format_memory(measurement.peak_rss_bytes)}{bound}"
    )
    _pass("Specialist provider live authorization check completed successfully")
    if completeness is not None:
        completeness.completed("developer-probe", measurement.peak_rss_bytes > 0)
    return record


_MODEL_REFUSAL_FIX = "re-run `booley doctor --deep` after changing the setting named above"


def _run_model_access_probes(
    project: ProjectAudit,
    reporter: _Reporter,
    tracker: doctor_deep.DeepCheckTracker,
    internal_record: _AgentCallRecord | None,
) -> None:
    """Probe every model the ``[models]`` table resolves, so a refusal fails Doctor, not a later Specialist run.

    The memory probe already exercised the internal model. Each distinct Specialist model
    gets one trivial provider turn on the Agent CLI it implies. A gateway fixes the model
    server-side, so gateway-routed Codex models add no probe. Without a working internal
    call (host run, auth failure, usage cap) the extra spend is pointless and the check
    stays incomplete.
    """
    from booley.config.agent import SPECIALISTS, load_agent_settings
    from booley.harness import developer_probe

    if internal_record is None:
        return
    if internal_record.error is not None and not isinstance(
        internal_record.error, ModelUnavailableError
    ):
        reporter.skip_("Specialist model access probes skipped - the provider probe failed")
        return
    settings = load_agent_settings(project.project_root, booley_dir=project.booley_dir)
    probed_all = True
    # model -> verdict; one probe per model even when several [models] lists share it.
    verdicts: dict[str, _ModelProbe] = {}
    for model, keys in settings.model_settings(include_lists=False).items():
        cli = settings.cli_for_model_id(model)
        if model == settings.internal_model() or settings.auth_for(cli) == GATEWAY_AUTH:
            continue
        _announce_long_check(
            f"provider-backed check: Specialist model access probe for {model}",
            "one provider turn; usually seconds, times out after "
            f"{format_duration(developer_probe.PROBE_TIMEOUT_S)}",
        )
        if not _probe_one_model(project, reporter, model, keys, verdicts):
            probed_all = False
            break
    if probed_all:
        for name in sorted(SPECIALISTS):
            entries = settings.model_candidates(name)
            if entries is not None and not _probe_model_list(
                project, reporter, settings, name, entries, internal_record, verdicts
            ):
                probed_all = False
                break
    tracker.completed("model-access", probed_all)


@dataclass(frozen=True)
class _ModelProbe:
    """The graded result of one trivial provider turn on a Specialist model."""

    outcome: str  # "accepted", "refused", "failed" (FAIL), or "skipped" (inconclusive)
    message: str = ""
    fix: str = ""


def _run_model_probe(project: ProjectAudit, reporter: _Reporter, model: str) -> _ModelProbe:
    """Probe *model* once and grade the verdict; spend is recorded on *reporter*."""
    from booley.harness import developer_probe

    try:
        usage = developer_probe.probe_model_access(
            project.project_root, model, booley_dir=project.booley_dir
        )
    except Exception as exc:  # noqa: BLE001 — fail-soft by contract; grade it, never crash
        cause = exc.__cause__ or exc
        if getattr(exc, "agent_called", False):
            reporter.record_agent_call(
                _AgentCallRecord("model probe", getattr(exc, "usage", None), cause)
            )
        if isinstance(cause, ModelUnavailableError):
            return _ModelProbe("refused", str(cause), _MODEL_REFUSAL_FIX)
        if getattr(exc, "agent_failure", False):
            return _ModelProbe(
                "failed",
                f"Specialist model {model} probe could not complete a trivial call: {exc}",
                "check the provider's error in the harness log",
            )
        return _ModelProbe("skipped", f"Specialist model {model} probe skipped - {exc}")
    reporter.record_agent_call(_AgentCallRecord("model probe", usage))
    return _ModelProbe("accepted")


def _probe_one_model(
    project: ProjectAudit,
    reporter: _Reporter,
    model: str,
    keys: tuple[str, ...],
    verdicts: dict[str, _ModelProbe],
) -> bool:
    """Probe *model*, grade the verdict, and return whether the next model may be probed."""
    probe = verdicts[model] = _run_model_probe(project, reporter, model)
    if probe.outcome == "accepted":
        reporter.pass_(f"Specialist model {model} accepted by the provider ({', '.join(keys)})")
        return True
    if probe.outcome == "refused":
        reporter.fail_(probe.message, probe.fix)
        return True
    if probe.outcome == "failed":
        reporter.fail_(probe.message, probe.fix)
    else:
        reporter.skip_(probe.message)
    return False


def _probe_model_list(
    project: ProjectAudit,
    reporter: _Reporter,
    settings: AgentSettings,
    name: str,
    entries: tuple[str, ...],
    internal_record: _AgentCallRecord | None,
    verdicts: dict[str, _ModelProbe],
) -> bool:
    """Walk the hidden ``[models] <name>`` fallback list as a launch would (#2836).

    PASS when the first entry works, WARN naming the skipped or refused entries and the
    model chosen, FAIL when no entry works. Entries a launch skips make no probe. Returns
    whether the next list may be probed (``False`` after an inconclusive probe).
    """
    from booley.harness import developer_probe
    from booley.runtime.model_fallback import REASON_REFUSED, entry_skip_reason

    key = f"[models] {name}"
    passed_over: list[tuple[str, str]] = []
    for model in entries:
        reason = entry_skip_reason(settings, model, remembered=False)
        if reason is not None:
            passed_over.append((model, reason))
            continue
        cli = settings.cli_for_model_id(model)
        if model == settings.internal_model() and internal_record is not None:
            # The memory probe already called it: reuse its verdict.
            refused = isinstance(internal_record.error, ModelUnavailableError)
            probe = _ModelProbe("refused" if refused else "accepted")
        elif settings.auth_for(cli) == GATEWAY_AUTH:
            probe = _ModelProbe("accepted")  # the gateway fixes the model server-side
        elif model in verdicts:
            probe = verdicts[model]
        else:
            _announce_long_check(
                f"provider-backed check: Specialist model access probe for {model}",
                "one provider turn; usually seconds, times out after "
                f"{format_duration(developer_probe.PROBE_TIMEOUT_S)}",
            )
            probe = verdicts[model] = _run_model_probe(project, reporter, model)
        if probe.outcome == "refused":
            passed_over.append((model, REASON_REFUSED))
            continue
        if probe.outcome != "accepted":
            if probe.outcome == "failed":
                reporter.fail_(probe.message, probe.fix)
            else:
                reporter.skip_(probe.message)
            return False
        if not passed_over:
            reporter.pass_(f"Specialist model list for {key}: {model} accepted by the provider")
            return True
        skipped = "; ".join(f"{item} ({why})" for item, why in passed_over)
        reporter.warn_(
            warning(
                "agent.model-fallback",
                f"Specialist model list for {key} falls back to {model}: {skipped}.",
                subject=key,
            ),
            "log in to the Agent CLI of the first entry or choose a model the account can use",
        )
        return True
    tried = ", ".join(f"'{item}' ({why})" for item, why in passed_over)
    reporter.fail_(
        f"No model in `{key}` could run: {tried}. Set `{key}` to a model the account can use.",
        _MODEL_REFUSAL_FIX,
        check_id="agent.model-fallback",
        subject=key,
    )
    return True


def _parse_docker_created(value: str) -> float | None:
    """Parse a docker ``.Created`` RFC3339 timestamp into a UTC epoch."""
    match = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?", value.strip())
    if not match:
        return None
    base = match.group(1)
    frac = (match.group(2) or "")[:7]
    fmt = "%Y-%m-%dT%H:%M:%S.%f" if frac else "%Y-%m-%dT%H:%M:%S"
    try:
        dt = datetime.strptime(base + frac, fmt)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC).timestamp()


def _image_created_epoch(docker_exe: str, image: str) -> float | None:
    """Return an image's build time as a UTC epoch, or None if unavailable.

    ``None`` covers every "can't tell" case (missing image, docker error,
    unparseable timestamp) so callers degrade to silence instead of a false
    staleness verdict.
    """
    try:
        created = docker_cli.inspect_value(
            idk.runner(docker_exe),
            "image",
            image,
            timeout=10,
            template="{{json .Created}}",
            require=require_str_value,
        )
    except (docker_cli.InspectError, subprocess.SubprocessError, FileNotFoundError):
        return None
    return _parse_docker_created(created)


def _image_stale_remedy(project: ProjectAudit | None, checkout: Path | None) -> str:
    """Name the documented steps that recreate the Sandbox on a fresh image."""
    from booley.runtime import session_runtime

    if project is None:
        return UNKNOWN_SANDBOX_STEPS
    return session_runtime.sandbox_remedy(project.project_root, checkout=checkout)


def _check_sandbox_image_provenance(
    project: ProjectAudit | None,
    image: str,
    _pass: Check,
    _warn: Check,
    _skip: Check,
    *,
    checkout: Path | None,
) -> None:
    """Judge the Sandbox Image with the lifecycle CHECK that `booley init --check-only` runs."""
    if project is None:
        return
    _warn = _warning_sink(_warn, "sandbox.image-stale", subject=image, dedupe=image)
    try:
        result = image_lifecycle.reconcile_planned(
            ProjectImageScope(project.project_root), ImageLifecycleIntent.CHECK
        )
        # CHECK reuses a compatible image under another tag; `booley init` would retag.
        unadopted = result.status is ImageLifecycleStatus.CURRENT and (
            idk.image_id(result.selected_reference) != result.selected_id
        )
    except (
        ImageLifecycleError,
        ImageProvenanceError,
        idk.ImageInspectError,
        OSError,
        ValueError,
    ) as exc:
        _skip(f"Sandbox Image provenance check could not run: {exc}")
        return
    if result.status is ImageLifecycleStatus.STALE or unadopted:
        reasons = ", ".join(dict.fromkeys(item.message for item in result.diagnostics))
        _warn(
            f"Sandbox Image '{image}' provenance is stale: "
            f"{reasons or 'the selected image is built but this Project has not adopted it'}. "
            f"Recreate the Sandbox: {_image_stale_remedy(project, checkout)}."
        )
    elif result.status is ImageLifecycleStatus.CURRENT:
        _pass(f"Sandbox Image '{image}' provenance matches the current settings")


def _check_custom_image_freshness(
    project: ProjectAudit | None,
    docker_exe: str | None,
    image: str,
    _pass: Check,
    _warn: Check,
    *,
    checkout: Path | None,
) -> None:
    """Warn when a hand-named ``[sandbox].image`` predates its project Dockerfile.

    The provenance check judges the base and the auto-generated ``<slug>-booley-sandbox``.
    A *custom* ``[sandbox].image`` (e.g. ``openc910-booley-sandbox``, built from a
    hand-maintained ``.booley/docker/Dockerfile``) falls through both — so
    the classic "edited the Dockerfile, forgot to rebuild, container runs the old
    toolchain" drift goes unflagged. Compare the image build time against that
    Dockerfile's mtime; degrade to silence when there is nothing to compare.
    """
    _warn = _warning_sink(_warn, "sandbox.image-stale", subject=image, dedupe=image)
    if not docker_exe or project is None:
        return
    if image == DOCKER_IMAGE or image == pi.project_image_name(project.project_root):
        return  # base / auto-generated derived — judged by provenance
    dockerfile = project.common_booley_dir / "docker" / "Dockerfile"
    if not dockerfile.is_file():
        return  # no project Dockerfile to compare against (e.g. externally built)
    created = _image_created_epoch(docker_exe, image)
    if created is None:
        return
    try:
        dockerfile_mtime = dockerfile.stat().st_mtime
    except OSError:
        return
    if dockerfile_mtime > created:
        _warn(
            f"custom sandbox image '{image}' predates {dockerfile}; the container "
            "runs the old toolchain (edited Dockerfile, no rebuild); "
            f"{_image_stale_remedy(project, checkout)}"
        )
    else:
        _pass(f"custom sandbox image '{image}' is newer than its Dockerfile")


def _check_image_bakes_current_booley(
    project: ProjectAudit | None,
    docker_exe: str | None,
    image: str,
    _pass: Check,
    _warn: Check,
    *,
    checkout: Path | None,
) -> None:
    """Report managed Sandbox Image freshness from authoritative provenance."""
    _warn = _warning_sink(_warn, "sandbox.image-stale", subject=image, dedupe=image)
    if not docker_exe:
        return
    generated = pi.project_image_name(project.project_root) if project else None
    if image not in (DOCKER_IMAGE, generated, *FLAVOR_IMAGES):
        return
    if project is not None:
        try:
            spec = json.loads(
                dc.devcontainer_path(project.project_root).read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            return
        issued_image = spec.get("image") if isinstance(spec, dict) else None
        if not isinstance(issued_image, str) or not issued_image:
            return
        result = idk.compare_issued_build(issued_image, executable=docker_exe)
        if result.status is image_identity.Status.MISMATCH:
            _warn(
                f"issued Sandbox Image '{issued_image}' bakes Booley sources that no longer "
                f"match the canonical host installation ({result.detail}); the sandbox runs "
                "stale code (egress is locked, so it can't pip-install the "
                f"fix). Recreate the Sandbox: {_image_stale_remedy(project, checkout)}."
            )
            return
        if result.status is image_identity.Status.MATCH:
            _pass(f"issued Sandbox Image '{issued_image}' bakes current Booley sources")
            return


def _check_container_uid(  # noqa: PLR0911 — ordered precondition ladder; each early return is a distinct skip/failure case
    project: ProjectAudit | None,
    docker_exe: str | None,
    image: str,
    _pass: Check,
    _warn: Check,
    _fail: Fail,
) -> None:
    """Compare the in-container agent uid against the .booley owner.

    On native Linux, bind-mounted project files keep their host uid; if the
    container user has a different uid it cannot write into .booley and
    the MCP server fails opaquely. Docker Desktop (macOS/Windows) remaps mount
    ownership, so this check only applies on Linux hosts.
    """
    _warn = _warning_sink(_warn, "sandbox.uid-probe", subject=image)
    if project is None or not docker_exe:
        return
    if not sys.platform.startswith("linux") or not hasattr(os, "getuid"):
        return
    try:
        result = run_captured_bounded([docker_exe, "run", "--rm", image, "id", "-u"], timeout=30)
    except (subprocess.SubprocessError, FileNotFoundError) as exc:
        _warn(f"could not probe container uid: {exc}")
        return
    if result.returncode != 0:
        _warn("could not probe container uid")
        return
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    try:
        container_uid = int(lines[-1])
    except (IndexError, ValueError):
        _warn(f"unexpected container uid output: {result.stdout.strip()!r}")
        return
    try:
        owner_uid = project.booley_dir.stat().st_uid
    except OSError as exc:
        _warn(f"could not stat {project.booley_dir}: {exc}")
        return
    if container_uid == owner_uid:
        _pass(f"container agent uid {container_uid} matches .booley owner")
        return
    _fail(
        f"container agent uid {container_uid} != .booley owner uid "
        f"{owner_uid}; bind-mounted files are unwritable in the sandbox",
        f"rebuild the sandbox image with the agent user pinned to host uid {os.getuid()}",
    )


def _project_declares_verible_lint(project: ProjectAudit | None) -> bool:
    """True when some ``.core`` lint Target selects the Verible EDA tool (ADR 0033).

    A cheap ``.core`` YAML read (no subprocess) — the same enumeration the
    Booley Flows' ``--target`` validation drives off. Gates the container check for
    ``verible-verilog-lint`` so projects without a Verible Target are never
    nagged about a binary they don't use.
    """
    if project is None:
        return False
    try:
        handles = TargetCatalog.build(project.project_root).list()
    except Exception:  # noqa: BLE001 — unreadable .core files are their own doctor findings
        return False
    return any(
        "lint" in handle.drivable_by
        and LINT_EDA_TOOL_FAMILIES.get(handle.eda_tool or "") == "verible"
        for handle in handles
    )


def _no_docker_skip_reason() -> str:
    """Why the container checks are being skipped, in the reader's own terms.

    Reading "runtime or sandbox image not available" from *inside* the Session
    Runtime sounds like a fault (fpu F-19). It isn't: the sandbox deliberately
    has no nested Docker, and these checks probe the *host's* images — so say
    that, instead of a message written for the host case.
    """
    from booley.runtime import runtime_context

    if runtime_context.inside_session_runtime():
        inside = (
            "container checks not applicable in here - you are already inside the "
            "Sandbox, which has no nested Docker"
        )
        if runtime_context.in_hand_written_sandbox():
            return inside
        return f"{inside}. Run `booley doctor` on the host to audit the sandbox images"
    return "container checks skipped - no Docker/Podman runtime found on this host"


def _check_current_runtime_web_isolation(_pass: Check, _fail: Fail) -> None:
    """Validate provider-side web policy from inside the Sandbox."""
    from booley.harness.web_isolation import policy_error

    error = policy_error()
    if error:
        _fail(
            f"agent provider-side web access is not disabled: {error}",
            "rebuild the sandbox image, then rebuild/reopen the Sandbox",
        )
        return
    _pass("agent provider-side web access disabled")


def _check_current_runtime_git_identity(
    project: ProjectAudit | None,
    checkout: ProjectAudit | None,
    _pass: Check,
    _warn: Warn,
    _skip: Check,
) -> None:
    """Check Git would commit as ``[agent.git]`` and no gitconfig competes with it
    or installs a credential helper.

    ``[agent.git]`` is the Sandbox *project*'s; Git is asked in *checkout*, whose
    branch can select conditional configuration."""
    if project is None or checkout is None:
        _skip("Sandbox Git identity checks skipped - project config invalid")
        return
    for result in (
        sandbox_git_identity.inspect_override(checkout.project_root, project.booley_dir),
        sandbox_git_identity.inspect_gitconfig_identity(checkout.project_root),
        *sandbox_git_identity.inspect_credential_helpers(checkout.project_root),
    ):
        if result.warning is not None:
            _warn(result.warning, result.fix)
        else:
            _pass(result.passed)


def _effective_proxy_url() -> str:
    """The first proxy variable set, else Booley's own.

    Doctor runs after the entry point forced the proxy variables, so the first
    one set is Booley's unless one was delivered."""
    proxy_urls = (
        os.environ.get(var) for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    )
    return next((url for url in proxy_urls if url), dc.PROXY_URL)


def _check_current_runtime_egress(
    _pass: Check, _warn: Check, _fail: FailWithId, *, probes: bool = False
) -> None:
    """Report the declared Sandbox egress mode and whether the proxy answers.

    Without *probes* only the proxy host's resolution is checked."""
    from booley.runtime import runtime_context

    if os.environ.get("BOOLEY_CONTAINER") != "1":
        return  # Booley forces no egress setting outside a Booley-marked Sandbox.
    try:
        mode = runtime_context.egress_mode()
    except runtime_context.EgressModeError as exc:
        _fail(
            str(exc),
            "set BOOLEY_EGRESS to `proxy` or `unproxied` in the Sandbox spec's containerEnv, then rebuild the Sandbox",
        )
        return
    if mode == "unproxied":
        _warning_sink(_warn, "sandbox.unproxied")(
            "Unproxied Sandbox (BOOLEY_EGRESS=unproxied): Booley does not force its "
            "egress proxy, so egress is not mediated by Booley"
        )
        return
    proxy_url = _effective_proxy_url()
    if probes:
        _check_egress_probes(proxy_url, _pass, _fail)
        return
    # A scheme-less value such as `corp:3128` parses with no hostname unless
    # given the netloc marker.
    host = urlsplit(proxy_url if "//" in proxy_url else f"//{proxy_url}").hostname or dc.PROXY_HOST
    try:
        socket.getaddrinfo(host, None)
    except OSError:
        _fail(
            f"egress proxy {host} does not resolve; agent and model-service calls cannot leave this Sandbox",
            "start the Sandbox from a Booley-issued devcontainer spec, or declare an Unproxied Sandbox with BOOLEY_EGRESS=unproxied in the spec's containerEnv",
        )
        return
    _pass(f"egress proxy {host} resolves")


_DEFAULT_PROXY_PORTS = {"": 80, "http": 80, "https": 443}


def _proxy_port(parts: SplitResult) -> int | None:
    """The port the proxy URL names, else its scheme's default; None when neither is valid."""
    try:
        port = parts.port
    except ValueError:
        return None
    return port if port is not None else _DEFAULT_PROXY_PORTS.get(parts.scheme)


def _check_egress_probes(proxy_url: str, _pass: Check, _fail: FailWithId) -> None:
    """FAIL a `proxy` Sandbox whose proxy does not answer or whose direct egress is open.

    Neither FAIL is waivable: `_fail` never consults the Project's waivers."""
    parts = urlsplit(proxy_url if "//" in proxy_url else f"//{proxy_url}")
    host = parts.hostname or dc.PROXY_HOST
    port = _proxy_port(parts)
    failed = port is None
    if port is None:
        _fail(
            f"proxy URL for host {host} names no valid port; agent and model-service calls cannot leave this Sandbox",
            "set a port in the proxy URL that HTTPS_PROXY or HTTP_PROXY names in the Sandbox spec's containerEnv",
            check_id="sandbox.egress-proxy",
        )
    result = egress_probes.probe_egress(None if port is None else (host, port))
    target = egress_probes.label(host, port or 0)
    if result.proxy_error is not None:
        failed = True
        _fail(
            f"egress proxy {target} {result.proxy_error}; agent and model-service calls cannot leave this Sandbox",
            "start the proxy that HTTPS_PROXY or HTTP_PROXY names in the Sandbox spec's containerEnv (or start the Sandbox from a Booley-issued devcontainer spec), or declare an Unproxied Sandbox with BOOLEY_EGRESS=unproxied",
            check_id="sandbox.egress-proxy",
        )
    seen = ", ".join(f"{probe.label}: {probe.observed}" for probe in result.direct if probe.open)
    if seen:
        failed = True
        _fail(
            f"direct egress is open, bypassing the egress proxy ({seen})",
            "restore the Sandbox's block on direct egress (Booley's internal network, or the spec's own rules), or declare an Unproxied Sandbox with BOOLEY_EGRESS=unproxied, which Doctor reports as the waivable WARN `sandbox.unproxied`",
            check_id="sandbox.direct-egress",
        )
    if not failed:
        tried = ", ".join(f"{probe.label}: {probe.observed}" for probe in result.direct)
        _pass(f"egress proxy {target} accepts connections; direct connects blocked ({tried})")


def _check_container_runtime_payload(check: Callable[[str, list[str], str], None]) -> None:
    """Check Booley, bwave, and provider-web policy baked into the image."""
    check(
        "bwave binary (native)",
        [
            "python3",
            "-c",
            "from booley.runtime.paths import native_bwave_binary as n; raise SystemExit(0 if n() else 1)",
        ],
        "rebuild sandbox image",
    )
    check(
        "bwave CLI on PATH is the wrapper (`bwave gui`)",
        ["bwave", "gui", "--help"],
        "rebuild the sandbox image — its ~/.cargo/bin/bwave shadows the wrapper on PATH",
    )
    check(
        "booley package in container", ["python3", "-c", "import booley"], "rebuild sandbox image"
    )
    check(
        "agent provider-side web access disabled",
        ["python3", "-m", "booley.harness.web_isolation"],
        "rebuild the sandbox image, then rebuild/reopen the Sandbox",
    )


def _run_container_checks(
    project: ProjectAudit | None,
    docker_exe: str | None,
    image: str,
    verbose: bool,
    _pass: Check,
    _warn: Check,
    _skip: Check,
    _fail: Fail,
    *,
    checkout: ProjectAudit | None,
) -> None:
    """Run container EDA tool and runtime checks.

    *project* owns the Sandbox; *checkout*'s Git state and Targets are what runs in it.
    """
    from booley.runtime import runtime_context

    _section("Container checks")
    if runtime_context.inside_session_runtime():
        _check_current_runtime_web_isolation(_pass, _fail)
        _check_current_runtime_git_identity(project, checkout, _pass, _warn, _skip)
        flags = readable_features(None if checkout is None else checkout.project_root)
        probes = feature_enabled("egress-probes", flags)
        _check_current_runtime_egress(_pass, _warn, _fail, probes=probes)
        _skip(_no_docker_skip_reason())
        return
    if not docker_exe:
        _skip(_no_docker_skip_reason())
        return

    checkout_root = None if checkout is None else checkout.project_root
    if _docker_image_exists_by_name(image):
        _pass(f"{image} image present")
    else:
        init = runtime_context.booley_init_command(checkout_root)
        _fail(f"{image} image missing", f"{init} or build the configured sandbox image")
        return

    _check_sandbox_image_provenance(project, image, _pass, _warn, _skip, checkout=checkout_root)
    _check_custom_image_freshness(project, docker_exe, image, _pass, _warn, checkout=checkout_root)
    _check_image_bakes_current_booley(
        project, docker_exe, image, _pass, _warn, checkout=checkout_root
    )
    _check_container_uid(project, docker_exe, image, _pass, _warn, _fail)
    container_check = _container_command_check(docker_exe, image, verbose, _pass, _fail)
    _run_container_tool_checks(checkout, container_check)
    _check_riscv_toolchain(docker_exe, image, _pass, _skip, _fail)


ContainerCheck = Callable[..., None]


def _container_command_check(
    docker_exe: str, image: str, verbose: bool, _pass: Check, _fail: Fail
) -> ContainerCheck:
    """Return a check that passes when *cmd* exits zero in a fresh *image* container."""

    def _container_check(description: str, cmd: list[str], fix: str = "") -> None:
        try:
            result = run_captured_bounded([docker_exe, "run", "--rm", image, *cmd], timeout=30)
            if result.returncode == 0:
                _pass(description)
                if verbose and result.stdout.strip():
                    info(f"    {result.stdout.strip().splitlines()[0]}")
            else:
                _fail(description, fix)
        except (subprocess.SubprocessError, FileNotFoundError):
            _fail(f"{description} (timeout/error)", fix)

    return _container_check


def _run_container_tool_checks(
    project: ProjectAudit | None, _container_check: ContainerCheck
) -> None:
    """Check the EDA tools and Booley runtime payload baked into the sandbox image."""
    _container_check("verilator", ["verilator", "--version"], "rebuild sandbox image")
    _container_check("yosys", ["yosys", "-V"], "rebuild sandbox image")
    _container_check("iverilog", ["iverilog", "-V"], "rebuild sandbox image")
    _container_check("sv2v", ["sv2v", "--version"], "rebuild sandbox image")
    # Conditional (ADR 0033 decision 8): only a project whose .core declares a
    # Verible lint Target needs the binary — an unconditional check would nag
    # every project that doesn't use it, so absent that Target there is no
    # check and no output at all.
    if _project_declares_verible_lint(project):
        _container_check(
            "verible-verilog-lint (a .core lint Target selects verible)",
            ["verible-verilog-lint", "--version"],
            "rebuild the sandbox image — it predates Verible support",
        )
    _container_check("ripgrep", ["rg", "--version"], "rebuild sandbox image")
    # Two distinct things, and an image can have one without the other:
    #   - the native binary, off PATH, which every query/FIFO caller runs;
    #   - the Python wrapper, the only `bwave` on PATH, which owns the `gui`
    #     verb. Images built before the binary moved out of ~/.cargo/bin have
    #     it shadowing the wrapper on PATH, so `bwave gui` fails for a human
    #     at a shell while the MCP tool (which calls the wrapper directly)
    #     keeps working — exactly the asymmetry this check makes visible.
    _check_container_runtime_payload(_container_check)

    # Conditional (ADR 0034 / F1): only a project with a Cocotb Target needs
    # cocotb in the image — the vanilla SV project is never faulted for it.
    if project is not None and cocotb_target_checks.project_has_cocotb_target(
        project.project_root
    ):
        _container_check(
            "cocotb in container (a Cocotb Target exists)",
            ["cocotb-config", "--version"],
            "sandbox image predates cocotb support — rebuild the sandbox image",
        )


def _check_riscv_toolchain(
    docker_exe: str, image: str, _pass: Check, _skip: Check, _fail: Fail
) -> None:
    """Render the extracted RISC-V image toolchain audit."""
    flavor = _image_env_value(docker_exe, image, "BOOLEY_SANDBOX_FLAVOR")
    findings = eda_environment.audit_riscv_toolchain(
        docker_exe, image, flavor, run=run_captured_bounded
    )
    for finding in findings:
        if finding.severity is eda_environment.EdaFindingSeverity.PASS:
            _pass(finding.message)
        else:
            _fail(finding.message, finding.fix)


def _expected_sandbox_spec(project_root: Path) -> Callable[[str | None], dict] | None:
    """How inspection rebuilds the spec ``booley init`` would write; ``None`` in the Sandbox.

    Inside the Sandbox the host inputs init reads are invisible, so inspection
    compares only the host-independent parts of the spec instead.
    """
    if runtime_context.inside_session_runtime():
        return None
    from booley.harness import init_cmd

    return functools.partial(init_cmd.current_interactive_spec, project_root)


def _run_mcp_checks(
    project: ProjectAudit | None,
    sandbox: ProjectAudit | None,
    docker_exe: str | None,
    image: str,
    reporter: _Reporter,
) -> None:
    """Validate the Sandbox: devcontainer spec, excludes, Docker objects,
    auth token, and in-container MCP server discovery (ADR 0018)."""
    _section("Sandbox setup checks")
    if runtime_context.inside_session_runtime():
        _check_sandbox_mcp_server(reporter)
    if project is None or sandbox is None:
        reporter.skip_("Sandbox setup checks skipped - project config invalid")
        return

    request = inspection.RuntimeInspectionRequest(
        sandbox.project_root,
        image,
        docker_exe,
        declared_provider=_declared_provider(sandbox),
        declared_clis=_declared_clis(sandbox),
        eda=sandbox.eda,
        fpga_enabled=_flow_enabled(sandbox, "fpga"),
        booley_dir=sandbox.booley_dir,
        expected_spec=_expected_sandbox_spec(sandbox.project_root),
        checkout=project.project_root,
    )
    reporter.diagnostics(inspection.inspect_runtime(request).report)
    reporter.diagnostics(
        inspection.inspect_interactive_git(
            # The worktree's own index, not the main checkout's.
            inspection.InteractiveGitRequest(project.project_root, project.booley_dir)
        )
    )
    _run_agent_credential_checks(sandbox, reporter, checkout=project.project_root)
    reporter.diagnostics(
        bundled_extensions.inspect_bundled_extensions(
            bundled_extensions.BundledExtensionsRequest(sandbox.project_root, docker_exe)
        )
    )
    reporter.diagnostics(inspection.inspect_retained_resources(sandbox.project_root, docker_exe))

    if not docker_exe:
        reporter.skip_("MCP server probe skipped - container runtime unavailable")
        return
    if not _docker_image_exists_by_name(image):
        reporter.skip_("MCP server probe skipped - sandbox image unavailable")
        return
    reporter.diagnostics(
        server_inspection.inspect_mcp_server(
            _mcp_server_inspection_request(sandbox, docker_exe, image)
        )
    )


def _check_sandbox_mcp_server(reporter: _Reporter) -> None:
    """Check the running HTTP MCP server from inside the Sandbox, where Docker is absent."""
    from booley.config import agent, agent_app

    try:
        clis = agent.sandbox_agent_clis()
    except agent_app.AgentAppError as exc:
        # The start hook exits before starting the server; the agent checks FAIL this choice.
        reporter.skip_(f"Sandbox MCP server check skipped - {exc}")
        return
    reporter.diagnostics(
        incontainer_setup.inspect_http_server(
            incontainer_setup.HttpServerInspectionRequest(agent_clis=clis)
        )
    )


def _mcp_server_inspection_request(
    project: ProjectAudit, docker_exe: str, image: str
) -> server_inspection.McpServerInspectionRequest:
    """Describe the MCP probe; Doctor alone knows whether it covers the FPGA axis."""
    return server_inspection.McpServerInspectionRequest(
        project_root=project.project_root,
        booley_dir=project.booley_dir,
        docker_exe=docker_exe,
        image=image,
        booley_toml=project.booley_toml,
        fpga_covered=_fpga_doctor_applicable(project),
    )


def _sandbox_login_enabled(project: ProjectAudit) -> bool:
    """Whether ``[features]`` enables ``sandbox-login`` in *project*'s authoritative Booley Directory."""
    source: Path | None = None
    env = os.environ.get("BOOLEY_DIR")
    if env:
        if runtime_context.inside_session_runtime():
            candidate = Path(env)
            if candidate.is_dir():
                source = candidate
        else:
            from booley.runtime import session_issuance

            try:
                source = session_issuance.authorized_project_data_source(project.project_root)
            except (OSError, session_issuance.RuntimeSpecError):
                source = None
    if source is not None and source != project.booley_dir:
        try:
            return feature_enabled(SANDBOX_LOGIN_FLAG, directory_features(source))
        except (OSError, FeatureConfigError, tomllib.TOMLDecodeError):
            return False
    try:
        enabled = parse_enabled_features(project.booley_toml)
    except FeatureConfigError:
        return False
    return feature_enabled(SANDBOX_LOGIN_FLAG, enabled)


def _is_sandbox_subscription(
    project: ProjectAudit | None, cli: str, auth_policy: str, *, sandbox_login: bool
) -> bool:
    """Whether *cli* runs under ``sandbox-login`` subscription policy rather than host/gateway."""
    return (
        sandbox_login
        and auth_policy == "subscription"
        and _recorded_auth(_declared_agent(project), cli) != GATEWAY_AUTH
    )


def _sandbox_login_host_note(cli: str, reporter: _Reporter) -> None:
    """Note on the host that *cli*'s subscription sign-in is graded inside the Sandbox."""
    label = _AGENT_APP_LABELS[cli]
    reporter.note_(
        f"{label}: subscription sign-in is checked inside the Sandbox; "
        "run `booley doctor` in a T3 Code thread's terminal to check it "
        "(from a host shell: `booley session enter -- booley doctor`)"
    )


def _run_agent_credential_checks(
    project: ProjectAudit, reporter: _Reporter, *, checkout: Path | None = None
) -> None:
    """Run credential checks when the invocation profile includes agents."""
    if not reporter.agent_check_enabled("agent credential checks"):
        return
    reported, auto_choice = _report_agent_app_choice(reporter)
    if not reported:
        return
    audit = _agent_audit(project, auto_choice)
    default_cli, allowed = audit.default_cli, audit.allowed
    _check_auth_recorded(project, audit.listed, reporter, checkout=checkout)
    _warn_ignored_gateway_handoff(reporter)
    # Pins apply to gateway-routed Codex only, so judge them under Codex's policy when it is listed.
    pin_cli = auth_token.APP_CODEX if auth_token.APP_CODEX in allowed else default_cli
    _check_gateway_model_pin(audit.policy(pin_cli), pin_cli, reporter)
    from booley.config.agent import required_agent_clis

    required = required_agent_clis(default_cli, project.booley_toml.get("models"))
    sandbox_login = _sandbox_login_enabled(project)
    for cli in allowed:
        _check_cli_credentials(
            project,
            cli,
            reporter,
            is_default=cli == default_cli,
            required=cli in required,
            auto_choice=auto_choice,
            auth_policy=audit.policy(cli),
            sandbox_login=sandbox_login,
        )


def _recorded_auth_fix(
    declared: DeclaredAgent | None, clis: tuple[str, ...], cli: str, value: str, init: str
) -> str:
    """How to record *value* for *cli*, in the form ``[agent] auth`` already has."""
    auth = declared.auth if declared else None
    if isinstance(auth, dict):
        where = f'set {cli} = "{value}" under [agent.auth]'
    elif len(clis) == 1:
        where = f'set auth = "{value}" under [agent]'
    elif auth is None:
        where = f'set {cli} = "{value}" under [agent.auth]'
    else:
        where = (
            f'replace auth = "{auth}" under [agent] with an [agent.auth] table that sets '
            f'{cli} = "{value}"'
        )
    return f"{where} in booley.toml, or re-run {init}"


def _check_auth_recorded(
    project: ProjectAudit,
    clis: tuple[str, ...],
    reporter: _Reporter,
    *,
    checkout: Path | None = None,
) -> None:
    """FAIL each Project CLI whose ``[agent] auth`` is missing, ``auto``, or a stray ``visitor``.

    ``visitor`` is stray outside a Sandbox set up by hand.

    A Project records its billing choice. The finding names the value ``booley init``
    would record. ``visitor`` runs only where ``visitor_mode_honoured`` holds.
    """
    from booley.config.agent import RETIRED_AUTH, visitor_mode_honoured
    from booley.harness import init_cmd

    declared = _declared_agent(project)
    for cli in clis:
        recorded = _recorded_auth(declared, cli)
        if recorded not in (None, RETIRED_AUTH, auth_token.VISITOR_AUTH):
            continue
        if recorded == auth_token.VISITOR_AUTH and visitor_mode_honoured():
            continue
        value = init_cmd.detected_auth_policy(cli)
        state = {None: "is not set", RETIRED_AUTH: f"{RETIRED_AUTH!r} is retired"}.get(
            recorded, f"{recorded!r} applies only in a Sandbox set up by hand"
        )
        reporter.fail_(
            f"{cli}: booley.toml [agent] auth {state}; detected: {value}",
            _recorded_auth_fix(
                declared, clis, cli, value, runtime_context.booley_init_command(checkout)
            ),
            check_id="agent.credential-policy",
            subject=cli,
        )


def _check_gateway_cli(
    cli: str, reporter: _Reporter, *, auto_choice: AgentAppChoice | None, required: bool
) -> None:
    if _gateway_hidden_here():
        reporter.note_(_HIDDEN_GATEWAY_NOTE)
        return
    _check_gateway_auth(cli, reporter, chosen_by_auto=auto_choice is not None or not required)


def _check_cli_credentials(
    project: ProjectAudit | None,
    cli: str,
    reporter: _Reporter,
    *,
    is_default: bool,
    required: bool,
    auto_choice: AgentAppChoice | None,
    auth_policy: str,
    sandbox_login: bool = False,
) -> None:
    """Audit one allowed Agent CLI's credential, policy, and rotation risk."""
    if auth_policy == GATEWAY_AUTH:
        _check_gateway_cli(cli, reporter, auto_choice=auto_choice, required=required)
        return
    sandbox_sub = _is_sandbox_subscription(project, cli, auth_policy, sandbox_login=sandbox_login)
    if sandbox_sub and not runtime_context.inside_session_runtime():
        _sandbox_login_host_note(cli, reporter)
        return
    try:
        plan = auth_token.credential_plan(cli, auth_policy, sandbox_login=sandbox_sub)
    except ValueError as exc:
        reporter.fail_(str(exc), check_id="agent.credential-policy", subject=cli)
        return
    _check_agent_auth_token(
        cli,
        reporter.pass_,
        reporter.warn_,
        reporter.skip_,
        policy=auth_policy,
        plan=plan,
        _fail=(
            (
                lambda message, fix="": reporter.fail_(
                    message, fix, check_id="agent.credential-missing", subject=cli
                )
            )
            if (required or sandbox_sub)
            else None
        ),
        missing_fix=auth_token.missing_credential_fix(cli, auth_policy, sandbox_login=sandbox_sub),
        is_default=is_default,
        missing_fails=required and not is_default,
        sandbox_login=sandbox_sub,
    )
    if sandbox_sub or (plan.selected is None and not is_default):
        return  # no host login or rotation risk to check
    recorded = _recorded_auth(_declared_agent(project), cli) == auth_policy
    _check_cli_rotation_risk(
        cli, reporter, auth_policy, plan, is_default=is_default, policy_recorded=recorded
    )


def _check_cli_rotation_risk(
    cli: str,
    reporter: _Reporter,
    policy: str,
    plan: auth_token.CredentialPlan,
    *,
    is_default: bool,
    policy_recorded: bool = True,
) -> None:
    """Check *cli*'s OAuth token and subscription credential health."""
    _check_oauth_token(
        cli,
        reporter.pass_,
        reporter.warn_,
        reporter.skip_,
        policy=policy,
        _note=reporter.note_,
        plan=plan,
        is_default=is_default,
        policy_recorded=policy_recorded,
    )
    _check_subscription_creds_health(
        cli,
        reporter.pass_,
        reporter.warn_,
        policy=policy,
        plan=plan,
        display_overrides=reporter.display_overrides,
    )


def _report_agent_app_choice(reporter: _Reporter) -> tuple[bool, AgentAppChoice | None]:
    """PASS the app ``BOOLEY_AGENT_APP=auto`` chose; FAIL when it cannot be honored.

    Prints nothing for explicit values. Returns whether the remaining agent
    checks should run (``False`` after a FAIL, which they would only repeat)
    and the ``auto`` choice, ``None`` for an explicit app.
    """
    from booley.config import agent_app

    try:
        choice = agent_app.auto_choice()
    except agent_app.AgentAppError as exc:
        reporter.fail_(str(exc), check_id="agent.credential-policy", subject="BOOLEY_AGENT_APP")
        return False, None
    if choice is not None:
        labels = [_AGENT_APP_LABELS[cli] for cli in choice.clis]
        if len(labels) > 1:
            labels[0] += " (default)"
            subject = "Agent CLIs: " + ", ".join(labels)
        else:
            subject = f"Agent app: {labels[0]}"
        reporter.pass_(f"{subject} chosen by BOOLEY_AGENT_APP=auto ({choice.reason})")
    return True, choice


def _warn_ignored_gateway_handoff(reporter: _Reporter) -> None:
    """Warn that a host-exported ``BOOLEY_PRIMARY_AUTH=gateway`` changes nothing."""
    from booley.config.agent import env_auth_handoff, gateway_handoff_active

    if env_auth_handoff() == GATEWAY_AUTH and not gateway_handoff_active():
        reporter.warn_(
            warning(
                "agent.credential-policy",
                "BOOLEY_PRIMARY_AUTH=gateway is honored only inside a Sandbox that sets it "
                "(for example a Codespace); a Booley-issued Sandbox forwards the gateway "
                'for [agent.auth] codex = "gateway" instead',
            )
        )


def _check_gateway_model_pin(auth_policy: str, provider: str, reporter: _Reporter) -> None:
    """FAIL an invalid gateway model/effort pin; NOTE pin variables set where they are ignored.

    The pin applies only under the gateway policy with the Codex provider, as in
    ``config.agent._gateway_pin``. A valid pin prints nothing (the gateway check
    stays one PASS). Values are never printed.
    """
    if auth_policy == GATEWAY_AUTH and provider == auth_token.APP_CODEX:
        try:
            gateway_model_pin_from_env()
        except GatewayConfigError as exc:
            reporter.fail_(str(exc), check_id="agent.credential-policy", subject=provider)
        return
    ignored = [
        name
        for name in (GATEWAY_MODEL_ENV, GATEWAY_EFFORT_ENV)
        if (os.environ.get(name) or "").strip()
    ]
    if ignored:
        reporter.note_(
            f"{' and '.join(ignored)} ignored: only BOOLEY_PRIMARY_AUTH=gateway "
            "with the Codex provider inside a Sandbox applies them"
        )


def _check_gateway_auth(provider: str, reporter: _Reporter, *, chosen_by_auto: bool) -> None:
    """Grade the env-selected gateway policy: it routes Codex only and needs URL + token.

    *chosen_by_auto* means ``BOOLEY_AGENT_APP=auto`` picked the gateway because it
    found no Claude or Codex login, or because the CLI is not the Project's default
    (it cannot run yet), so a token command that cannot print a token yet is a
    warning. With an explicit default app it stays a FAIL.
    """
    if provider != auth_token.APP_CODEX:
        reporter.fail_(
            f"auth '{GATEWAY_AUTH}' routes Codex only; set [agent] default = 'codex'",
            check_id="agent.credential-missing",
            subject=provider,
        )
        return
    try:
        settings = gateway_settings_from_env()
    except GatewayConfigError as exc:
        reporter.fail_(str(exc), check_id="agent.credential-missing", subject=provider)
        return
    if settings.token_command:
        # A fresh check, not the cache: Doctor reports whether the command works now.
        try:
            run_token_command(settings.token_command)
        except GatewayTokenCommandError as exc:
            if chosen_by_auto:
                # Like a missing login in the visitor mode: the user has not signed in
                # yet, which is a warning, not a broken setup.
                reporter.warn_(
                    warning("agent.credential-missing", str(exc), subject=provider),
                    "get the gateway token its command reads, or sign in to Claude Code or "
                    "Codex and run `python -m booley.harness.incontainer_register`",
                )
            else:
                reporter.fail_(
                    str(exc),
                    "get the gateway token its command reads",
                    check_id="agent.credential-missing",
                    subject=provider,
                )
            return
    reporter.pass_(f"Codex auth: the gateway at {settings.url} ({settings.token_source})")


def _declared_agent(project: ProjectAudit | None) -> DeclaredAgent | None:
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


def _declared_provider(project: ProjectAudit | None) -> str | None:
    """The project's *explicitly declared* default Agent CLI, else ``None``.

    Deliberately NOT env-aware: this exists to drift-check the on-disk devcontainer
    spec, so it must mirror exactly what re-seeding would decide --
    ``session_issuance._select_agent_app`` consults booley.toml and nothing else.
    An undeclared default means the seeder falls back to host detection, which no
    on-disk value can be compared against, so the caller skips the check.
    """
    declared = _declared_agent(project)
    return declared.default if declared else None


def _declared_clis(project: ProjectAudit | None) -> tuple[str, ...] | None:
    """The Agent CLIs ``[agent]`` explicitly allows (declared ``clis``, else the default)."""
    declared = _declared_agent(project)
    if declared is None:
        return None
    return declared.clis or ((declared.default,) if declared.default else None)


def _recorded_auth(declared: DeclaredAgent | None, cli: str) -> str | None:
    """The auth policy booley.toml records for *cli*, ``None`` when it records none."""
    auth = declared.auth if declared else None
    return auth if isinstance(auth, str) else (auth or {}).get(cli)


@dataclass(frozen=True)
class _AgentAudit:
    """The Agent CLIs a Project run resolves and the policy each one runs under."""

    default_cli: str
    listed: tuple[str, ...]  # the Project's Agent CLIs, default first
    allowed: tuple[str, ...]  # the CLIs to audit, default first
    policies: dict[str, str]  # CLI -> the resolver's policy
    fallback: str  # the policy of a CLI the resolver gave none

    def policy(self, cli: str) -> str:
        """*cli*'s policy; the hand-off audits a sole listed Claude as gateway (it routes Codex only)."""
        from booley.config.agent import RETIRED_AUTH, gateway_handoff_active

        if gateway_handoff_active() and self.listed == (cli,):
            return GATEWAY_AUTH
        policy = self.policies.get(cli, self.fallback)
        return self.fallback if policy == RETIRED_AUTH else policy


def _resolved_agent(
    project: ProjectAudit | None, clis: tuple[str, ...] = ()
) -> tuple[str, tuple[str, ...], dict[str, str]] | None:
    """What the runtime resolves from the Project's ``[agent]``; ``None`` when it refuses it.

    *clis*, when given, replaces ``[agent] clis``. The config audit FAILs a refused table.
    """
    from booley.config.agent import BackendConfigError, resolve_agent_clis

    if project is None:
        return None
    agent: dict[str, Any] = as_dict(project.booley_toml.get("agent"), default={}) or {}
    if clis:
        agent["clis"] = list(clis)
    try:
        return resolve_agent_clis({"agent": agent}, lazy=False, keep_retired_auth=True)
    except BackendConfigError:
        return None


def _agent_audit(project: ProjectAudit | None, auto_choice: AgentAppChoice | None) -> _AgentAudit:
    """The default CLI, allowed CLIs and policies Doctor audits, from the runtime resolver.

    A table the resolver refuses audits the default CLI alone. Without a Project the
    ambient ``BOOLEY_PRIMARY_AUTH`` hand-off is the policy.
    """
    from booley.config.agent import (
        _DEFAULT_PROVIDER,
        DEFAULT_AUTH,
        VALID_AUTH_MODES,
        env_auth_handoff,
        resolve_default_cli,
    )

    resolved = _resolved_agent(project)
    if resolved is None:
        found = resolve_default_cli(_declared_agent(project))
        default_cli, others, policies = (found[0] if found else _DEFAULT_PROVIDER), (), {}
    else:
        default_cli, clis, policies = resolved
        others = tuple(cli for cli in clis if cli != default_cli)
    listed = (default_cli, *others)
    allowed = listed
    if auto_choice is not None:  # the auto set can name a CLI that [agent] clis does not list
        allowed = (default_cli, *(cli for cli in auto_choice.clis if cli != default_cli))
        widened = _resolved_agent(project, allowed) if resolved else None
        policies = widened[2] if widened else policies
    fallback = DEFAULT_AUTH
    if project is None:
        env_auth = env_auth_handoff() or ""
        if env_auth in (*VALID_AUTH_MODES, auth_token.VISITOR_AUTH):
            fallback = env_auth
    return _AgentAudit(default_cli, listed, allowed, policies, fallback)


_AGENT_APP_LABELS = {auth_token.APP_CLAUDE: "Claude Code", auth_token.APP_CODEX: "Codex"}


def _agent_app_installed(provider: str) -> bool:
    """Whether *provider*'s CLI is on this host (indirection keeps both
    detectors monkeypatchable as module globals)."""
    if provider == auth_token.APP_CLAUDE:
        return host_environment.inspect_agent_installation("claude").installed
    return host_environment.inspect_agent_installation("codex").installed


def _provider_not_installed_reason(provider: str, *, is_default: bool = True) -> str:
    """Explain an unchecked auth audit: the selected provider is absent here."""
    if is_default:
        return f"the configured [agent] default ({provider}) is not installed on this host"
    return f"the allowed Agent CLI ({provider}) is not installed on this host"


def _missing_pinned_credential_message(
    provider: str, policy: str, missing_fix: str, *, sandbox_login: bool
) -> str:
    if sandbox_login and policy == "subscription":
        return f"{provider}: not signed in inside the Sandbox; {missing_fix}"
    return (
        f"{provider}: no usable credential under auth = '{policy}'; provide the pinned credential"
    )


def _missing_cli_credential_message(provider: str, label: str, policy: str) -> str:
    hint = (
        f"[agent] auth = '{policy}' pins the billing mode — provide that credential "
        "or change the knob"
        if not auth_token.defers_to_cli(policy)
        else "run its login or export an API key"
    )
    return (
        f"{label} detected but no usable credential under auth = '{policy}' "
        f"(login file: {auth_token.subscription_creds_path(provider)}) — {hint}"
    )


def _check_agent_auth_token(
    provider: str,
    _pass: Check,
    _warn: Warn,
    _skip: Check,
    policy: str = "subscription",
    *,
    _fail: Fail | None = None,
    plan: auth_token.CredentialPlan | None = None,
    missing_fix: str = "",
    is_default: bool = True,
    missing_fails: bool = False,
    sandbox_login: bool = False,
) -> None:
    """ADR 0018: verify the agent's credential where it actually lives (not assumed)."""
    _warn = _warning_sink(_warn, "agent.credential-missing", subject=provider)
    plan = plan or auth_token.credential_plan(provider, policy, sandbox_login=sandbox_login)
    if not auth_token.defers_to_cli(policy) and plan.selected is None:
        message = _missing_pinned_credential_message(
            provider, policy, missing_fix, sandbox_login=sandbox_login
        )
        if _fail:
            _fail(message, missing_fix)
        else:
            _warn(message, missing_fix)
        return
    if not _agent_app_installed(provider):
        reason = _provider_not_installed_reason(provider, is_default=is_default)
        _skip(f"agent auth token check skipped - {reason}")
        return
    label = _AGENT_APP_LABELS[provider]
    effective = plan.selected
    if effective is None:
        message = _missing_cli_credential_message(provider, label, policy)
        if missing_fails and _fail:
            _fail(message, missing_fix)
        else:
            _warn(message, missing_fix)
        return
    line = f"{label} auth: {effective.source}"
    if effective.overridden:
        line += " — outranks " + ", ".join(effective.overridden)
    _pass(line)


def _rotation_free_state(
    provider: str, policy: str, plan: auth_token.CredentialPlan | None = None
) -> tuple[bool, bool, str | None]:
    """The credentials that could cover *provider*: ``(api_key, env_token, stored)``.

    An exported API key outranks every other credential under the agent CLI's
    precedence AND never rotates, so it satisfies the rotation-free check — it
    also makes a `booley auth` token inert, so recommending one would steer the
    user to a credential the key overrides anyway.

    Under ``auth = "subscription"`` Booley scrubs the API keys from agent envs,
    so none of them can be the rotation-free credential. For Codex that covers
    its env/stored key too (its token IS an API key).
    """
    plan = plan or auth_token.credential_plan(provider, policy)
    credential = auth_token.CREDENTIALS[provider]
    values = dict(plan.values)
    api_key = credential.env_var != auth_token.API_KEY_ENV[provider] and bool(
        values.get(auth_token.API_KEY_ENV[provider])
    )
    env_token = credential.env_var in plan.allowed_env and bool(os.environ.get(credential.env_var))
    stored = (
        auth_token.read_stored_token(provider) if credential.env_var in plan.allowed_env else None
    )
    return api_key, env_token, stored


def _host_login_can_rotate(provider: str) -> bool:
    """Whether a host-side login may hold *provider*'s refresh token too.

    On the host the agents use the host login itself. In a Sandbox only a
    credential seeded from the host shares its refresh token, and Booley
    binds that seed at the app's sidecar path.
    """
    if not runtime_context.inside_session_runtime():
        return True
    return Path(dc._APP_CREDS_SEED_TARGET[provider]).is_file()


def _subscription_basis(policy_recorded: bool) -> str:
    """Why the rotation-risk NOTE accepts the risk: a recorded ``subscription`` or the fallback."""
    if policy_recorded:
        return "accepted by explicit auth = 'subscription'"
    return "the fallback policy auth = 'subscription' applies"


def _report_refreshing_login(
    provider: str, policy: str, policy_recorded: bool, note_sink: Check, warn: Warn
) -> None:
    """Report that *provider*'s agents use a refreshing login, with no rotation-free credential."""
    label = _AGENT_APP_LABELS[provider]
    if not _host_login_can_rotate(provider):
        note_sink(
            f"{label}: no rotation-free credential; agents use a refreshing login made "
            "inside the Sandbox, which no host-side login can revoke"
        )
        return
    message = (
        f"{label}: no rotation-free credential; agents use a refreshing one, which a "
        "host-side login can revoke mid-run"
    )
    if policy == "subscription":
        note_sink(f"{message} ({_subscription_basis(policy_recorded)})")
    else:
        warn(message, f"booley auth --cli {provider}")


def _check_oauth_token(
    provider: str,
    _pass: Check,
    _warn: Warn,
    _skip: Check,
    policy: str = "subscription",
    *,
    _note: Check | None = None,
    plan: auth_token.CredentialPlan | None = None,
    is_default: bool = True,
    policy_recorded: bool = True,
) -> None:
    """Report whether agents run on a rotation-free credential or a refreshing one.

    The default credential of BOTH apps refreshes, and refreshing ROTATES it: the
    host and the container hold copies of the same refresh token, so an unrelated
    agent session on the host can revoke a running container's copy and turn every
    in-flight agent into "Not logged in". The rotation-free alternative is
    per-app — Claude's one-year `claude setup-token`, Codex's API key — and
    neither can be revoked by a refresh elsewhere. Advisory: plenty of short runs
    are fine on subscription creds, but a multi-hour headless run is not.

    Stays a WARN (see :class:`_Reporter`) in the visitor mode and under ``api_key``:
    it names a real, reachable failure mode with a one-command remedy. A
    ``subscription`` policy accepts that tradeoff, so it is a NOTE: "explicit" when
    booley.toml records it, the fallback policy otherwise (``policy_recorded``).
    In a Sandbox without the app's seed sidecar the login was made inside it, no
    host-side login shares its refresh token, and the finding is a NOTE too.
    A CLI the Project does not list gets no line -- see :class:`_AgentAudit`.
    """
    note_sink = _note or _pass
    _warn = _warning_sink(_warn, "agent.rotation-risk", subject=provider)
    if not _agent_app_installed(provider):
        reason = _provider_not_installed_reason(provider, is_default=is_default)
        _skip(f"rotation-free credential check skipped - {reason}")
        return
    plan = plan or auth_token.credential_plan(provider, policy)
    if policy == "api_key" and plan.selected is None:
        return
    label = _AGENT_APP_LABELS[provider]
    credential = auth_token.CREDENTIALS[provider]
    api_key_var = auth_token.API_KEY_ENV[provider]
    api_key, env_token, stored = _rotation_free_state(provider, policy, plan)
    if not api_key and not env_token and not stored:
        _report_refreshing_login(provider, policy, policy_recorded, note_sink, _warn)
        return
    # F-18: `stored` is truthy when the token comes from the read-only sidecar
    # seed too (the in-container case), but the privacy check only stats the
    # config-dir path. When that file is absent the mode is None → "not
    # private", firing an unfixable "chmod 600 <missing file>" WARN. Gate on the
    # config file actually existing (mode is not None), so the hint is only
    # shown where the chmod is real and actionable.
    if (
        stored
        and auth_token.stored_token_mode(provider) is not None
        and not auth_token.stored_token_is_private(provider)
    ):
        _warn(
            f"{label}: stored credential is readable by others: {auth_token.token_path(provider)}",
            f"chmod 600 {quote_arg(str(auth_token.token_path(provider)))}",
        )
        return
    if api_key:
        note = f" — it outranks the stored {credential.label}" if env_token or stored else ""
        _pass(f"{label}: rotation-free API key configured ({api_key_var}, bills per token){note}")
        return
    source = credential.env_var if env_token else str(auth_token.token_path(provider))
    _pass(f"{label}: rotation-free {credential.label} configured ({source})")


def _claude_creds_expiry(path: Path) -> float | None:
    """``claudeAiOauth.expiresAt`` (epoch seconds) from *path*, or ``None``.

    ``None`` covers absent AND unparseable/field-less files — the presence
    checks elsewhere own those; this helper only feeds the expiry check.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        expires_ms = data["claudeAiOauth"]["expiresAt"]
        return float(expires_ms) / 1000.0
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _subscription_expiry_message(
    expiry: float,
    now: float,
    prefix: str,
    suffix: str = "",
    *,
    display_overrides: dict[str, str] | None = None,
) -> str:
    """Keep a frozen diagnostic message and an independent console clock."""
    legacy = (
        format_human_datetime(datetime.fromtimestamp(expiry).astimezone())
        if expiry > 0
        else "epoch 0"
    )
    recorded = f"{prefix}{legacy}{suffix}"
    if display_overrides is not None:
        shown = format_clock(expiry, now=now) if expiry > 0 else "epoch 0"
        display_overrides[recorded] = f"{prefix}{shown}{suffix}"
    return recorded


def _check_subscription_creds_health(
    provider: str,
    _pass: Check,
    _warn: Warn,
    policy: str = "subscription",
    *,
    plan: auth_token.CredentialPlan | None = None,
    display_overrides: dict[str, str] | None = None,
) -> None:
    """A PRESENT subscription login can still be DEAD — check what's checkable.

    Claude's ``.credentials.json`` carries a machine-readable
    ``claudeAiOauth.expiresAt``; an expired one means the CLI must refresh at
    session start, and in-container that routinely fails (the host's own
    refresh ROTATES the shared refresh token; the 2026-07-23 incident wedged
    the file at ``expiresAt: 0`` and crashed every ticket at launch while
    doctor stayed green). In-container the seed SIDECAR is checked too: a
    single-file bind pins the host file's inode at container start, so after a
    host refresh the postStart re-copy re-seeds an already-dead snapshot.

    Only a WARN, and only when no rotation-free credential covers agent runs —
    with one present the creds file is an unused fallback (Codex has no
    comparable expiry field, so this is Claude-only).
    """
    _warn = _warning_sink(_warn, "agent.subscription-credential-expired", subject=provider)

    from booley.runtime import runtime_context

    if (
        provider != auth_token.APP_CLAUDE
        or not host_environment.inspect_agent_installation("claude").installed
    ):
        return
    app = auth_token.APP_CLAUDE
    selected = (plan or auth_token.credential_plan(app, policy)).selected
    rotation_free = bool(selected and selected.rotation_free)
    if policy == "api_key":
        return

    now = wall_clock()
    creds_path = auth_token.subscription_creds_path(app)
    expiry = _claude_creds_expiry(creds_path)
    if expiry is not None and expiry <= now:
        if rotation_free:
            _pass(
                _subscription_expiry_message(
                    expiry,
                    now,
                    f"subscription login at {creds_path} is expired (",
                    ") — harmless: agents run on the rotation-free credential",
                    display_overrides=display_overrides,
                )
            )
        else:
            if _host_login_can_rotate(app):
                suffix, fix = (
                    ") and refresh fails once the host has rotated the shared refresh token — agents then crash at launch",
                    f"booley auth --cli {app}  (or refresh the host login and recreate the container)",
                )
            else:
                suffix, fix = (
                    ") and must refresh when an agent starts — agents crash at launch if that refresh fails",
                    "sign in again inside the Sandbox: run claude and use /login",
                )
            _warn(
                _subscription_expiry_message(
                    expiry,
                    now,
                    f"subscription login at {creds_path} is expired (",
                    suffix,
                    display_overrides=display_overrides,
                ),
                fix,
            )
    elif expiry is not None:
        _pass(
            _subscription_expiry_message(
                expiry, now, "subscription login valid until ", display_overrides=display_overrides
            )
        )

    if not runtime_context.inside_session_runtime():
        return
    seed_path = Path(dc._APP_CREDS_SEED_TARGET[app])
    seed_expiry = _claude_creds_expiry(seed_path)
    if seed_expiry is not None and seed_expiry <= now and not rotation_free:
        _warn(
            f"credentials seed {seed_path} is expired — the single-file bind is pinned "
            "to a pre-refresh inode, so every container (re)start re-seeds dead "
            "credentials",
            "recreate the container to re-bind the current host file — or store a "
            f"rotation-free credential: booley auth --cli {app}",
        )


def _run_project_checks(
    project: ProjectAudit | None, reporter: _Reporter, *, sandbox: ProjectAudit | None = None
) -> None:
    """Run shared Project configuration, repository, and backend checks."""
    _section("Project checks")
    if project is None:
        reporter.skip_("Project checks skipped - project config invalid")
        return

    _check_ticket_leftovers(project.common_booley_dir, reporter.warn_)
    _check_unclassified_paths(project.booley_dir, project.common_booley_dir, reporter)
    _check_handle_map_size(project.common_booley_dir, project.project_root, reporter.warn_)
    _check_project_gitignore(
        project.booley_dir,
        project.common_booley_dir,
        reporter.pass_,
        reporter.warn_,
        checkout=project.project_root,
    )
    _check_project_trackability(project.project_root, project.booley_dir, reporter.warn_)
    _check_git_state(project.project_root, reporter.pass_, reporter.note_, reporter.fail_)
    _check_repo_footprint(project.project_root, reporter.pass_, reporter.warn_)
    _check_custom_endpoints(project.project_root, reporter.pass_, reporter.warn_, reporter.fail_)
    _check_disabled_endpoints(project, reporter.note_)
    if reporter.agent_check_enabled("worker backend health check"):
        _check_agent_backend_health(
            project.project_root,
            reporter.pass_,
            reporter.warn_,
            _note=reporter.note_,
            deep=reporter.profile.deep,
            authority=sandbox or project,
        )


# Shipped guidance bytes are pinned in tests/fixtures/ticket_guidance/provenance.json.
# Hashes normalize CRLF to LF; provenance below names the source commit and path.
_SHIPPED_TICKET_GUIDANCE_HASHES = frozenset(
    [
        # 0a04b01e145009d2ae6c28bfafa969320bf67b56:
        # src/booley/data/skills/booley-ticket-create/TICKET_CREATION_TEMPLATE.md
        "327f2c465f58d8a02e54d449e8d73a93d54385a4a3768c277c7230aafd8f0deb",
        # a992f445894323b3a9334f4aa66085b3b6576bb6:
        # src/booley/data/skills/booley-ticket-create/TICKET_DEFAULTS_TEMPLATE.md
        "6726a385942fc92999b8af11a91f03a49b40473cd71a3c4199af9e2a1d763cb3",
        # 06da0fd586e8fad894e6eea4e99b290188390162:
        # src/booley/data/skills/booley-ticket-create/TICKET_CREATION_TEMPLATE.md
        "70b52fc601a60d43b51aadf3c201da8b02213fe8bccd92003393788909af299f",
        # e34dfdb5f5f460eb3d50e4505368e31a6d09b25d:
        # src/booley/data/skills/booley-ticket-create/TICKET_CREATION_TEMPLATE.md
        "bedd4e02040c2a1ba2c4594933e729a2a9380e0d8d92a5befa000256fef87137",
    ]
)


_TICKET_GUIDANCE_NAMES = ("ticket_creation.md", "ticket_defaults.md")


def _reported_leftovers(booley_dir: Path) -> set[str]:
    """Return the top-level paths the retired-feature leftover checks report in *booley_dir*."""
    reported = {name for name in _TICKET_GUIDANCE_NAMES if (booley_dir / name).is_file()}
    if (booley_dir / _RETIRED_JOB_LOGS_DIR_NAME).is_dir():
        reported.add(_RETIRED_JOB_LOGS_DIR_NAME)
    return reported


def _printable(text: str) -> str:
    """Escape what a file name that is not UTF-8 would make unprintable."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _check_unclassified_paths(booley_dir: Path, common_dir: Path, reporter: _Reporter) -> None:
    """Warn about each path of *booley_dir* that no classification row covers.

    In the Main Booley Directory, paths a leftover check reports are left to it.
    """
    try:
        named = unclassified_paths(booley_dir)
    except OSError as exc:
        reporter.skip_(f"Booley Directory classification check skipped - {exc}")
        return
    reported = (
        _reported_leftovers(booley_dir) if booley_dir.resolve() == common_dir.resolve() else set()
    )
    unclassified = [path for path in named if path not in reported]
    for path in unclassified:
        # A warning subject must not be blank, and a file name can be.
        subject = _printable(path) if path.strip() else repr(path)
        _warning_sink(reporter.warn_, "project-data.unclassified-path", subject=subject)(
            f"{_printable(str(booley_dir / path))} has no Booley Directory classification: "
            "a Snapshot does not copy it, and it is not protected as Common Booley State",
            "move it out of the Booley Directory if you put it there, or commit it if Git "
            "versions the Booley Directory and it belongs there; if Booley wrote it, "
            "report it with the booley-feedback skill",
        )
    if not unclassified:
        reporter.pass_(f"every path in {booley_dir} has a Booley Directory classification")


def _check_ticket_leftovers(booley_dir: Path, _warn: Check) -> None:
    """Warn about actionable board data and guidance; keep Ticket History inert."""
    _check_leftover_board(booley_dir, _warn)
    _check_leftover_guidance(booley_dir, _warn)


def _check_leftover_board(booley_dir: Path, _warn: Check) -> None:
    nonempty: dict[Path, str] = {}
    empty: list[str] = []
    for name in ("board", "state", "logs", "locks", "waiver-candidates"):
        path = booley_dir / RETIRED_TICKETS_DIR / name
        try:
            if not path.is_dir():
                continue
            if any(path.iterdir()):
                nonempty[path] = f"leftover Ticket Board data in {path}"
            else:
                empty.append(name)
        except OSError as exc:
            nonempty[path] = f"could not inspect leftover Ticket Board data in {path}: {exc}"
    suffix = f"; empty directories: {', '.join(empty)}" if empty else ""
    for path, message in nonempty.items():
        _warning_sink(_warn, "tickets.leftover-board", subject=path.name)(
            message + suffix, f"archive any Ticket you still need, then delete {path}"
        )


def _check_leftover_guidance(booley_dir: Path, _warn: Check) -> None:
    for name in _TICKET_GUIDANCE_NAMES:
        path = booley_dir / name
        warning = _warning_sink(_warn, "tickets.leftover-guidance", subject=name)
        try:
            if not path.is_file():
                continue
            content = path.read_bytes().replace(b"\r\n", b"\n")
        except OSError as exc:
            warning(
                f"could not read leftover Ticket guidance in {path}: {exc}",
                f"check permissions for {path}; keep any needed rules in the Project's AGENTS.md before deleting it",
            )
            continue
        shipped = hashlib.sha256(content).hexdigest() in _SHIPPED_TICKET_GUIDANCE_HASHES
        fix = (
            f"delete {path}"
            if shipped
            else (f"move its rules into the Project's AGENTS.md, then delete {path}")
        )
        warning(f"leftover Ticket guidance in {path}", fix)


_HANDLE_MAP_VSCODE = (
    "stop the Sandbox through Dev Containers, then reopen the folder in the container"
)


def _handle_map_restart(project_root: Path) -> str:
    """Name the smallest step that restarts the MCP server, which prunes handles at start.

    The server starts from ``postStartCommand``, so stopping and resuming the
    container restarts it. ``booley session down`` would remove a headless
    container, and refuses a running VS Code one, so neither owner is told to
    run it. Inside the Sandbox, or when the owner cannot be found, both steps
    are named.
    """
    attachment = None
    if not runtime_context.inside_session_runtime():
        try:
            attachment = session_runtime.sandbox_attachment(project_root)
        except session_runtime.SessionError:
            attachment = None
    if attachment is Attachment.VSCODE:
        return _HANDLE_MAP_VSCODE
    if attachment is Attachment.HEADLESS:
        name = quote_arg(session_runtime.session_container_name(project_root))
        return f"run `docker stop {name}`, then `booley session up` on the host"
    if runtime_context.in_hand_written_sandbox():
        return "stop this Sandbox, then start it again"
    return (
        f"in VS Code, {_HANDLE_MAP_VSCODE}; headless, stop the Sandbox container "
        "with `docker stop`, then run `booley session up` on the host"
    )


def _check_handle_map_size(booley_dir: Path, project_root: Path, _warn: Check) -> None:
    """Warn when the Job handle map nears the cap past which allocation fails."""
    path = handle_maps.HandleStore(booley_dir).path
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size > handle_maps.MAP_WARN_BYTES:
        _warning_sink(_warn, "handles.map-size", subject="job")(
            f"job handle map {path} is {size / 2**20:.1f} MiB of its "
            f"{handle_maps.MAX_MAP_BYTES // 2**20} MiB cap",
            "restart the Sandbox so its MCP server prunes expired handles at start: "
            + _handle_map_restart(project_root),
        )


def _check_project_gitignore(
    booley_dir: Path, main_booley_dir: Path, _pass: Check, _warn: Warn, *, checkout: Path
) -> None:
    """Warn when ``.booley/.gitignore`` lacks a transient-state pattern ``init`` adds.

    A missing ``tickets/board/`` pattern leaves closed Tickets' deletions in
    the checkout, which blocks the next Ticket's completion. A linked worktree
    holds no Common Booley State, so patterns for that state are skipped there,
    and the fix goes through a commit in the main checkout.
    """
    _warn = _warning_sink(_warn, "project.gitignore")
    main_dir = main_booley_dir.resolve()
    linked = booley_dir.resolve() != main_dir
    fix = (
        f"add any missing pattern to .gitignore in {main_dir}, run `git add .gitignore` "
        "and `git commit` there, then merge or rebase this branch"
        if linked
        else runtime_context.booley_init_hint(
            checkout=runtime_context.booley_dir_init_checkout(booley_dir, checkout)
        )
    )
    gitignore = booley_dir / ".gitignore"
    if not gitignore.is_file():
        _warn(".booley/.gitignore missing; transient Booley state may be tracked", fix)
        return
    try:
        content = gitignore.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        _warn(f"could not read {gitignore}: {exc}")
        return
    missing = missing_gitignore_patterns(content)
    if linked:
        missing = [p for p in missing if not is_common_state_pattern(p)]
    if missing:
        _warn(
            f".booley/.gitignore is missing {len(missing)} pattern(s): {', '.join(missing)}", fix
        )
        return
    _pass("transient Booley state is gitignored")


def _check_project_trackability(root: Path, booley_dir: Path, _warn: Warn) -> None:
    """Inspect durable inputs in their owning repositories, separately from outer history."""
    from booley.commit_policy import stealth_enabled
    from booley.runtime.project_trackability import (
        STEALTH_UNSET,
        fix,
        inspect_project_trackability,
        stealth_unset_fix,
        unrecorded_stealth_exclusions,
    )

    if stealth_enabled(root, booley_dir=booley_dir):
        return
    for name in unrecorded_stealth_exclusions(root, booley_dir):
        _warning_sink(_warn, "stealth.enabled-unset", subject=name)(
            STEALTH_UNSET.format(name=name), stealth_unset_fix(root)
        )
    inspection = inspect_project_trackability(root, booley_dir)
    for group in inspection.ignored:
        _warning_sink(_warn, "project.inputs-ignored", subject=group.subject)(
            group.message, fix(root)
        )
    for error in inspection.errors:
        _warning_sink(_warn, "project.trackability-inspection", subject="inspection-incomplete")(
            error, "repair repository access and rerun booley doctor"
        )


def _check_git_state(project_root: Path, _pass: Check, _note: Check, _fail: Fail) -> None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        _fail(f"git probe failed: {exc}", "install git and check repository state")
        return
    if result.returncode != 0:
        _fail("not inside a git work tree", "run doctor from the RTL repository")
        return

    _pass("git repository detected")
    _note_if_dirty(project_root, _note)
    _check_git_conflicts(project_root, _pass, _fail)


def _note_if_dirty(project_root: Path, _note: Check) -> None:
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "--ignore-submodules"],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return
    if result.returncode != 0:
        return
    dirty = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if dirty:
        _note(f"git working tree has {len(dirty)} modified file(s)")


def _check_git_conflicts(project_root: Path, _pass: Check, _fail: Fail) -> None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return
    if result.returncode != 0:
        return
    git_dir = Path(result.stdout.strip())
    if not git_dir.is_absolute():
        git_dir = project_root / git_dir
    conflict_markers = {
        "merge": git_dir / "MERGE_HEAD",
        "rebase": git_dir / "rebase-merge",
        "rebase-apply": git_dir / "rebase-apply",
        "cherry-pick": git_dir / "CHERRY_PICK_HEAD",
    }
    active = [name for name, path in conflict_markers.items() if path.exists()]
    if active:
        _fail(f"git operation in progress: {', '.join(active)}", "resolve git state")
    else:
        _pass("no git merge/rebase/cherry-pick in progress")


# Booley-branded scaffolding filenames that must never be committed into a
# target repo. Booley's operational state lives under the gitignored
# `.booley/` dir (minimal-footprint / stealth rule, booley-setup
# SKILL.md); a tracked `*.booley.md` note means a setup agent leaked Booley
# scaffolding into the project's history. Leading `*` makes each git pathspec
# match at any depth (git wildcard pathspecs cross `/`).
_BOOLEY_FOOTPRINT_PATHSPECS = ("*.booley.md", "*.booley.txt", "*.booley.rst")


def _check_repo_footprint(project_root: Path, _pass: Check, _warn: Check) -> None:
    """Warn when Booley-branded scaffolding is committed into the target repo.

    Booley keeps all operational state under the gitignored `.booley/`
    dir, so a tracked `README.booley.md` / integration note means the setup
    agent broke the minimal-footprint rule and littered the project's history
    with Booley scaffolding. Warn (the repo still builds) with a `git rm
    --cached` remedy; notes belong under `.booley/`.
    """
    _warn = _warning_sink(_warn, "project.scaffolding-tracked")
    try:
        result = subprocess.run(
            ["git", "ls-files", "--", *_BOOLEY_FOOTPRINT_PATHSPECS],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return  # not a git repo / git missing — footprint is unknowable, stay quiet
    if result.returncode != 0:
        return
    stray = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if stray:
        shown = ", ".join(stray[:5]) + (", …" if len(stray) > 5 else "")
        _warn(
            f"{len(stray)} Booley scaffolding file(s) committed into the repo "
            f"({shown}) — Booley state belongs under the gitignored "
            ".booley/; move any notes there and `git rm --cached` the "
            "strays (booley-setup SKILL.md: minimal-footprint rule)"
        )
    else:
        _pass("no Booley scaffolding files tracked in the repo")


def _check_custom_endpoints(project_root: Path, _pass: Check, _warn: Warn, _fail: Fail) -> None:
    try:
        from booley.mcp.endpoint_validation import validate_custom_endpoints

        skipped = validate_custom_endpoints(project_root)
    except SourceCheckoutProjectError as exc:
        _fail(
            f"custom endpoint validation failed: {exc}",
            "run Doctor from the Project's workspace, not a Booley source checkout",
        )
        return
    except (ImportError, OSError, ValueError) as exc:
        _fail(
            f"custom endpoint validation failed: {exc}",
            "fix .booley/mcp_tools and the [flows]/[specialists] tables in booley.toml",
        )
        return
    for item in skipped:
        _warning_sink(_warn, "project.custom-endpoint-skipped", subject=item.file)(
            f"custom endpoint {item.file} skipped: {item.reason}", item.fix
        )
    if not skipped:
        _pass("custom endpoints validated")


def _check_disabled_endpoints(project: ProjectAudit, _note: Check) -> None:
    """NOTE the Specialists and custom Flows that ``booley.toml`` turns off.

    Built-in Flows are left out: the Flow audit already prints a line for each.
    Invalid endpoint configuration is reported by the custom-endpoint check instead.
    """
    from booley.mcp.endpoint_config import EndpointConfigError, parse_endpoint_config
    from booley.mcp.registry import BUILTIN_FLOW_PACKAGES, discover_mcp_inventory, filter_mcp_tools

    try:
        specialists, flows = parse_endpoint_config(project.booley_toml)
        inventory = discover_mcp_inventory(project_mcp_tools_dir=project.booley_dir / "mcp_tools")
        enabled = filter_mcp_tools(inventory, specialist_config=specialists, flow_config=flows)
    except EndpointConfigError:
        return
    enabled_names = {info.name for info in enabled}
    disabled = sorted(
        {
            info.name
            for info in inventory
            if info.name not in enabled_names
            and not (info.kind == "flow" and info.name in BUILTIN_FLOW_PACKAGES)
        }
    )
    if disabled:
        _note(f"MCP endpoints disabled in booley.toml: {', '.join(disabled)}")


def _check_agent_backend_health(
    project_root: Path,
    _pass: Check,
    _warn: Check,
    *,
    _note: Check | None = None,
    deep: bool = False,
    authority: ProjectAudit | None = None,
) -> None:
    _warn = _warning_sink(_warn, "agent.backend-health")
    try:
        from booley.config.agent import RetiredAuthError
        from booley.runtime.agent_config import get_backend_config, load_backend_config

        try:
            load_backend_config(project_root)
        except RetiredAuthError:
            # The agent.credential-policy rows already name the value to set.
            (_note or _pass)("worker backend health check skipped - set [agent] auth first")
            return
        cfg = get_backend_config()
        if authority is not None and _sandbox_login_enabled(authority):
            default_cli = cfg.settings.default_cli
            sandbox_sub = _is_sandbox_subscription(
                authority, default_cli, cfg.settings.auth_for(default_cli), sandbox_login=True
            )
            if sandbox_sub and not runtime_context.inside_session_runtime():
                if not deep:
                    (_note or _pass)(
                        f"worker backend ({cfg.active_backend.name}): "
                        "subscription sign-in is checked inside the Sandbox"
                    )
                return
            warning = cfg.active_backend.health_check(sandbox_login=sandbox_sub)
        else:
            warning = cfg.active_backend.health_check()
    except (ImportError, AttributeError, RuntimeError, OSError, ValueError) as exc:
        _warn(f"worker backend health check failed: {exc}")
        return
    if warning:
        _warn(f"worker backend ({cfg.active_backend.name}): {warning}")
    elif not deep:
        note_sink = _note or _pass
        note_sink(
            f"worker backend configured locally: {cfg.active_backend.name}; "
            "provider authorization was not exercised and the CLI was not started "
            "by plain Doctor "
            "(run `booley doctor --deep` for a live check)"
        )


def _check_design_size(project: ProjectAudit, _pass: Check, _note: Check) -> None:
    """Advise when the design is large enough to strain ``--deep`` budgets (F5).

    ``--deep``'s asic/sim smokes can OOM (a big flatten on a memory-tight host)
    or run long. ``_deep_timeout_s`` already raises the wall-clock budget from a
    project's ``timeout_ms``, but nothing says so *before* opting into ``--deep``,
    and a raised timeout does not help an OOM. Set expectations up front instead
    of surfacing a scary spurious FAIL after a 30-minute smoke.

    A NOTE, not a WARN: a big design is a fact about the project, not a defect.
    Nothing here is broken and there is nothing to fix -- the size only sets
    expectations for ``--deep``.
    """
    audit = design_size.analyze_design_size(
        project.project_root, project.booley_dir, _project_target_matrix(project).seed_targets
    )
    label = (
        "Doctor Target filesets"
        if audit.scope is design_size.DesignSizeScope.CONFIGURED_TARGETS
        else "whole-repository estimate"
    )
    files = audit.hdl_files
    loc = audit.lines_of_code
    if audit.exceeds_deep_smoke_budget:
        _note(
            f"large design ({label}: ~{files} HDL files / ~{loc:,} LOC): --deep's smoke "
            "checks may run long or OOM (asic flatten especially). Validate heavy "
            "flows manually with a raised --timeout. For Simulation compiler "
            "progress, raise [flows.sim].build_timeout_ms; for simulator or "
            "standalone-sweep progress, raise timeout_ms. Set the corresponding "
            "[flows.<flow>] knob so --deep honors the larger budget."
        )
    else:
        _pass(
            f"design size ({label}: ~{files} HDL files / ~{loc:,} LOC) within --deep smoke budgets"
        )


def _run_flow_audit(
    project: ProjectAudit,
    flow_runtime: _DoctorFlowRuntime,
    _pass: Check,
    _note: Check,
    _warn: Check,
    _skip: Check,
    _fail: Fail,
    *,
    _diagnostics: Diagnostics,
) -> None:
    """Validate enabled Flows and run Sandbox dry-run smoke checks."""
    _check_design_size(project, _pass, _note)
    rejected_cores = core_tree_inspection.fusesoc_rejected_cores(project.project_root)
    for flow_name in _PLAIN_DOCTOR_FLOWS:
        if not _flow_enabled(project, flow_name):
            _skip(f"{flow_name} disabled in booley.toml")
            continue
        if flow_name == "fpga" and not _fpga_doctor_applicable(project):
            _skip("fpga not applicable - no [flows.fpga] table or marked Doctor Target")
            continue
        _pass(f"{flow_name} executes in the Sandbox")
        # Pre-Sim Commands (ADR 0039): a true observation about healthy config —
        # the lines run inside the Sandbox before every sim run, so their
        # cost and side effects are worth a heads-up in the audit.
        if flow_name == "sim":
            flows_tbl = project.booley_toml.get("flows", {})
            sim_tbl = flows_tbl.get("sim", {}) if isinstance(flows_tbl, dict) else {}
            pre_sim_commands = (
                sim_tbl.get("pre_run_commands") if isinstance(sim_tbl, dict) else None
            )
            if pre_sim_commands:
                _note(
                    f"sim pre_run_commands configured ({len(pre_sim_commands)} "
                    f"line(s)); they run in the Sandbox before "
                    "each sim run (BOOLEY_* env contract)"
                )
        if flow_name == "sim":
            _check_sim_run_cwd(project, _pass, _warn)
        targets = _check_doctor_targets(
            project, flow_name, _fail, _skip=_skip, rejected_cores=rejected_cores
        )
        if not targets:
            continue
        _run_flow_runtime_inspection(
            project, flow_name, targets, flow_runtime=flow_runtime, _diagnostics=_diagnostics
        )
        for target in targets:
            rejected_core = core_tree_inspection.rejected_target_core(
                project.project_root, target, rejected_cores
            )
            if rejected_core is not None:
                _skip(
                    f"{flow_name} dry-run [{target}] skipped - FuseSoC rejects "
                    f"{rejected_core.name}; see the .core schema FAIL under FuseSoC .core checks"
                )
                continue
            outcome = _run_flow_check(
                project,
                flow_name,
                target=target,
                dry_run=True,
                flow_runtime=flow_runtime,
                # The fusesoc roots scan alone can exceed 60s on large repos.
                timeout_s=_configured_timeout_s(project, flow_name, _DRY_RUN_TIMEOUT_S),
            )
            _diagnostics(outcome.report)


def _run_flow_runtime_inspection(
    project: ProjectAudit,
    flow_name: str,
    targets: list[str],
    *,
    flow_runtime: _DoctorFlowRuntime,
    _diagnostics: Diagnostics,
) -> None:
    """Render the Flow's runtime probe: Vivado startup for FPGA, else per-binary checks."""
    request = runtime_reality.FlowRuntimeInspectionRequest(
        flow_name=flow_name,
        targets=tuple(targets),
        project_root=project.project_root,
        sandbox_root=flow_runtime.sandbox_root,
        runtime_available=flow_runtime.available,
        inside_sandbox=flow_runtime.inside,
        sandbox_command=flow_runtime.command,
    )
    if flow_name == "fpga":
        _diagnostics(vivado_startup.inspect_vivado_startup(request))
    else:
        _diagnostics(runtime_reality.inspect_flow_runtime_reality(request))


def _doctor_target_incompatibility(
    target: str, flow_name: str, handle: TargetHandle
) -> tuple[str, str] | None:
    """Return the diagnostic for an invalid Doctor Target/Flow pairing."""
    if flow_name in handle.drivable_by:
        return None
    return (
        f"Target {target!r} selects incompatible Doctor Flow {flow_name!r} "
        f"(CAPI2 flow={handle.flow or '?'}, EDA tool={handle.eda_tool or '?'})",
        f"remove {flow_name!r} from flow_options.booley.doctor or fix the "
        "Target's `flow` and `flow_options.tool` fields",
    )


def _check_doctor_target_compatibility(root: Path, _pass: Check, _fail: Fail) -> None:
    """Validate every explicit Doctor Target/Flow pairing."""
    handles = TargetCatalog.build(root).list()
    selected = 0
    for handle in handles:
        for flow_name in handle.doctor_flows:
            selected += 1
            failure = _doctor_target_incompatibility(handle.name, flow_name, handle)
            if failure:
                _fail(*failure)
    if selected:
        _pass(f"Doctor Target matrix valid: {selected} Target/Flow pair(s)")
    else:
        _pass("Doctor Target matrix is empty")


def _check_sim_target_setup(
    project: ProjectAudit,
    inputs: _CoreAuditInputs,
    _pass: Check,
    _warn: Check,
    _fail: Fail,
    note_sink: Check,
) -> None:
    """Run source-backed setup checks for every simulation Target."""
    for name, ref in sorted(inputs.refs.items()):
        if not flow_can_drive("sim", ref):
            continue
        try:
            sources = inputs.sources_for(name)
        except fusesoc_registry.FuseSocError:
            continue  # malformed CAPI2 is already reported by the schema audit
        explicit = fusesoc_registry.explicit_target_sources(project.project_root, ref)
        inferred = sorted(
            item.path
            for item in inputs.inspection_for(name).inputs
            if item.file_type.lower() in {"cppsource", "csource"}
            and "tb" in item.tags
            and fusesoc_registry.canonical_project_path(project.project_root, item.path)
            not in explicit.tb_files
        )
        if inferred:
            _warning_sink(_warn, "sim.harness-untagged", subject=name)(
                f"sim Target '{name}' untagged C/C++ harness files: {', '.join(inferred)}; add tags:[tb] to their fileset"
            )
        if ref.flow != "sim":
            continue  # preserve legacy setup auditing while still warning on inferred roles
        _check_sim_target_tb_staging(name, explicit, _pass, _fail)
        _check_sim_verdict_setup(
            project,
            project.project_root,
            name,
            ref,
            _pass,
            _warn,
            sources=sources,
            _note=note_sink,
        )


def _enumerate_core_audit_targets(
    root: Path, _pass: Check, _fail: Fail
) -> tuple[TargetCatalog, dict[str, TargetHandle]] | None:
    """Enumerate selectable Targets, reporting structural failures."""
    try:
        catalog = TargetCatalog.build(root)
        handles = catalog.list()
    except FuseSocError as exc:
        _fail(f".core enumeration failed: {exc}", "fix the malformed .core")
        return None
    # The first handle per name; ``core_tree_inspection.inspect_core_security``
    # keeps the same rule over the same cached TargetCatalog snapshot.
    refs: dict[str, TargetHandle] = {}
    for handle in handles:
        refs.setdefault(handle.name, handle)
    if not refs:
        _fail(
            "project has no .core: a resolvable FuseSoC .core Target is a "
            "precondition for every Booley Flow",
            "author a .core (the booley-setup skill's project-config step walks through it)",
        )
    else:
        _pass(f".core Targets enumerated: {', '.join(sorted(refs))}")
    return catalog, refs


@dataclass(frozen=True)
class _CoreAuditContext:
    """Project and reporting sinks shared by one authored-core audit."""

    project: ProjectAudit
    pass_: Check
    warn: Check
    skip: Check
    fail: Fail
    note: Check

    @property
    def root(self) -> Path:
        """Return the audited Project Root."""
        return self.project.project_root


def _check_target_metadata(
    audit: _CoreAuditContext, refs: dict[str, TargetHandle], diagnostics: Diagnostics
) -> None:
    """Check Target declarations that do not need source partitions."""
    _check_doctor_target_compatibility(audit.root, audit.pass_, audit.fail)
    _check_synth_recipe_migrations(refs, audit.warn)
    _check_target_flow_option_defines(audit.root, audit.fail)
    _check_yosys_targets_have_arch(refs, audit.pass_, audit.warn)
    _check_sim_traceable(refs, audit.pass_, audit.warn)
    diagnostics(
        cocotb_target_checks.inspect_cocotb_targets(
            cocotb_target_checks.CocotbTargetRequest(
                tuple(refs.values()), _load_tests_toml_normalized(audit.project)
            )
        )
    )


def _check_target_flow_option_defines(root: Path, _fail: Fail) -> None:
    """FAIL a Doctor-selected Target whose `flow_options` sets `defines`.

    No Flow applies the key, so it would be silently ignored. Presence is
    tested rather than truthiness so an empty value is caught too.
    """
    from booley.core.boundary import as_dict

    for handle in TargetCatalog.build(root).list():
        if not handle.doctor_flows:
            continue
        try:
            document = fusesoc_registry.read_core(handle.core_file)
        except fusesoc_registry.FuseSocError:
            continue  # The owning core audit reports unreadable declarations.
        targets = as_dict(document.get("targets"), default={}) or {}
        target = as_dict(targets.get(handle.name), default={}) or {}
        options = as_dict(target.get("flow_options"), default={}) or {}
        if "defines" in options:
            _fail(
                f"Target {handle.identity!r} sets flow_options.defines, which no Flow applies "
                f"({handle.core_file.name})",
                "delete flow_options.defines and declare each define as a vlogdefine "
                "parameter on the Target",
            )


def _check_synth_recipe_migrations(refs: dict[str, TargetHandle], warn: Check) -> None:
    """Surface recipe fixes even when Sandbox resolution cannot reach the Flow.

    These advisories leave the Flow's existing rejection and exit code intact.
    """
    from booley.core.boundary import as_dict
    from booley.flows.synth.recipe_migrations import retired_option_message

    for name, ref in sorted(refs.items()):
        if not flow_can_drive("synth", ref):
            continue
        try:
            document = fusesoc_registry.read_core(ref.core_file)
        except fusesoc_registry.FuseSocError:
            continue  # The owning core audit reports unreadable declarations.
        targets = as_dict(document.get("targets"), default={}) or {}
        target = as_dict(targets.get(name), default={}) or {}
        options = as_dict(target.get("flow_options"), default={}) or {}
        for key in ("timing_engine", "yosys", "openroad"):
            if key in options:
                _warning_sink(warn, "core.synth-recipe-migration", subject=f"{name}:{key}")(
                    retired_option_message(key, f"Target {name!r} flow_options")
                )


def _check_target_sources(
    audit: _CoreAuditContext, refs: dict[str, TargetHandle], inputs: _CoreAuditInputs
) -> None:
    """Run Target checks that share source partitions."""
    _check_sim_target_setup(audit.project, inputs, audit.pass_, audit.warn, audit.fail, audit.note)
    _check_icarus_sv_language_mode(
        refs,
        audit.pass_,
        audit.warn,
        audit.fail,
        _note=audit.note,
        selected_targets=set(_project_target_matrix(audit.project).seed_targets) or None,
        inputs=inputs,
    )
    _check_toplevel_interface_ports(audit.root, refs, audit.pass_, audit.warn, inputs=inputs)
    _check_sim_dump_declared(audit.root, refs, audit.pass_, audit.warn, inputs=inputs)
    _check_sim_copyto_collisions(audit.root, refs, inputs, audit.warn)
    _check_stale_sim_outputs(audit, refs, inputs)


def _check_sim_copyto_collisions(
    root: Path, refs: dict[str, TargetHandle], inputs: _CoreAuditInputs, warn: Check
) -> None:
    """Warn about declared inputs that would conflict at a usable literal run cwd."""
    from booley.flows.sim.execution import literal_run_cwd_problem
    from booley.flows.sim.runtime_inputs import (
        RuntimeInputError,
        destination_parent_conflict,
        iter_runtime_inputs,
        runtime_input_matches,
        safe_runtime_relative,
    )

    configured = resolve_run_cwd(root)
    try:
        if parse_run_cwd_template(configured) or literal_run_cwd_problem(root) is not None:
            return
        run = (root / configured).absolute()
    except (ValueError, OSError):
        return  # Configuration and cwd audits own unusable run directories.
    for name, ref in sorted(refs.items()):
        if not flow_can_drive("sim", ref):
            continue
        try:
            declarations = inputs.inspection_for(name).inputs
        except (fusesoc_registry.FuseSocError, OSError):
            continue  # Source diagnostics own unavailable inspections.
        for item, copyto in iter_runtime_inputs(declarations):
            source = root / item.path
            try:
                relative = safe_runtime_relative(copyto)
                destination = run / relative
                conflict = destination_parent_conflict(run, relative)
                if not conflict and (
                    not source.is_file()
                    or not (destination.exists() or destination.is_symlink())
                    or runtime_input_matches(source, destination)
                ):
                    continue
            except (RuntimeInputError, OSError):
                continue  # Missing/generated/unreadable inputs cannot be compared.
            _warning_sink(warn, "sim.runtime-input-collision", subject=f"{name}:{destination}")(
                f"sim Target {name!r}: copyto source {source} conflicts with {destination}"
                + (f": {conflict}" if conflict else ""),
                "Rename the copyto destination, remove the checked-in copy, or choose a "
                "literal run_cwd without the collision.",
            )


def _sim_target_inputs(
    refs: dict[str, TargetHandle], inputs: _CoreAuditInputs
) -> Iterator[tuple[TargetInput, ...]]:
    """Yield the declared inputs of each sim Target Doctor can inspect."""
    for name, ref in sorted(refs.items()):
        if not flow_can_drive("sim", ref):
            continue
        try:
            yield inputs.inspection_for(name).inputs
        except (fusesoc_registry.FuseSocError, OSError):
            continue  # Source diagnostics own unavailable inspections.


def _main_dump_names(
    root: Path, refs: dict[str, TargetHandle], inputs: _CoreAuditInputs
) -> Iterator[str]:
    """Yield the dump names the owned Verilator C++ mains open."""
    for name, _ref in _owned_main_verilator_sims(refs):
        try:
            yield from sim_dump.owned_main_dump_literals(root, inputs.inspection_for(name))
        except (fusesoc_registry.FuseSocError, OSError):
            continue  # Source diagnostics own unavailable inspections.


def _check_stale_sim_outputs(
    audit: _CoreAuditContext, refs: dict[str, TargetHandle], inputs: _CoreAuditInputs
) -> None:
    """Under ``sim-run-view``, name the untracked top-level outputs that can be deleted.

    Silent unless runs use their own run directory, and when no such file exists.
    """
    from booley.flows.sim.execution import stale_top_level_outputs

    try:
        stale = stale_top_level_outputs(
            audit.root,
            _sim_target_inputs(refs, inputs),
            _main_dump_names(audit.root, refs, inputs),
            sim_dump.glob_covers,
        )
    except RuntimeError as exc:
        audit.skip(f"stale simulation output check skipped - {exc}")
        return
    if not stale:
        return
    # A file name that is not valid UTF-8 must still print.
    listed = ", ".join(
        os.fsencode(name).decode("utf-8", "backslashreplace") for name in sorted(stale)
    )
    _warning_sink(audit.warn, "sim.stale-output")(
        "the Project Root holds simulation outputs that no run writes or reads since "
        f"sim-run-view runs each attempt in its own run directory: {listed}",
        "delete them: they can be deleted since Git does not track them",
    )


def _run_core_audit(
    project: ProjectAudit,
    _pass: Check,
    _warn: Check,
    _skip: Check,
    _fail: Fail,
    *,
    _diagnostics: Diagnostics,
    _note: Check | None = None,
) -> None:
    """Coordinate the structural, security, and metadata core audits."""
    audit = _CoreAuditContext(project, _pass, _warn, _skip, _fail, _note or _pass)
    _diagnostics(
        core_tree_inspection.inspect_core_tree(
            core_tree_inspection.CoreTreeInspectionRequest(
                project.project_root, _project_target_matrix(project).seed_targets
            )
        )
    )
    catalog_and_refs = _enumerate_core_audit_targets(audit.root, _pass, _fail)
    if catalog_and_refs is None:
        return
    catalog, refs = catalog_and_refs
    if refs:
        inputs = _CoreAuditInputs(catalog, refs)
        _check_target_metadata(audit, refs, _diagnostics)
        _check_target_sources(audit, refs, inputs)
        _diagnostics(
            core_repository_hygiene.inspect_core_repository_hygiene(
                core_repository_hygiene.CoreRepositoryHygieneRequest(project.project_root)
            )
        )
    _diagnostics(
        core_tree_inspection.inspect_core_security(
            core_tree_inspection.CoreSecurityInspectionRequest(
                project.project_root, tuple(_project_write_scope(project.project_root))
            )
        )
    )
    _diagnostics(
        target_test_plan_inspection.inspect_target_test_plans(
            TargetTestPlanInspectionRequest(project.project_root, project.booley_dir)
        )
    )
    _diagnostics(pi.inspect_native_dependencies(_native_dependency_request(project)))


def _check_sim_target_tb_staging(
    name: str, sources: fusesoc_registry.CoreSources, _pass: Check, _fail: Fail
) -> None:
    """Fail a sim Target whose staged fileset carries no usable testbench.

    Two shapes of the same defect — a sim Target that cannot produce a
    verdict, caught at setup time instead of as a runtime error blamed on
    the design:

    - files staged but none tagged ``tags:[tb]`` (ADR 0022 dec 13): Source
      Isolation would mis-classify the TB as RTL (the Mutation Flow would
      mutate it).
    - ZERO files staged at all: the untagged-TB predicate needs RTL files to
      fire, so a sim Target whose filesets list stages nothing (e.g. the tb
      fileset dropped from ``filesets:``) slipped past it and died at run
      time with a toplevel-not-found error pointing at the design.
    """
    if sources.rtl_source_files and not sources.tb_files:
        _fail(
            f"sim Target '{name}' has files but none tagged tags:[tb]",
            "tag the testbench fileset tags:[tb] so Source Isolation can partition RTL vs TB",
        )
    elif not sources.tb_files:
        _fail(
            f"sim Target '{name}' stages zero files — no testbench "
            "(or design) ever reaches the simulator",
            "list the rtl + tb filesets in the Target's filesets: "
            "entry (the tb fileset tagged tags:[tb])",
        )
    else:
        _pass(f"sim Target '{name}' TB fileset tagged")


def _sim_pass_sentinels(project: ProjectAudit) -> tuple[list[str], bool]:
    """Return configured verdict sentinels and whether they were explicit."""
    flows = project.booley_toml.get("flows", {})
    sim_cfg = flows.get("sim", {}) if isinstance(flows, dict) else {}
    sentinels = [str(s) for s in (sim_cfg.get("pass_sentinels") or [])] or ["[SIM_RESULT] PASSED"]
    configured = isinstance(sim_cfg, dict) and bool(sim_cfg.get("pass_sentinels"))
    return sentinels, configured


def _tb_emits_sentinel(root: Path, tb_files: tuple[str, ...], sentinels: list[str]) -> bool:
    """Return whether any readable TB source contains a verdict sentinel."""
    for rel in tb_files:
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(sentinel in text for sentinel in sentinels):
            return True
    return False


def _warn_missing_sim_sentinel(
    name: str, tb_files: tuple[str, ...], shown: str, _warn: Check
) -> None:
    """Explain the correct sentinel remedy for HDL and Python testbenches."""
    emit = _warning_sink(_warn, "sim.pass-sentinel-missing", subject=name)
    if any(Path(rel).suffix == ".py" for rel in tb_files):
        emit(
            f"sim Target '{name}' TB emits no configured pass sentinel ({shown}) "
            "and its TB fileset is Python — for a cocotb TB declare "
            "flow_options.cocotb_module on the Target so the verdict "
            "comes from results.xml; $display sentinels only apply to SV TBs"
        )
        return
    emit(
        f"sim Target '{name}' TB emits no configured pass sentinel ({shown}) "
        "— a passing run will read as INCONCLUSIVE; add a $display sentinel "
        "(refs/sim_result_sentinel.sv) or set [flows.sim].pass_sentinels"
    )


def _check_sim_verdict_setup(
    project: ProjectAudit,
    root: Path,
    name: str,
    ref: TargetRef | TargetHandle,
    _pass: Check,
    _warn: Check,
    *,
    sources: fusesoc_registry.CoreSources,
    _note: Check | None = None,
) -> None:
    """Check that a non-cocotb simulation TB can emit a pass verdict."""
    if ref.cocotb_module:
        return
    sentinels, configured = _sim_pass_sentinels(project)
    tb_files = sources.tb_files
    if not tb_files:
        return  # the untagged-TB check already covered "sim Target has no TB"
    if _tb_emits_sentinel(root, tb_files, sentinels):
        _pass(f"sim Target '{name}' TB emits a recognized pass sentinel")
        return
    shown = ", ".join(repr(sentinel) for sentinel in sentinels)
    if configured:
        (_note or _pass)(
            f"sim Target '{name}' uses explicitly configured pass sentinel(s) ({shown}); "
            "none appears literally in its tagged TB sources, so validate the runtime "
            "producer with this Target's simulation"
        )
        return
    _warn_missing_sim_sentinel(name, tb_files, shown, _warn)


def _check_yosys_targets_have_arch(refs: dict, _pass: Check, _warn: Check) -> None:
    """Warn when a Yosys synth Target omits the mandatory ``flow_options.arch``.

    edalize's Yosys backend requires an ``arch`` option (it selects the
    ``synth_<arch>`` pass); a ``.core`` that drops it is valid CAPI2 and passes
    enumeration, then fails only at ``--deep`` resolution with the opaque
    ``yosys requires tool option 'arch'``. A warn (not fail): the ``.core`` is
    structurally sound and Booley's own synth script overrides the pass, but the
    field must be present for edalize to configure. Reads flow_options host-side.
    """
    yosys_targets = [
        (name, ref)
        for name, ref in sorted(refs.items())
        if (ref.eda_tool or "").lower() == "yosys"
    ]
    if not yosys_targets:
        return
    for name, ref in yosys_targets:
        try:
            doc = fusesoc_registry.read_core(ref.core_file)
        except fusesoc_registry.FuseSocError:
            continue
        arch = fusesoc_registry.core_target_flow_option(doc, name, "arch")
        if arch:
            _pass(f"synth Target '{name}' (yosys) declares flow_options.arch")
        else:
            _warning_sink(_warn, "core.yosys-arch-missing", subject=name)(
                f"synth Target '{name}' (yosys) has no flow_options.arch — "
                "edalize's yosys backend requires it and --deep resolution will "
                "fail with \"yosys requires tool option 'arch'\"; add e.g. "
                "flow_options: {tool: yosys, arch: xilinx}"
            )


# iverilog language-generation flags that enable SystemVerilog parsing.
# iverilog's DEFAULT generation is IEEE1364-2005 (plain Verilog), so a .sv
# fileset compiled without one of these dies on the first `logic`/`always_ff`
# with a bare syntax error that reads like a design bug — a staging defect
# that has manufactured whole benchmark failures. -g2012 is the one Booley
# recommends; the older SV-enabling spellings are accepted so a working .core
# is not nagged into churn.
_ICARUS_SV_FLAGS = frozenset({"-g2005-sv", "-g2009", "-g2012"})


def _icarus_sv_flag_state(
    name: str, ref: TargetRef | TargetHandle, sources: fusesoc_registry.CoreSources
) -> bool | None:
    """Return SV-flag presence, or ``None`` when the check does not apply."""
    has_sv = any(
        str(path).lower().endswith(".sv")
        for path in (*sources.rtl_source_files, *sources.tb_files)
    )
    if not has_sv:
        return None
    try:
        doc = fusesoc_registry.read_core(ref.core_file)
    except fusesoc_registry.FuseSocError:
        return None
    options = fusesoc_registry.core_target_flow_option(doc, name, "iverilog_options")
    flags = {str(option) for option in options} if isinstance(options, list) else set()
    return bool(flags & _ICARUS_SV_FLAGS)


def _report_missing_icarus_sv_flag(
    name: str,
    ref: TargetRef | TargetHandle,
    selected_targets: set[str] | None,
    _note: Check,
    _warn: Check,
    _fail: Fail,
) -> None:
    """Report a missing Icarus SV flag at Target-appropriate severity."""
    message = (
        f"Target '{name}': SV sources with Icarus but iverilog_options "
        "missing -g2012 — iverilog defaults to Verilog-2005 and rejects "
        "SystemVerilog syntax (`logic`, `always_ff`) at compile"
    )
    fix = f"add iverilog_options: [-g2012] to the Target's flow_options in {ref.core_file.name}"
    qualified = f"{ref.vlnv}#{name}"
    selected = (
        selected_targets is None or name in selected_targets or qualified in selected_targets
    )
    if not selected:
        _note(
            f"{message} — this Target is not selected by the project, so modernizing it is optional"
        )
    elif ref.flow == "sim":
        _fail(message, fix)
    else:
        _warning_sink(_warn, "core.icarus-sv-mode-missing", subject=name)(f"{message}; fix: {fix}")


def _check_icarus_sv_language_mode(
    refs: dict,
    _pass: Check,
    _warn: Check,
    _fail: Fail,
    *,
    _note: Check | None = None,
    selected_targets: set[str] | None = None,
    inputs: _CoreAuditInputs,
) -> None:
    """Flag Icarus Targets whose SystemVerilog sources lack an SV flag."""
    icarus_targets = [
        (name, ref)
        for name, ref in sorted(refs.items())
        if (ref.eda_tool or "").lower() == "icarus"
    ]
    if not icarus_targets:
        return
    for name, ref in icarus_targets:
        try:
            sources = inputs.sources_for(name)
        except fusesoc_registry.FuseSocError:
            continue  # an unresolvable Target is enumeration's to report
        flag_state = _icarus_sv_flag_state(name, ref, sources)
        if flag_state is None:
            continue
        if flag_state:
            _pass(f"Target '{name}' (icarus) declares an SV language flag for its .sv sources")
            continue
        _report_missing_icarus_sv_flag(name, ref, selected_targets, _note or _pass, _warn, _fail)


# Verilator's own build-a-binary entry points: both generate the vanilla auto
# main (`traceEverOn(true)` but no tracer object), so `sim --trace` has
# nothing to hook. A trace-capable Verilator sim Target instead ships a cppSource
# `--exe` main that opens the VCD or FST tracer matching its authored options —
# so the presence of either flag is the definitive "cannot trace" signal.
_VERILATOR_AUTO_MAIN_FLAGS = frozenset({"--main", "--binary"})


def _check_sim_traceable(refs: dict, _pass: Check, _warn: Check) -> None:
    """Warn when a Verilator sim Target cannot produce a waveform under --trace.

    Booley traces a Verilator Target through a launcher option patch. It
    preserves an authored VCD/FST recipe, or injects VCD tracing when no format
    is authored, and never *synthesises* a tracer. A Target built with Verilator's
    auto ``--main`` (or ``--binary``) has no C++ main to construct a
    ``VerilatedVcdC`` or ``VerilatedFstC``, so the trace option hooks into nothing: the
    run produces no usable waveform (typically a bare ~443-byte FST header with
    **0 signals**), and a run that would otherwise pass is reported inconclusive
    (exit 1; an Error, exit 2, if the trace pipeline stalls) — a trap that
    otherwise surfaces only on the first trace run. The
    remedy is the convention traceable sim Targets already follow: a committed
    ``cppSource`` ``--exe`` main that opens the matching tracer and honors
    ``+trace``/``+tracefile=<file>`` (or the project's declared
    ``[flows.sim].trace_args``), and drop ``--main``/``--binary``.

    Verilator-only by design: for Icarus/Xcelium/VCS the traced build
    *auto-supplies* the ``booley_vcd_dump`` module from Booley's ``refs/`` when
    the design lacks it (:func:`booley.flows.sim.trace_patch.trace_option_patch`),
    so those EDA tools self-heal — a pre-flight check earns nothing there. The
    findings are aggregated into a single WARN: a project with many untraced unit
    TBs (each independently fixable) should not spray one WARN per Target and
    train the reader to ignore the tier.
    """
    verilator_sims = [
        (name, ref)
        for name, ref in sorted(refs.items())
        if ref.flow == "sim" and (ref.eda_tool or "").lower() == "verilator"
    ]
    if not verilator_sims:
        return
    non_traceable: list[str] = []
    traceable = 0
    for name, ref in verilator_sims:
        try:
            doc = fusesoc_registry.read_core(ref.core_file)
        except fusesoc_registry.FuseSocError:
            continue  # a malformed .core is the .core-schema check's to report
        opts = fusesoc_registry.core_target_flow_option(doc, name, "verilator_options") or []
        if {str(o) for o in opts} & _VERILATOR_AUTO_MAIN_FLAGS:
            non_traceable.append(name)
        else:
            traceable += 1
    if traceable:
        _pass(f"{traceable} Verilator sim Target(s) trace-capable (own a --exe main)")
    if non_traceable:
        offending = ", ".join(sorted(non_traceable))
        _warning_sink(_warn, "sim.trace-unavailable", subject=offending)(
            f"Verilator sim Target(s) cannot trace: {offending} — they build with "
            "Verilator's auto --main/--binary, which has no tracer for "
            "`sim --trace` to hook, so a traced run produces no usable waveform: "
            "one that would otherwise pass ends inconclusive (exit 1), or as an "
            "Error (exit 2) if the trace pipeline stalls. Give each "
            "a cppSource --exe main that opens the matching VCD/FST tracer and "
            "handles Booley's +trace and +tracefile=<file> arguments (or declare "
            "[flows.sim].trace_args for the options your main accepts), and drop "
            "--main/--binary from verilator_options (mirror a traceable sim Target's "
            "tb_cpp fileset)."
        )


def _owned_main_verilator_sims(refs: dict) -> list[tuple[str, TargetHandle]]:
    """Verilator sim Targets that own their C++ ``main()`` (no auto ``--main``)."""
    owned: list[tuple[str, TargetHandle]] = []
    for name, ref in sorted(refs.items()):
        if ref.flow != "sim" or (ref.eda_tool or "").lower() != "verilator":
            continue
        try:
            doc = fusesoc_registry.read_core(ref.core_file)
        except fusesoc_registry.FuseSocError:
            continue  # a malformed .core is the .core-schema check's to report
        opts = fusesoc_registry.core_target_flow_option(doc, name, "verilator_options") or []
        if not {str(o) for o in opts} & _VERILATOR_AUTO_MAIN_FLAGS:
            owned.append((name, ref))
    return owned


def _check_sim_dump_declared(
    root: Path, refs: dict, _pass: Check, _warn: Check, *, inputs: _CoreAuditInputs
) -> None:
    """Warn when an owned C++ main's hardcoded dump is not in ``trace_files``.

    ``sim --trace`` adopts a Verilator owned-main dump only when
    ``[flows.sim].trace_files`` declares it (the trace patch adds no dump module for
    Verilator), so an undeclared ``tfp->open("sim.vcd")`` makes every traced run
    inconclusive. The C++ sources are scanned textually
    (:mod:`booley.harness.doctor_sim_dump`): a non-literal open, a macro or a
    generated source yields silence, never a false WARN. Targets built with
    ``--main``/``--binary`` own no ``main()`` and are the ``sim.trace-unavailable``
    check's business. A file that mentions a Verilator tracer *and* unrelatedly
    ``.open("x.vcd")``s something is an accepted false positive.
    """
    candidates = _owned_main_verilator_sims(refs)
    if not candidates:
        return
    patterns = resolve_trace_files(root)
    run_cwd = resolve_run_cwd(root)
    is_template = bool(_safe_run_cwd_fields(run_cwd))
    undeclared: dict[str, list[str]] = {}
    scanned = 0
    for name, _ref in candidates:
        try:
            literals = sim_dump.owned_main_dump_literals(root, inputs.inspection_for(name))
        except (fusesoc_registry.FuseSocError, OSError):
            continue
        if not literals:
            continue
        scanned += 1
        missing = [
            literal
            for literal in literals
            if not sim_dump.literal_is_declared(
                literal,
                patterns,
                project_root=root,
                run_cwd=run_cwd,
                run_cwd_is_template=is_template,
            )
        ]
        if missing:
            undeclared[name] = missing
    if undeclared:
        _warn_undeclared_dumps(_warn, undeclared, patterns)
    elif scanned:
        _pass(
            f"{scanned} Verilator sim Target(s) declare their C++ main's dump "
            "in [flows.sim].trace_files"
        )


def _safe_run_cwd_fields(run_cwd: str) -> tuple[str, ...]:
    """Return ``run_cwd`` placeholders; an invalid template counts as none."""
    try:
        return parse_run_cwd_template(run_cwd)
    except ValueError:
        return ()


def _warn_undeclared_dumps(
    warn_sink: Check, undeclared: dict[str, list[str]], patterns: list[str]
) -> None:
    """Emit the single aggregated ``sim.trace-dump-undeclared`` WARN."""
    detail = "; ".join(
        f"{name} opens {', '.join(lits)}" for name, lits in sorted(undeclared.items())
    )
    literals = sorted({lit for lits in undeclared.values() for lit in lits})
    _warning_sink(warn_sink, "sim.trace-dump-undeclared", subject=", ".join(sorted(undeclared)))(
        f"Verilator sim Target(s) write a waveform that [flows.sim].trace_files does "
        f"not declare ({detail}) — `sim --trace` cannot adopt it, so traced runs "
        "come back inconclusive",
        sim_dump.trace_files_fix(patterns, literals),
    )


# A SystemVerilog interface port on a module's port list, e.g.
#     taxi_axis_if.snk  s_axis_tx,
# The `<type>.<modport> <name>` shape is unambiguous — no other port syntax has
# a dot in the type position — so matching it is safe. A *bare* interface port
# (`taxi_axis_if s_axis_tx`) is deliberately NOT matched: it is textually
# identical to an ordinary user-defined-type port (`my_pkg_t cfg`), and a check
# that cried wolf on every typed port would be worse than no check.
_IFACE_PORT_RE = re.compile(
    r"^\s*(?P<iface>[A-Za-z_]\w*)\.(?P<modport>[A-Za-z_]\w*)\s+(?P<port>[A-Za-z_]\w*)\s*(?:,|\)|$)",
    re.MULTILINE,
)

# Line comments are stripped before the header scan so a commented-out example
# port (or a `// foo.bar baz` note) cannot fabricate a finding.
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")


def _module_header(text: str, module: str) -> str:
    """The ``module <module> ... ;`` header (params + port list), or ``""``.

    Everything from the module keyword to the first ``;`` — which, for a module
    declaration, is exactly the end of the ANSI port list.
    """
    stripped = _LINE_COMMENT_RE.sub("", text)
    m = re.search(rf"\bmodule\s+{re.escape(module)}\b", stripped)
    if not m:
        return ""
    end = stripped.find(";", m.end())
    return stripped[m.start() : end if end != -1 else len(stripped)]


def _interface_ports(
    root: Path, sources: fusesoc_registry.CoreSources, toplevel: str
) -> list[str] | None:
    """Interface ports on *toplevel*, or ``None`` if its source can't be read.

    ``None`` (source not found / unreadable) and ``[]`` (found, no interface
    ports) are deliberately distinct: only the latter is worth a PASS.
    """
    for rel in sources.rtl_source_files:
        path = root / rel
        if path.suffix.lower() not in _HDL_SUFFIXES:
            continue
        try:
            header = _module_header(path.read_text(encoding="utf-8", errors="replace"), toplevel)
        except OSError:
            continue
        if not header:
            continue  # this file doesn't declare the toplevel
        return [
            f"{m.group('iface')}.{m.group('modport')} {m.group('port')}"
            for m in _IFACE_PORT_RE.finditer(header)
        ]
    return None


def _target_interface_ports(
    root: Path, inputs: _CoreAuditInputs, name: str, ref: TargetRef | TargetHandle
) -> tuple[str, list[str]] | None:
    """Return an auditable Target's toplevel and interface ports."""
    try:
        doc = fusesoc_registry.read_core(ref.core_file)
    except fusesoc_registry.FuseSocError:
        return None
    toplevel = fusesoc_registry.core_target_toplevel(doc, name)
    if not toplevel:
        return None
    try:
        sources = inputs.sources_for(name)
    except (fusesoc_registry.FuseSocError, OSError):
        return None
    ports = _interface_ports(root, sources, toplevel)
    return None if ports is None else (toplevel, ports)


def _check_toplevel_interface_ports(
    root: Path, refs: dict, _pass: Check, _warn: Check, *, inputs: _CoreAuditInputs
) -> None:
    """Warn when a lint/synth toplevel cannot elaborate without interfaces."""
    for name, ref in sorted(refs.items()):
        if ref.flow == "sim":
            continue
        target_ports = _target_interface_ports(root, inputs, name, ref)
        if target_ports is None:
            continue
        toplevel, ports = target_ports
        if not ports:
            _pass(f"{ref.flow} Target '{name}' toplevel '{toplevel}' elaborates standalone")
            continue
        shown = ", ".join(ports[:3]) + (f", +{len(ports) - 3} more" if len(ports) > 3 else "")
        _warning_sink(_warn, "core.interface-toplevel", subject=name)(
            f"{ref.flow} Target '{name}' toplevel '{toplevel}' has SystemVerilog "
            f"interface ports ({shown}) — it cannot be elaborated standalone, so "
            f"{ref.flow} will fail on an interface parameter mismatch, not on a "
            "real defect in the RTL",
            "point this Target at a flat-port wrapper: a thin module that "
            "instantiates the interfaces with real parameters, instantiates the "
            "toplevel, and exposes plain signal ports of its own",
        )


def _git_output(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    """Run one read-only git command; None when git is missing or times out."""
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=15, check=False
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return None


def _literal_sim_run_cwd(project: ProjectAudit) -> str | None:
    """Return the configured literal sim ``run_cwd``; None when unset, ``.``, or templated."""
    flows = project.booley_toml.get("flows", {})
    sim = config_section(flows, "sim") if isinstance(flows, dict) else {}
    configured = str(sim.get("run_cwd") or ".")
    if configured == ".":
        return None
    try:
        # Templated values are Booley-owned; an invalid template is rejected by planning.
        return None if parse_run_cwd_template(configured) else configured
    except ValueError:
        return None


def _check_sim_run_cwd(project: ProjectAudit, _pass: Check, _warn: Check) -> None:
    """Warn when a literal ``[flows.sim].run_cwd`` will be missing at run time.

    Booley never creates a literal ``run_cwd`` (docs/user/FLOW-SIM.md), so it must
    exist in every checkout and Goal worktree. That means a real directory that
    holds at least one *committed* file: an empty directory, a gitignored one, or
    one whose placeholder is only staged vanishes in a fresh checkout. Unset,
    ``.``, and templated values (Booley-owned) are not checked.
    """
    configured = _literal_sim_run_cwd(project)
    if configured is None:
        return
    from booley.flows.sim.execution import literal_run_cwd_problem

    path = (project.project_root / configured).absolute()
    problem = literal_run_cwd_problem(project.project_root)
    if problem is not None:
        _warning_sink(_warn, "sim.run-cwd-missing", subject=configured)(
            problem, LITERAL_RUN_CWD_REMEDY
        )
        return
    if not path.resolve().is_relative_to(project.project_root.resolve()):
        _pass(f"sim run_cwd {configured} is outside the checkout (shared by every worktree)")
        return
    inside = _git_output(["rev-parse", "--is-inside-work-tree"], path)
    if inside is None or inside.returncode != 0:
        return  # not in a repository: tracking is unknowable, stay quiet
    # The committed tree (not the index): a staged-only placeholder does not count.
    # git resolves the innermost repository that owns the directory.
    tree = _git_output(["ls-tree", "-r", "--name-only", "HEAD", "--", "."], path)
    if tree is None or tree.returncode != 0 or not tree.stdout.strip():
        _warning_sink(_warn, "sim.run-cwd-untracked", subject=configured)(
            f"sim run_cwd {configured} exists but contains no committed file "
            "(gitignored, untracked, or only staged), so it will be missing in a "
            "fresh checkout or worktree",
            LITERAL_RUN_CWD_REMEDY,
        )
        return
    _pass(f"sim run_cwd {configured} is committed")


def _project_write_scope(root: Path) -> list[str]:
    """The agent's project-wide writable Scope as glob patterns (category dirs).

    Doctor has no Goal-specific Scope, so the ``.core`` security audit treats the union
    of the writable category dirs (``rtl/``, ``tb/``, …) as the agent's Scope: an
    imperative ``.core`` script under one of them is agent-mutable, hence not
    confined (decision 21). A script under, say, ``scripts/`` is out-of-Scope and
    passes.
    """
    dirs: set[str] = set()
    try:
        category_dirs = get_category_dirs(root)
    except fusesoc_registry.FuseSocError:
        # No .core at all — the core audit already hard-FAILs that (ADR
        # 0039); don't crash the audit deriving a Scope from nothing.
        return []
    for prefixes in category_dirs.values():
        for prefix in prefixes:
            if prefix.endswith(("/", "\\")):
                stem = prefix.rstrip("/\\")
                dirs.add(f"{stem}/*")
            else:
                dirs.add(prefix)
    return sorted(dirs)


def _load_tests_toml_normalized(project: ProjectAudit) -> dict[str, dict]:
    """The normalized tests.toml sections, or empty when absent/invalid.

    Invalidity is reported by ``target_test_plan_inspection``, not this reader — the
    cocotb owner's request just degrades to the no-tests view.
    """
    tests_path = project.booley_dir / "tests.toml"
    if not tests_path.exists():
        return {}
    try:
        with tests_path.open("rb") as f:
            return normalize_tests_toml(tomllib.load(f))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return {}


def _native_dependency_sources(project: ProjectAudit) -> list[str]:
    """Collect selected compile inputs from both source roles for native scanning."""
    seeds = _project_target_matrix(project).seed_targets
    if not seeds:
        return []
    sources: list[str] = []
    try:
        catalog = TargetCatalog.build(project.project_root)
    except FuseSocError:
        return []
    for token in seeds:
        try:
            sources.extend(
                item.path
                for item in catalog.inspect(catalog.select(token)).inputs
                if not item.is_include
            )
        except FuseSocError:
            continue  # an unresolvable Target is already reported elsewhere
    return sources


def _native_dependency_request(project: ProjectAudit) -> pi.NativeDependencyRequest:
    """Build the Project image owner's request from Doctor's selected Targets."""
    return pi.NativeDependencyRequest(
        project_root=project.project_root,
        sources=tuple(_native_dependency_sources(project)),
        dockerfile=project.common_booley_dir / "docker" / "Dockerfile",
    )


def _run_deep_checks(
    project: ProjectAudit,
    flow_runtime: _DoctorFlowRuntime,
    _pass: Check,
    _warn: Check,
    _skip: Check,
    _fail: Fail,
    *,
    _diagnostics: Diagnostics,
    completeness: doctor_deep.DeepCheckTracker | None = None,
) -> None:
    """Run the real EDA smoke matrix selected by ``.core`` metadata."""
    tracker = completeness or doctor_deep.DeepCheckTracker()
    for flow_name in _DEEP_DOCTOR_FLOWS:
        if not _flow_enabled(project, flow_name):
            _skip(f"{flow_name} deep check skipped - disabled")
            continue
        if flow_name == "fpga" and not _fpga_doctor_applicable(project):
            continue
        targets = _doctor_targets(project, flow_name)
        if not targets:
            tracker.require(f"{flow_name}.doctor-targets")
            _skip(f"{flow_name} deep check skipped - no Doctor Target selected")
            continue
        timeout_s = _deep_timeout_s(project, flow_name)
        for target in targets:
            _announce_long_check(
                f"{flow_name} deep check [{target}]",
                f"real EDA run; timeout {format_duration(timeout_s)}",
            )
            identifier = f"{flow_name}.smoke.{hashlib.sha256(target.encode()).hexdigest()[:16]}"
            tracker.require(identifier)
            outcome = _run_flow_check(
                project,
                flow_name,
                target=target,
                dry_run=False,
                flow_runtime=flow_runtime,
                timeout_s=timeout_s,
            )
            _diagnostics(outcome.report)
            tracker.completed(identifier, outcome.completed)
    _run_selftest_checks(project, flow_runtime, _pass, _warn, _skip, _fail, completeness=tracker)


@dataclass(frozen=True)
class _SelftestCase:
    """One convention-resolved Flow invocation used by Doctor's fail-path proof."""

    target: str
    test: str | None
    display: str


@dataclass(frozen=True)
class _SelftestPlan:
    """The known-good and known-bad invocations for one verification Flow."""

    good: _SelftestCase
    bad: _SelftestCase


def _warn_unvalidated_selftest(flow_name: str, _warn: Check) -> None:
    """Explain the missing conventional fixture for one enabled Flow."""
    if flow_name == "sim":
        requirement = "add at least one file beneath .booley/selftest/sim/bad-overlay/"
    else:
        requirement = (
            f"add a known-bad Target named {_LINT_SELFTEST_BAD_TARGET!r} in a dedicated "
            ".core with booley.doctor_selftest metadata"
        )
    _warning_sink(_warn, "flow.fail-path-unvalidated", subject=flow_name)(
        f"{flow_name} fail-path unvalidated - {requirement} so --deep proves a "
        "known-bad grades as a failure (not a false pass). The setup agent authors "
        f"the known-bad fixture. {_SELFTEST_FOOTPRINT_NOTE[flow_name]} "
        "A waiver stops this warning counting as a problem but doesn't make deep "
        f"checks current: deep Doctor stays due until {flow_name} has its known-bad "
        "fixture, so both its good and bad self-tests run."
    )


def _selftest_plan(project: ProjectAudit, flow_name: str, _warn: Check) -> _SelftestPlan | None:
    """Resolve conventional good/bad cases, or warn when the fixture is absent."""
    targets = _doctor_targets(project, flow_name)
    if not targets:
        return None  # The ordinary Flow target check owns this configuration failure.
    target = targets[0]
    if flow_name == "sim":
        if not selftest_overlay.has_bad_overlay(project.booley_dir, flow_name):
            _warn_unvalidated_selftest(flow_name, _warn)
            return None
        test = _first_smoke_test(project, target)
        display = test or target
        return _SelftestPlan(
            good=_SelftestCase(target, test, display),
            bad=_SelftestCase(target, test, f"{display} + bad overlay"),
        )
    previous_kind = os.environ.get(selftest_overlay.INTERNAL_KIND_ENV)
    os.environ[selftest_overlay.INTERNAL_KIND_ENV] = selftest_overlay.BAD_KIND
    try:
        bad_handle = TargetCatalog.build(project.project_root).select(_LINT_SELFTEST_BAD_TARGET)
    except FuseSocError:
        _warn_unvalidated_selftest(flow_name, _warn)
        return None
    finally:
        if previous_kind is None:
            os.environ.pop(selftest_overlay.INTERNAL_KIND_ENV, None)
        else:
            os.environ[selftest_overlay.INTERNAL_KIND_ENV] = previous_kind
    if not bad_handle.doctor_private:
        _warn_unvalidated_selftest(flow_name, _warn)
        return None
    return _SelftestPlan(
        good=_SelftestCase(target, None, target),
        bad=_SelftestCase(_LINT_SELFTEST_BAD_TARGET, None, _LINT_SELFTEST_BAD_TARGET),
    )


def _run_selftest_checks(
    project: ProjectAudit,
    flow_runtime: _DoctorFlowRuntime,
    _pass: Check,
    _warn: Check,
    _skip: Check,
    _fail: Fail,
    *,
    completeness: doctor_deep.DeepCheckTracker | None = None,
) -> None:
    """Prove enabled verification Flows pass good and reject known-bad fixtures.

    The project supplies conventional fixtures. Exit 0 is required for the good
    case and graded-design-failure exit 1 for the bad case; absent fixtures WARN.
    """
    tracker = completeness or doctor_deep.DeepCheckTracker()
    for flow_name in _SELFTEST_FLOWS:
        if not _flow_enabled(project, flow_name):
            continue  # disabled Flow — nothing to prove
        # Backend-agnostic since ADR 0039: the fixture mechanism proves the
        # fail path of the BUILT-IN flow exactly as it did the adapters'
        # (the C910 re-port gate found this check silently skipping builtin).
        tracker.require(f"{flow_name}.selftest.good")
        tracker.require(f"{flow_name}.selftest.bad")
        plan = _selftest_plan(project, flow_name, _warn)
        if plan is None:
            continue
        completed = _run_one_selftest(
            project,
            flow_name,
            plan.good,
            expect_pass=True,
            flow_runtime=flow_runtime,
            _pass=_pass,
            _warn=_warn,
            _skip=_skip,
            _fail=_fail,
        )
        tracker.completed(f"{flow_name}.selftest.good", completed)
        completed = _run_one_selftest(
            project,
            flow_name,
            plan.bad,
            expect_pass=False,
            flow_runtime=flow_runtime,
            _pass=_pass,
            _warn=_warn,
            _skip=_skip,
            _fail=_fail,
        )

        tracker.completed(f"{flow_name}.selftest.bad", completed)


def _prepare_selftest_invocation(
    project: ProjectAudit,
    flow_name: str,
    case: _SelftestCase,
    label: str,
    kind: str,
    *,
    flow_runtime: _DoctorFlowRuntime,
    _skip: Check,
    _fail: Fail,
) -> tuple[list[str], dict[str, str], int] | None:
    """Resolve the Flow configuration and build the argv for one self-test case.

    Returns ``None`` after reporting why the Sandbox cannot be entered.
    """
    if not flow_runtime.available:
        _skip(f"{label} skipped - '{_CONTAINER_CLI}' runtime not available")
        return None
    try:
        cmd = _flow_command(
            project,
            flow_name,
            case.target,
            dry_run=False,
            flow_runtime=flow_runtime,
            test_override=case.test,
            doctor_selftest_kind=kind,
        )
    except session_runtime.SandboxEntrySkippedError as exc:
        _skip(f"{label} skipped - {exc}")
        return None
    except session_runtime.SessionError as exc:
        _fail(
            f"{label} could not enter the Sandbox: {exc}",
            session_runtime.sandbox_entry_remedy(
                flow_runtime.sandbox_root, exc, checkout=flow_runtime.project_root
            ),
        )
        return None
    env = _doctor_subprocess_env(project)
    env[selftest_overlay.INTERNAL_KIND_ENV] = kind
    timeout_s = _deep_timeout_s(project, flow_name)
    return cmd, env, timeout_s


def _doctor_subprocess_env(project: ProjectAudit) -> dict[str, str]:
    """Return a diagnostic environment with execution context removed."""
    env = {key: value for key, value in os.environ.items() if key not in _PROJECT_CONTEXT_ENV}
    from booley.flows.cli_selection import INVOCATION_ORIGIN_ENV

    env["BOOLEY_DIR"] = str(project.booley_dir)
    env[INVOCATION_ORIGIN_ENV] = "transport"
    # Flow runs Doctor starts must not write Resource History records.
    env[DOCTOR_RUN_ENV] = "1"
    return env


def _execute_selftest(
    project: ProjectAudit,
    cmd: list[str],
    env: dict[str, str],
    timeout_s: int,
    label: str,
    flow_name: str,
    *,
    _fail: Fail,
) -> subprocess.CompletedProcess | None:
    """Run the self-test subprocess, reporting infra failures as they occur.

    Returns ``None`` after reporting a timeout or failure to start; otherwise
    returns the completed process for the caller to grade.
    """
    try:
        result = run_captured_bounded(cmd, timeout=timeout_s, cwd=project.project_root, env=env)
    except subprocess.TimeoutExpired:
        remedy = (
            "raise [flows.sim].build_timeout_ms for credible compiler progress, "
            "raise [flows.sim].timeout_ms for credible simulator or standalone-sweep "
            "progress, or use a lighter fixture"
            if flow_name == "sim"
            else f"raise [flows.{flow_name}].timeout_ms or use a lighter fixture"
        )
        _fail(f"{label} timed out after {timeout_s}s", remedy)
        return None
    except OSError as exc:
        _fail(f"{label} failed to start: {exc}", "check the sandbox / toolchain")
        return None
    return result


def _selftest_report_path(project: ProjectAudit) -> Path:
    return project.booley_dir / DOCTOR_TMP_DIR / "flow-reports" / "sim.json"


def _read_selftest_simulation_record(project: ProjectAudit, case: _SelftestCase, rc: int) -> dict:
    report = require_dict(json.loads(_selftest_report_path(project).read_text(encoding="utf-8")))
    if report.get("$schema") != "booley.simulation-report/v3" or report.get("flow") != "sim":
        raise ValueError("report is not a Simulation Flow v3 report")
    if require_int(report.get("exit_code"), field="exit_code") != rc:
        raise ValueError("report exit code does not match this invocation")
    records = require_dict(require_dict(report.get("detail")).get("records"))
    simulation_record = require_dict(records.get(case.target), field="selected Simulation Record")
    if simulation_record.get("complete") is not True:
        raise ValueError("selected Simulation Record is incomplete")
    return simulation_record


def _selftest_observation_pairs(simulation_record: dict) -> list[tuple[dict, dict]]:
    rows = require_list(simulation_record.get("test_runs"), field="test_runs")
    observations = require_list(simulation_record.get("observations"), field="observations")
    if (
        require_int(simulation_record.get("test_run_total")) != len(rows)
        or require_int(simulation_record.get("observation_total")) != len(observations)
        or len(rows) != len(observations)
        or simulation_record.get("test_runs_truncated") is not False
        or simulation_record.get("observations_truncated") is not False
    ):
        raise ValueError("Test Run rows and observations are truncated or inconsistent")
    pairs = [
        (require_dict(row), require_dict(obs)) for row, obs in zip(rows, observations, strict=True)
    ]
    if any(
        "test" not in row or "test" not in obs or row["test"] != obs["test"] for row, obs in pairs
    ):
        raise ValueError("Test Run rows and observations do not correspond")
    return pairs


def _selftest_row_selected(row: dict, case: _SelftestCase) -> bool:
    if row["test"] is None:
        if row.get("variant") is not None:
            raise ValueError("unnamed Test Run has a Variant")
        return case.test is None
    recorded = parse_test_selector(require_str(row, "name"))
    if row["test"] != recorded.test or row.get("variant") != recorded.variant:
        raise ValueError("Test Run name contradicts its Test or Variant")
    if case.test is None:
        return True
    selected = parse_test_selector(case.test)
    return recorded.test == selected.test and recorded.variant == selected.variant


def _sim_selftest_evidence(
    simulation_record: dict, case: _SelftestCase
) -> tuple[bool, str | None]:
    pairs = _selftest_observation_pairs(simulation_record)
    selected = [(row, obs) for row, obs in pairs if _selftest_row_selected(row, case)]
    for _row, obs in selected:
        if obs.get("execution") == "blocked_by_build" and obs.get("failure_class") == "design":
            detail = require_dict(obs.get("detail"))
            return False, require_str(detail, "reason")
    if require_list(simulation_record.get("build_stage"), field="build_stage"):
        raise ValueError("report contains failed build-stage evidence")
    for row, obs in selected:
        if (
            row.get("grade") == "fail"
            and obs.get("execution") == "completed"
            and obs.get("failure_class") in (None, "design")
            and (obs.get("functional") == "fail" or obs.get("assertions") == "dirty")
        ):
            return True, None
    raise ValueError("no selected completed behavioral Test failure was observed")


def _grade_sim_bad_selftest(project, case, result, label, _pass, _warn) -> bool:
    try:
        simulation_record = _read_selftest_simulation_record(project, case, result.returncode)
        accepted, compiler_reason = _sim_selftest_evidence(simulation_record, case)
    except (OSError, ValueError, BoundaryError) as exc:
        _warning_sink(_warn, "flow.selftest-evidence-unvalidated", subject="sim")(
            f"{label} fail-path unvalidated - {exc}"
        )
        return False
    if not accepted:
        overlay = selftest_overlay.bad_overlay_dir(project.booley_dir, "sim").resolve()
        _warning_sink(_warn, "flow.selftest-overlay-build-failed", subject="sim")(
            f"{label}: bad overlay no longer builds against the current design — update {overlay}"
        )
        for line in (compiler_reason or "").splitlines()[-8:]:
            info(f"    {line[:300]}")
        return False
    _pass(f"{label} correctly graded a failure")
    return True


def _grade_selftest_result(
    result: subprocess.CompletedProcess,
    label: str,
    *,
    expect_pass: bool,
    _pass: Check,
    _fail: Fail,
) -> None:
    """Translate the self-test subprocess exit code into a doctor check verdict."""
    rc = result.returncode
    if expect_pass:
        if rc == _TOOL_EXIT_PASS:
            _pass(f"{label} passes")
        else:
            _fail(
                f"{label} did not pass (exit {rc})",
                "the 'good' fixture must pass - fix the Flow config or pick a passing case",
            )
            _print_output_excerpt(result)
        return
    # bad case: must be a GRADED design failure (exit 1) — never a pass or infra error.
    if rc == _TOOL_EXIT_DESIGN_FAIL:
        _pass(f"{label} correctly graded a failure")
    elif rc == _TOOL_EXIT_PASS:
        _fail(
            f"{label} FALSE-PASSED (exit 0) on a known-bad design",
            "the Flow reports pass on a failing build - it is trusting a "
            "stale artifact or ignoring the build exit code (QA-4)",
        )
        _print_output_excerpt(result)
    else:
        _fail(
            f"{label} returned an infra error (exit {rc}) instead of a graded failure",
            "the fail-path response likely violates the finding contract (e.g. a "
            "finding with an empty 'file'); sanitize lint findings so a real "
            "failure grades as 'fail', not contract_error (QA-5)",
        )
        _print_output_excerpt(result)


def _run_one_selftest(
    project: ProjectAudit,
    flow_name: str,
    case: _SelftestCase,
    *,
    expect_pass: bool,
    flow_runtime: _DoctorFlowRuntime,
    _pass: Check,
    _warn: Check,
    _skip: Check,
    _fail: Fail,
) -> bool:
    kind = "good" if expect_pass else "bad"
    label = f"{flow_name} self-test {kind} case '{case.display}'"
    prepared = _prepare_selftest_invocation(
        project, flow_name, case, label, kind, flow_runtime=flow_runtime, _skip=_skip, _fail=_fail
    )
    if prepared is None:
        return False
    cmd, env, timeout_s = prepared
    if flow_name == "sim" and not expect_pass:
        try:
            _selftest_report_path(project).unlink(missing_ok=True)
        except OSError as exc:
            _fail(
                f"{label} cannot clear prior report: {exc}", "remove the Doctor-owned sim report"
            )
            return False
    _announce_long_check(label, f"real EDA run; timeout {format_duration(timeout_s)}")
    result = _execute_selftest(project, cmd, env, timeout_s, label, flow_name, _fail=_fail)
    if result is None:
        return False
    if flow_name == "sim" and not expect_pass and result.returncode == _TOOL_EXIT_DESIGN_FAIL:
        return _grade_sim_bad_selftest(project, case, result, label, _pass, _warn)
    _grade_selftest_result(result, label, expect_pass=expect_pass, _pass=_pass, _fail=_fail)

    return True


def _flow_enabled(project: ProjectAudit, flow_name: str) -> bool:
    """Return *flow_name*'s enablement from parsed booley.toml."""
    return execution.flow_enabled_from_config(flow_name, project.booley_toml)


def _fpga_doctor_applicable(project: ProjectAudit) -> bool:
    """Whether this project asks plain Doctor to cover the optional FPGA axis."""
    flows = project.booley_toml.get("flows")
    has_flow_table = isinstance(flows, dict) and "fpga" in flows
    return has_flow_table or bool(_doctor_targets(project, "fpga"))


def _deep_timeout_s(project: ProjectAudit, flow_name: str) -> int:
    """Wall-clock budget for a ``--deep`` Flow smoke, in seconds (F5).

    The hardcoded :data:`_DEEP_TIMEOUTS_S` floor is a *minimum*, not the
    authority. Synthesis and FPGA honor their configured run budget plus
    finalization.
    Simulation validates and reserves its distinct build, Pre-Sim, run, and
    finalization budgets, read with the Flow's own readers.
    """
    if flow_name == "sim":
        build_s = max(1, resolve_sim_build_timeout_ms(project.project_root) // 1000)
        run_s = max(1, resolve_sim_timeout_ms(project.project_root) // 1000)
        planned_s = build_s + DEFAULT_TIMEOUT_S + run_s + _SIM_DEEP_FINALIZE_MARGIN_S
        return max(_DEEP_TIMEOUTS_S["sim"], planned_s)
    timeout_s = _configured_timeout_s(project, flow_name, _DEEP_TIMEOUTS_S[flow_name])
    if flow_name in ("synth", "fpga"):
        timeout_s += _IMPLEMENTATION_DEEP_FINALIZE_MARGIN_S
    return timeout_s


def _configured_timeout_s(project: ProjectAudit, flow_name: str, floor: int) -> int:
    """``max(floor, [flows.<flow>].timeout_ms)`` in seconds; the floor stands
    when the knob is absent. An invalid value raises ``BoundaryError``."""
    flows = project.booley_toml.get("flows", {})
    section = config_section(flows, flow_name) if isinstance(flows, dict) else {}
    if not isinstance(section, dict):
        return floor
    configured_ms = flow_knobs.timeout_ms(flow_name, section, "timeout_ms")
    if configured_ms is None:
        return floor
    return max(floor, configured_ms // 1000)


def _display_report_dir(project: ProjectAudit, report_dir: Path) -> str:
    """Render *report_dir* so the hint is valid where it is READ, not where run.

    Doctor may run inside the Sandbox, where the Booley Directory is the
    ``/booley`` bind mount — a path that exists in no other runtime, while
    the FAIL hint is often read from the host (where the same files sit under
    ``<repo>/.booley/``). For that well-known mount, print the
    repo-relative rendering that resolves on both host and runtime; any other Booley Directory
    (host default, or an explicit ``[project].dir`` override) is printed as-is.
    """
    if project.booley_dir.as_posix() not in {
        dc.BOOLEY_DIR_TARGET,
        sandbox_booley_dir(project.project_root),
    }:
        return str(report_dir)
    own_dir = own_booley_dir_repo_path(project.project_root)
    canonical = contains(report_dir, booley_dir=project.booley_dir)
    if canonical is None:
        return str(report_dir)
    rel = canonical.relative_to(project.booley_dir.resolve())
    return f"{own_dir}/{rel.as_posix()} (under the Project Root)"


def _run_flow_check_subprocess(
    project: ProjectAudit,
    cmd: list[str],
    *,
    timeout_s: int,
    label: str,
    report_dir: Path,
    findings: Findings,
) -> subprocess.CompletedProcess[str] | None:
    """Run *cmd* for a Flow check; ``None`` means a FAIL was already recorded."""
    env = _doctor_subprocess_env(project)
    try:
        return run_captured_bounded(cmd, timeout=timeout_s, cwd=project.project_root, env=env)
    except subprocess.TimeoutExpired:
        findings.fail(
            f"{label} timed out after {timeout_s}s",
            f"see {_display_report_dir(project, report_dir)}",
        )
        return None
    except OSError as exc:
        findings.fail(
            f"{label} failed to start: {exc}", f"see {_display_report_dir(project, report_dir)}"
        )
        return None


def _grade_flow_check_result(
    project: ProjectAudit,
    flow_name: str,
    result: subprocess.CompletedProcess[str],
    *,
    target: str,
    dry_run: bool,
    label: str,
    report_dir: Path,
    findings: Findings,
) -> None:
    """Turn a finished Flow run into a doctor verdict recorded in *findings*.

    The one question this smoke check exists to answer is "can this Flow run
    against this project at all" — so a *graded* nonzero exit is not
    automatically a setup defect (see :func:`_is_lint_findings_exit`).
    """
    synth_error = _synth_deep_report_error(flow_name, target, dry_run, report_dir)
    if result.returncode == 0 and synth_error:
        findings.fail(
            f"{label} produced incomplete synthesis evidence: {synth_error}",
            f"see {_display_report_dir(project, report_dir)}",
        )
    elif _is_synth_warning_verdict(flow_name, dry_run, result):
        findings.warn(
            f"{label} returned a WARN verdict",
            f"run `booley flow synth --target {target}` and resolve its reported findings",
            check_id="flow.synth-deep-warning",
            subject=target,
        )
        _record_output_excerpt(findings, result)
    elif result.returncode == 0:
        findings.pass_(f"{label} passed")
        _record_output_excerpt(findings, result, max_lines=1)
    elif _is_simulate_tb_top_skip(project, flow_name, dry_run, result):
        findings.skip(
            f"{label} skipped - tb_top is resolved at runtime "
            "(no static tb_top in the first config)"
        )
    elif _is_lint_findings_exit(flow_name, result):
        # Lint findings are a project-quality verdict, not a setup defect: the
        # flow demonstrably ran end to end (it produced a graded WARN). Faulting
        # them made --deep unpassable for any project with a single lint warning
        # — the FAIL block would literally embed "RESULT: WARN (58 warnings)" —
        # which says nothing about whether lint is wired up correctly, the only
        # question this smoke check exists to answer.
        findings.pass_(
            f"{label} ran end-to-end; the design has lint findings "
            f"(exit {_TOOL_EXIT_DESIGN_FAIL} = WARN), which belong to `booley lint`"
        )
        _record_output_excerpt(findings, result)
    else:
        findings.fail(
            f"{label} failed with exit {result.returncode}",
            f"see {_display_report_dir(project, report_dir)}",
        )
        # A failure's excerpt is the evidence the reader needs: shown always.
        _record_output_excerpt(findings, result, verbose_only=False)


def _record_output_excerpt(
    findings: Findings,
    result: subprocess.CompletedProcess[str],
    *,
    max_lines: int = 8,
    verbose_only: bool = True,
) -> None:
    """Attach the informative slice of *result*'s output to the last finding."""
    for line in output_excerpt_lines(result.stderr or result.stdout or "", max_lines):
        findings.detail(line, verbose_only=verbose_only)


def _synth_deep_report_error(flow_name: str, target: str, dry_run: bool, report_dir: Path) -> str:
    """Return why a successful deep synth lacks terminal PPA/timing evidence."""
    if flow_name != "synth" or dry_run:
        return ""
    from booley.flows.implementation_publication import target_report_path

    path = target_report_path("synth", target, report_dir)
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"report is unreadable ({exc})"
    return _synth_report_evidence_error(report)


def _synth_report_evidence_error(report: object) -> str:
    """Validate logical mapped area or physical/legacy constrained timing."""
    if not isinstance(report, dict):
        return "report is not a JSON object"
    if report.get("ppa_complete") is not True:
        return "ppa_complete is not true"
    mode = report.get("synth_mode", "")
    if mode == "logical":
        return _logical_synth_evidence_error(report)
    if mode not in ("", "physical"):
        return f"unknown synthesis mode {mode!r}"
    if report.get("timing_complete") is not True or not report.get("per_clock"):
        return "no completed constrained-clock timing result"
    return ""


def _logical_synth_evidence_error(report: dict) -> str:
    if report.get("termination") != "completed":
        return "logical synthesis did not complete"
    if report.get("area_source") != "yosys_mapped":
        return "no completed Yosys mapped-area result"
    return ""


def _is_lint_findings_exit(flow_name: str, result: subprocess.CompletedProcess[str]) -> bool:
    """True when lint exited "findings present" rather than "lint is broken".

    Lint uses exit 1 for both warning findings and fatal design parse/elaboration
    errors. Its stable report marker distinguishes them: only the former says
    ``RESULT: WARN``. Treating every exit 1 as advisory hid an undefined-signal
    ``%Error`` behind a green doctor run (Taxi F-31).
    """
    output = f"{result.stdout}\n{result.stderr}"
    return (
        flow_name == "lint"
        and result.returncode == _TOOL_EXIT_DESIGN_FAIL
        and "RESULT: WARN" in output
    )


def _flow_report_dir(project: ProjectAudit) -> Path:
    """Directory holding the reports of Doctor's Flow checks."""
    return project.booley_dir / DOCTOR_TMP_DIR / "flow-reports"


def _prepare_flow_report_dir(
    project: ProjectAudit, flow_name: str, target: str, dry_run: bool
) -> Path:
    """Create the Doctor report directory and remove stale synth evidence."""
    report_dir = _flow_report_dir(project)
    report_dir.mkdir(parents=True, exist_ok=True)
    if flow_name != "synth" or dry_run:
        return report_dir
    from booley.flows.implementation_publication import target_report_path

    with contextlib.suppress(OSError):
        target_report_path("synth", target, report_dir).unlink(missing_ok=True)
    return report_dir


def _doctor_flow_command(
    project: ProjectAudit,
    flow_runtime: _DoctorFlowRuntime,
    flow_name: str,
    target: str,
    dry_run: bool,
    label: str,
    findings: Findings,
) -> list[str] | None:
    """Build a Flow command or record why the issued Sandbox cannot run it."""
    if not flow_runtime.available:
        findings.skip(f"{label} skipped - '{_CONTAINER_CLI}' runtime not available")
        return None
    try:
        return _flow_command(
            project, flow_name, target, dry_run=dry_run, flow_runtime=flow_runtime
        )
    except session_runtime.SandboxEntrySkippedError as exc:
        findings.skip(f"{label} skipped - {exc}")
        return None
    except session_runtime.SessionError as exc:
        findings.fail(
            f"{label} could not enter the Sandbox: {exc}",
            session_runtime.sandbox_entry_remedy(
                flow_runtime.sandbox_root, exc, checkout=flow_runtime.project_root
            ),
        )
        return None


def _is_synth_warning_verdict(
    flow_name: str, dry_run: bool, result: subprocess.CompletedProcess[str]
) -> bool:
    """True when a completed deep synthesis run grades its design as WARN."""
    output = f"{result.stdout}\n{result.stderr}"
    return (
        flow_name == "synth"
        and not dry_run
        and result.returncode == _TOOL_EXIT_PASS
        and "RESULT: WARN" in output
    )


@dataclass(frozen=True)
class _FlowCheckOutcome:
    """Findings and run facts from one Doctor Flow check."""

    report: DiagnosticReport
    # None: the command was not launched, timed out, or failed to start.
    process: subprocess.CompletedProcess[str] | None
    # The Flow ran and was not the stateless sim dry-run tb_top skip.
    completed: bool


def _run_flow_check(
    project: ProjectAudit,
    flow_name: str,
    *,
    target: str,
    dry_run: bool,
    flow_runtime: _DoctorFlowRuntime,
    timeout_s: int,
) -> _FlowCheckOutcome:
    """Run one Flow smoke check and return its graded report."""
    findings = Findings()
    label = f"{flow_name} {'dry-run' if dry_run else 'deep check'} [{target}]"
    cmd = _doctor_flow_command(project, flow_runtime, flow_name, target, dry_run, label, findings)
    if cmd is None:
        return _FlowCheckOutcome(findings.report(), None, completed=False)
    report_dir = _prepare_flow_report_dir(project, flow_name, target, dry_run)
    result = _run_flow_check_subprocess(
        project, cmd, timeout_s=timeout_s, label=label, report_dir=report_dir, findings=findings
    )
    if result is None:
        return _FlowCheckOutcome(findings.report(), None, completed=False)
    _grade_flow_check_result(
        project,
        flow_name,
        result,
        target=target,
        dry_run=dry_run,
        label=label,
        report_dir=report_dir,
        findings=findings,
    )
    return _FlowCheckOutcome(
        findings.report(),
        result,
        completed=not _is_simulate_tb_top_skip(project, flow_name, dry_run, result),
    )


def _is_simulate_tb_top_skip(
    project: ProjectAudit, flow_name: str, dry_run: bool, result: subprocess.CompletedProcess[str]
) -> bool:
    """Recognize the stateless dry-run tb_top limitation as a skip, not a fail.

    A stateless ``simulate --dry-run`` cannot resolve tb_top from run state. When
    no config pins tb_top statically, the Flow exits non-zero with a --tb-top
    error that does not reflect a real misconfiguration; real state-backed runs
    resolve tb_top from the sim Target's toplevel (``tb_top_for_target``).
    """
    if flow_name != "sim" or not dry_run:
        return False
    needle = "--tb-top is required"
    if needle in f"{result.stderr or ''}\n{result.stdout or ''}":
        return True
    report = _flow_report_dir(project) / f"{flow_name}.json"
    try:
        payload = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return needle in str(payload.get("report_text", ""))


def _doctor_targets(project: ProjectAudit, flow_name: str) -> list[str]:
    """Every ``.core`` Target that explicitly selects one Doctor Flow."""
    return list(target_matrix.doctor_targets(project.project_root, flow_name))


def _project_target_matrix(project: ProjectAudit) -> target_matrix.DoctorTargetMatrix:
    """Build the domain view consumed by Doctor's target orchestration."""
    return target_matrix.build_doctor_target_matrix(project.project_root)


def _check_doctor_targets(
    project: ProjectAudit,
    flow_name: str,
    _fail: Fail,
    *,
    _skip: Check | None = None,
    rejected_cores: Mapping[Path, fusesoc_registry.FuseSocCoreRejection] | None = None,
) -> list[str]:
    """Validate and return the Target matrix selected for *flow_name*.

    A Flow with no Doctor Target is a FAIL, unless FuseSoC rejects a core whose
    misplaced ``booley: {doctor: [...]}`` mapping names this Flow: the marker is
    invisible to Booley's reader, and the schema FAIL already names the cause.
    """
    targets = _doctor_targets(project, flow_name)
    if not targets:
        misplaced = sorted(
            core.name
            for core, rejection in (rejected_cores or {}).items()
            if flow_name in rejection.misplaced_flows
        )
        if misplaced and _skip is not None:
            _skip(
                f"{flow_name} has no Doctor Target - FuseSoC rejects "
                f"{', '.join(misplaced)}; see the .core schema FAIL"
            )
            return []
        try:
            available = [
                handle.selector for handle in TargetCatalog.build(project.project_root).list()
            ]
        except FuseSocError:
            available = []
        candidates = f"; available Targets: {', '.join(available)}" if available else ""
        _fail(
            f"{flow_name} has no Doctor Target{candidates}",
            "add the Flow name to a compatible .core Target's "
            "flow_options.booley.doctor list (or disable the Flow in booley.toml)",
        )
        return []
    valid: list[str] = []
    catalog = TargetCatalog.build(project.project_root)
    for target in targets:
        try:
            handle = catalog.select(target)
        except FuseSocError as exc:
            _fail(f"{flow_name} Doctor Target {target!r} does not resolve: {exc}", "fix the .core")
            continue
        failure = _doctor_target_incompatibility(target, flow_name, handle)
        if failure:
            _fail(*failure)
            continue
        valid.append(target)
    return valid


def _first_smoke_test(project: ProjectAudit, target: str) -> str | None:
    """The one test the deep simulate smoke should pin for *target*.

    Without a ``--test``, the Simulation Flow runs the Target's WHOLE test list —
    on a large design that blows the smoke budget (openc910: 16 full-chip C910
    sims vs. one ~190 s case) and turns the deep check into a spurious timeout
    FAIL. tests.toml is the per-Target test registry, so read it, honoring the
    ``skip`` list — the first *runnable* test, not a known-hang or a
    deliberately-failing selftest fixture. A Test that declares Variants is
    selected as ``<test>+<default>``, the Variant its run records, which the
    self-test grading compares with. Without an entry, return None (no --test:
    the Target's single/default run).
    """
    tests_path = project.booley_dir / "tests.toml"
    if tests_path.is_file():
        try:
            with tests_path.open("rb") as f:
                sections = normalize_tests_toml(tomllib.load(f))
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            sections = {}  # target_test_plan_inspection already reported the breakage
        try:
            handle = TargetCatalog.build(project.project_root).select(target, for_flow="sim")
            section = lookup_target_section(sections, handle.identity)
        except (FuseSocError, TargetSectionConflictError):
            section = None  # reported by the resolve and section-key audits
        if isinstance(section, dict):
            tests = section.get("tests")
            if isinstance(tests, list) and tests:
                skips = set(section.get("skip") or [])
                runnable = [t for t in tests if t not in skips]
                # All-skip misconfig: fall back to the declared head rather
                # than silently smoke nothing (mirrors the Simulation Flow).
                first = (runnable or tests)[0]
                table = (section.get("variants") or {}).get(first)
                return f"{first}+{table['default']}" if table else first
    return None


def _flow_argv(
    project: ProjectAudit,
    flow_name: str,
    target: str,
    *,
    dry_run: bool,
    flow_runtime: _DoctorFlowRuntime,
    test_override: str | None = None,
) -> list[str]:
    if flow_runtime.inside:
        work_dir = str(project.project_root)
        report_dir = str(project.booley_dir / DOCTOR_TMP_DIR / "flow-reports")
    else:
        work_dir, booley_dir = flow_runtime.host_paths()
        report_dir = f"{booley_dir}/{DOCTOR_TMP_DIR.as_posix()}/flow-reports"
    argv = ["--work-dir", work_dir, "--report-dir", report_dir, "--target", target]
    if dry_run:
        argv.extend(["--dry-run", "--timeout-ms", "30000"])
    if flow_name == "fpga" and not dry_run:
        # A warm implementation cache returns stored metrics before Vivado
        # runs, so a deep run must bypass it to prove the tool works.
        argv.append("--no-cache")
    if flow_name == "sim":
        if test_override is not None:
            argv.extend(["--test", test_override])
        else:
            first = _first_smoke_test(project, target)
            if first:
                argv.extend(["--test", first])
    return argv


def _flow_command(
    project: ProjectAudit,
    flow_name: str,
    target: str,
    *,
    dry_run: bool,
    flow_runtime: _DoctorFlowRuntime,
    test_override: str | None = None,
    doctor_selftest_kind: str | None = None,
) -> list[str]:
    host_entry = not flow_runtime.inside
    argv = _flow_argv(
        project,
        flow_name,
        target,
        dry_run=dry_run,
        flow_runtime=flow_runtime,
        test_override=test_override,
    )

    from booley.targets.flow_names import implementation_module

    inner = [
        "python3" if host_entry else sys.executable,
        "-m",
        f"booley.flows.{implementation_module(flow_name)}",
        *argv,
    ]
    from booley.flows.cli_selection import INVOCATION_ORIGIN_ENV

    command_env = dict.fromkeys(_PROJECT_CONTEXT_ENV, "")
    command_env[INVOCATION_ORIGIN_ENV] = "transport"
    command_env[DOCTOR_RUN_ENV] = "1"
    if doctor_selftest_kind is not None:
        command_env[selftest_overlay.INTERNAL_KIND_ENV] = doctor_selftest_kind
    return flow_runtime.command(inner, env=command_env)


def _print_text_excerpt(text: str, max_lines: int = 8) -> None:
    """Print :func:`output_excerpt_lines` of *text*."""
    for line in output_excerpt_lines(text, max_lines):
        info(line)


def _print_output_excerpt(result: subprocess.CompletedProcess[str], max_lines: int = 8) -> None:
    """Print the informative slice of a failed command's output (:func:`_print_text_excerpt`)."""
    _print_text_excerpt(result.stderr or result.stdout or "", max_lines)
