"""Public ``booley projects`` command contracts."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from booley.config.sandbox import project_image_name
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
from booley.runtime import host_install, sandbox_spec
from booley.runtime.lifecycle_lock import LifecycleLockError
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import image_keepers as runtime_image_keepers
from booley.runtime.session import issuance_invalidation, session_issuance, session_runtime
from tests import eda_grant_support
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import sandbox_image

_A, _B, _C, _D = ("sha256:" + digit * 64 for digit in "abcd")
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
    (project / ".booley" / "config").mkdir(parents=True)
    project_inventory.remember_project(project)
    return project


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
    (project / ".booley" / "config").mkdir(parents=True)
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


def _plant_legacy_ownership(project: Path) -> Path:
    eda_dir = config_dir() / "eda"
    legacy_dir = eda_dir / "refresh-image-ownership"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    eda_dir.chmod(0o700)
    legacy_dir.chmod(0o700)
    record = legacy_dir / f"{hashlib.sha256(str(project.resolve()).encode()).hexdigest()}.json"
    record.write_text("{corrupt-pre-0.6.0-ownership", encoding="utf-8", newline="\n")
    return record


@pytest.mark.parametrize("output", ["human", "json"])
def test_forget_ignores_dangling_images_and_legacy_ownership_files(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str], output: str
) -> None:
    project = _remember(tmp_path)
    dangling = f"{project_image_name(project)}:<none>"
    docker.images[dangling] = "sha256:" + "7" * 64
    legacy = _plant_legacy_ownership(project)

    assert _cli("projects", "forget", str(project), *(["--json"] if output == "json" else [])) == 0

    printed = capsys.readouterr().out
    if output == "human":
        assert "No Docker resources left behind for this Project." in printed
        assert "unrecorded" not in printed
    else:
        assert json.loads(printed)["leftovers"] == []
    assert dangling in docker.images
    assert legacy.read_text(encoding="utf-8") == "{corrupt-pre-0.6.0-ownership"

    assert (
        _cli(
            "projects",
            "forget",
            "--purge",
            str(project),
            *(["--json"] if output == "json" else []),
        )
        == 0
    )
    capsys.readouterr()
    assert dangling in docker.images
    assert legacy.read_text(encoding="utf-8") == "{corrupt-pre-0.6.0-ownership"


def test_forget_lists_leftovers_with_sizes_and_tags(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _remember(tmp_path)
    docker.images.update({f"{project_image_name(project)}:latest": _A, "mirror:x": _A})
    root = str(project.resolve())
    volume = min(sandbox_spec.state_volume_names(project_name_id(root)))
    docker.volumes[volume] = {}
    docker.containers[_CONTAINER] = {"Image": _B, "Volumes": [volume]}
    docker.containers["d" * 64] = {"Image": _A}
    docker.networks["licensed"] = {"booley.project-id": min(accepted_project_labels(root))}

    assert _cli("projects", "forget", str(project)) == 0

    table = render_table(
        ["Kind", "Name", "Size", "Reason", "Tags"],
        [
            ["image", _A, "1GB", "shared", f"{project_image_name(project)}:latest"],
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
    dangling = f"{family}:<none>"
    docker.images.update(
        {
            f"{family}:latest": _A,
            f"{family}-wheel:latest": _B,
            "mirror:x": _B,
            dangling: "sha256:" + "7" * 64,
        }
    )
    legacy = _plant_legacy_ownership(project)
    root = str(project.resolve())
    volume = min(sandbox_spec.state_volume_names(project_name_id(root)))
    docker.volumes[volume] = {}
    docker.containers["d" * 64] = {"Image": _B}
    assert _cli("projects", "forget", str(project)) == 0
    first = capsys.readouterr().out
    assert f"booley projects forget --purge {quote_arg(str(project))}" in first
    assert "unrecorded:" not in first

    assert _cli("projects", "forget", "--purge", str(project)) == 0

    output = capsys.readouterr().out
    assert f"Removed: {family}-wheel:latest\nRemoved: {family}:latest\n" in output
    assert "No Docker resources left behind" in output and "mirror:x" in docker.images
    assert "d" * 64 in docker.containers
    assert dangling in docker.images
    assert legacy.read_text(encoding="utf-8") == "{corrupt-pre-0.6.0-ownership"
    assert "in-use:" not in output
    assert f"Removed: {volume}\n" in output and volume not in docker.volumes
    docker.images.update(
        {f"{family}-busy:latest": _C, f"{family}-own:latest": _D, "booley-sandbox:latest": _D}
    )
    docker.containers[_CONTAINER] = _C
    docker.containers["e" * 64] = {
        "Image": _D,
        "Labels": {"booley.project-id": min(accepted_project_labels(root))},
    }
    assert _cli("projects", "forget", "--purge", str(project)) == 0
    second = capsys.readouterr().out
    assert (
        f"in-use: kept because a container still uses it; rerun `booley projects forget --purge {quote_arg(str(project))}`"
        in second
    )
    assert f"{family}-busy:latest" in second and f"{family}-own:latest" in second
    assert "booley-sandbox:latest" not in second
    # Every removal is the exact release of one of the Project's own tags.
    assert {tuple(call) for call in docker.removals()} == {
        ("image", "rm", "--no-prune", f"{family}:latest"),
        ("image", "rm", "--no-prune", f"{family}-wheel:latest"),
    }


def test_forget_reports_leftover_listing_failure_after_forgetting(
    tmp_path: Path, docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _remember(tmp_path)
    docker.answer("image", "ls", "--all", code=1, stderr="daemon went away")

    assert _cli("projects", "forget", str(project)) == 2

    error = capsys.readouterr().err
    assert f"forgot {project.resolve()}" in error
    assert "could not list its leftover Docker resources" in error
    assert "daemon went away" in error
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
) -> None:
    """Forget withdraws the Project's Sandbox issuance so it must be reissued (#1112)."""
    monkeypatch.setenv("PATH", str(docker.path.parent))
    project = _remember(tmp_path)
    (project / ".booley" / "config" / "booley.toml").write_text(
        '[agent]\nclis = ["claude"]\n', encoding="utf-8"
    )
    docker.images[project_image_name(project)] = sandbox_image(_A)
    ask = session_issuance.IssuanceRequest(project, None, agent_app="claude")
    session_issuance.issue(ask)
    policy_dir = config_dir() / "t3code-policies"
    policies = sorted(policy_dir.glob("*.json")) if policy_dir.is_dir() else []
    assert len(policies) == 1, "issuance must publish a digest-addressed T3 Code policy"
    docker.containers[_CONTAINER] = _A

    assert _cli("projects", "forget", str(project), "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    assert "keeper" not in payload
    assert not session_issuance.stamp_path(project).exists()
    assert list(policy_dir.glob("*.json")) == []
    with pytest.raises(session_issuance.RuntimeSpecError, match="Sandbox issuance was withdrawn"):
        session_issuance.validate_issued(project)
    # The Session takes the withdrawn-stamp path: `booley session refresh` reissues the stamp.
    place(monkeypatch, RuntimeLocation.HOST)
    assert session_runtime.sandbox_remedy(project) == "run `booley session refresh` on the host"
    session_issuance.issue(ask)
    assert sorted(policy_dir.glob("*.json")) == policies
    assert session_issuance.validate_issued(project).issuance.image_id == _A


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


@pytest.mark.parametrize("output", ["human", "json"])
def test_projects_lists_old_layout_alongside_current_project(
    tmp_path: Path,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output: str,
) -> None:
    current = _remember(tmp_path, "current")
    (current / ".git").mkdir()
    (current / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    eda_grant_support.register_license()
    eda_grant_support.add_grant(current, license_profile="registered")
    old = _remember(tmp_path, "old project")
    (old / ".git").mkdir()
    (old / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    shutil.rmtree(old / ".booley" / "config")
    (old / ".booley" / "booley.toml").write_bytes(b"[project]\n")
    current_root, old_root = str(current.resolve()), str(old.resolve())
    quoted_old = quote_arg(old_root)
    remedy = (
        f"run `booley -C {quoted_old} host doctor` for migration steps, "
        f"or `booley projects forget {quoted_old}`"
    )

    argv = ("projects", "--json") if output == "json" else ("projects",)
    assert _run_without_keepers(*argv) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    if output == "json":
        assert json.loads(captured.out) == {
            "schema": 1,
            "projects": [
                {
                    "project_root": current_root,
                    "status": "present",
                    "remembered": True,
                    "grants": [
                        {"kind": "vivado", "installation": None, "license_profile": "registered"}
                    ],
                },
                {
                    "project_root": old_root,
                    "status": "migration-needed",
                    "remembered": True,
                    "grants": [],
                    "remedy": remedy,
                },
            ],
        }
        return

    assert captured.out.splitlines() == [
        "Project Inventory",
        f"  {current_root} [present]",
        "    vivado",
        "      Installation: none",
        "      License Profile: registered",
        f"  {old_root} [migration-needed]",
        f"    Remedy: {remedy}",
        "    Grants: none",
    ]
    monkeypatch.chdir(current)
    place(monkeypatch, RuntimeLocation.HOST)
    monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    monkeypatch.setattr(sys, "argv", ["booley", "-C", old_root, "host", "doctor"])
    assert booley.main() == 1
    doctor_out = capsys.readouterr().out
    assert old_root in doctor_out and "booley.toml" in doctor_out
    assert _cli("projects", "forget", old_root) == 0
    assert [entry.project_root for entry in project_inventory.project_inventory()] == [
        current_root
    ]
    assert docker.removals() == []
