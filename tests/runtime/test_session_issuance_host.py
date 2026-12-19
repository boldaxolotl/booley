"""Cases from ``test_session_issuance.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest
from tests.conftest import symlink_or_skip
from tests.fake_docker_executable import FakeDocker
from tests.runtime.test_session_issuance import (
    _HOST_GIT,
    _HOST_PATH,
    _set_toml,
    docker,  # noqa: F401  (fixture)
    installed_host,  # noqa: F401  (fixture)
    issuable_project,  # noqa: F401  (fixture)
    issued,  # noqa: F401  (fixture)
    licensed_project,  # noqa: F401  (fixture)
)
from tests.session_issuance_support import issue_project, rewrite_stamp, sandbox_image
from tests.sharing_error_support import hold_replaces, hold_unlinks
from tests.subprocess_budget import run_bounded_child

from booley.config.sandbox import project_image_name
from booley.core.user_paths import config_dir
from booley.runtime import sandbox_spec
from booley.runtime.platform_paths import docker_mount_path
from booley.runtime.regular_file import (
    open_dir_from_pinned_root,
    open_from_pinned_root,
    pin_trusted_root,
)
from booley.runtime.session import session_issuance as runtime_spec


def _fail_directory_sync(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Fail ``fsync`` of *directory* alone: the last step of replacing a file in it."""
    target = directory.stat()
    sync = os.fsync

    def failing(descriptor: int) -> None:
        if os.path.samestat(os.fstat(descriptor), target):
            raise OSError("disk full")
        sync(descriptor)

    monkeypatch.setattr(os, "fsync", failing)


_POSIX_SYNC = pytest.mark.skipif(os.name == "nt", reason="the directory sync is POSIX")


