"""Cases from ``test_bootstrap.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from booley.harness import bootstrap, bootstrap_cli, init_cmd
from booley.runtime.images.image_lifecycle import Intent
from tests.conftest import require_symlinks
from tests.harness.test_bootstrap import (
    _bootstrap_probes_use_subprocess_run,  # noqa: F401  autouse fixture
    _inspection_environment,
    _run_inspection,
    _wire_current,
)


def test_qa_reconciliation_relinks_on_refresh_and_prunes_on_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire_current(monkeypatch)
    packaged = tmp_path / "packaged"
    packaged.mkdir()
    monkeypatch.setattr(bootstrap, "skills_dir", lambda: packaged)
    observed: list[tuple[Path, frozenset[str], bool]] = []
    recorded = Mock(return_value=Path("/qa"))
    monkeypatch.setattr(bootstrap, "active_qa_source_root", recorded)

    def reconcile(source, *, names, allow_retarget, **_kwargs):
        observed.append((source, names, allow_retarget))
        return ()

    monkeypatch.setattr(bootstrap, "reconcile_host_qa_skills", reconcile)

    calls = ((Intent.ENSURE, False), (Intent.REFRESH, False), (Intent.ENSURE, True))
    for intent, opt_out in calls:
        result = bootstrap.reconcile_bootstrap(intent, qa_opt_out=opt_out, include_images=False)
        (finding,) = (item for item in result.findings if item.resource == "qa-skills")
        assert finding.state is bootstrap.BootstrapState.CURRENT
    assert observed == [
        (Path("/qa"), bootstrap.QA_SKILL_NAMES, False),
        (Path("/qa"), bootstrap.QA_SKILL_NAMES, True),
        (packaged, frozenset(), False),
    ]
    assert recorded.call_count == 2  # opt-out never reads a possibly corrupt selection


def _record_qa_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Record a complete source checkout in the current release's selection format."""
    _wire_current(monkeypatch)
    monkeypatch.setattr(bootstrap_cli, "register_host_installation", Mock())
    root = tmp_path / "Booley"
    root.mkdir()
    (root / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    for name in bootstrap.QA_SKILL_NAMES:
        (root / "qa" / name).mkdir(parents=True)
        (root / "qa" / name / "SKILL.md").write_text("# QA\n")
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    for agent in (".agents", ".claude"):
        (home / agent / "skills").mkdir(parents=True)
    sample = Path(__file__).parents[1] / "runtime" / "fixtures" / "qa-selection-v1.json"
    document = {**json.loads(sample.read_text()), "checkout_root": str(root)}
    (home / ".agents" / "booley-qa-skills.json").write_text(json.dumps(document))
    return root


def test_enable_links_every_agent_folder_and_refuses_linked_worktree(
    tmp_path, monkeypatch, capsys
) -> None:
    root = _record_qa_checkout(tmp_path, monkeypatch)
    selection = tmp_path / "home" / ".agents" / "booley-qa-skills.json"
    (root / ".git").mkdir()  # primary checkout; branch, cleanliness and HEAD are not inspected
    monkeypatch.chdir(root / "qa")
    enable = SimpleNamespace(with_qa_skills=True)

    assert bootstrap_cli.run_bootstrap(enable) == 0
    recorded = selection.read_bytes()
    assert json.loads(recorded) == {"checkout_root": str(root)}
    for agent in (".agents", ".claude"):
        for name in bootstrap.QA_SKILL_NAMES:
            assert (tmp_path / "home" / agent / "skills" / name).resolve() == root / "qa" / name
    (root / ".git").rmdir()
    (root / ".git").write_text("gitdir: elsewhere\n")  # linked worktree links would dangle
    assert bootstrap_cli.run_bootstrap(enable) == 2
    assert "primary Booley source checkout" in capsys.readouterr().out
    assert selection.read_bytes() == recorded


@pytest.mark.parametrize("equivalent", [False, True])
def test_force_does_not_adopt_unrecorded_qa_links(tmp_path, monkeypatch, capsys, equivalent):
    require_symlinks(tmp_path)
    skill = _record_qa_checkout(tmp_path, monkeypatch) / "qa" / "booley-qa-run"
    if equivalent:
        skill = shutil.copytree(skill, tmp_path / "copy" / "booley-qa-run")
    link = tmp_path / "home" / ".agents" / "skills" / "booley-qa-run"
    link.symlink_to(skill, target_is_directory=True)

    assert bootstrap_cli.run_bootstrap(SimpleNamespace(force=True)) == 0
    assert f"`{link}` is not Booley's" in capsys.readouterr().out
    assert link.resolve() == skill.resolve()  # Windows readlink adds a \\?\ prefix
    manifest = json.loads((link.parent / ".booley-qa-skill-links.json").read_text())
    assert "booley-qa-run" not in manifest["links"]


# "." moves the whole recorded checkout away; pyproject.toml carries its source marker.
@pytest.mark.parametrize(
    "missing", [".", "pyproject.toml", *(f"qa/{n}" for n in sorted(bootstrap.QA_SKILL_NAMES))]
)
@pytest.mark.parametrize("consumer", ["plain", "check-only", "init"])
def test_missing_qa_source_warns_without_git(tmp_path, monkeypatch, consumer, missing) -> None:
    root = _record_qa_checkout(tmp_path, monkeypatch)
    bootstrap.reconcile_bootstrap(Intent.ENSURE)  # record owned QA links first
    skills = tmp_path / "home" / ".agents" / "skills"

    def entries() -> dict[Path, object]:  # realpath covers junctions; lower: Windows case drift
        return {
            f: f.read_bytes() if f.suffix == ".json" else os.path.realpath(f).lower()
            for f in skills.iterdir()
        }

    owned = entries()
    (root / missing).rename(tmp_path / "moved")
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=AssertionError("QA ran Git")))
    result = {
        "plain": lambda: bootstrap.reconcile_bootstrap(Intent.ENSURE),
        "check-only": lambda: bootstrap.inspect_bootstrap(include_images=False),
        # private: booley init would run Project Setup, far heavier than this check.
        "init": lambda: init_cmd._reconcile_init_bootstrap(
            init_cmd.InitContext(project_root=tmp_path), SimpleNamespace()
        ),
    }[consumer]()

    assert len(owned) > len(bootstrap.QA_SKILL_NAMES)  # QA links plus their manifest
    assert result is not None and result.exit_status == 0
    qa = [finding for finding in result.findings if finding.resource == "qa-skills"]
    assert [finding.state for finding in qa] == [bootstrap.BootstrapState.WARNING]
    assert "--without-qa-skills" in qa[0].detail
    assert entries() == owned  # a missing skill never prunes owned links


def test_complete_inspection_never_takes_lock_or_registers(monkeypatch, tmp_path, capsys):
    _inspection_environment(monkeypatch, tmp_path, recorded=False)

    def forbidden(*_args, **_kwargs):
        pytest.fail("read-only inspection attempted mutation")

    monkeypatch.setattr(bootstrap_cli, "host_lifecycle_lock", forbidden)
    monkeypatch.setattr(bootstrap_cli, "register_host_installation", forbidden)
    monkeypatch.setattr(bootstrap.nangate_pdk, "fetch", forbidden)
    monkeypatch.setattr(bootstrap.nangate_pdk, "secure_config_dir_for_cache", forbidden)
    status, _output = _run_inspection(capsys)
    assert status == 1
