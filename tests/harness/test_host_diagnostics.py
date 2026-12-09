"""Host diagnostics use Bootstrap observations without initiating preparation."""

import hashlib
import json
import os
import shutil
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import pytest

from booley.audit import host_environment
from booley.audit.diagnostic_results import Severity
from booley.config.host_config import SandboxHostPolicy
from booley.core.host_shell import quote_arg
from booley.eda.provisioning import authority
from booley.harness import host_diagnostics
from booley.harness.eda_grants import COORDINATOR
from booley.projects import inventory
from booley.runtime import host_install
from booley.runtime.host_install import HostInstallationIdentity
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import issuance_invalidation, session_admission, session_issuance
from tests import eda_grant_support
from tests.booley_checkouts_support import isolate_git, main_project, snapshot
from tests.conftest import symlink_or_skip
from tests.path_tool_fake import PathToolFake
from tests.sandbox_venue_fake import place


def _identity() -> HostInstallationIdentity:
    return HostInstallationIdentity(
        schema_version=1,
        version="1.2.3",
        revision="abc123",
        payload_fingerprint="f" * 64,
        executable="/usr/local/bin/booley",
        interpreter="/usr/local/bin/python3",
        distribution_root="/opt/booley",
    )


def _record_installation(identity: HostInstallationIdentity) -> None:
    """Write the canonical record in the persisted format ``load_host_installation`` reads."""
    path = host_install.host_installation_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(json.dumps(asdict(identity)).encode())


@dataclass
class OfflineHost:
    """What the replaced host observations answer; the intents Bootstrap was asked for."""

    findings: tuple = ()
    policy: SandboxHostPolicy | None = None
    running: HostInstallationIdentity | None = None
    intents: tuple = ()


@pytest.fixture
def offline_host(monkeypatch, tmp_path):
    """A host whose `inspect_host` reaches every check offline, with a recorded installation.

    The search path holds no ``booley`` and no ``docker`` unless a test adds one.
    """
    host = OfflineHost(running=_identity())
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    place(monkeypatch, RuntimeLocation.HOST)
    _record_installation(_identity())
    bootstrap = host_diagnostics.bootstrap

    def reconcile(intent):
        host.intents += (intent,)
        return bootstrap.BootstrapResult(intent, host.findings, policy=host.policy)

    # Bootstrap's pending, warning and error states come from host provisioning.
    monkeypatch.setattr(bootstrap, "reconcile_bootstrap", reconcile)
    # The running identity is this process's argv[0], interpreter and installed payload.
    monkeypatch.setattr(
        host_diagnostics, "current_host_installation", lambda _source: host.running
    )
    skip = host_environment.EnvironmentFinding(
        host_environment.EnvironmentSeverity.SKIP, "offline"
    )
    # The clock probe uses the network.
    monkeypatch.setattr(host_environment, "probe_host_clock", lambda: skip)
    return host


def _bootstrap_finding(state: str):
    bootstrap = host_diagnostics.bootstrap
    return bootstrap.BootstrapFinding("docker", bootstrap.BootstrapState[state], "observed")


@pytest.mark.parametrize(
    "state, severity, check_id",
    [
        ("CURRENT", Severity.PASS, None),
        ("PENDING", Severity.WARN, "host.bootstrap-pending"),
        ("WARNING", Severity.WARN, "host.bootstrap-warning"),
        ("ERROR", Severity.FAIL, None),
    ],
)
def test_host_bootstrap_states_are_complete_typed_findings(
    monkeypatch, tmp_path, offline_host, state, severity, check_id
):
    offline_host.findings = (_bootstrap_finding(state),)
    docker = PathToolFake.install(tmp_path / "bin", "docker", monkeypatch)

    result = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path)

    finding = next(f for f in result.report.findings if "Host Bootstrap docker" in f.message)
    assert (finding.severity, finding.check_id) == (severity, check_id)
    assert finding.subject == ("docker" if check_id else None)
    assert offline_host.intents == (host_diagnostics.Intent.CHECK,)
    if state == "CURRENT":
        assert os.path.normcase(result.docker_exe) == os.path.normcase(docker.executable)
    else:
        assert result.docker_exe is None