@pytest.mark.parametrize(
    "failure", ["first-issue", "reissue", pytest.param("stamp-sync", marks=_POSIX_SYNC)]
)
def test_failed_issuance_restores_the_prior_issuance(
    issuable_project: Path,  # noqa: F811 -- shared fixture keeps its required name
    docker: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    project = issuable_project
    ask = runtime_spec.IssuanceRequest(project, None)
    stamp = runtime_spec.stamp_path(project)
    if failure != "first-issue":
        runtime_spec.issue(ask)
        before = stamp.read_bytes()
    if failure == "stamp-sync":
        docker.images[project_image_name(project)] = sandbox_image("sha256:new")
        # Fails after the new stamp replaced the old one.
        _fail_directory_sync(monkeypatch, stamp.parent)
    else:
        docker.answer_in_turn(
            "image",
            "inspect",
            "sha256:image",
            "--format",
            "{{json .Id}}",
            answers=[
                (0, '"sha256:image"\n', ""),
                (0, '"sha256:image"\n', ""),
                (0, '"sha256:image"\n', ""),
                (1, "", "disk full"),
            ],
        )
    # The rollback's own file call meets one Windows sharing error and retries.
    hold = {"first-issue": hold_unlinks, "reissue": hold_replaces}.get(failure)
    attempts = hold(monkeypatch, {stamp: 1}) if hold is not None else None
    docker.forget_calls()

    with pytest.raises((OSError, runtime_spec.RuntimeSpecError), match="disk full"):
        runtime_spec.issue(ask)

    if attempts is not None:
        assert attempts[stamp] == 2
    if failure != "first-issue":
        assert stamp.read_bytes() == before
    else:
        assert not stamp.exists()


def test_issuance_paths_reject_any_missing_generated_bind_source(
    issuable_project: Path,  # noqa: F811 -- shared fixture keeps its required name
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = issuable_project
    _set_toml(project, "[sandbox]\nmount_host_skills = true\n")
    home = tmp_path / "home"
    host_skill = home / ".agents" / "skills" / "example-skill"
    host_skill.mkdir(parents=True)
    (host_skill / "SKILL.md").write_text("# Example skill\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    issue_project(project)
    (host_skill / "SKILL.md").unlink()
    host_skill.rmdir()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        runtime_spec.validate_issued(project)

    message = str(caught.value)
    assert "generated bind source" in message
    assert docker_mount_path(host_skill) in message
    assert f"{sandbox_spec.HOST_SKILLS_SIDECAR}/example-skill" in message
    assert "missing" in message


def test_external_booley_dir_refused_with_variable_value_and_fix(
    licensed_project: Path,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch: pytest.MonkeyPatch,
    docker: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
) -> None:
    project = licensed_project
    external = project.parent / "external-booley"
    external.mkdir()
    missing = project.parent / "missing-booley"
    escaped = project / ".." / external.name
    cases = [str(external), str(missing), str(escaped)]
    if os.name != "nt":
        linked = project / "linked-data"
        symlink_or_skip(linked, external, target_is_directory=True)
        (external / "sub").mkdir()
        cases.extend([str(linked), str(linked / "sub" / "..")])

    ask = runtime_spec.IssuanceRequest(project, None, agent_app=sandbox_spec.APP_NONE)
    for value in cases:
        monkeypatch.setenv("BOOLEY_DIR", value)
        docker.forget_calls()
        for call in (
            lambda: runtime_spec.authorized_project_data_source(project),
            lambda: runtime_spec.preview_issuance(ask),
            lambda: runtime_spec.issue(ask),
        ):
            with pytest.raises(runtime_spec.RuntimeSpecError) as exc_info:
                call()
            message = str(exc_info.value)
            assert "BOOLEY_DIR" in message
            assert value in message
            assert "unset" in message and ".booley" in message
        assert docker.calls == []

    # A previously-issued licensed external stamp is refused before any Docker call.
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    issue_project(project, agent_app=sandbox_spec.APP_NONE)
    rewrite_stamp(project, lambda document: document.update(project_data_source=str(external)))
    docker.forget_calls()
    with pytest.raises(runtime_spec.RuntimeSpecError, match="outside Project Root"):
        runtime_spec.validate_issued(project)
    assert docker.calls == []


def test_seal_pins_canonical_directory_mounts(issued) -> None:  # noqa: F811 -- shared fixture keeps its required name
    project, spec, stamp = issued
    expected_source = str((project / ".booley").resolve())
    assert stamp.project_data_source == expected_source
    expected_mount_source = docker_mount_path(Path(expected_source))
    booley_dir = sandbox_spec.BindMount(expected_mount_source, "/work/.booley")
    assert [b for b in spec.bind_mounts if b.target in {"/booley", "/work/.booley"}] == [
        booley_dir
    ]
    assert spec.bind_mounts[1] == booley_dir
    assert spec.env["BOOLEY_DIR"] == "/work/.booley"


def test_real_git_issued_environment_preserves_host_identity(issued) -> None:  # noqa: F811 -- shared fixture keeps its required name
    assert _HOST_GIT is not None, "real Git is required for the identity regression"
    project, spec, stamp = issued
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        PATH=_HOST_PATH,
        HOME=str(project.parent),
        GIT_CONFIG_GLOBAL=str(project.parent / "global.gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
        PYTHONPATH=str(Path(sandbox_spec.__file__).resolve().parents[2]),
    )

    def git(*args, env=environment):
        return run_bounded_child(
            [_HOST_GIT, "-C", str(project), *args], env=env, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "--global", "user.name", "Human Global")
    git("config", "--global", "user.email", "global@example.invalid")
    git("config", "user.name", "Human")
    git("config", "user.email", "human@example.invalid")
    sandbox = {
        **environment,
        **spec.env,
        "BOOLEY_DIR": stamp.project_data_source,
        "BOOLEY_MCP_DEVELOPER_AGENT": "1",
    }
    applied = run_bounded_child(
        [sys.executable, *sandbox_spec.git_identity_command().split()[1:]],
        cwd=project,
        env=sandbox,
    )
    assert applied.returncode == 0, applied.stderr
    for env, expected in (
        (environment, "Human <human@example.invalid>"),
        (sandbox, "Dev <dev@localhost>"),
    ):
        git("-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "identity", env=env)
        assert (
            git("show", "-s", "--format=%an <%ae>|%cn <%ce>", env=env) == f"{expected}|{expected}"
        )
    assert git("config", "user.name") == "Human"
    assert git("config", "--global", "user.name") == "Human Global"


def test_runtime_directory_mount_requires_host_source_authority(issued) -> None:  # noqa: F811 -- shared fixture keeps its required name
    project, spec, _stamp = issued
    with pytest.raises(
        runtime_spec.RuntimeSpecError, match="lacks an authorized Booley Directory"
    ):
        # private: the stamp schema refuses an empty source, so no issuance carries one here.
        runtime_spec._require_project_data_mount(spec, None, project)


def test_physical_disjointness_refuses_private_store_and_t3_policy_overlap(
    issued,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    project, _spec, _stamp = issued
    inside_cfg = project / ".host-cfg"
    inside_cfg.mkdir()
    with monkeypatch.context() as ctx:
        ctx.setenv("XDG_CONFIG_HOME", str(inside_cfg))
        ask = runtime_spec.IssuanceRequest(project, None)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="physically disjoint"):
            runtime_spec.preview_issuance(ask)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="physically disjoint"):
            runtime_spec.issue(ask)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="physically disjoint"):
            runtime_spec.validate_auth_reseed_storage(project)

    if os.name != "nt":
        # Isolated T3 Code policy directory symlinked into project refuses admission while
        # PrivateStore remains disjoint.
        policy_dir = config_dir() / "t3code-policies"
        in_work_policies = project / ".in-work-policies"
        in_work_policies.mkdir()
        # The fixture issued for Claude, whose T3 Code policy this directory holds.
        issued_policies = policy_dir.rename(policy_dir.with_name("t3code-policies.issued"))
        policy_dir.symlink_to(in_work_policies, target_is_directory=True)
        try:
            with pytest.raises(runtime_spec.RuntimeSpecError, match="T3 Code policy directory"):
                runtime_spec.validate_issued(project)
        finally:
            policy_dir.unlink()
            issued_policies.rename(policy_dir)

        # Live Booley Directory symlink check is preserved on validate_issued.
        shutil.copytree(project / ".booley", project / "real-booley")
        shutil.rmtree(project / ".booley")
        (project / ".booley").symlink_to(project / "real-booley", target_is_directory=True)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="symlink"):
            runtime_spec.validate_issued(project)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="symlink"):
            runtime_spec.validate_auth_reseed_storage(project)


