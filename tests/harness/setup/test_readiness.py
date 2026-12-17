"""Migrated readiness diagnostic contracts exercised through owning interfaces."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.audit import host_environment
from booley.audit.diagnostic_results import Severity
from booley.core.host_shell import quote_arg
from booley.harness.setup import readiness
from booley.harness.setup.guidance_links import ensure_guidance_links
from booley.runtime.paths import skills_dir
from booley.runtime.runtime_context import RuntimeLocation
from tests.booley_checkouts_support import isolate_git, main_project, snapshot
from tests.docker_cli_guard import route_bounded_capture_through_subprocess_run
from tests.fake_docker_executable import install_fake_docker
from tests.git_command_fake import GitCommandFake
from tests.harness.doctor_run_support import write_project
from tests.project_runtime_git_support import git
from tests.sandbox_venue_fake import place


def test_doctor_prefers_linked_checkout_project_snapshot(tmp_path, monkeypatch):
    """F-25: Doctor config and design inputs must share one checkout."""
    canonical_root = tmp_path / "canonical"
    checkout_root = tmp_path / "ticket-checkout"
    canonical_root.mkdir()
    checkout_root.mkdir()
    canonical_dir = write_project(canonical_root)
    checkout_dir = write_project(checkout_root)
    checkout_toml = checkout_dir / "config" / "booley.toml"
    checkout_toml.write_text(
        checkout_toml.read_text(encoding="utf-8").replace('name = "unit"', 'name = "ticket"'),
        encoding="utf-8",
    )
    monkeypatch.setenv("BOOLEY_DIR", str(canonical_dir))

    audit = readiness.load_project(checkout_root).project

    assert audit is not None
    assert audit.booley_dir == checkout_dir.resolve()
    assert audit.booley_toml["project"]["name"] == "ticket"
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    assert audit.common_booley_dir == checkout_dir.resolve()


def test_doctor_names_enabled_flags_without_changing_its_verdict(
    tmp_path, monkeypatch, feature_flags
):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    plain_root = tmp_path / "plain"
    flagged_root = tmp_path / "flagged"
    plain_root.mkdir()
    flagged_root.mkdir()
    write_project(plain_root)
    feature_flags.enable(write_project(flagged_root), "test-flag")

    plain = readiness.load_project(plain_root).report
    flagged = readiness.load_project(flagged_root).report

    assert flagged.health == plain.health
    assert not any("test-flag" in f.message for f in plain.findings)
    named = [f for f in flagged.findings if "test-flag" in f.message]
    assert [f.severity for f in named] == ["pass"]


def _core(name: str) -> str:
    return f"CAPI=2:\nname: ::{name}:0\n"


@pytest.mark.parametrize(
    ("cores", "failure", "left"),
    [
        pytest.param({"repo.core": "repo"}, None, False, id="clean"),
        # Cores directly under .booley/ are skipped, so their Targets silently vanish.
        pytest.param({".booley/stranded.core": "s"}, "stranded.core", False, id="stranded"),
        pytest.param(
            {".booley/.git": "gitdir: ../.git/worktrees/vbd\n", ".booley/stranded.core": "s"},
            "stranded.core",
            False,
            id="versioned-booley-dir-still-fails-stranded",
        ),
        pytest.param(
            {
                ".booley/common/worktrees/t1/copy.core": "c",
                ".booley/.baseline-wt-7-abc/.git": "gitdir: ../../.git/worktrees/old\n",
                ".booley/.baseline-wt-7-abc/copy.core": "c",
                ".booley/tmp/fusesoc-isolated-cores/copy.core": "c",
                # A T3 Code thread's checkout and its Paired Checkout.
                ".booley/t3-worktrees/work/t3-1a2b/rtl/copy.core": "c",
                ".booley/t3-worktrees/work/t3-1a2b/.booley/cores/copy.core": "c",
            },
            None,
            False,
            id="worktree-and-registry-copies",
        ),
        pytest.param(
            {".booley/notes/worktrees/x.core": "n"}, "notes", False, id="nested-worktrees-name"
        ),
        pytest.param(
            {"repo.core": "dup", ".booley/config/cores/s.core": "dup"},
            None,
            True,
            id="same-vlnv-left-in-booley-cores",
        ),
        pytest.param(
            {".booley/config/cores/s.core": "old"}, None, True, id="left-in-booley-cores"
        ),
        # The core scan reads cores/tmp too, so the transient-folder filter must not hide it.
        pytest.param(
            {".booley/config/cores/tmp/s.core": "old"}, None, True, id="left-in-cores-tmp"
        ),
    ],
)
def test_booley_dir_cores_are_graded(
    tmp_path: Path, cores: dict[str, str], failure: str | None, left: bool
):
    """Cores left in .booley/config/cores warn; other cores in the Booley Directory fail."""
    root = tmp_path / "repo"
    (root / ".booley" / "config" / "cores").mkdir(parents=True)
    for rel, name in cores.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(_core(name) if rel.endswith(".core") else name, encoding="utf-8")
    audit = readiness.ProjectAudit(root, root / ".booley", {}, "")

    findings = readiness.check_booley_dir_cores(audit).findings

    warn_findings = [f for f in findings if f.severity is Severity.WARN]
    assert [f.check_id for f in warn_findings] == (["stealth.booley-dir-cores"] if left else []), (
        findings
    )
    if left:
        assert warn_findings[0].subject == ".booley/config/cores"
    failures = [f.message for f in findings if f.severity is Severity.FAIL]
    if failure is None:
        assert failures == [], findings
    else:
        assert any(failure in message for message in failures), findings


_SCOPED = "- The MCP tools below exist only {}.\n- At the start of a tab, call `booley_status`.\n"


@pytest.mark.parametrize(
    ("body", "links", "warnings"),
    [
        pytest.param(_SCOPED.format("inside the Sandbox"), True, [], id="scoped-sandbox"),
        pytest.param(_SCOPED.format("Session Runtime"), True, [], id="scoped-runtime"),
        # The root CLAUDE.md link resolves on the host too, so unscoped guidance tells a
        # host-side agent to call MCP tools that do not exist there.
        pytest.param(
            "- At the start of a tab, call `booley_status`.\n",
            True,
            ["guidance.session-runtime-scope"],
            id="unscoped-tools",
        ),
        pytest.param("# AGENTS.md\n\n- Project purpose: a UART.\n", True, [], id="no-tools"),
        # The template Doctor's fix hint points at must itself pass.
        pytest.param(None, True, [], id="shipped-template"),
        pytest.param("# Project guidance\n", False, ["guidance.links-unhealthy"], id="no-links"),
    ],
)
def test_guidance_must_scope_booley_tools_to_the_sandbox(
    tmp_path: Path, body: str | None, links: bool, warnings: list[str]
):
    booley_dir = tmp_path / ".booley"
    (booley_dir / "config").mkdir(parents=True)
    template = skills_dir() / "booley-setup" / "AGENTS_TEMPLATE.md"
    text = template.read_text(encoding="utf-8") if body is None else body
    (booley_dir / "config" / "AGENTS.md").write_text(text, encoding="utf-8")
    if links:
        ensure_guidance_links(tmp_path, booley_dir)

    report = readiness.check_guidance(readiness.ProjectAudit(tmp_path, booley_dir, {}, ""))

    assert [f.check_id for f in report.findings if f.severity is not Severity.PASS] == warnings
    assert all(f.severity in (Severity.PASS, Severity.WARN) for f in report.findings)
    assert any("root links current" in f.message for f in report.findings) is links
    # Doctor only reports broken links; `booley init` owns the repair.
    assert all((tmp_path / name).exists() is links for name in ("AGENTS.md", "CLAUDE.md"))
    unhealthy = [f for f in report.findings if f.check_id == "guidance.links-unhealthy"]
    assert all("booley init" in f.fix for f in unhealthy)


def test_linked_worktree_remedies_do_not_name_booley_init(tmp_path: Path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    place(monkeypatch, RuntimeLocation.HOST)
    main = main_project(tmp_path)
    worktree = snapshot(main)
    booley_dir = worktree / ".booley"
    (booley_dir / "config" / "AGENTS.md").write_text("# Guidance\n", encoding="utf-8")
    audit = readiness.ProjectAudit(worktree, booley_dir, {"stealth": {"enabled": True}}, "")
    [finding] = [
        f
        for f in readiness.check_guidance(audit).findings
        if f.check_id == "guidance.links-unhealthy"
    ]

    assert "`booley worktree prepare`" in finding.fix
    assert "booley init" not in finding.fix


def test_linked_worktree_remedies_name_the_checkout_that_owns_them(tmp_path: Path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    place(monkeypatch, RuntimeLocation.HOST)
    main = main_project(tmp_path)
    worktree = snapshot(main)
    init = f"booley init --project {quote_arg(str(main.resolve()))}"
    booley_dir = worktree / ".booley"
    audit = readiness.ProjectAudit(worktree, booley_dir, {"stealth": {"enabled": True}}, "")

    # The repository config belongs to the main checkout.
    request = readiness.WorktreePortabilityRequest(
        project=audit, docker_exe=None, sandbox_image="booley-sandbox", inside_runtime=False
    )
    policy = [
        f.fix
        for f in readiness.inspect_worktree_portability(request).findings
        if "worktree.useRelativePaths is unset" in f.message
    ]
    assert policy and set(policy) == {f"run `{init}`"}


@pytest.mark.parametrize("own", [False, True], ids=["inherits-main", "own-directory"])
@pytest.mark.parametrize(
    ("toml", "message"),
    [(None, "booley.toml missing"), ('[agent]\nclis = ["nope"]\n', "nope")],
    ids=["missing", "invalid-agent"],
)
def test_booley_toml_remedies_name_main_only_when_the_worktree_reads_mains_directory(
    tmp_path: Path, monkeypatch, own: bool, toml: str | None, message: str
):
    isolate_git(tmp_path, monkeypatch)
    place(monkeypatch, RuntimeLocation.HOST)
    main = main_project(tmp_path)
    if own:
        worktree = snapshot(main)
    else:
        worktree = main / ".booley" / "t3-worktrees" / "t1"
        git(main, "worktree", "add", "-q", "--detach", str(worktree))
    config = (worktree if own else main) / ".booley" / "config" / "booley.toml"
    if toml is None:
        config.unlink()
    else:
        config.write_text(toml, encoding="utf-8")

    [finding] = [
        f
        for f in readiness.load_project(worktree).report.findings
        if message in f.message and f.fix
    ]

    scope = "" if own else f" --project {quote_arg(str(main.resolve()))}"
    assert finding.fix.endswith(f"booley init{scope}")


def test_project_audit_reports_a_missing_booley_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    loaded = readiness.load_project(tmp_path)
    assert loaded.booley_dir is None
    assert loaded.project is None
    assert any("Booley Directory not found" in f.message for f in loaded.report.findings)


@pytest.mark.parametrize(
    "severity",
    [host_environment.EnvironmentSeverity.FAIL, host_environment.EnvironmentSeverity.WARN],
)
def test_installation_check_preserves_environment_failures_and_warning_identity(
    monkeypatch, severity
):
    """The installation check keeps an environment finding's severity, fix and warning ID."""
    observation = host_environment.EnvironmentFinding(
        severity,
        "legacy package observation",
        "remove legacy package",
        "host.legacy-package" if severity is host_environment.EnvironmentSeverity.WARN else None,
    )
    monkeypatch.setattr(host_environment, "audit_legacy_distribution", lambda: observation)
    findings = readiness.inspect_installation().findings
    assert [f.severity for f in findings[:2]] == [Severity.PASS, Severity.PASS]
    assert findings[0].message.startswith("Python 3.")
    assert findings[1].message.startswith("booley package v")
    (actual,) = [f for f in findings if f.message == observation.message]
    assert actual.severity == severity.value
    assert (actual.fix, actual.check_id) == (observation.fix, observation.check_id)


