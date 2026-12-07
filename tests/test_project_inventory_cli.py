"""Public ``booley projects`` command contracts."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from booley.config.sandbox import project_image_name, project_image_name_for_identity
from booley.core.booley_dir import reset_cache
from booley.core.host_shell import quote_arg
from booley.core.project_identity import accepted_project_labels, project_name_id
from booley.core.user_paths import config_dir
from booley.eda.provisioning import authority
from booley.eda.provisioning.policies.vivado import Inspection
from booley.harness import booley, projects_view
from booley.presentation.terminal_table import render_table
from booley.projects import cli as project_inventory_cli
from booley.projects import image_keepers as project_image_keepers
from booley.projects import inventory as project_inventory
from booley.runtime import host_install
from booley.runtime.images import image_lifecycle, project_image
from booley.runtime.lifecycle_lock import LifecycleLockError
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import (
    devcontainer,
    issuance_invalidation,
    session_issuance,
    session_runtime,
)
from booley.runtime.session import image_keepers as runtime_image_keepers
from tests import eda_grant_support
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import install_trusted_validator, sandbox_image

_A, _B, _C = ("sha256:" + digit * 64 for digit in "abc")
_CONTAINER = "c" * 64


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    project_inventory_cli.add_subparser(parser.add_subparsers(dest="command"))
    return parser


def _cli(*argv: str) -> int:
    return project_inventory_cli.run(
        _parser().parse_args(argv),
        keeper_operations=runtime_image_keepers,
        leftovers_view=projects_view.render_leftovers,
    )


def _run_without_keepers(*argv: str) -> int:
    return project_inventory_cli.run(
        _parser().parse_args(argv), leftovers_view=projects_view.render_leftovers
    )


def _remember(tmp_path: Path, name: str = "project") -> Path:
    project = tmp_path / name
    (project / ".booley").mkdir(parents=True)
    project_inventory.remember_project(project)
    return project


def _grant(root: Path) -> None:
    """A real license-only Project Grant, which needs no installation inspection."""
    eda_grant_support.register_license()
    eda_grant_support.add_grant(root, license_profile="registered")


def _write_session_files(project_root: str) -> None:
    """Give a Project root a Sandbox issuance stamp."""
    document = json.dumps({"project_root": project_root})
    session_issuance.stamp_store().write(project_root, document)


def _session_files_remain(project_root: str) -> bool:
    return session_issuance.stamp_store().locate(project_root) is not None


def test_discover_and_list_need_no_keeper_operations(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    search_root = tmp_path / "workplace"
    project = search_root / "project"
    (project / ".git").mkdir(parents=True)
    (project / ".booley").mkdir()
    root = str(project.resolve())

    assert _run_without_keepers("projects", "discover", str(search_root)) == 0
    assert capsys.readouterr().out == f"Remembered 1 Project Root(s):\n  {root}\n"
    assert _run_without_keepers("projects", "discover", str(search_root), "--json") == 0
    assert json.loads(capsys.readouterr().out) == {"schema": 1, "discovered": [root]}
    assert _run_without_keepers("projects", "--json") == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema": 1,
        "projects": [
            {"project_root": root, "status": "present", "remembered": True, "grants": []}
        ],
    }
    assert docker.calls == []


@pytest.mark.parametrize("output", ["json", "human"])
def test_forget_output_omits_keeper_and_keeps_schema_v1(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str], output: str
) -> None:
    project = _remember(tmp_path)

    assert _cli("projects", "forget", str(project), *(["--json"] if output == "json" else [])) == 0

    printed = capsys.readouterr().out
    if output == "json":
        payload = json.loads(printed)
        assert "keeper" not in payload
        assert payload == {
            "schema": 1,
            "forgotten": str(project.resolve()),
            "purge": None,
            "leftovers": [],
        }
    else:
        assert printed.splitlines() == [
            f"Forgot Project path: {project.resolve()}",
            "No Docker resources left behind for this Project.",
        ]
    assert docker.removals() == []
    assert project_inventory.project_inventory() == ()


@pytest.mark.usefixtures("docker")
def test_prune_keepers_subcommand_is_removed(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        _cli("projects", "prune-keepers")
    assert caught.value.code == 2
    assert "invalid choice: 'prune-keepers'" in capsys.readouterr().err

    assert _parser().parse_args(["projects", "prune-stamps"]).projects_action == "prune-stamps"
    forget = _parser().parse_args(["projects", "forget", "project", "--purge"])
    assert forget.projects_action == "forget" and forget.purge is True
    for removed in ("KeeperRelease", "Candidate", "PruneResult"):
        assert not hasattr(project_image_keepers, removed)
    assert not hasattr(runtime_image_keepers, "prune_keepers")


def test_projects_human_output_lists_status_and_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli("projects") == 0
    assert "No remembered Project paths or Project Grants" in capsys.readouterr().out
    present = _remember(tmp_path)
    deleted = tmp_path / "deleted"
    source = tmp_path / "Xilinx" / "2025.2"
    (deleted / ".git").mkdir(parents=True)
    source.mkdir(parents=True)
    # Inspection runs the Vivado launcher's -version probe on Linux x86-64 only, and no shared
    # fake installation exists, so this one test stubs it to check the installation value.
    monkeypatch.setattr(
        authority,
        "inspect_installation",
        lambda source, project_root=None: Inspection(source.resolve(), "2025.2", "linux-x86_64"),
    )
    authority.register_installation("vivado_2025_2", "vivado", source)
    eda_grant_support.register_license()
    eda_grant_support.add_grant(
        deleted, installation="vivado_2025_2", license_profile="registered"
    )
    shutil.rmtree(deleted)

    assert _cli("projects") == 0

    output = capsys.readouterr().out
    assert output.splitlines() == [
        "Project Inventory",
        f"  {deleted.resolve()} [missing; grant only]",
        "    vivado",
        "      Installation: vivado_2025_2",
        "      License Profile: registered",
        f"  {present.resolve()} [present]",
        "    Grants: none",
    ]


@pytest.mark.parametrize("state", ["inventory", "grants"])
def test_projects_reports_unreadable_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    if state == "inventory":
        _remember(tmp_path)
        project_inventory.state_path().write_text("{", encoding="utf-8")
        expected = "ERROR: Project Inventory is unreadable"
    else:
        eda_grant_support.register_license()
        authority.state_path().write_text("{", encoding="utf-8")
        expected = "ERROR: cannot read Project Grants"

    assert _cli("projects") == 2

    assert capsys.readouterr().err.startswith(expected)


_UNRECORDED_LINE = (
    "unrecorded: kept because Booley cannot tell which Project it belongs to; "
    "remove it with `docker image rm <id>` once no other Project uses it"
)


@pytest.mark.parametrize("output", ["human", "json"])
def test_forget_explains_unrecorded_leftovers(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str], output: str
) -> None:
    project = _remember(tmp_path)
    # A digest pull can leave the Project's repository on an untagged image no record names.
    image = "sha256:" + "7" * 64
    docker.images[f"{project_image_name(project)}:<none>"] = image

    assert _cli("projects", "forget", str(project), *(["--json"] if output == "json" else [])) == 0

    printed = capsys.readouterr().out
    if output == "human":
        table = render_table(
            ["Kind", "Name", "Size", "Reason", "Tags"], [["image", image, "1GB", "unrecorded", ""]]
        )
        assert "\n".join(table) + "\n" + _UNRECORDED_LINE + "\n" in printed
    else:
        assert "unrecorded:" not in printed.replace('"reason": "unrecorded"', "")
        assert json.loads(printed)["leftovers"] == [
            {"kind": "image", "name": image, "reason": "unrecorded", "size": "1GB", "tags": []}
        ]


def test_forget_lists_leftovers_with_sizes_and_tags(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _remember(tmp_path)
    docker.images.update({f"{project_image_name(project)}:latest": _A, "mirror:x": _A})
    root = str(project.resolve())
    volume = min(devcontainer.state_volume_names(project_name_id(root)))
    docker.volumes[volume] = {}
    docker.containers[_CONTAINER] = {"Image": _B, "Volumes": [volume]}
    docker.networks["licensed"] = {"booley.project-id": min(accepted_project_labels(root))}

    assert _cli("projects", "forget", str(project)) == 0

    table = render_table(
        ["Kind", "Name", "Size", "Reason", "Tags"],
        [
            ["image", _A, "1GB", "shared", f"mirror:x, {project_image_name(project)}:latest"],
            ["volume", volume, "1GB", "in-use", ""],
            ["network", "licensed", "", "labelled", ""],
        ],
    )
    assert "Left behind for this Project:\n" + "\n".join(table) + "\n" in capsys.readouterr().out


def test_forget_purge_removes_unused_own_tags_and_names_the_rest(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _remember(tmp_path, "it's a project")
    family = project_image_name(project)
    docker.images.update({f"{family}:latest": _A, f"{family}-wheel:latest": _B, "mirror:x": _B})
    volume = min(devcontainer.state_volume_names(project_name_id(str(project.resolve()))))
    docker.volumes[volume] = {}
    assert _cli("projects", "forget", str(project)) == 0
    first = capsys.readouterr().out
    assert f"booley projects forget --purge {quote_arg(str(project))}" in first
    assert "unrecorded:" not in first

    assert _cli("projects", "forget", "--purge", str(project)) == 0

    output = capsys.readouterr().out
    assert f"Removed: {family}-wheel:latest\nRemoved: {family}:latest\n" in output
    assert "No Docker resources left behind" in output and "mirror:x" in docker.images
    assert "in-use:" not in output
    assert f"Removed: {volume}\n" in output and volume not in docker.volumes
    docker.images[f"{family}-busy:latest"] = _C
    docker.containers[_CONTAINER] = _C
    assert _cli("projects", "forget", "--purge", str(project)) == 0
    assert (
        f"in-use: kept because a container still uses it; rerun `booley projects forget --purge {quote_arg(str(project))}`"
        in capsys.readouterr().out
    )
    # Every removal is the exact release of one of the Project's own tags.
    assert {tuple(call) for call in docker.removals()} == {
        ("image", "rm", "--no-prune", f"{family}:latest"),
        ("image", "rm", "--no-prune", f"{family}-wheel:latest"),
    }


@pytest.mark.parametrize("grant", [False, True])
def test_purge_accepts_a_forgotten_root_unless_a_grant_holds_it(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str], grant: bool
) -> None:
    base = tmp_path.resolve()
    deleted = base / "deleted"
    (deleted / ".git").mkdir(parents=True)
    if grant:
        _grant(deleted)
    shutil.rmtree(deleted)
    own = f"{project_image_name_for_identity(str(deleted))}:latest"
    docker.images[own] = _A
    # The old path now points at another Project; purge must not follow it there.
    other = _remember(base / "other-root")  # a remembered Project with its own images
    docker.images[f"{project_image_name(other)}:latest"] = _C
    deleted.symlink_to(other, target_is_directory=True)
    _write_session_files(str(deleted))

    assert _cli("projects", "forget", "--purge", str(deleted), "--json") == (2 if grant else 0)

    if grant:
        assert "revoke" in capsys.readouterr().err
        assert len(docker.images) == 2 and docker.calls == []
    else:
        assert json.loads(capsys.readouterr().out)["purge"]["removed"] == [own]
    assert f"{project_image_name(other)}:latest" in docker.images
    assert str(other) in [entry.project_root for entry in project_inventory.project_inventory()]
    # A refused purge withdraws nothing; an accepted one clears the stamp.
    assert _session_files_remain(str(deleted)) is grant


@pytest.mark.parametrize("owned_image", [False, True], ids=["no-owned", "with-owned"])
def test_forget_reports_leftover_listing_failure_after_forgetting(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str], owned_image: bool
) -> None:
    project = _remember(tmp_path)
    if owned_image:
        image_lifecycle.OwnedImages(project).record({}, (_B,))
    docker.answer("image", "ls", "--all", code=1, stderr="daemon went away")

    assert _cli("projects", "forget", str(project)) == 2

    error = capsys.readouterr().err
    assert f"forgot {project.resolve()}" in error
    assert "could not list its leftover Docker resources" in error
    assert "daemon went away" in error
    assert project_inventory.project_inventory() == ()


@pytest.mark.parametrize("change", ["missing", "uninitialized", "replacement-symlink"])
def test_forget_uses_exact_stored_identity(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    project = _remember(tmp_path)
    expected = str(project.resolve())
    if change == "uninitialized":
        shutil.rmtree(project / ".booley")
    else:
        shutil.rmtree(project)
        if change == "replacement-symlink":
            target = tmp_path / "replacement"
            target.mkdir()
            project.symlink_to(target, target_is_directory=True)

    assert _cli("projects", "forget", str(project), "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    assert "keeper" not in payload
    assert payload["forgotten"] == expected
    assert project_inventory.project_inventory() == ()


def test_lifecycle_contention_becomes_cli_error(
    tmp_path: Path,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = _remember(tmp_path)

    # The real lock waits DEFAULT_WAIT_TIMEOUT_SECONDS (120 s) under contention, the CLI exposes
    # no timeout and the default is bound at definition time: no public entry point reaches the
    # refusal quickly, so the lock is replaced by one that refuses at once.
    @contextmanager
    def busy(_operation: Any) -> Iterator[None]:
        raise LifecycleLockError("lifecycle busy")
        yield

    monkeypatch.setattr(runtime_image_keepers, "host_lifecycle_lock", busy)
    for operation in ("forget", "prune-stamps"):
        assert _cli("projects", operation, str(project)) == 2
        assert "lifecycle busy" in capsys.readouterr().err and docker.calls == []


def test_forget_withdraws_issuance_stamp(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = _remember(tmp_path / "kept")
    purged = _remember(tmp_path / "purged")
    bystander = _remember(tmp_path / "bystander")
    for project in (kept, purged, bystander):
        _write_session_files(str(project.resolve()))
    purged_root = str(purged.resolve())
    shutil.rmtree(purged)  # a purge also accepts a deleted remembered root

    for flags in ([str(kept)], ["--purge", purged_root]):
        assert _cli("projects", "forget", *flags, "--json") == 0
        capsys.readouterr()

    assert not _session_files_remain(str(kept.resolve()))
    assert not _session_files_remain(purged_root)
    # Forget withdraws only its own Project's Session authority.
    assert _session_files_remain(str(bystander.resolve()))
    remembered = [entry.project_root for entry in project_inventory.project_inventory()]
    assert remembered == [str(bystander.resolve())]


def test_forget_withdraws_a_real_issuance_until_it_is_reissued(
    tmp_path: Path,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    """Forget withdraws the Project's Sandbox issuance so it must be reissued (#1112)."""
    reset_cache()
    request.addfinalizer(reset_cache)
    validator = install_trusted_validator(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", os.pathsep.join((str(validator.parent), str(docker.path.parent))))
    project = _remember(tmp_path)
    (project / ".booley" / "booley.toml").write_text(
        '[agent]\nclis = ["claude"]\n', encoding="utf-8"
    )
    docker.images[project_image_name(project)] = sandbox_image(_A)
    docker.answer("run", stdout="directory\n")  # the Booley Directory layout probe
    project_image.project_data_alias_capable.cache_clear()
    ask = session_issuance.IssuanceRequest(project, None, agent_app="claude")
    session_issuance.issue(ask)
    policy_dir = config_dir() / "t3code-policies"
    policies = sorted(policy_dir.glob("*.json")) if policy_dir.is_dir() else []
    assert len(policies) == 1, "issuance must publish a digest-addressed T3 Code policy"
    path = devcontainer.devcontainer_path(project)
    spec = json.loads(path.read_text(encoding="utf-8"))
    docker.containers[_CONTAINER] = _A

    assert _cli("projects", "forget", str(project), "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    assert "keeper" not in payload
    assert not session_issuance.stamp_path(project).exists()
    assert list(policy_dir.glob("*.json")) == []
    with pytest.raises(session_issuance.RuntimeSpecError, match="Sandbox issuance was withdrawn"):
        session_issuance.validate(project, spec, path)
    # The Session takes the withdrawn-stamp path: `booley session refresh` reissues the stamp.
    place(monkeypatch, RuntimeLocation.HOST)
    assert session_runtime.sandbox_remedy(project) == "run `booley session refresh` on the host"
    session_issuance.issue(ask)
    assert sorted(policy_dir.glob("*.json")) == policies
    assert session_issuance.validate(project, spec, path).image_id == _A


@pytest.mark.usefixtures("docker")
def test_main_wires_the_keeper_service_into_forget_and_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`booley.main` hands host cleanup operations to `projects` (#1112)."""
    monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    # `main` refuses a host without a Booley install; the test host has none, and the install
    # check reads the host's real directories, which the shared fake does not cover.
    place(monkeypatch, RuntimeLocation.HOST)
    monkeypatch.setattr(host_install, "host_install_error", lambda _directory: None)
    project = _remember(tmp_path)
    orphan = str(tmp_path / "orphan")
    _write_session_files(orphan)

    def invoke(*argv: str) -> Any:
        monkeypatch.setattr(sys, "argv", ["booley", *argv])
        assert booley.main() == 0
        return json.loads(capsys.readouterr().out)

    forgotten = invoke("projects", "forget", str(project), "--json")
    assert "keeper" not in forgotten
    assert forgotten["forgotten"] == str(project.resolve())
    pruned = invoke("projects", "prune-stamps", orphan, "--json")
    assert pruned["withdrawn"] == [orphan]
    assert not _session_files_remain(orphan)


def test_prune_stamps_withdraws_only_orphan_session_files(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only a deleted, unremembered root loses its stamp; no Docker command runs."""
    orphan = str(tmp_path / "orphan")
    remembered_gone = _remember(tmp_path, "remembered-gone")
    existing = tmp_path / "existing"
    existing.mkdir()
    roots = [orphan, str(remembered_gone.resolve()), str(existing)]
    for root in roots:
        _write_session_files(root)
    shutil.rmtree(remembered_gone)
    inventory_before = project_inventory.project_inventory()

    assert _cli("projects", "prune-stamps", "--json") == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["candidates"] == [orphan]
    assert preview["withdrawn"] == [] and preview["kept"] == []
    assert all(_session_files_remain(root) for root in roots)

    named = ["projects", "prune-stamps", orphan, str(remembered_gone.resolve()), "--json"]
    assert _cli(*named) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["withdrawn"] == [orphan]
    assert result["kept"] == [str(remembered_gone.resolve())]
    assert not _session_files_remain(orphan)
    assert _session_files_remain(str(remembered_gone.resolve()))
    assert _session_files_remain(str(existing))
    # No Docker command ran, so no image or state volume was removed.
    assert docker.calls == []
    assert project_inventory.project_inventory() == inventory_before


def test_prune_stamps_human_output_names_the_exact_command(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    orphan = str(tmp_path / "orphan root")
    _write_session_files(orphan)
    assert _cli("projects", "prune-stamps") == 0
    preview = capsys.readouterr().out
    assert f"Removable: {orphan}" in preview
    assert f"booley projects prune-stamps {quote_arg(orphan)}" in preview
    assert _cli("projects", "prune-stamps", orphan) == 0
    removed = capsys.readouterr().out
    assert f"Removed Sandbox issuance stamp: {orphan}" in removed
    assert "booley projects forget --purge" in removed
    assert _cli("projects", "prune-stamps") == 0
    assert "No Sandbox issuance stamps" in capsys.readouterr().out
    existing = tmp_path / "existing"
    existing.mkdir()
    assert _cli("projects", "prune-stamps", str(existing)) == 2
    kept = capsys.readouterr().out
    assert f"Kept (not a deleted, forgotten Project): {existing}" in kept
    assert "Removed Sandbox" not in kept and "forget --purge" not in kept
    assert docker.calls == []


@pytest.mark.parametrize("operation", ["forget", "prune-stamps"])
@pytest.mark.parametrize("journal_kind", ["invalidation", "malformed-invalidation"])
def test_real_pending_journal_preserves_inventory(
    tmp_path: Path,
    docker: FakeDocker,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    journal_kind: str,
) -> None:
    project = _remember(tmp_path)
    issuance_invalidation.prepare(str(project))
    journal = issuance_invalidation.journal_store().path(str(project))
    if journal_kind == "malformed-invalidation":
        journal.write_text("{invalid")
    before_journal = journal.read_bytes()
    before_inventory = project_inventory.state_path().read_bytes()
    argv = ["projects", operation, str(project)]

    assert _cli(*argv) == 2

    captured = capsys.readouterr()
    assert captured.err and captured.out == ""
    assert docker.calls == []
    assert journal.read_bytes() == before_journal
    assert project_inventory.state_path().read_bytes() == before_inventory


@pytest.mark.parametrize("action", ["forget", "prune-stamps"])
def test_missing_keeper_adapter_refuses_before_observation(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    project = _remember(tmp_path)
    issuance_invalidation.prepare(str(project))
    journal = issuance_invalidation.journal_store().path(str(project))
    before = (project_inventory.state_path().read_bytes(), journal.read_bytes())
    argv = ["projects", action, str(project)]

    assert _run_without_keepers(*argv) == 2

    assert capsys.readouterr().err.strip() == (
        "ERROR: Project lifecycle cleanup requires host lifecycle coordination"
    )
    assert docker.calls == []
    assert (project_inventory.state_path().read_bytes(), journal.read_bytes()) == before


def test_purge_sweeps_records_of_absent_images(tmp_path: Path, docker: FakeDocker) -> None:
    gone = "sha256:" + "d" * 64
    _remember(tmp_path)
    docker.images.update({"present:latest": _A})
    registered = image_lifecycle.OwnedImages(tmp_path / "project")
    registered.record({}, (gone,))
    stale = image_lifecycle.OwnedImages(str(tmp_path / "unregistered"))
    stale.record({"booley-lifecycle-x:candidate": gone}, (gone, _A))

    assert _cli("projects", "forget", "--purge", str(tmp_path / "unrelated")) == 0

    assert image_lifecycle.OwnedImages(tmp_path / "project").ids == [gone]
    swept = image_lifecycle.OwnedImages(str(tmp_path / "unregistered"))
    assert (swept.ids, swept.refs) == ([_A], {})
    assert docker.removals() == []
