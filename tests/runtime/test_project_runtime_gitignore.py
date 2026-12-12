"""Real Git cleanliness at Project runtime publication boundaries."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.project_runtime_git_support import (
    NEW_RUNTIME_PATHS,
    assert_clean,
    git,
    initialize_repository,
)
from tests.subprocess_budget import run_bounded_child

from booley.core import booley_dir_parts

# The public `initialize_project` also writes skeletons, hooks and Sandbox files,
# which would hide whether only the tracked evidence changed.
from booley.harness.init_cmd import InitContext, _backfill_project_gitignore

# Audit policy owners, including interrupted publications. Concrete writer calls
# below complement these path fixtures; these are deliberately Git-policy tests.
RUNTIME_PATHS = (
    *NEW_RUNTIME_PATHS,
    "reviewer-evidence/.audit.json.tmp",
    "setup-evidence/attachments/.log.txt.json.tmp",
    "tmp/setup/run/manifest.json",
    "tmp/doctor/report.json",
    "tmp/fusesoc-isolated-cores/demo.core",
    "flow-reports/sim/1/report.json",
    "flow-reports/fpga/.report.json.tmp",
    ".runtime/build/run.log",
    ".runtime/traces/results.json",
    ".runtime/compiler-cache/cache-tag",
    ".runtime/sessions/log.json",
    ".runtime/mutation/mutant.sv",
    ".runtime/executions/id/.record.json.tmp",
    ".runtime/campaign-child-executions/entries/id.json",
    ".managed/project-git-hooks.pyz",
    ".managed/.project-git-hooks.pyz.interrupted.tmp",
    "runtime/doctor_stamp.json",
    "runtime/sessions/thread.json",
    "runtime/jobs/slots/memory/token.json",
    "job_logs/session.log",
    "worktrees/run/rtl/top.sv",
    "logs/diagnostic.log",
    "hooks/__pycache__/hook.pyc",
    "SETUP-REPORT.md",
    "SETUP-PLAN.md",
)
AUTHORED_PATHS = (
    "booley.toml",
    "tests.toml",
    "criteria.toml",
    "AGENTS.md",
    "FUSESOC_IGNORE",
    "doctor-waivers.toml",
    "cores/top.core",
    "selftest/sim/fixture.sv",
    "hooks/check.py",
    "tickets/history/ticket.md",
    "cores/logs/result.log",
    "custom-output/report.json",
    *(f"{prefix}/{path}" for prefix in ("cores", "selftest") for path in NEW_RUNTIME_PATHS),
)


@pytest.fixture(params=["standalone", "nested"])
def versioned_project(tmp_path, monkeypatch, request):
    root = tmp_path / "design"
    data = root / ".booley"
    data.mkdir(parents=True)
    (data / "booley.toml").write_text('[project]\nname = "fixture"\n')
    repo = data if request.param == "standalone" else root
    initialize_repository(repo, data, monkeypatch)
    yield root, data, repo


@pytest.mark.parametrize("path", RUNTIME_PATHS)
def test_runtime_policy_hides_only_local_outputs(versioned_project, path):
    _root, data, repo = versioned_project
    output = data / path
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("local evidence\n")
    assert output.is_file()
    assert_clean(repo)


@pytest.mark.parametrize("path", AUTHORED_PATHS)
def test_authored_inputs_remain_trackable(versioned_project, path):
    _root, data, _repo = versioned_project
    output = data / path
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("authored input\n")
    result = run_bounded_child(
        ["git", "-C", str(data), "check-ignore", "--no-index", "--quiet", path]
    )
    assert result.returncode == 1, (path, result.stderr)


def test_backfill_preserves_already_tracked_evidence(versioned_project):
    root, data, repo = versioned_project
    evidence_file = data / "PARITY-REPORT.md"
    evidence_file.write_text("# historical parity report\n", encoding="utf-8")
    git(repo, "add", "-f", str(evidence_file))
    git(repo, "commit", "-qm", "existing tracked evidence")
    before = evidence_file.read_bytes()
    # Backfill alone, for the reason given at the import.
    _backfill_project_gitignore(data, InitContext(project_root=root))
    assert evidence_file.read_bytes() == before
    assert git(repo, "ls-files", str(evidence_file))
    evidence_file.write_text("# updated parity report\n", encoding="utf-8")
    assert " M " in git(repo, "status", "--short", "--untracked-files=all")


def test_every_project_gitignore_pattern_classifies_without_error():
    from booley.runtime.project_gitignore import (
        PROJECT_GITIGNORE_PATTERNS,
        is_common_state_pattern,
    )

    for pattern in PROJECT_GITIGNORE_PATTERNS:
        assert isinstance(is_common_state_pattern(pattern), bool)


def _publish_bookkeeping(root, data, repo):
    """Doctor, MCP sessions/jobs, supervision: runtime/ and .runtime/."""
    from booley.core.atomic_files import atomic_write_json
    from booley.runtime.doctor_stamp import record_clean_run
    from booley.runtime.execution_records import execution_paths
    from booley.runtime.job_records import JobRecord, write_record

    stamp = record_clean_run(data, root, deep=False)
    assert stamp is not None and stamp.is_file()
    assert_clean(repo)
    jobs = data / "common/runtime/jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    write_record(JobRecord("run", "sim", "2026-10-10T00:00:00Z", 10), jobs)
    assert (jobs / "run.json").is_file()
    assert_clean(repo)
    execution = execution_paths("a" * 32, booley_dir=data).record
    atomic_write_json(execution, {"schema_version": 1, "state": "starting"})
    return (stamp, jobs / "run.json", execution)


def _publish_logs_and_cache(root, data, repo):
    """Build/trace logs, mutation proposals, diagnostics, MCP transcripts."""
    from booley.core import booley_dir_parts
    from booley.core.booley_dir import BooleyPaths
    from booley.flows.mutation import workspace as mutation_workspace
    from booley.flows.run_log import write_run_log
    from booley.flows.sim.trace_session import TraceSession

    runtime = BooleyPaths.from_ambient(root).build_path(booley_dir_parts.MUTATION_RUNTIME).parent
    outputs = []
    for directory in (runtime / "build", data / "common" / "logs", data / "common" / "job_logs"):
        directory.mkdir(parents=True, exist_ok=True)
        outputs.append(write_run_log(directory, "actual diagnostic publication\n"))
        assert outputs[-1].is_file()
        assert_clean(repo)
    mutant_log = mutation_workspace.mutant_logs_dir(runtime) / "mutant_1.log"
    mutant_log.parent.mkdir(parents=True, exist_ok=True)
    mutant_log.write_bytes(b"mutant simulator output\n")
    outputs.append(mutant_log)
    assert outputs[-1].is_file()
    assert_clean(repo)
    trace = TraceSession(runtime / "traces", backend="verilator", target="sim", test="smoke")
    trace.record_attempt("simulation", "started")
    outputs.append(trace.manifest_path)
    return tuple(outputs)


def _publish_cleanup(root, data, repo):
    """Setup run root: tmp/."""
    from booley.harness.setup.run_root_cleanup import MARKER, prepare

    scratch = Path(prepare(root, "audit")["run_root"])
    assert (scratch / MARKER).is_file()
    assert_clean(repo)
    return (scratch / MARKER,)


def test_audited_storage_families_keep_project_clean(versioned_project):
    root, data, repo = versioned_project
    # Authored core/config are committed before the runtime projection writer.
    (data / "booley.toml").write_text("[stealth]\nenabled = true\nignore_native_cores = true\n")
    core = data / "cores/demo.core"
    core.parent.mkdir()
    core.write_text("CAPI=2:\nname: booley::demo:0\nfilesets: {}\ntargets: {}\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "authored projection inputs")
    for publish in (_publish_bookkeeping, _publish_logs_and_cache, _publish_cleanup):
        outputs = publish(root, data, repo)
        assert outputs, publish.__name__
        assert all(path.is_file() for path in outputs), outputs
        assert_clean(repo)
    # Git worktrees are themselves a runtime storage family. The real Git
    # command publishes administrative state and a checkout under its owner.
    linked = data / "common/worktrees/audit"
    git(repo, "worktree", "add", "-q", "--detach", str(linked))
    assert (linked / ".git").is_file()
    assert_clean(repo)


@pytest.mark.parametrize("family", ["lint", "sim", "synth", "fpga"])
@pytest.mark.parametrize("owner", ["default", "doctor"])
def test_actual_flow_report_publication_keeps_project_clean(
    versioned_project, monkeypatch, family, owner
):
    from tests.sandbox_venue_fake import place

    from booley.flows import endpoint_reporting, endpoint_session
    from booley.flows.fpga.flow import FpgaImplFlow
    from booley.flows.lint.flow import LintFlow
    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.synth.flow import AsicSynthesizeFlow
    from booley.harness.doctor_check_reports import DoctorReportFolders, check_key
    from booley.runtime.endpoint_execution import EndpointOutcome
    from booley.runtime.runtime_context import RuntimeLocation

    root, data, repo = versioned_project
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_LOGS_DIR", raising=False)
    flow = {
        "lint": LintFlow,
        "sim": SimulateFlow,
        "synth": AsicSynthesizeFlow,
        "fpga": FpgaImplFlow,
    }[family]()
    folders = DoctorReportFolders(data, root)
    if owner == "default":
        place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
        flow.parse_args(["--target", "demo", "-C", str(root)])
        # Selects (and creates) the default report root; the later outcome is not under test.
        endpoint_session.prepare_execution(flow)
    else:
        reports = folders.begin(check_key(family, "demo"), family).root
        flow.parse_args(["--target", "demo", "-C", str(root), "--report-dir", str(reports)])
    report_root = Path(flow.args.report_dir)
    assert report_root.is_relative_to(data / "build")
    try:
        with flow.publication_resources:
            path = endpoint_reporting.write_report(flow, EndpointOutcome(exit_code=0))
    finally:
        folders.close()
    assert path is not None and path.is_file()
    assert (report_root / f"{family}.json").is_file()
    assert (data / "build" / ".gitignore").read_bytes() == b"*\n"
    assert_clean(repo)
    if family == "lint":
        # A lint report is otherwise written only after a real Verilator run.
        flow._lint_invocation_dir = flow.reserve_invocation_dir()
        with flow.publication_resources:
            # Same reason as the invocation directory above.
            path = flow._write_lint_report(["demo"], [], 0.0)
        assert path is not None and path.is_file()
        assert_clean(repo)


@pytest.mark.parametrize("family", ["synth", "fpga"])
def test_implementation_envelope_storage_keeps_project_clean(versioned_project, family):
    from tests.flows.test_implementation_report import _context, _run

    from booley.flows.implementation_publication import ImplementationPublisher
    from booley.flows.implementation_report import MetricPolicy, build_implementation_report

    root, data, repo = versioned_project
    reports = data / "flow-reports"
    invocation = reports / family / "1"
    invocation.mkdir(parents=True)
    report = build_implementation_report(
        _context(flow=family), _run(), None, MetricPolicy(("area",))
    )
    published = ImplementationPublisher(root, reports, invocation).publish_report(
        report, {"passed": True}
    )
    assert published.stable_path.is_file()
    assert published.invocation_path.is_file()
    assert_clean(repo)


def test_compiler_cache_preparation_keeps_project_clean(versioned_project, monkeypatch):
    from booley.flows.sim.compiler_cache import execution_environment, resolve_policy
    from booley.runtime.compiler_cache import COMPILER_CACHE_RELATIVE, COMPILER_CACHE_ROOT_ENV

    root, data, repo = versioned_project
    policy = resolve_policy(root, {COMPILER_CACHE_ROOT_ENV: str(data / COMPILER_CACHE_RELATIVE)})
    monkeypatch.setattr("booley.flows.sim.compiler_cache.shutil.which", lambda *a, **kw: "/ccache")
    environment = execution_environment(policy, policy.environment(), ambient={})
    assert environment["OBJCACHE"] == "ccache"
    assert policy.root is not None
    assert policy.root.is_dir()
    assert_clean(repo)


def test_simulation_record_publications_and_run_lock_keep_project_clean(versioned_project):
    from tests.flows.sim.simulation_record_test_support import publish_record
    from tests.flows.sim.test_simulation_record_manifest_codec import _manifest

    from booley.flows.sim.record.codec import (
        canonical_json_bytes,
        decode_simulation_record_manifest,
    )
    from booley.flows.sim.record.run_directory import claimed_run_directory, expand_run_directory

    root, data, repo = versioned_project
    manifest = decode_simulation_record_manifest(canonical_json_bytes(_manifest()))
    store = publish_record(data / ".runtime/records/audit/record", manifest, root)
    assert (store.root.parent / "simulation.json").is_file()
    assert_clean(repo)
    with store.mutation_lock():
        assert (store.root / ".lock").is_file()
    assert_clean(repo)
    run = expand_run_directory(
        str(data / ".runtime/record-runs/{attempt}"),
        project_root=root,
        simulation_record_id="audit",
        target_key="sim",
        work_item_key="smoke",
        attempt_key="first",
    )
    identity = {"simulation_record_id": "audit", "work_item_id": "smoke", "attempt_id": "first"}
    with claimed_run_directory(run, identity=identity) as directory:
        assert (directory / ".booley-simulation-attempt.json").is_file()
        assert run.lock_path.is_file()
        assert_clean(repo)
    assert not run.path.exists()
    assert not run.lock_path.exists()
    assert_clean(repo)


def test_upgrade_publication_keeps_project_clean(versioned_project):
    from booley.harness import upgrade_review

    _root, data, repo = versioned_project
    upgrade_review.observe(data, current_version="0.3.0", now="2026-10-10T00:00:00Z")
    assert upgrade_review.state_path(data).is_file()
    assert_clean(repo)


def test_job_slot_publication_keeps_project_clean(versioned_project):
    from booley.runtime.job_slots import CLASS_MEMORY, MemoryClaim, SlotStore

    _root, data, repo = versioned_project
    store = SlotStore(data / "common/runtime/jobs/slots", now=lambda: 100.0)
    token = store.submit(
        CLASS_MEMORY, pid=1, argv=["fixture"], memory=MemoryClaim(budget_mb=1024, run_alone=True)
    )
    try:
        assert (data / "common/runtime/jobs/slots/admission.db").is_file()
        assert_clean(repo)
    finally:
        store.release(token)
    assert_clean(repo)


def test_default_mutation_log_storage_keeps_project_clean(versioned_project, monkeypatch):
    from booley.flows.mutation import workspace as mutation_workspace

    root, data, repo = versioned_project
    monkeypatch.chdir(root)
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    monkeypatch.delenv("BOOLEY_LOGS_DIR", raising=False)
    mutant_log = mutation_workspace.mutant_logs_dir() / "mutant_1.log"
    mutant_log.parent.mkdir(parents=True, exist_ok=True)
    mutant_log.write_bytes(b"mutant simulator output\n")
    assert mutant_log.is_file()
    # No ignore pattern names build/: its own .gitignore keeps the tree clean.
    assert mutant_log.is_relative_to(booley_dir_parts.BUILD.under(data))
    assert_clean(repo)