_GIT_NEW = "git version 2.53.0\n"
_GIT_OLD = "git version 2.47.9\n"


@pytest.mark.parametrize(
    ("external", "inside_runtime", "host_git", "sandbox_git", "expected", "version_fix"),
    [
        pytest.param(
            True,
            False,
            _GIT_NEW,
            None,
            ("[sandbox].image", "booley host doctor"),
            ("sandbox-image-git", "[sandbox].image is present locally"),
            id="host-external-probe-failed",
        ),
        pytest.param(
            True,
            False,
            _GIT_NEW,
            _GIT_OLD,
            ("Git 2.48",),
            ("sandbox-image-git", "update the configured [sandbox].image"),
            id="host-external-old-git",
        ),
        pytest.param(
            True,
            True,
            _GIT_NEW,
            _GIT_NEW,
            ("booley host doctor",),
            None,
            id="sandbox-false-policy",
        ),
        pytest.param(
            True,
            True,
            _GIT_NEW,
            _GIT_OLD,
            ("[sandbox].image", "Git 2.48"),
            ("sandbox-git", "update the configured [sandbox].image"),
            id="sandbox-external-old-git",
        ),
        pytest.param(
            False,
            True,
            _GIT_NEW,
            _GIT_OLD,
            ("Sandbox Image provides Git 2.48", "booley host doctor"),
            ("sandbox-git", "install or restore Git 2.48"),
            id="sandbox-managed-old-git",
        ),
        pytest.param(
            False,
            False,
            _GIT_OLD,
            _GIT_NEW,
            ("host Git", "booley host doctor"),
            ("host-git", "install or restore Git 2.48"),
            id="host-old-git",
        ),
        pytest.param(
            False,
            False,
            _GIT_NEW,
            _GIT_OLD,
            ("update the Sandbox Image", "booley host doctor"),
            ("sandbox-image-git", "install or restore Git 2.48"),
            id="host-managed-old-git",
        ),
        pytest.param(
            False,
            False,
            _GIT_NEW,
            None,
            ("Docker and the Sandbox Image", "booley host doctor"),
            ("sandbox-image-git", "install or restore Git 2.48"),
            id="host-managed-probe-failed",
        ),
    ],
)
def test_worktree_portability_hint_avoids_booley_init_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    external: bool,
    inside_runtime: bool,
    host_git: str,
    sandbox_git: str | None,
    expected: tuple[str, ...],
    version_fix: tuple[str, str] | None,
):
    """Doctor must not point back to `booley init` when relative worktrees cannot succeed."""
    isolate_git(tmp_path, monkeypatch)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX if inside_runtime else RuntimeLocation.HOST)
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "--local", "worktree.useRelativePaths", "false")
    image = "custom-sandbox" if external else "booley-sandbox"
    booley_dir = write_project(root, sandbox_image=image if external else None)
    audit = readiness.ProjectAudit(root, booley_dir, {}, "")
    route_bounded_capture_through_subprocess_run(monkeypatch, readiness)
    fake = GitCommandFake.install(monkeypatch)
    git_stdout = (sandbox_git or "") if inside_runtime else host_git
    fake.answer("git", "--version", returncode=0, stdout=git_stdout.encode())
    replies: dict[str, tuple[int, str]] = {"": (1, "entrypoint failed")}
    if sandbox_git is not None:
        replies["--pull=never --entrypoint=git --version"] = (0, sandbox_git)
    fake_docker = install_fake_docker(tmp_path / "docker-bin", monkeypatch, replies)
    request = readiness.WorktreePortabilityRequest(
        audit, None if inside_runtime else "docker", image, inside_runtime
    )
    findings = readiness.inspect_worktree_portability(request).findings
    policy = [f for f in findings if "worktree.useRelativePaths is false" in f.message]
    assert policy and all(
        "booley init" not in f.fix and all(s in f.fix for s in expected) for f in policy
    )
    if version_fix is not None:
        subject, snippet = version_fix
        (ver_finding,) = [f for f in findings if f.subject == subject]
        assert snippet in ver_finding.fix
    if external and not inside_runtime and sandbox_git is None:
        fake_docker.replies.replace(
            {
                "": (1, "entrypoint failed"),
                "--pull=never --entrypoint=git --version": (0, "git version 2.53.0\n"),
            }
        )
        converged = readiness.inspect_worktree_portability(request).findings
        policy_after = [f for f in converged if "worktree.useRelativePaths is false" in f.message]
        assert policy_after and all("booley init" in f.fix for f in policy_after)