@pytest.mark.parametrize(
    ("docker_state", "policy", "expected_egress_messages"),
    [
        pytest.param(
            "ERROR",
            SandboxHostPolicy(egress="unproxied"),
            [
                "host Sandbox egress mode: unproxied",
                "running Sandbox egress check skipped - Docker is not ready",
            ],
            id="docker-not-ready-skips-inventory",
        ),
        pytest.param("CURRENT", None, [], id="unparsed-host-config-reports-no-egress"),
    ],
)
def test_host_egress_check_never_lists_sandboxes_without_ready_docker_and_policy(
    monkeypatch, tmp_path, offline_host, docker_state, policy, expected_egress_messages
):
    """The Sandbox inventory runs only when Docker is ready and the host policy parsed."""
    from tests.fake_docker_executable import install_fake_docker

    offline_host.findings = (_bootstrap_finding(docker_state),)
    offline_host.policy = policy
    if docker_state == "CURRENT":
        install_fake_docker(tmp_path / "docker-bin", monkeypatch, {})
    monkeypatch.setattr(
        session_admission,
        "running_sandboxes",
        lambda **_kw: pytest.fail("Sandbox inventory listed"),
    )
    findings = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path).report.findings
    egress_messages = [f.message for f in findings if "egress" in f.message]
    assert egress_messages == expected_egress_messages


def test_in_runtime_host_diagnosis_does_not_prepare_or_probe_host(monkeypatch, tmp_path):
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setattr(
        host_diagnostics.bootstrap,
        "reconcile_bootstrap",
        lambda *_a: pytest.fail("host preparation"),
    )
    monkeypatch.setattr(
        host_environment, "probe_host_clock", lambda: pytest.fail("host clock probe")
    )
    result = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path)
    assert result.docker_exe is None
    assert any(
        f.severity is Severity.SKIP and "inside" in f.message for f in result.report.findings
    )


@pytest.mark.parametrize(
    "case, severity, present, fix",
    [
        pytest.param(
            "canonical",
            Severity.PASS,
            (
                "v1.2.3 revision=abc123 fingerprint=abcdef012345",
                "/opt/booley",
                "executable=/usr/local/bin/booley",
            ),
            "",
            id="canonical",
        ),
        pytest.param(
            "mismatched",
            Severity.FAIL,
            ("does not match the canonical host installation", "revision abc123 -> def456"),
            "booley bootstrap --update",
            id="mismatched",
        ),
        pytest.param(
            "missing",
            Severity.FAIL,
            ("canonical host installation is not recorded",),
            "booley bootstrap",
            id="missing",
        ),
    ],
)
def test_host_diagnosis_reports_the_installation_state(
    tmp_path, offline_host, case, severity, present, fix
):
    identity = replace(_identity(), payload_fingerprint="abcdef0123456789")
    _record_installation(identity)
    offline_host.running = identity
    if case == "mismatched":
        offline_host.running = replace(identity, revision="def456")
    if case == "missing":
        host_install.host_installation_path().unlink()

    findings = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path).report.findings

    (finding,) = [f for f in findings if "host installation" in f.message]
    assert (finding.severity, finding.fix) == (severity, fix)
    for text in present:
        assert text in finding.message
    if case == "mismatched":
        assert identity.distribution_root not in finding.message


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell-script stand-ins for booley")
def test_host_diagnosis_lists_shadowing_path_install(tmp_path, monkeypatch, offline_host):
    paths: list[Path] = []
    for directory, version in (("old", "0.9.0"), ("new", "1.2.3")):
        (tmp_path / directory).mkdir()
        script = tmp_path / directory / "booley"
        script.write_bytes(f"#!/bin/sh\necho 'booley {version} (abc, x)'\n".encode())
        script.chmod(0o755)
        paths.append(script.resolve())
    old, new = paths
    monkeypatch.setenv("PATH", os.pathsep.join(str(item.parent) for item in paths))
    identity = replace(_identity(), executable=str(old), version="0.9.0")
    _record_installation(identity)
    offline_host.running = replace(
        identity, executable=str(new), version="1.2.3", revision="def456"
    )

    findings = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path).report.findings

    (finding,) = [f for f in findings if "host installation" in f.message]
    assert finding.severity is Severity.FAIL
    assert f"{old} (v0.9.0, recorded), {new} (v1.2.3, running)" in finding.message
    assert finding.fix == (
        "remove or upgrade the installs listed before the one you want, "
        "or run `booley bootstrap --update` to record the running one"
    )


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize(
    "directory, executable", [(False, None), (True, None), (False, "/bin/agent")]
)
def test_agent_detection_uses_config_or_executable(
    tmp_path, monkeypatch, provider, directory, executable
):
    monkeypatch.setattr(host_environment.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(host_environment.shutil, "which", lambda _name: executable)
    if directory:
        (tmp_path / f".{provider}").mkdir()
    result = host_environment.inspect_agent_installation(provider)
    assert result.installed is (directory or executable is not None)
    assert result.config_present is directory
    assert result.executable == executable


@pytest.mark.parametrize(
    "severity",
    [host_environment.EnvironmentSeverity.FAIL, host_environment.EnvironmentSeverity.WARN],
)
def test_host_diagnostics_preserves_environment_failures_and_warning_identity(
    monkeypatch, tmp_path, severity
):
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    observation = host_environment.EnvironmentFinding(
        severity,
        "legacy package observation",
        "remove legacy package",
        "host.legacy-package" if severity is host_environment.EnvironmentSeverity.WARN else None,
    )
    monkeypatch.setattr(host_environment, "audit_legacy_distribution", lambda: observation)
    report = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path).report
    actual = next(f for f in report.findings if f.message == observation.message)
    assert actual.severity == severity.value
    assert (actual.fix, actual.check_id) == (observation.fix, observation.check_id)


