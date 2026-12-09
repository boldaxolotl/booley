"""Host-wide Sandbox admission policy."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.session_issuance_support import write_leftover_start_claim
from tests.time_budget import scaled

from booley.config.host_config import host_config_path
from booley.core import host_shell
from booley.core.user_paths import config_dir
from booley.runtime import platform_paths, sandbox_apply, sandbox_spec
from booley.runtime.session import session_admission, session_runtime
from booley.runtime.session.session_runtime import session_container_name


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
                "booley.project-id": project_id or sandbox_spec.canonical_project_id(project),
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
    """Write the user's host config in directories the private stores accept."""
    path = host_config_path()
    for directory in (config_dir().parent, config_dir()):
        directory.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def _cap(max_sessions: int) -> None:
    _host_config(f"[sandbox]\nmax_sessions = {max_sessions}\n")


def _serve(docker: FakeDocker, documents: dict[str, dict]) -> None:
    """Answer the listings and inspections of *documents*; serve again after editing one."""
    running, running_with_folder, every = "", "", ""
    for container_id, document in documents.items():
        folder = document["Config"]["Labels"].get("devcontainer.local_folder", "")
        every += f"{container_id}\teditor\t{folder}\n"
        if document["State"]["Running"]:
            running += f"{container_id}\teditor\n"
            running_with_folder += f"{container_id}\teditor\t{folder}\n"
        docker.answer("inspect", container_id, stdout=json.dumps(document))
    docker.answer("ps", stdout=running)
    docker.answer("ps", "{{.Label", stdout=running_with_folder)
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
    _listing(docker, ["abc\texisting\t"], _headless_inspection("abc", "existing", other))
    _cap(1)

    with pytest.raises(session_admission.AdmissionError) as caught:
        session_admission.admit_start(current, target_name="new", now=now)

    message = str(caught.value)
    assert "max_sessions=1" in message
    assert f"Project {other}" in message
    assert age in message
    assert session_admission.shell_command(["booley", "session", "down", "--project"]) in message
    assert "existing" in message


@pytest.mark.parametrize("entry", ["admit", "status", "down"])
def test_leftover_start_claim_is_ignored(tmp_path: Path, docker: FakeDocker, entry: str) -> None:
    """A claim file an earlier version left neither holds a slot nor shows in any command."""
    project = tmp_path / "project"
    project.mkdir()
    _cap(1)
    write_leftover_start_claim(project)
    write_leftover_start_claim(tmp_path / "elsewhere")
    docker.answer("inspect", code=1, stderr="No such object")

    if entry == "admit":
        session_admission.admit_start(project, target_name="headless")
    elif entry == "status":
        assert session_runtime.status(project) == "absent", "status must ignore the claim"
    else:
        result = session_runtime.down(project)
        assert result == session_runtime.DownResult(), "down must ignore the claim"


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
        ("devcontainers", {"code": 1, "stderr": "daemon unavailable"}, "daemon unavailable"),
        ("devcontainers", {"stdout": "missing-tab\n"}, "incomplete listing"),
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
            session_admission.devcontainers_containers(project)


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
    document = _headless_inspection("abc", "existing", project)
    if field == "role":
        document["Config"]["Labels"]["booley.role"] = value
    else:
        document["Name"] = value
    _listing(docker, ["abc\texisting\t"], document)

    with pytest.raises(session_admission.AdmissionError, match=message):
        session_admission.admit_start(project, target_name="headless")


