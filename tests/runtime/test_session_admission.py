"""Host-wide Sandbox admission policy."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.time_budget import scaled

from booley.config.host_config import host_config_path
from booley.core import host_shell
from booley.core.user_paths import config_dir
from booley.runtime import devcontainer as dc
from booley.runtime import (
    platform_paths,
    sandbox_apply,
    session_admission,
    session_issuance,
    session_runtime,
)
from booley.runtime.session_runtime import session_container_name


def _vscode_inspection(
    project: Path,
    *,
    container_id: str = "editor-id",
    running: bool = False,
    started: str = "0001-01-01T00:00:00Z",
    project_id: str | None = None,
) -> dict:
    return {
        "Id": container_id,
        "Name": "/editor",
        "Created": "2026-09-27T08:00:00.123456Z",
        "Config": {
            "Labels": {
                "booley.role": "interactive",
                "devcontainer.local_folder": str(project),
                "booley.project-id": project_id or dc.canonical_project_id(project),
            }
        },
        "State": {"Running": running, "StartedAt": started},
        "Mounts": [],
    }


@pytest.fixture(autouse=True)
def docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeDocker:
    """An empty host: the default runner's ``docker`` lists nothing until a test serves rows."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {})


def _headless_inspection(container_id: str, name: str, root: Path) -> dict:
    """A running headless Sandbox of the Project at *root*."""
    started = "2026-09-27T08:00:00Z"
    return {
        "Id": container_id,
        "Name": f"/{name}",
        "Created": started,
        "Config": {"Labels": {"booley.role": "interactive"}},
        "State": {"Running": True, "StartedAt": started},
        "Mounts": [{"Type": "bind", "Source": str(root), "Destination": "/work"}],
    }


def _host_config(text: str) -> Path:
    """Write the user's host config; the claim store requires private directories."""
    path = host_config_path()
    for directory in (config_dir().parent, config_dir()):
        directory.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def _cap(max_sessions: int) -> None:
    _host_config(f"[sandbox]\nmax_sessions = {max_sessions}\n")


def _serve(docker: FakeDocker, documents: dict[str, dict]) -> None:
    """Answer the listings and inspections of *documents*; serve again after editing one."""
    running, every = "", ""
    for container_id, document in documents.items():
        folder = document["Config"]["Labels"].get("devcontainer.local_folder", "")
        every += f"{container_id}\teditor\t{folder}\n"
        if document["State"]["Running"]:
            running += f"{container_id}\teditor\n"
        docker.answer("inspect", container_id, stdout=json.dumps(document))
    docker.answer("ps", stdout=running)
    docker.answer("ps", "-a", stdout=every)


def _listing(docker: FakeDocker, rows: list[str], document: dict | None = None) -> None:
    """Answer ``docker ps`` with *rows* and each inspection with *document*, or fail it."""
    docker.answer("ps", stdout="".join(f"{row}\n" for row in rows))
    if document is None:
        docker.answer("inspect", code=1, stderr="no workspace mount")
    else:
        docker.answer("inspect", stdout=json.dumps(document))


def _inspected(docker: FakeDocker) -> list[str]:
    return [call[2] for call in docker.calls if call[:2] == ["container", "inspect"]]


@pytest.mark.parametrize(
    ("now", "age"),
    [
        (datetime(2026, 9, 27, 10, 0, tzinfo=UTC), "started 2h ago"),
        (datetime(2026, 9, 27, 8, 0, 1, tzinfo=UTC), "started just now"),
    ],
)
def test_new_sandbox_at_cap_is_refused_with_live_project_and_age(
    tmp_path: Path, docker: FakeDocker, now: datetime, age: str
) -> None:
    current = tmp_path / "current"
    current.mkdir()
    other = tmp_path / "other project"
    other.mkdir()
    _listing(docker, ["abc\texisting"], _headless_inspection("abc", "existing", other))
    _cap(1)

    with pytest.raises(session_admission.AdmissionError) as caught:
        session_admission.admit_start(current, target_name="new", now=now)

    message = str(caught.value)
    assert "max_sessions=1" in message
    assert f"Project {other}" in message
    assert age in message
    assert session_admission.shell_command(["booley", "session", "down", "--project"]) in message
    assert "existing" in message