def _assert_store_repairs(findings, count: int, main: Path | None) -> None:
    """From a linked worktree the repair points at the message's command, naming no Project."""
    reissue = "`booley init --seed`"
    if main is not None:
        reissue = "the `booley init --seed --project` command it names"
    fixes = [f.fix for f in findings if "reissue with" in f.fix]
    assert len(fixes) == count
    for fix in fixes:
        assert f"then remove the file and reissue with {reissue}); " in fix
        assert main is None or str(main) not in fix


@pytest.fixture
def own_checkout(tmp_path: Path, monkeypatch, checkout: str) -> tuple[Path, Path | None]:
    """This Project's root and, for a linked worktree, the main checkout that owns it.

    Request it before ``offline_host``, which takes Git off the search path.
    """
    if checkout == "linked":
        isolate_git(tmp_path, monkeypatch)
        main = main_project(tmp_path)
        return snapshot(main), main.resolve()
    root = tmp_path / "own"
    root.mkdir()
    return root, None


@pytest.mark.parametrize("checkout", ["main", "linked"])
def test_host_doctor_reports_session_store_file_named_for_another_root(
    tmp_path: Path, own_checkout, offline_host
):
    """A Session store file not named for the Project Root it holds fails Doctor read-only."""
    held_root = str(tmp_path / "project")
    misnamed = []
    for module, attribute in (
        (session_issuance, "stamp_store"),
        (issuance_invalidation, "journal_store"),
    ):
        store = getattr(module, attribute)()
        store.private.ensure_directory()
        path = store.private.root / (hashlib.sha256(b"another-root").hexdigest() + ".json")
        store.private.atomic_write_text(path.name, json.dumps({"project_root": held_root}))
        misnamed.append((path, path.read_bytes()))

    own_root, main = own_checkout

    result = host_diagnostics.inspect_host(own_root, sandbox_root=own_root)

    findings = result.report.findings
    _assert_store_repairs(findings, len(misnamed), main)
    failures = [f for f in findings if f.severity is Severity.FAIL]
    notes = [f for f in findings if f.severity is Severity.NOTE]
    # Another Project's stamp never fails this Project: stamps are read per Project only.
    assert len(failures) == len(misnamed) - 1
    assert len(notes) == 1
    stamp_path, stamp_before = misnamed[0]
    assert "another Project's Sandbox issuance stamp is unusable" in notes[0].message
    assert str(stamp_path) in notes[0].message
    assert "booley init --seed --project" in notes[0].message
    assert "run any Docker commands it names" in notes[0].fix
    (journal_failure,) = failures
    for (path, before), failure in zip(misnamed, (None, journal_failure), strict=True):
        assert path.read_bytes() == before
        if failure is not None:
            assert str(path) in failure.message
            assert "booley init --seed --project" in failure.message
    assert stamp_path.read_bytes() == stamp_before
    assert "docker container rm -f" in journal_failure.message
    assert "run any Docker commands it names" in journal_failure.fix
    assert "then rerun `booley host doctor`;" in journal_failure.fix


@pytest.mark.parametrize("broken", ["content", "symlink"])
def test_host_doctor_fails_for_this_projects_unusable_stamp_only(
    tmp_path: Path, offline_host, broken
):
    """A broken stamp is one Project's problem: a NOTE for another Project, FAIL for this one."""
    own_root = tmp_path / "own"
    own_root.mkdir()
    stamps = session_issuance.stamp_store()
    stamps.private.ensure_directory()
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    own_name = stamps.filename(str(own_root.resolve()))
    other_name = hashlib.sha256(b"unrelated").hexdigest() + ".json"

    def break_stamp(name: str) -> None:
        if broken == "content":
            stamps.private.atomic_write_text(name, "not json")
        else:
            symlink_or_skip(stamps.private.root / name, target, target_is_directory=False)

    break_stamp(other_name)
    findings = host_diagnostics.inspect_host(own_root, sandbox_root=own_root).report.findings
    assert not [f for f in findings if f.severity is Severity.FAIL]
    notes = [f for f in findings if f.severity is Severity.NOTE]
    assert len(notes) == 1 and other_name in notes[0].message

    break_stamp(own_name)
    findings = host_diagnostics.inspect_host(own_root, sandbox_root=own_root).report.findings
    failures = [f for f in findings if f.severity is Severity.FAIL]
    notes = [f for f in findings if f.severity is Severity.NOTE]
    assert len(failures) == 1 and own_name in failures[0].message
    assert len(notes) == 1 and other_name in notes[0].message