def test_validate_issued_and_reissue_handle_corrupt_records_and_symlinks(
    issued,  # noqa: F811 -- shared fixture keeps its required name
) -> None:
    project, _spec, _stamp = issued
    stamp_file = runtime_spec.stamp_path(project)

    # Corrupt sandbox_spec payload in stored v6 record raises IssuanceUnavailableError.
    rewrite_stamp(project, lambda doc: doc.__setitem__("sandbox_spec", {"image": 123}))
    with pytest.raises(runtime_spec.IssuanceUnavailableError, match="SandboxSpec is invalid"):
        runtime_spec.validate_issued(project)

    # Corrupt prior stamp JSON is ignored when snapshotting for a fresh reissue.
    stamp_file.write_bytes(b"{not-json")
    reissued_spec, _reissued_stamp = issue_project(project)
    assert runtime_spec.validate_issued(project).spec.image == reissued_spec.image


@pytest.mark.skipif(os.name == "nt", reason="pinned roots use POSIX directory descriptors")
def test_pinned_root_refuses_symlinks(tmp_path: Path) -> None:
    real, outside = tmp_path / "real", tmp_path / "outside"
    (real / "sub").mkdir(parents=True)
    (outside / "nested").mkdir(parents=True)
    (real / "sub" / "f.txt").write_bytes(b"ok")
    (outside / "f.txt").write_bytes(b"secret")
    symlink_or_skip(tmp_path / "linked", real, target_is_directory=True)
    for root in (tmp_path / "linked", tmp_path / "linked" / "sub"):
        with pytest.raises(OSError):
            pin_trusted_root(root)

    root_fd = pin_trusted_root(real)
    try:
        os.close(open_from_pinned_root(root_fd, Path("sub/f.txt"))[0])
        (real / "sub" / "f.txt").unlink()
        (real / "sub").rmdir()
        symlink_or_skip(real / "sub", outside, target_is_directory=True)
        with pytest.raises(OSError):
            open_from_pinned_root(root_fd, Path("sub/f.txt"))
        with pytest.raises(OSError):
            open_dir_from_pinned_root(root_fd, Path("sub/nested"))
    finally:
        os.close(root_fd)