def test_pending_editor_claim_takes_the_last_slot_and_is_idempotent(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    _cap(1)

    assert session_admission.claim_vscode_start(first) is True
    assert session_admission.claim_vscode_start(first) is False
    with pytest.raises(session_admission.AdmissionError, match="pending editor start"):
        session_admission.claim_vscode_start(second)
    with pytest.raises(session_admission.AdmissionError, match="pending editor start"):
        session_admission.admit_start(first, target_name="headless")
    assert session_admission.clear_vscode_claim(first) is True
    assert session_admission.claim_vscode_start(second) is True


def test_headless_start_does_not_consume_own_editor_claim_below_cap(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _cap(2)

    assert session_admission.claim_vscode_start(project)
    with pytest.raises(session_admission.AdmissionError, match="pending editor start"):
        session_admission.admit_start(project, target_name="headless")


def test_invalid_host_policy_is_an_admission_error(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _host_config("[sandbox\n")

    with pytest.raises(session_admission.AdmissionError, match="malformed TOML"):
        session_admission.admit_start(project, target_name="headless")


@pytest.mark.parametrize(
    ("entry", "answer", "message"),
    [
        ("admit_start", {"code": 1, "stderr": "daemon unavailable"}, "daemon unavailable"),
        ("admit_start", {"stdout": "missing-tab\n"}, "incomplete Sandbox listing"),
        ("vscode_sandboxes", {"code": 1, "stderr": "daemon unavailable"}, "daemon unavailable"),
        ("vscode_sandboxes", {"stdout": "too\tfew\n"}, "incomplete VS Code Sandbox listing"),
    ],
)
def test_listing_failure_fails_closed(
    tmp_path: Path, docker: FakeDocker, entry: str, answer: dict, message: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    docker.answer("ps", **answer)

    with pytest.raises(session_admission.AdmissionError, match=message):
        if entry == "admit_start":
            session_admission.admit_start(project, target_name="headless")
        else:
            session_admission.vscode_sandboxes(project)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("role", "other", "cannot prove Sandbox ownership"),
        ("name", "/renamed", "Sandbox identity changed"),
    ],
)
def test_inspection_revalidates_role_and_name(
    tmp_path: Path, docker: FakeDocker, field: str, value: str, message: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = _vscode_inspection(project, running=True, started="2026-09-27T08:00:00Z")
    if field == "role":
        document["Config"]["Labels"]["booley.role"] = value
    else:
        document["Name"] = value
    _serve(docker, {"editor-id": document})

    with pytest.raises(session_admission.AdmissionError, match=message):
        session_admission.vscode_sandboxes(project)


@pytest.mark.parametrize(("field", "value"), [("Name", 7), ("StartedAt", "0001-01-01T00:00:00Z")])
def test_malformed_live_inspection_fails_closed(
    tmp_path: Path, docker: FakeDocker, field: str, value: object
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = _vscode_inspection(project, running=True, started="2026-09-27T08:00:00Z")
    if field == "StartedAt":
        document["State"][field] = value
    else:
        document[field] = value

    _serve(docker, {"editor-id": document})

    with pytest.raises(session_admission.AdmissionError, match="incomplete inspection"):
        session_admission.admit_start(project, target_name="headless")


@pytest.mark.parametrize(
    ("second", "message"),
    [
        ((1, "", "gone"), "cannot revalidate Sandbox editor-id: gone"),
        ((0, "[]", ""), "cannot revalidate Sandbox editor-id identity"),
    ],
)
def test_workspace_revalidation_reports_a_failed_second_inspection(
    tmp_path: Path, docker: FakeDocker, second: tuple[int, str, str], message: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = _vscode_inspection(project, running=True, started="2026-09-27T08:00:00Z")
    labels = document["Config"]["Labels"]
    row = f"editor-id\teditor\t{project}\t{labels['booley.project-id']}\tinteractive\n"
    document["Mounts"] = [{"Type": "bind", "Source": str(project), "Destination": "/work"}]
    docker.answer("ps", stdout=row)
    docker.answer_in_turn("inspect", answers=[(0, json.dumps(document), ""), second])

    with pytest.raises(session_admission.AdmissionError, match=message):
        session_admission.running_project_sandboxes(project)


def test_running_exact_target_is_idempotent_at_cap(tmp_path: Path, docker: FakeDocker) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _listing(docker, ["abc\theadless"], _headless_inspection("abc", "headless", project))
    _cap(1)

    session_admission.admit_start(project, target_name="headless")


def test_claim_reconciliation_uses_observed_container_state_not_cross_clock(
    tmp_path: Path, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = _vscode_inspection(project)
    _serve(docker, {"editor-id": document})
    _cap(2)

    assert session_admission.claim_vscode_start(
        project, now=datetime(2026, 9, 27, 8, 0, 0, 900000, tzinfo=UTC)
    )
    assert session_admission.has_pending_claim(project)

    document["State"]["StartedAt"] = "2026-09-27T08:00:01.000001Z"
    _serve(docker, {"editor-id": document})
    assert not session_admission.has_pending_claim(project)


def test_claim_for_moved_project_can_be_reconciled_and_cleared(
    tmp_path: Path, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    project_id = dc.canonical_project_id(project)
    _cap(2)
    assert session_admission.claim_vscode_start(project)
    project.rmdir()

    _serve(docker, {"editor-id": _vscode_inspection(project, project_id=project_id)})
    assert not session_admission.has_pending_claim(project)

    project.mkdir()
    _serve(docker, {})
    assert session_admission.claim_vscode_start(project)
    project.rmdir()
    assert session_admission.clear_vscode_claim(project)


def test_vscode_cleanup_rejects_mismatched_sealed_project_identity(
    tmp_path: Path, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _serve(
        docker,
        {
            "editor-id": _vscode_inspection(
                project, running=True, started="2026-09-27T08:00:00Z", project_id="wrong"
            )
        },
    )

    with pytest.raises(session_admission.AdmissionError, match="identity disagrees"):
        session_admission.vscode_sandboxes(project)


def test_unrelated_stopped_sandbox_is_not_in_admission_boundary(
    tmp_path: Path, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    malformed = _vscode_inspection(other)
    malformed["Name"] = 7
    _serve(docker, {"old": malformed})
    _cap(1)

    session_admission.admit_start(project, target_name="headless")
    assert not any("-a" in call for call in docker.calls)


@pytest.mark.parametrize(
    ("claim_text", "message"),
    [
        ("{}", "does not name a Project Root"),
        ("[]", "does not name a Project Root"),
        ("not json", "cannot read"),
        (None, "cannot inspect"),
    ],
)
def test_unreadable_claim_fails_closed(
    tmp_path: Path, docker: FakeDocker, claim_text: str | None, message: str
) -> None:
    """A corrupt claim, or a claimed editor that vanishes during inspection, refuses."""
    project, claim = _pending_claim(tmp_path)
    if claim_text is None:
        docker.answer("ps", "-a", stdout=f"gone\teditor\t{project}\n")
        docker.answer("inspect", code=1, stderr="no such container")
    else:
        claim.write_text(claim_text, encoding="utf-8")

    with pytest.raises(session_admission.AdmissionError, match=message):
        session_admission.admit_start(project, target_name="headless")


@pytest.mark.parametrize("canonical", [False, True])
def test_runtime_reports_legacy_host_policy_migration(
    tmp_path: Path, docker: FakeDocker, caplog: pytest.LogCaptureFixture, canonical: bool
) -> None:
    project, other = tmp_path / "project", tmp_path / "other"
    project.mkdir()
    other.mkdir()
    _listing(docker, ["abc\texisting"], _headless_inspection("abc", "existing", other))
    original = (
        f"[interactive]\nmax_sessions = {2 if canonical else 1}\n"
        'idle_timeout_seconds = 600\negress_allowlist = ["foo.test"]\n'
    )
    if canonical:
        original += "[sandbox]\nmax_sessions = 1\n"
    path = _host_config(original)

    with pytest.raises(session_admission.AdmissionError) as caught:
        session_admission.admit_start(project, target_name="headless")

    assert "[interactive] is deprecated" in caplog.text
    if canonical:
        assert "ignored" in caplog.text
    else:
        assert "idle_timeout_seconds = 600" in caplog.text
        assert 'egress_allowlist = ["foo.test"]' in caplog.text
    refusal = str(caught.value)
    assert "rename it to [sandbox] first" in refusal
    assert "preserving all existing settings" in refusal
    assert "instead of adding a second policy table" in refusal
    assert path.read_bytes() == original.encode()


def _issued_labels(project: Path) -> dict[str, str]:
    issuance = session_issuance.Issuance(
        version=1,
        project_root=str(project.resolve()),
        spec_sha256="a" * 64,
        image="image",
        image_id="sha256:" + "b" * 64,
        keeper_image="keeper",
        policy_revision=1,
        installation=None,
        license_profile=None,
        wrapper_sha256=None,
        relay_image_id=None,
        validator_sha256="c" * 64,
    )
    return dict(label.split("=", 1) for label in session_issuance.labels(issuance))


@pytest.mark.parametrize("foreign", [False, True])
@pytest.mark.parametrize("running", [False, True])
def test_admission_accepts_real_issuance_labels(tmp_path, docker, foreign, running):
    project = tmp_path / "project"
    project.mkdir()
    requester = tmp_path / "requester" if foreign else project
    requester.mkdir(exist_ok=True)
    _cap(4)
    assert session_admission.claim_vscode_start(project)
    document = _vscode_inspection(
        project,
        running=running,
        started="2026-09-27T08:00:00Z" if running else "0001-01-01T00:00:00Z",
    )
    document["Config"]["Labels"].update(_issued_labels(project))
    _serve(docker, {"editor-id": document})
    session_admission.admit_start(requester, target_name="headless")
    assert not session_admission.has_pending_claim(project)


@pytest.mark.parametrize("entry", ["claim", "inventory"])
def test_editor_boundaries_accept_real_issuance_labels(tmp_path, docker, entry):
    project = tmp_path / "project"
    project.mkdir()
    document = _vscode_inspection(project, running=True, started="2026-09-27T08:00:00Z")
    document["Config"]["Labels"].update(_issued_labels(project))
    _serve(docker, {"editor-id": document})
    if entry == "claim":
        assert not session_admission.claim_vscode_start(project)
    else:
        assert session_admission.vscode_sandboxes(project)[0].container_id == "editor-id"


@pytest.mark.parametrize("cap", [2, 3])
@pytest.mark.parametrize("running", [False, True])
def test_foreign_mismatch_retains_reservation_and_reports_recovery(
    tmp_path, caplog, docker, cap, running
):
    project = tmp_path / "project space"
    project.mkdir()
    requester = tmp_path / "requester"
    requester.mkdir()
    _cap(cap)
    assert session_admission.claim_vscode_start(project)
    mismatched = _vscode_inspection(
        project,
        project_id="wrong",
        running=running,
        started="2026-09-27T08:00:00Z" if running else "0001-01-01T00:00:00Z",
    )
    _serve(docker, {"editor-id": mismatched})
    if cap == 2 and running:
        with pytest.raises(session_admission.AdmissionError) as caught:
            session_admission.admit_start(requester, target_name="headless")
        assert session_admission.shell_command(["docker", "rm", "editor-id"]) in str(caught.value)
    else:
        session_admission.admit_start(requester, target_name="headless")
    assert session_admission.shell_command(["docker", "stop", "editor-id"]) in caplog.text
    assert session_admission.shell_command(["docker", "rm", "editor-id"]) in caplog.text
    assert (
        session_admission.shell_command(["booley", "session", "down", "--project"]) in caplog.text
    )
    assert (session_admission.claim_store().path(str(project))).exists()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("baseline", [False, True])
def test_matching_container_cannot_hide_own_mismatch(tmp_path, docker, reverse, baseline):
    project = tmp_path / "project"
    project.mkdir()
    _cap(5)
    bad = _vscode_inspection(project, project_id="wrong")
    if baseline:
        # A historical valid baseline later drifts to another Project identity.
        bad["Config"]["Labels"].update(_issued_labels(project))
        _serve(docker, {"bad": bad})
    assert session_admission.claim_vscode_start(project)
    bad["Config"]["Labels"]["booley.project-id"] = "wrong"
    good = _vscode_inspection(project)
    good["Config"]["Labels"].update(_issued_labels(project))
    pairs = [("good", good), ("bad", bad)]
    _serve(docker, dict(reversed(pairs) if reverse else pairs))
    with pytest.raises(session_admission.AdmissionError, match="identity disagrees"):
        session_admission.admit_start(project, target_name="headless")
    assert (session_admission.claim_store().path(str(project))).exists()


def test_deleted_root_observed_spelling_is_verified_before_label_acceptance(
    tmp_path, monkeypatch, docker
):
    project = tmp_path / "Project"
    project.mkdir()
    observed = str(project).upper()
    monkeypatch.setattr(session_admission.os.path, "normcase", str.lower)
    # Private: a case-insensitive host may canonicalize to a spelling that differs in case
    # from the observed label, and no public entry point can make POSIX do that.
    canonical_text = session_admission._canonical_text
    monkeypatch.setattr(
        session_admission, "_canonical_text", lambda value: canonical_text(value).lower()
    )
    document = _vscode_inspection(project)
    document["Config"]["Labels"]["devcontainer.local_folder"] = observed
    document["Config"]["Labels"]["booley.project-id"] = hashlib.sha256(
        observed.encode()
    ).hexdigest()
    _serve(docker, {"editor-id": document})
    project.rmdir()
    assert session_admission.vscode_sandboxes(project)
    document["Config"]["Labels"]["booley.project-id"] = hashlib.sha256(b"/unrelated").hexdigest()
    _serve(docker, {"editor-id": document})
    with pytest.raises(session_admission.AdmissionError, match="identity disagrees"):
        session_admission.vscode_sandboxes(project)


@pytest.mark.parametrize("vscode", [False, True])
@pytest.mark.parametrize("shell", ["posix", "nt"])
def test_capacity_refusal_names_owner_recovery(tmp_path, monkeypatch, docker, vscode, shell):
    """The nt case also guards PowerShell quoting of a metacharacter Project Root."""
    from types import SimpleNamespace

    project, other = tmp_path / "project", tmp_path / "A&B's $work"
    project.mkdir()
    other.mkdir()
    if vscode:
        editor = _vscode_inspection(other, running=True, started="2026-09-27T08:00:00Z")
        _serve(docker, {"editor-id": editor})
    else:
        _listing(docker, ["abc\texisting"], _headless_inspection("abc", "existing", other))
    _cap(1)
    fake_os = SimpleNamespace(name=shell, path=session_admission.os.path)
    for module in (session_admission, sandbox_apply, host_shell):
        monkeypatch.setattr(module, "os", fake_os)

    with pytest.raises(session_admission.AdmissionError) as caught:
        session_admission.admit_start(project, target_name="headless")

    message = str(caught.value)
    assert ("Dev Containers" in message) is vscode
    down = "& 'booley' 'session' 'down'" if shell == "nt" else "booley session down"
    assert (down in message) is not vscode
    if shell == "nt" and not vscode:
        assert f"'--project' '{tmp_path.resolve()}{os.sep}A&B''s $work'" in message


def test_project_root_identity_preserves_posix_case_and_symlinks(tmp_path):
    upper, lower = tmp_path / "Project", tmp_path / "project"
    upper.mkdir()
    lower.mkdir(exist_ok=True)
    if upper.samefile(lower):
        pytest.skip("case-insensitive filesystem")
    assert not platform_paths.same_host_path(str(upper), str(lower))
    alias = tmp_path / "alias"
    alias.symlink_to(upper, target_is_directory=True)
    _cap(1)
    assert session_admission.claim_vscode_start(alias)
    assert session_admission.claim_store().path(str(upper.resolve())).exists()
    assert platform_paths.same_host_path(str(alias), str(upper))


def test_project_inventory_skips_host_sidecars(tmp_path: Path, docker: FakeDocker) -> None:
    """Regression #1898: reaper and egress proxy rows must not abort the inventory."""
    project = tmp_path / "project"
    project.mkdir()
    _listing(
        docker,
        ["reaper-id\tbooley-reaper\t\t\treaper", "proxy-id\tbooley-proxy\t\t\tegress-proxy"],
    )

    assert session_admission.running_project_sandboxes(project) == ()
    assert _inspected(docker) == []


@pytest.mark.parametrize(
    "row",
    [
        # A sidecar role does not hide a row that carries Project identity.
        "odd-id\todd\t\tsome-project-id\treaper",
        "odd-id\todd\t{folder}\t\treaper",
        # Nor does it hide a row under the local Sandbox name.
        "odd-id\t{local}\t\t\treaper",
        # Sandbox roles and unlabeled roles stay fail-closed too.
        "odd-id\todd\t\t\tinteractive",
        "odd-id\todd\t\t\tlicense-relay",
    ],
)
def test_project_inventory_still_inspects_possible_sandboxes(
    tmp_path: Path, docker: FakeDocker, row: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    row = row.format(folder=project, local=session_container_name(project))
    _listing(docker, [row])

    with pytest.raises(session_admission.AdmissionError):
        session_admission.running_project_sandboxes(project)
    assert _inspected(docker) == ["odd-id"]


def _pending_claim(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    _cap(1)
    assert session_admission.claim_vscode_start(project)
    return project, session_admission.claim_store().path(str(project.resolve()))


@pytest.mark.parametrize("held", [1, 99])
def test_claim_clear_retries_a_sharing_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, held: int
) -> None:
    """A transient violation is retried to success; a lasting one raises after retrying."""
    from tests.sharing_error_support import hold_unlinks

    project, claim = _pending_claim(tmp_path)
    attempts = hold_unlinks(monkeypatch, {claim: held})
    if held == 1:
        assert session_admission.clear_vscode_claim(project) is True
        assert attempts[claim] == 2
        assert not claim.exists()
    else:
        with pytest.raises(PermissionError):
            session_admission.clear_vscode_claim(project)
        assert attempts[claim] > 1


def _relay_hinted_row(project: Path) -> str:
    """A listing row hinted `license-relay` under a name other than the local Sandbox's."""
    return f"hinted-id\thinted\t{project}\t{dc.canonical_project_id(project)}\tlicense-relay"


def _hinted_document(project: Path, *, workspace_bind: bool) -> dict:
    """Inspect document for the hinted row: a relay without `/work`, or an interactive Sandbox."""
    labels = {
        "booley.role": "interactive" if workspace_bind else "license-relay",
        "booley.project-id": dc.canonical_project_id(project) if workspace_bind else "relay",
    }
    mounts = [{"Type": "bind", "Source": str(project), "Destination": "/work"}]
    return {
        "Id": "hinted-id",
        "Name": "/hinted",
        "Created": "2026-09-27T08:00:00Z",
        "Config": {"Labels": labels},
        "State": {"Running": True, "StartedAt": "2026-09-27T08:00:00Z"},
        "Mounts": mounts if workspace_bind else [],
    }


@pytest.mark.parametrize(
    ("workspace_bind", "edit", "expected", "inspections"),
    [
        # An interactive Sandbox costs one inspect plus the re-check.
        (True, {}, ["hinted-id"], 2),
        # A `/work` bind under the relay role is classified from its single inspect.
        (True, {"booley.role": "license-relay"}, "identify|prove|inspect", 1),
        # Malformed `Mounts` is refused, never skipped.
        (False, {"Mounts": "not-a-list"}, "cannot inspect possible Sandbox", 1),
        # A proven relay is skipped.
        (False, {}, [], 1),
    ],
    ids=["interactive", "unproven-relay", "malformed-mounts", "proven-relay"],
)
def test_project_inventory_classifies_relay_hinted_row(
    tmp_path: Path,
    docker: FakeDocker,
    workspace_bind: bool,
    edit: dict[str, str],
    expected: list[str] | str,
    inspections: int,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = _hinted_document(project, workspace_bind=workspace_bind)
    if "Mounts" in edit:
        document["Mounts"] = edit["Mounts"]
    else:
        document["Config"]["Labels"].update(edit)
    _listing(docker, [_relay_hinted_row(project)], document)

    if isinstance(expected, str):
        with pytest.raises(session_admission.AdmissionError, match=expected):
            session_admission.running_project_sandboxes(project)
    else:
        sandboxes = session_admission.running_project_sandboxes(project)
        assert [item.container_id for item in sandboxes] == expected
    assert _inspected(docker) == ["hinted-id"] * inspections


@pytest.mark.parametrize(("listed", "inspections"), [("editor", 1), ("other-name", 2)])
def test_claim_inspects_each_listed_editor_once(
    tmp_path: Path, docker: FakeDocker, listed: str, inspections: int
) -> None:
    """The admission snapshot reuses an inspection only when ID and name both match."""
    project = tmp_path / "project"
    project.mkdir()
    documents = [_vscode_inspection(project, running=True, started="2026-09-27T08:00:00Z")]
    if listed != "editor":
        documents.insert(0, {**documents[0], "Name": f"/{listed}"})
    docker.answer("ps", stdout=f"editor-id\t{listed}\n")
    docker.answer("ps", "-a", stdout=f"editor-id\teditor\t{project}\n")
    docker.answer_in_turn("inspect", answers=[(0, json.dumps(d), "") for d in documents])

    assert session_admission.claim_vscode_start(project) is False
    assert _inspected(docker) == ["editor-id"] * inspections


# ---------------------------------------------------------------------------
# Bounded commands (real processes, no Docker needed)
# ---------------------------------------------------------------------------


def _hung_docker(timeouts: list[float | None], hung: list[str]):
    """The session runtime's own runner with ``docker ps`` replaced by a hanging child.

    A stand-in of the injected Session runner port: the logic above it is that each
    inventory listing hands its runner a finite timeout, which a ``docker`` on ``PATH``
    cannot observe.

    Records each call's ``timeout`` and runs the hung child with a 1 s timeout when
    the listing gave one.
    """

    def run(args: list[str], timeout: int):
        assert args[:1] == ["ps"], args
        timeouts.append(timeout)
        # Private: the runner the Session runtime injects (`_docker_runner` wraps it).
        # Production's 30 s bound cannot elapse within a test, so no public entry point
        # shows a hung listing ending.
        return session_runtime._run(hung, timeout=scaled(1) if timeout else None)

    return run


def test_every_listing_is_bounded_through_the_session_runner(tmp_path: Path) -> None:
    """Each inventory listing hands its runner a finite timeout, so a hung ``docker ps`` ends."""
    project = tmp_path / "project"
    project.mkdir()
    listings = {
        "running_sandboxes": lambda run: session_admission.running_sandboxes(run=run),
        "vscode_sandboxes": lambda run: session_admission.vscode_sandboxes(project, run=run),
        "running_project_sandboxes": lambda run: session_admission.running_project_sandboxes(
            project, run=run
        ),
    }
    hung = [sys.executable, "-c", "import time; time.sleep(10)"]
    for name, listing in listings.items():
        timeouts: list[float | None] = []
        hung_docker = _hung_docker(timeouts, hung)

        start = time.monotonic()
        with pytest.raises((session_admission.AdmissionError, subprocess.TimeoutExpired)):
            listing(hung_docker)
        elapsed = time.monotonic() - start
        assert elapsed < scaled(25), f"{name} hung {elapsed:.1f}s"
        assert timeouts, name
        assert all(t is not None and t > 0 for t in timeouts), (name, timeouts)