@pytest.mark.parametrize(("field", "value"), [("Name", 7), ("StartedAt", "0001-01-01T00:00:00Z")])
def test_malformed_live_inspection_fails_closed(
    tmp_path: Path, docker: FakeDocker, field: str, value: object
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = _headless_inspection("abc", "existing", project)
    if field == "StartedAt":
        document["State"][field] = value
    else:
        document[field] = value
    _listing(docker, ["abc\texisting\t"], document)

    with pytest.raises(session_admission.AdmissionError, match="incomplete inspection"):
        session_admission.admit_start(project, target_name="headless")


@pytest.mark.parametrize(
    ("second", "message"),
    [
        ((1, "", "gone"), "cannot revalidate Sandbox abc: gone"),
        ((0, "[]", ""), "cannot revalidate Sandbox abc identity"),
    ],
)
def test_workspace_revalidation_reports_a_failed_second_inspection(
    tmp_path: Path, docker: FakeDocker, second: tuple[int, str, str], message: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = _headless_inspection("abc", "existing", project)
    project_id = sandbox_spec.canonical_project_id(project)
    document["Config"]["Labels"]["booley.project-id"] = project_id
    row = f"abc\texisting\t\t{project_id}\tinteractive\n"
    docker.answer("ps", stdout=row)
    docker.answer_in_turn("inspect", answers=[(0, json.dumps(document), ""), second])

    with pytest.raises(session_admission.AdmissionError, match=message):
        session_admission.running_project_sandboxes(project)


def test_running_exact_target_is_idempotent_at_cap(tmp_path: Path, docker: FakeDocker) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _listing(docker, ["abc\theadless\t"], _headless_inspection("abc", "headless", project))
    _cap(1)

    session_admission.admit_start(project, target_name="headless")


def test_mismatched_sealed_project_identity_is_refused(tmp_path: Path, docker: FakeDocker) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = _headless_inspection("abc", "existing", project)
    document["Config"]["Labels"]["booley.project-id"] = "wrong"
    row = "abc\texisting\t\twrong\tinteractive\n"
    _listing(docker, [row.strip()], document)

    with pytest.raises(session_admission.AdmissionError, match="identity disagrees") as caught:
        session_admission.running_project_sandboxes(project)
    assert "Then run `booley session up`." in str(caught.value)


def test_unrelated_stopped_sandbox_is_not_in_admission_boundary(
    tmp_path: Path, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    malformed = _headless_inspection("old", "old", other)
    malformed["State"]["Running"] = False
    malformed["Name"] = 7
    _serve(docker, {"old": malformed})
    _cap(1)

    session_admission.admit_start(project, target_name="headless")
    assert not any("-a" in call for call in docker.calls)


@pytest.mark.parametrize("canonical", [False, True])
def test_runtime_reports_legacy_host_policy_migration(
    tmp_path: Path, docker: FakeDocker, caplog: pytest.LogCaptureFixture, canonical: bool
) -> None:
    project, other = tmp_path / "project", tmp_path / "other"
    project.mkdir()
    other.mkdir()
    _listing(docker, ["abc\texisting\t"], _headless_inspection("abc", "existing", other))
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


@pytest.mark.parametrize(("vscode", "shell"), [(False, "posix"), (False, "nt"), (True, "posix")])
def test_capacity_refusal_names_owner_recovery(tmp_path, monkeypatch, docker, vscode, shell):
    """The nt case also guards PowerShell quoting of a metacharacter Project Root."""
    from types import SimpleNamespace

    project, other = tmp_path / "project", tmp_path / "A&B's $work"
    project.mkdir()
    other.mkdir()
    _cap(1)
    if vscode:
        editor = _vscode_inspection(other, running=True, started="2026-09-27T08:00:00Z")
        _serve(docker, {"editor-id": editor})
        session_admission.admit_start(project, target_name="headless")
        return

    _listing(docker, ["abc\texisting\t"], _headless_inspection("abc", "existing", other))
    fake_os = SimpleNamespace(name=shell, path=session_admission.os.path)
    for module in (session_admission, sandbox_apply, host_shell):
        monkeypatch.setattr(module, "os", fake_os)

    with pytest.raises(session_admission.AdmissionError) as caught:
        session_admission.admit_start(project, target_name="headless")

    message = str(caught.value)
    assert "Dev Containers" not in message
    down = "& 'booley' 'session' 'down'" if shell == "nt" else "booley session down"
    assert down in message
    if shell == "nt":
        assert f"'--project' '{tmp_path.resolve()}{os.sep}A&B''s $work'" in message


def test_devcontainers_containers_preserves_trailing_space_in_folder(tmp_path, docker):
    if os.name == "nt":
        pytest.skip("Windows normalizes trailing spaces in directory names")
    plain = tmp_path / "project"
    spaced = tmp_path / "project "
    plain.mkdir()
    spaced.mkdir()
    docker.answer("ps", "-a", stdout=f"spaced-editor\t{spaced}\nplain-editor\t{plain}\n")
    assert session_admission.devcontainers_containers(plain) == ("plain-editor",)
    assert session_admission.devcontainers_containers(spaced) == ("spaced-editor",)


def test_project_root_identity_preserves_posix_case_and_symlinks(tmp_path, docker):
    upper, lower = tmp_path / "Project", tmp_path / "project"
    upper.mkdir()
    lower.mkdir(exist_ok=True)
    if upper.samefile(lower):
        pytest.skip("case-insensitive filesystem")
    assert not platform_paths.same_host_path(str(upper), str(lower))
    alias = tmp_path / "alias"
    alias.symlink_to(upper, target_is_directory=True)
    docker.answer("ps", "-a", stdout=f"bad\trelative/path\neditor\t{upper}\n")
    assert session_admission.devcontainers_containers(alias) == ("editor",)
    docker.answer("ps", "-a", stdout=f"editor\t{lower}\n")
    assert session_admission.devcontainers_containers(alias) == ()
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
    row = row.format(local=session_container_name(project))
    _listing(docker, [row])

    with pytest.raises(session_admission.AdmissionError):
        session_admission.running_project_sandboxes(project)
    assert _inspected(docker) == ["odd-id"]


def _relay_hinted_row(project: Path) -> str:
    """A listing row hinted `license-relay` under a name other than the local Sandbox's."""
    return f"hinted-id\thinted\t\t{sandbox_spec.canonical_project_id(project)}\tlicense-relay"


def _hinted_document(project: Path, *, workspace_bind: bool) -> dict:
    """Inspect document for the hinted row: a relay without `/work`, or an interactive Sandbox."""
    labels = {
        "booley.role": "interactive" if workspace_bind else "license-relay",
        "booley.project-id": sandbox_spec.canonical_project_id(project)
        if workspace_bind
        else "relay",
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
        # The runner the Session runtime injects (`docker_runner` wraps it).
        # Production's 30 s bound cannot elapse within a test, so no public entry point
        # shows a hung listing ending.
        return session_runtime.run_argv(hung, timeout=scaled(1) if timeout else None)

    return run


def test_every_listing_is_bounded_through_the_session_runner(tmp_path: Path) -> None:
    """Each inventory listing hands its runner a finite timeout, so a hung ``docker ps`` ends."""
    project = tmp_path / "project"
    project.mkdir()
    listings = {
        "running_sandboxes": lambda run: session_admission.running_sandboxes(run=run),
        "devcontainers_containers": lambda run: session_admission.devcontainers_containers(
            project, run=run
        ),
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