def test_host_doctor_passes_healthy_session_stores(tmp_path: Path, offline_host):
    """Doctor counts per-Project Session store files named for their Project Roots."""
    project_root = str(tmp_path / "project")
    stores = (session_issuance.stamp_store(), issuance_invalidation.journal_store())
    for store in stores:
        store.write(project_root, json.dumps({"project_root": project_root}))
    findings = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path).report.findings

    assert not [f for f in findings if f.severity is Severity.FAIL]
    assert any(f"Session stores: {len(stores)} per-Project file(s)" in f.message for f in findings)


def _remembered_project(root: Path) -> str:
    """Remember an initialized Project and return its stored root."""
    (root / ".booley").mkdir(parents=True)
    inventory.remember_project(root)
    return str(root.resolve())


def _granted_then_deleted_project(root: Path) -> str:
    """Grant a Project through the public coordinator, then delete its directory."""
    (root / ".git").mkdir(parents=True)
    eda_grant_support.register_license()
    grant = COORDINATOR.add(
        root, authority.VIVADO_KIND, installation=None, license_profile="registered"
    )
    shutil.rmtree(root)
    return grant.project_root


def _forgotten_stamp_findings(findings) -> list:
    return [f for f in findings if "belong to deleted Projects" in f.message]


def test_host_doctor_notes_once_for_stamps_of_deleted_forgotten_projects(
    tmp_path: Path, offline_host
):
    """Only stamps of deleted roots outside the Project Inventory raise the NOTE."""
    remembered = _remembered_project(tmp_path / "remembered")
    # A remembered Project whose directory is gone is still in the inventory: no NOTE.
    remembered_gone = _remembered_project(tmp_path / "remembered-gone")
    shutil.rmtree(remembered_gone)
    granted_gone = _granted_then_deleted_project(tmp_path / "granted-gone")
    seeded = tmp_path / "seeded-worktree"
    seeded.mkdir()
    deleted = [str(tmp_path / "gone-a"), str(tmp_path / "gone-b")]
    stamps = session_issuance.stamp_store()
    for root in (remembered, remembered_gone, granted_gone, str(seeded), *deleted):
        stamps.write(root, json.dumps({"project_root": root}))

    report = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path).report
    findings = report.findings

    notes = _forgotten_stamp_findings(findings)
    assert len(notes) == 1
    note = notes[0]
    assert note.severity is Severity.NOTE
    assert note.message.startswith("2 ")
    command = " ".join(quote_arg(root) for root in deleted)
    assert f"booley projects prune-stamps {command}" in note.fix
    details = [d.message.strip() for d in report.details if not d.verbose_only]
    assert details == deleted
    for kept in (remembered, remembered_gone, granted_gone, str(seeded)):
        assert kept not in note.fix
        assert kept not in details


def test_host_doctor_skips_forgotten_stamp_check_when_inventory_is_unreadable(
    tmp_path: Path, offline_host
):
    """A corrupt Project Inventory skips the check instead of failing or crashing Doctor."""
    gone = str(tmp_path / "gone")
    session_issuance.stamp_store().write(gone, json.dumps({"project_root": gone}))
    inventory.state_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    inventory.state_path().write_bytes(b"not json")
    inventory.state_path().chmod(0o600)
    findings = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path).report.findings

    assert not _forgotten_stamp_findings(findings)
    skips = [f for f in findings if f.severity is Severity.SKIP]
    assert any("forgotten-Project stamp check skipped" in f.message for f in skips)
    assert any("Project Inventory is unreadable" in f.message for f in skips)


def test_host_doctor_does_not_call_an_unreadable_root_deleted(
    monkeypatch, tmp_path: Path, offline_host
):
    """A root that cannot be checked (EACCES, stale mount) never earns a purge remedy."""
    unreadable = str(tmp_path / "unreadable")
    session_issuance.stamp_store().write(unreadable, json.dumps({"project_root": unreadable}))
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if str(path) == unreadable:
            raise PermissionError(13, "Permission denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    findings = host_diagnostics.inspect_host(tmp_path, sandbox_root=tmp_path).report.findings

    assert not _forgotten_stamp_findings(findings)
