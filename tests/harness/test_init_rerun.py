"""Golden re-run coverage for ``booley init`` (the clobber-guard contract).

Runs the FULL init flow twice over a scratch git repo, hand-editing every
scaffolded file in between, and asserts the ownership contract file by file:

- user-owned skeletons (booley.toml, tests.toml, ticket_creation.md, FUSESOC_IGNORE,
  .booley/.gitignore) keep their hand edits, and
- no ``devcontainer.json`` is written (ADR 0105).

Docker/vscode/systemctl are absent (shutil.which -> None). Image reconciliation
is stubbed as current so this clobber-contract test can exercise the remaining
steps without subprocesses.
The docker-file preservation path (SETUP-6, 8c6a01c) is exercised separately
with a stubbed image build.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from booley.core.user_paths import config_dir
from booley.harness import init_cmd
from booley.harness.setup.common import InitContext
from booley.runtime.git import add_git_excludes
from booley.runtime.images import project_image as pi
from booley.runtime.images.image_lifecycle import Diagnostic, LifecycleResult
from booley.runtime.images.image_lifecycle import Status as ImageLifecycleStatus
from booley.runtime.session import session_issuance as runtime_spec
from booley.runtime.session import session_runtime as sr
from tests.conftest import symlink_or_skip, use_terminal_stdin
from tests.docker_host_support import fake_docker_host
from tests.harness.init_agent_support import stub_host_images
from tests.harness.test_project_initialization import _initialize
from tests.session_issuance_support import SHIPPED_T3_POLICY
from tests.subprocess_budget import run_bounded_child


def _init_args(auth: str | None = None) -> argparse.Namespace:
    return argparse.Namespace(seed=False, check_only=False, force=False, verbose=False, auth=auth)


def _run_full_init(root: Path, auth: str | None = None) -> int:
    return init_cmd.run_init(_init_args(auth), root)


def _filesystem_snapshot(root: Path) -> dict[Path, tuple[bytes, int]]:
    return {
        path.relative_to(root.parent): (path.read_bytes(), path.stat().st_mode)
        for path in root.parent.rglob("*")
        if path.is_file()
    }


def _unknown_sandbox_git_version(monkeypatch) -> None:
    """Init's Sandbox git-version probe answers ``None``, as without the image."""
    monkeypatch.setattr(  # boundary: the Sandbox Git version probe runs Docker
        init_cmd, "sandbox_git_version", lambda *_args, **_kwargs: None
    )


@pytest.fixture(autouse=True)
def _no_sandbox_git_version(monkeypatch):
    _unknown_sandbox_git_version(monkeypatch)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    """A scratch git repo with isolated HOME and no docker/vscode/systemctl."""
    root = tmp_path / "proj"
    root.mkdir()
    run_bounded_child(["git", "init", str(root)], check=True)

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("BOOLEY_DIR", raising=False)

    trusted_booley_path = home / ".local" / "bin" / "booley"
    trusted_booley_path.parent.mkdir(parents=True)
    trusted_booley_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    trusted_booley_path.chmod(0o755)
    trusted_booley = str(trusted_booley_path)
    monkeypatch.setattr(shutil, "which", lambda name: trusted_booley if name == "booley" else None)

    monkeypatch.setattr(
        init_cmd,
        "reconcile_bootstrap",
        lambda intent, **_kwargs: init_cmd.BootstrapResult(intent, ()),
    )
    current_image = LifecycleResult(
        selected_reference="booley-sandbox",
        selected_id="sha256:test-image",
        status=ImageLifecycleStatus.CURRENT,
    )
    monkeypatch.setattr(
        init_cmd.image_lifecycle, "reconcile_planned", lambda *_args, **_kwargs: current_image
    )
    # private: the image's T3 Code policy is read through Docker too.
    monkeypatch.setattr(runtime_spec, "_image_t3_policy", lambda _image: SHIPPED_T3_POLICY)
    fake_docker_host(monkeypatch)
    monkeypatch.setattr("booley.runtime.host_docker.image_id", lambda _image: "sha256:test-image")
    # private: host-only probes (editor detection, credentials) that the public `run_init`
    # would answer from the host.
    monkeypatch.setattr(
        init_cmd, "_step_auth", lambda ctx, *_a, **_k: ctx.record("auth", "skip", "current")
    )
    monkeypatch.setattr(
        sr,
        "plan_stopped_headless_runtime_reconciliation",
        lambda *_args: type("Plan", (), {"pending": False})(),
    )
    monkeypatch.setattr(sr, "reconcile_stopped_headless_runtime", lambda *_args: False)
    runtime_spec.stamp_store().private.ensure_directory()  # the private config chain comes first
    pdk_root = config_dir() / "pdk" / "nangate45-test"  # where the real cache lives
    pdk_root.mkdir(parents=True)
    monkeypatch.setattr(init_cmd.nangate_pdk, "cache_root", lambda: pdk_root)
    _unknown_sandbox_git_version(monkeypatch)
    return root


def _write_booley_toml(repo: Path) -> None:
    (repo / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (repo / ".booley/config/booley.toml").write_text("[project]\nname = 'test'\n")


@pytest.mark.timeout(120)
def test_every_path_init_creates_is_classified(repo, monkeypatch):
    """Every file and empty directory of a full init has a Booley State part and passes Doctor."""
    from booley.audit.diagnostic_results import Severity
    from booley.core.booley_dir_parts import booley_dir_part
    from booley.harness import doctor_shared
    from tests.harness.doctor_environment_support import patch_doctor_environment
    from tests.harness.doctor_run_support import run_doctor

    # Seed minimal RTL + .core (ADR 0039 requires a resolvable .core for Doctor to pass).
    (repo / "rtl").mkdir()
    (repo / "tb").mkdir()
    (repo / "rtl" / "dut.sv").write_text("module dut; endmodule\n", encoding="utf-8")
    (repo / "tb" / "tb.sv").write_text(
        'module tb; initial $display("[SIM_RESULT] PASSED"); endmodule\n', encoding="utf-8"
    )
    (repo / "unit.core").write_text(
        "CAPI=2:\nname: ::unit:0\nfilesets:\n"
        "  rtl:\n    files: [rtl/dut.sv: {file_type: systemVerilogSource}]\n"
        "  tb:\n    files: [tb/tb.sv: {file_type: systemVerilogSource}]\n    tags: [tb]\n"
        "targets:\n"
        "  sim_fast:\n    flow: sim\n"
        "    flow_options: {tool: verilator, booley: {doctor: [sim]}}\n"
        "    filesets: [rtl, tb]\n    toplevel: tb\n"
        "  lint_fast:\n    flow: lint\n"
        "    flow_options: {tool: verilator, booley: {doctor: [lint]}}\n"
        "    filesets: [rtl]\n    toplevel: dut\n"
        "  synth_fast:\n    flow: generic\n"
        "    flow_options: {tool: yosys, arch: xilinx, booley: {doctor: [synth]}}\n"
        "    filesets: [rtl]\n    toplevel: dut\n",
        encoding="utf-8",
    )
    assert _run_full_init(repo) == 0
    booley = repo / ".booley"
    assert (booley / "config").is_dir()
    for name in ("booley.toml", "tests.toml", "metrics.toml"):
        assert (booley / "config" / name).is_file(), name
    created = [
        path
        for path in booley.rglob("*")
        if path.is_file() or (path.is_dir() and not any(path.iterdir()))
    ]
    assert created, "init created nothing under the Booley Directory"
    for path in created:
        booley_dir_part(path.relative_to(booley))
    assert (
        doctor_shared.old_layout_failure(
            repo, doctor_shared.DoctorProfile(), verbose=False, concise=False
        )
        is None
    )
    patch_doctor_environment(monkeypatch, repo, booley)
    result = run_doctor(repo)
    assert result.exit_code == 0
    assert [f for f in result.findings if f.severity is Severity.FAIL] == []


def _info_exclude(repo: Path) -> list[str]:
    return (repo / ".git/info/exclude").read_text(encoding="utf-8").splitlines()


@pytest.mark.timeout(120)
def test_fresh_init_keeps_booley_dir_trackable(repo):
    """Init neither hides ``.booley`` nor gives it a repository of its own."""
    assert _run_full_init(repo) == 0

    assert not (repo / ".booley/.git").exists()
    assert "/.booley" not in _info_exclude(repo)


@pytest.mark.timeout(120)
def test_init_never_hides_or_versions_booley_dir(repo):
    """The init step reached with a leftover ``[stealth]`` table acts on none of it."""
    config = repo / ".booley/config/booley.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[stealth]\nenabled = true\n", encoding="utf-8")

    assert _run_full_init(repo) == 0

    assert not (repo / ".booley/.git").exists()
    assert "/.booley" not in _info_exclude(repo)


@pytest.mark.timeout(120)
def test_trackability_check_only_is_read_only(repo, capsys):
    _write_booley_toml(repo)
    assert _run_full_init(repo) == 0
    capsys.readouterr()
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "initialized",
        ],
        cwd=repo,
        check=True,
    )
    ignores = repo.parent / "global ignores"
    ignores.write_text("# local policy\n.booley/\n")
    subprocess.run(["git", "config", "core.excludesFile", str(ignores)], cwd=repo, check=True)
    before = _filesystem_snapshot(repo)
    args = _init_args()
    args.check_only = True
    assert init_cmd.run_init(args, repo) == 1
    output = capsys.readouterr().out
    assert "project_trackability" in output and str(ignores) + ":2" in output
    assert "no longer its own repository" not in output
    assert _filesystem_snapshot(repo) == before

    (repo / ".booley/.git").mkdir()
    init_cmd.run_init(args, repo)
    assert "once .booley/ is no longer its own repository, edit" in capsys.readouterr().out


class TestFullInitRerun:
    # Windows CI measured 34.1s: 3x slowest rounded up to 30s requires 120s.
    @pytest.mark.timeout(120)
    def test_check_only_after_full_init_is_current_and_mutation_free(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run_full_init(repo) == 0
        capsys.readouterr()
        before = _filesystem_snapshot(repo)
        monkeypatch.setattr(
            runtime_spec,
            "issue",
            lambda *_args, **_kwargs: pytest.fail("check-only issued Runtime state"),
        )
        monkeypatch.setattr(
            sr,
            "reconcile_stopped_headless_runtime",
            lambda *_args: pytest.fail("check-only reconciled Runtime state"),
        )
        args = _init_args()
        args.check_only = True

        assert init_cmd.run_init(args, repo) == 0

        output = capsys.readouterr().out
        assert "project_git_hooks — current" in output
        assert "interactive — current" in output
        assert _filesystem_snapshot(repo) == before

    def test_check_only_on_fresh_repo_emits_no_warnings_or_git_128(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = _init_args()
        args.check_only = True
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            rc = init_cmd.run_init(args, repo)
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert rc == 1
        assert [str(w.message) for w in caught] == []
        assert "UserWarning" not in combined
        assert "git exited 128" not in combined
        assert "could not inspect published Project state" not in combined
        assert not (repo / ".booley").exists()

    @pytest.mark.timeout(120)
    def test_check_only_exits_pending_when_managed_tag_is_missing(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        adoption = "proj-booley-sandbox: would adopt the compatible image booley-sandbox"
        stale = LifecycleResult(
            "proj-booley-sandbox",
            "sha256:test-image",
            ImageLifecycleStatus.STALE,
            diagnostics=(Diagnostic("image.missing", adoption),),
        )
        current = LifecycleResult(
            "proj-booley-sandbox", "sha256:test-image", ImageLifecycleStatus.CURRENT
        )
        tag_present = False
        monkeypatch.setattr(  # boundary: Docker image inspection
            "booley.runtime.host_docker.image_id",
            lambda _image: "sha256:test-image" if tag_present else None,
        )
        check_args = argparse.Namespace(
            seed=False, check_only=True, force=False, verbose=False, auth=None
        )
        stub_host_images(monkeypatch, stale)
        assert init_cmd.run_init(check_args, repo) == 1
        assert adoption in capsys.readouterr().out and not (repo / ".booley").exists()

        tag_present = True
        stub_host_images(monkeypatch, current)
        assert _run_full_init(repo) == 0
        capsys.readouterr()

        tag_present = False
        before = _filesystem_snapshot(repo)
        stub_host_images(monkeypatch, stale)
        assert init_cmd.run_init(check_args, repo) == 1
        output = capsys.readouterr().out
        assert adoption in output and "Sandbox Image would be reconciled first" in output
        assert _filesystem_snapshot(repo) == before

        tag_present = True
        stub_host_images(monkeypatch, current)
        assert init_cmd.run_init(check_args, repo) == 0

    @pytest.mark.parametrize(
        ("row", "code", "message"),
        [
            ("reconciled", 0, "reconciled stopped Sandbox resources from their prior issuance"),
            ("apply-fails", 2, "could not reconcile the Sandbox: container became active"),
            (
                "inspect-fails",
                2,
                "could not reconcile the Sandbox: run `booley session refresh` on the host",
            ),
        ],
    )
    def test_sandbox_runtime_reconciliation(
        self,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        row: str,
        code: int,
        message: str,
    ) -> None:
        def inspect(*_args: object) -> SimpleNamespace:
            if row == "inspect-fails":
                raise sr.SessionError("run `booley session refresh` on the host")
            return SimpleNamespace(pending=True)

        def reconcile(*_args: object) -> bool:
            if row == "apply-fails":
                raise sr.SessionError("container became active")
            return True

        monkeypatch.setattr(sr, "plan_stopped_headless_runtime_reconciliation", inspect)
        monkeypatch.setattr(sr, "reconcile_stopped_headless_runtime", reconcile)

        assert _run_full_init(repo) == code

        output = capsys.readouterr().out
        assert message in output
        if row != "reconciled":
            assert "this project is ready" not in output

    def test_foreign_root_guidance_blocks_before_any_filesystem_mutation(self, repo: Path):
        booley_dir = repo / ".booley"
        (booley_dir / "config").mkdir(parents=True)
        canon = booley_dir / "config" / "AGENTS.md"
        canon.write_text("# canonical\n", encoding="utf-8")
        foreign = repo / "AGENTS.md"
        foreign.write_text("# user-owned\n", encoding="utf-8")
        before = _complete_snapshot(repo, skip_git=True)

        assert _run_full_init(repo) == 2

        assert _complete_snapshot(repo, skip_git=True) == before
        assert not (repo / "CLAUDE.md").exists()


@pytest.mark.parametrize(
    "base_packages", [{"cocotb": "2.1.0"}, {}], ids=["base-image", "no-base-image"]
)
def test_curated_override_advisory(repo, monkeypatch, capsys, base_packages):
    """F-13: a pin that re-versions a package the base image curated is named; no base, no noise."""
    (repo / ".booley" / "config").mkdir(parents=True)
    (repo / ".booley/config/booley.toml").write_text(
        '[sandbox]\npip_requirements = ["requirements.txt"]\n'
    )
    (repo / "requirements.txt").write_text("cocotb==1.5.1\nnumpy==2.0\n")
    monkeypatch.setattr(init_cmd, "base_image_packages", lambda *_a, **_k: base_packages)

    assert _run_full_init(repo) == 0

    out = capsys.readouterr().out
    if base_packages:
        assert "cocotb==1.5.1" in out and "cocotb==2.1.0" in out
        assert "numpy" not in out
    else:
        assert "overrides the base image" not in out


def test_init_writes_no_project_gitignore_and_pattern_list_is_retired(repo: Path) -> None:
    """`project_gitignore` and its backfill are gone; `init` never creates or edits `.gitignore`."""
    assert importlib.util.find_spec("booley.runtime.project_gitignore") is None
    assert not hasattr(init_cmd, "_backfill_project_gitignore")

    _initialize(repo)
    ignore = repo / ".booley" / ".gitignore"
    assert not ignore.exists()

    custom = b"# user-owned\nmy_scratch/\n"
    ignore.write_bytes(custom)
    _initialize(repo, check_only=True)
    assert ignore.read_bytes() == custom
    _initialize(repo)
    assert ignore.read_bytes() == custom


# ---------------------------------------------------------------------------
# Windows filesystem evidence for #609 (runs in the Windows CI shards)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stale", ["none", "headless"])
def test_image_convergence_reports_live_sandbox_drift(repo, monkeypatch, capsys, stale):
    image = pi.project_image_name(repo)
    changed = LifecycleResult(
        selected_reference=image,
        selected_id="sha256:new-image",
        status=ImageLifecycleStatus.CHANGED,
        changed_images=(image,),
    )
    name = sr.session_container_name(repo) if stale == "headless" else None
    stale_sessions = [name] if name else []
    monkeypatch.setattr(init_cmd.image_lifecycle, "reconcile_planned", lambda *a, **k: changed)
    monkeypatch.setattr(sr, "sessions_on_stale_image", lambda root, selected: stale_sessions)

    # private: a full init with a CHANGED image also retires superseded images, which needs Docker.
    assert init_cmd._step_image_lifecycle(InitContext(project_root=repo)) is changed

    output = " ".join(capsys.readouterr().out.split())
    assert "session down" not in output
    if stale == "headless":
        assert f"'{name}'" in output
        assert "To restart it on the image just built, run `booley session refresh`" in output
    else:
        assert "keeps serving it" not in output


def _complete_snapshot(
    root: Path, *, skip_git: bool = False
) -> dict[Path, tuple[bytes | None, int]]:
    return {
        path.relative_to(root): (
            path.read_bytes() if path.is_file() else None,
            stat.S_IMODE(path.stat().st_mode),
        )
        for path in [root, *root.rglob("*")]
        if not (skip_git and ".git" in path.relative_to(root).parts)
    }


def _managed_git(root: Path, *args: str) -> str:
    return run_bounded_child(["git", "-C", str(root), *args], check=True).stdout


def test_initial_authored_scaffolding_remains_uncommitted(repo):
    before = _managed_git(repo, "ls-files", "--stage", "-z")
    assert _run_full_init(repo) == 0
    data = repo / ".booley"
    assert (data / "config" / "booley.toml").is_file()
    assert _managed_git(repo, "ls-files", "--stage", "-z") == before
    assert not _managed_git(data, "ls-files", "--stage", "-z")
    assert "booley.toml" in _managed_git(data, "status", "--porcelain", "--untracked-files=all")


@pytest.mark.parametrize("spelling", ["relative", "absolute"])
def test_init_refuses_project_dir_key(repo, tmp_path, capsys, spelling: str) -> None:
    value = "state" if spelling == "relative" else (tmp_path / "ext").as_posix()
    toml_path = repo / "booley.toml"
    toml_path.write_bytes(f'[project]\ndir = "{value}"\n'.encode())

    rc = init_cmd.run_init(_init_args(), repo)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert rc == 2
    assert "[project].dir" in output
    assert str(toml_path) in output
    assert ".booley" in output
    assert "delete the key" in output


def _scaffold_args():
    args = _init_args()
    args.scaffold = "starter"
    args.sim_eda_tool = "verilator"
    args.lint_eda_tool = "verilator"
    args.tb_style = "sv"
    args.asic = False
    args.fpga_part = None
    return args


def test_scaffold_origin_survives_plain_rerun(repo, monkeypatch, capsys):
    assert init_cmd.run_init(_scaffold_args(), repo) == 0
    config = repo / ".booley/config/booley.toml"
    assert "# booley-init-origin: scaffold" in config.read_text(), (
        "scaffold rerun must use greenfield guidance"
    )
    assert "/booley-setup new" in capsys.readouterr().out
    for check in (False, True):
        args = _init_args()
        args.check_only = check
        assert init_cmd.run_init(args, repo) == 0
        output = capsys.readouterr().out
        assert "plan phase" not in output
        assert "Step 2 (fpga)" not in output
        assert "doctor" in output
        assert "AGENTS.md is" not in output
        assert "# booley-init-origin: scaffold" in config.read_text()


def test_check_only_scaffold_reports_prospective_greenfield_route(repo, monkeypatch, capsys):
    args = _scaffold_args()
    args.check_only = True
    before = _filesystem_snapshot(repo)

    assert init_cmd.run_init(args, repo) == 1

    output = capsys.readouterr().out
    assert "After applying the scaffold" in output, "planned scaffold needs prospective advice"
    assert "/booley-setup new` in your agent chat here on the host" in output
    advice = output[output.index("After applying the scaffold") :]
    assert advice.index("/booley-setup new") < advice.index("booley session up")
    assert "Reopen in Container" not in output
    assert "Scaffolded starter project" not in output
    assert "plan phase, here on the host" not in output
    assert "Checked initialization: pending or unresolved" in output.splitlines()[-1]
    assert _filesystem_snapshot(repo) == before
    assert not (repo / ".booley/config/booley.toml").exists()


def test_check_only_early_failures_end_with_matching_verdict(repo, monkeypatch, capsys):
    args = _init_args()
    args.check_only = True

    def fail(*_args):
        raise OSError("unique-inspection-failure")

    # private: an OSError from layout inspection has no public trigger.
    monkeypatch.setattr(init_cmd, "_check_init_layout", fail)
    assert init_cmd.run_init(args, repo) == 2
    output = capsys.readouterr().out
    assert "Checked initialization: failed" in output.splitlines()[-1], (
        "early check error must end with checked verdict"
    )
    assert "unique-inspection-failure" in output.splitlines()[-1]


def test_comment_only_port_skeleton_then_scaffold_updates_creation_origin(repo, monkeypatch):
    config = repo / ".booley/config/booley.toml"
    config.parent.mkdir(parents=True, mode=0o700)
    config.write_text(
        "# booley-init-origin: port\n" + init_cmd.BOOLEY_TOML_SKELETON, encoding="utf-8"
    )
    assert init_cmd.run_init(_scaffold_args(), repo) == 0
    assert "# booley-init-origin: scaffold" in config.read_text(encoding="utf-8")
    assert "# booley-init-origin: port" not in config.read_text(encoding="utf-8")


def test_existing_directory_config_backfill_never_invents_port_origin(repo, monkeypatch):
    (repo / ".booley" / "config").mkdir(parents=True, mode=0o700, exist_ok=True)
    assert _run_full_init(repo) == 0
    assert "booley-init-origin:" not in (repo / ".booley/config/booley.toml").read_text()


def test_legacy_init_modes_never_backfill_origin(repo, monkeypatch, capsys):
    monkeypatch.setattr(init_cmd.nangate_pdk, "is_ready", lambda: True)
    assert _run_full_init(repo) == 0
    config = repo / ".booley/config/booley.toml"
    original = config.read_text(encoding="utf-8").replace("# booley-init-origin: port\n", "")
    original = (
        "# booley.toml — generated by `booley init --scaffold` for the 'starter' starter IP.\n"
        + original
    )
    config.write_text(original, encoding="utf-8")
    for mode in ("plain", "force", "check_only", "seed"):
        args = _init_args()
        if mode != "plain":
            setattr(args, mode, True)
        assert init_cmd.run_init(args, repo) == 0
        assert config.read_text(encoding="utf-8") == original
        # A legacy header without the origin marker never gets the scaffold send-off.
        output = capsys.readouterr().out
        assert "Scaffolded starter project" not in output
        assert "if it ran this scaffold" not in output


def _git(root: Path, *args: str) -> str:
    """Run one Git command with a fixed identity and no detached auto-maintenance.

    ``git commit`` may spawn ``maintenance run --auto`` in the background; it
    creates and removes ``.git/objects/maintenance.lock`` at an arbitrary time,
    which flakes any test that snapshots the tree around a later call.
    """
    result = run_bounded_child(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            *args,
        ],
        cwd=root,
        check=True,
    )
    return result.stdout


def _plain_init_with_legacy_hidden_layout(repo: Path) -> None:
    """A completed init carrying an older Booley's hidden layout.

    Init does not hide `.booley/`, but a Project initialized by an older version can
    still have an empty inner repository and the `/.booley` exclusion.
    """
    assert _run_full_init(repo) == 0
    assert not (repo / ".booley/.git").exists(), "plain init must not create an inner repo"
    _git(repo / ".booley", "init", "-q")
    add_git_excludes(repo, [".booley"])
    assert "/.booley" in _exclude_lines(repo)


def _exclude_lines(repo: Path) -> list[str]:
    return (repo / ".git/info/exclude").read_text(encoding="utf-8").splitlines()


def _after_init_scaffold_args(**overrides):
    """Scaffold args as `/booley-setup new` passes them: no auth."""
    args = _scaffold_args()
    args.auth = None
    for name, value in overrides.items():
        setattr(args, name, value)
    return args


def _never_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the run interactive and fail the test on any prompt."""

    def no_prompt(*_args, **_kwargs):
        raise AssertionError("scaffold after plain init prompted the user")

    use_terminal_stdin(monkeypatch)
    monkeypatch.setattr("builtins.input", no_prompt)


def test_default_scaffold_omits_stealth_and_second_init_is_clean(repo, capsys):
    assert init_cmd.run_init(_scaffold_args(), repo) == 0
    config = repo / ".booley/config/booley.toml"
    initial_bytes = config.read_bytes()
    text = initial_bytes.decode("utf-8")
    assert "[stealth]" not in text
    assert "stealth" not in tomllib.loads(text)

    before = _filesystem_snapshot(repo)
    capsys.readouterr()
    check_args = _init_args()
    check_args.check_only = True
    assert init_cmd.run_init(check_args, repo) == 0
    check_captured = capsys.readouterr()
    assert check_captured.err == ""
    assert "  !  " not in check_captured.out
    assert "Checked initialization: nothing pending" in check_captured.out
    assert _filesystem_snapshot(repo) == before

    assert _run_full_init(repo) == 0
    rerun_captured = capsys.readouterr()
    assert rerun_captured.err == ""
    assert "  !  " not in rerun_captured.out
    assert config.read_bytes() == initial_bytes
    assert _filesystem_snapshot(repo) == before


def test_scaffold_after_plain_init_opens_hidden_layout(repo, monkeypatch, capsys):
    from booley.harness import doctor, doctor_shared

    assert _run_full_init(repo) == 0
    add_git_excludes(repo, [".booley"])
    assert "/.booley" in _exclude_lines(repo)
    config = repo / ".booley/config/booley.toml"
    assert "agent" not in tomllib.loads(config.read_text(encoding="utf-8"))
    _never_prompt(monkeypatch)
    capsys.readouterr()

    # A check-only pass reports the exclusion removal and changes nothing.
    before = _filesystem_snapshot(repo)
    check = _after_init_scaffold_args(check_only=True)
    assert init_cmd.run_init(check, repo) == 1
    output = capsys.readouterr().out
    assert "would remove empty inner git repository" not in output
    assert "would remove /.booley from git info/exclude" in output
    assert _filesystem_snapshot(repo) == before

    assert init_cmd.run_init(_after_init_scaffold_args(), repo) == 0

    text = config.read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert "agent" not in parsed
    assert "stealth" not in parsed
    assert "[stealth]" not in text
    assert "# booley-init-origin: scaffold" in text
    assert not (repo / ".booley/.git").exists(), "no inner repository for an open scaffold"
    assert "/.booley" not in _exclude_lines(repo)
    assert "?? .booley/" in _git(repo, "status", "--porcelain"), "`.booley/` must be trackable"
    assert (repo / "rtl/starter.sv").is_file()
    assert _run_full_init(repo) == 0

    # The result passes the same Doctor core audit as a fresh scaffold.
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "scaffold")
    project = doctor.ProjectAudit(repo, repo / ".booley", parsed, "sim")
    reporter = doctor_shared.Reporter.create()
    # private: the reporter is the audit's collector, and the public `doctor.run_doctor_result`
    # also runs host and Docker probes.
    doctor._run_core_audit(
        project,
        reporter.pass_,
        reporter.warn_,
        reporter.skip_,
        reporter.fail_,
        _diagnostics=reporter.diagnostics,
    )
    assert not [
        (f.check_id, f.subject, f.message)
        for f in reporter.result(0).findings
        if f.severity in {"warn", "fail"}
    ]


@pytest.mark.parametrize("mode", ["empty", "empty-check-only", "with-commits", "symlink"])
def test_scaffold_refuses_inner_git_repository(repo, capsys, tmp_path, mode):
    """No scaffold path deletes `.booley/.git`; every inner git repo produces a refusal."""
    _plain_init_with_legacy_hidden_layout(repo)
    inner_git = repo / ".booley" / ".git"
    if mode == "with-commits":
        inner = repo / ".booley"
        _git(inner, "add", "config/booley.toml")
        _git(inner, "commit", "-qm", "history")
    elif mode == "symlink":
        real_git = tmp_path / "elsewhere.git"
        inner_git.rename(real_git)
        symlink_or_skip(inner_git, real_git)
    capsys.readouterr()
    before = _filesystem_snapshot(repo)
    check_only = mode == "empty-check-only"

    assert init_cmd.run_init(_after_init_scaffold_args(check_only=check_only), repo) == 2

    output = capsys.readouterr().out
    assert str(inner_git) in output
    assert "never deletes" in output
    assert "manually and rerun" in output, "the refusal says how to resolve it"
    assert "with history" not in output
    assert _filesystem_snapshot(repo) == before, "a refused scaffold changes nothing"
    assert inner_git.exists() or inner_git.is_symlink()
    assert "/.booley" in _exclude_lines(repo)


def test_scaffold_ownership_conflict_keeps_hidden_layout(repo, capsys):
    """Refusals precede the destructive step: a blocked write leaves the exclusion."""
    assert _run_full_init(repo) == 0
    add_git_excludes(repo, [".booley"])
    assert "/.booley" in _exclude_lines(repo)
    constraints = repo / "constraints"
    constraints.mkdir()
    sdc = constraints / "starter.sdc"
    sdc.write_text("# user-owned\n", encoding="utf-8")
    _git(repo, "add", "constraints/starter.sdc")
    capsys.readouterr()

    args = _after_init_scaffold_args(asic=True)
    assert init_cmd.run_init(args, repo) == 2

    assert "user-owned path" in capsys.readouterr().out
    assert "/.booley" in _exclude_lines(repo)
    assert sdc.read_text(encoding="utf-8") == "# user-owned\n"


def test_scaffold_after_init_refuses_rtl_and_other_config(repo, monkeypatch):
    assert _run_full_init(repo) == 0
    config = repo / ".booley/config/booley.toml"

    # The generated config holds non-ASCII comments: write it back as UTF-8
    # (Windows defaults to cp1252) and keep "\n" line endings.
    config.write_text(
        config.read_text(encoding="utf-8") + '\n[project]\nname = "x"\n',
        encoding="utf-8",
        newline="\n",
    )
    authored = config.read_bytes()
    assert init_cmd.run_init(_after_init_scaffold_args(), repo) == 2
    assert config.read_bytes() == authored

    config.write_bytes(authored.split(b"\n[project]")[0])
    (repo / "top.sv").write_text("module top; endmodule\n", encoding="utf-8")
    assert init_cmd.run_init(_after_init_scaffold_args(), repo) == 2
    assert not (repo / "tb").exists()


def test_init_origin_ignores_external_booley_dir(repo, monkeypatch):
    external = repo.parent / "external"
    (external / "config").mkdir(parents=True)
    config = external / "config" / "booley.toml"
    config.write_text("# external\n")
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    assert _run_full_init(repo) == 0
    assert "# booley-init-origin: port" in (repo / ".booley/config/booley.toml").read_text()
    assert config.read_text() == "# external\n"
    assert os.environ["BOOLEY_DIR"] == str(external)


@pytest.mark.parametrize(
    "mode",
    [
        "scaffold",
        "plain",
        "force",
        "check",
        "seed",
        "seed+force",
        "seed+check",
        "seed+force+check",
        "bare-seed",
    ],
)
def test_init_mode_headings_are_sequential(repo, monkeypatch, capsys, mode):
    """F-2: step labels are 1..n with no gaps and no `9b`-style suffixes, in every mode."""
    flags = set(mode.split("+"))
    if "seed" in flags or mode in {"force", "check"}:
        assert _run_full_init(repo) == 0  # these modes act on an initialized Project
    monkeypatch.setattr(init_cmd.nangate_pdk, "is_ready", lambda: True)
    intents = []
    real = init_cmd.image_lifecycle.reconcile_planned
    monkeypatch.setattr(
        init_cmd.image_lifecycle,
        "reconcile_planned",
        lambda scope, intent, **kwargs: intents.append(intent) or real(scope, intent, **kwargs),
    )
    args = _scaffold_args() if mode == "scaffold" else _init_args()
    args.seed = bool(flags & {"seed", "bare-seed"})  # bare-seed: no Booley Directory yet
    args.force = "force" in flags
    args.check_only = "check" in flags
    capsys.readouterr()

    assert init_cmd.run_init(args, repo) == (2 if mode == "bare-seed" else 0)

    labels = re.findall(r"^Step (\S+) —", capsys.readouterr().out, re.MULTILINE)
    assert labels == [str(n) for n in range(1, len(labels) + 1)] and labels
    assert set(intents) <= {init_cmd.ImageLifecycleIntent.CHECK} or not args.seed  # #1564
    assert intents or "seed" not in flags


def test_excludes_step_hides_projected_cores_and_sweeps_leftovers(tmp_path, monkeypatch):
    """The step hides projected cores, never `.booley`, and sweeps leftovers."""
    root = tmp_path / "proj"
    root.mkdir()
    run_bounded_child(["git", "init", "-q", str(root)], check=True)
    project = root / ".booley"
    project.mkdir(parents=True)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)

    # private: `initialize_project` also adds these exclusions from later steps, which would
    # mask this step dropping them.
    owned = root / ".booley-projected-old.core"
    owned.write_bytes(
        b"CAPI=2:\n# Booley stealth core projection: .booley/config/cores/old.core\n"
    )
    registry = project / "tmp" / "fusesoc-isolated-cores"
    registry.mkdir(parents=True)
    init_cmd._step_stealth_excludes(InitContext(project_root=root, check_only=True))
    assert owned.exists()
    assert registry.exists()
    init_cmd._step_stealth_excludes(InitContext(project_root=root))

    exclude = (root / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
    assert "/.booley" not in exclude
    assert "/.booley-projected-*.core" in exclude
    assert not owned.exists()
    assert not registry.exists()


@pytest.mark.parametrize("check_only", [True, False])
def test_stealth_step_reports_a_leftover_sweep_that_fails(tmp_path, monkeypatch, check_only):
    def refuse(_root):
        raise PermissionError("sharing violation")

    monkeypatch.setattr(init_cmd, "leftover_paths", refuse)  # boundary: file lock
    monkeypatch.setattr(init_cmd, "sweep_leftovers", refuse)  # boundary: file lock
    (tmp_path / ".git").mkdir()
    ctx = InitContext(project_root=tmp_path, check_only=check_only)

    init_cmd._step_stealth_excludes(ctx)

    assert [r.status for r in ctx.results] == ["err"]


EXPECTED_FRESH_INIT = (
    [
        "Host Bootstrap",
        "Booley Directory",
        "agent authentication policy",
        "Booley Git excludes",
        "Sandbox Image lifecycle",
        "Project Git-hook retirement",
        "worktree prune guard",
        "worktree link policy",
        "line endings",
        "guidance links",
        "Sandbox",
        "Project Inventory",
        "Project trackability",
        "post-setup advisories",
    ],
    [
        ("booley_dir", "current"),
        ("agent_config", "skip"),
        ("stealth_excludes", "ok"),
        ("auth", "skip"),
        ("docker_image", "current"),
        ("project_git_hooks", "current"),
        ("worktree_prune_guard", "ok"),
        ("worktree_link_policy", "warn"),
        ("line_endings", "ok"),
        ("guidance_links", "ok"),
        ("interactive", "ok"),
        ("project_inventory", "ok"),
        ("project_trackability", "ok"),
        ("advisories", "ok"),
    ],
)

EXPECTED_RERUN_INIT = (
    [
        "Host Bootstrap",
        "Booley Directory",
        "agent authentication policy",
        "Booley Git excludes",
        "Sandbox Image lifecycle",
        "Project Git-hook retirement",
        "worktree prune guard",
        "worktree link policy",
        "line endings",
        "guidance links",
        "Sandbox",
        "Project Inventory",
        "Project trackability",
        "post-setup advisories",
    ],
    [
        ("booley_dir", "current"),
        ("agent_config", "skip"),
        ("stealth_excludes", "ok"),
        ("auth", "skip"),
        ("docker_image", "current"),
        ("project_git_hooks", "current"),
        ("worktree_prune_guard", "current"),
        ("worktree_link_policy", "current"),
        ("line_endings", "ok"),
        ("guidance_links", "ok"),
        ("interactive", "current"),
        ("project_inventory", "ok"),
        ("project_trackability", "ok"),
        ("advisories", "ok"),
    ],
)


def _init_banners_and_results(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[list[str], list[tuple[str, str]]]:
    """Run full init once; return its step banner titles and ``(record, status)`` pairs."""
    summaries: list[InitContext] = []
    # private: the summary prints status as a glyph, so record statuses come from its context.
    real_summary = init_cmd._print_summary

    def capture_summary(ctx: InitContext) -> int:
        summaries.append(ctx)
        return real_summary(ctx)

    monkeypatch.setattr(init_cmd, "_print_summary", capture_summary)
    assert _run_full_init(repo) == 0
    banners = re.findall(r"^Step \d+ — (.*)$", capsys.readouterr().out, re.MULTILINE)
    (ctx,) = summaries
    return banners, [(result.name, result.status) for result in ctx.results]


def test_full_init_output_order_is_unchanged(repo, monkeypatch, capsys):
    """Host init keeps its public step order and summary records (ADR 0085 refactor guard).

    The literal sequences were captured from ``main`` before Project Initialization was
    extracted; a step that is dropped, duplicated or reordered changes them.
    """
    (repo / ".booley" / "config").mkdir(parents=True)
    (repo / ".booley" / "config" / "AGENTS.md").write_text("# Project guide\n", encoding="utf-8")
    (repo / ".booley" / "config" / "booley.toml").write_text("[project]\nname = 'test'\n")

    fresh = _init_banners_and_results(repo, monkeypatch, capsys)
    rerun = _init_banners_and_results(repo, monkeypatch, capsys)

    assert fresh == EXPECTED_FRESH_INIT
    assert rerun == EXPECTED_RERUN_INIT


def test_seed_refuses_external_booley_dir_before_image_work(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    external = repo.parent / "external-booley"
    external.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    args = _init_args()
    args.seed = True

    rc = init_cmd.run_init(args, repo)

    output = capsys.readouterr().out
    assert rc == 2
    assert "BOOLEY_DIR" in output
    assert str(external) in output
    assert "unset" in output and ".booley" in output
    assert "Sandbox Image lifecycle" not in output
    assert "docker_image" not in output


def _set_project_mode(target: Path, mode: int) -> None:
    target.chmod(mode)
    if stat.S_IMODE(target.stat().st_mode) != mode:
        pytest.skip("filesystem cannot represent POSIX directory permissions")


def _stale_project(root: Path) -> Path:
    target = root / ".booley"
    target.mkdir()
    (target / ".gitignore").write_bytes(b"# custom ignore\ntmp/\n")
    return target


def test_booley_dir_check_inaccessible_reports_incomplete(repo, capsys):
    target = _stale_project(repo)
    for name in ("booley.toml", "tests.toml", "FUSESOC_IGNORE"):
        (target / name).write_bytes(b"# custom\n")
    before = _complete_snapshot(repo)
    _set_project_mode(target, 0o600)
    try:
        if os.access(target, os.R_OK | os.X_OK):
            pytest.skip("privileges bypass directory search permissions")
        # private: the full run's core-projection step stats `.booley/cores` and raises
        # PermissionError on Python 3.11 when the directory is unsearchable; only this step
        # reports the incomplete backfill.
        ctx = InitContext(project_root=repo, check_only=True)
        init_cmd._step_booley_dir(ctx)
        output = capsys.readouterr().out
        assert "would secure Booley Directory permissions" in output
        assert "backfill report is incomplete" in output
        assert "cannot inspect" in output
        assert "would add" not in output
        assert len(ctx.results) == 1 and ctx.results[0].status == "warn"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    finally:
        target.chmod(0o700)
    before[Path(".booley")] = (None, 0o700)
    assert _complete_snapshot(repo) == before


@pytest.mark.parametrize(
    "mask_paths",
    [
        pytest.param('["/etc"]', id="absolute"),
        pytest.param('["ok/path", "../escape"]', id="parent"),
        pytest.param('[".booley", "qa-masked"]', id="booley-dir"),
    ],
)
def test_init_fails_on_invalid_mask_paths(
    repo: Path, capsys: pytest.CaptureFixture[str], mask_paths: str
) -> None:
    cfg = repo / ".booley" / "config"
    cfg.mkdir(parents=True)
    (cfg / "AGENTS.md").write_bytes(b"# Project guidance\n")
    (cfg / "booley.toml").write_bytes(
        (
            '[project]\nname = "demo"\n'
            "[flows.sim]\nenabled = false\n[flows.lint]\nenabled = false\n"
            "[flows.synth]\nenabled = false\n[flows.fpga]\nenabled = false\n"
            f"[sandbox]\nmask_paths = {mask_paths}\n"
        ).encode()
    )
    secret = repo / "qa-masked" / "secret.txt"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(b"host-secret\n")

    for _ in range(2):
        rc = _run_full_init(repo)
        out = capsys.readouterr().out
        summary = out.split("Summary")[-1]
        assert rc == 2, out
        assert "mask_paths" in summary and "no paths will be masked" in summary
        assert "this project is ready" not in out
        spec = runtime_spec.load_issued_record(repo).spec
        assert not any("empty-mask" in str(m.source) for m in spec.bind_mounts)
        assert secret.read_bytes() == b"host-secret\n"


def test_current_interactive_spec_stays_silent_on_invalid_mask_paths(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rebuilding the expected spec for Doctor must not print a raw mask warning."""
    cfg = repo / ".booley" / "config"
    cfg.mkdir(parents=True)
    (cfg / "booley.toml").write_bytes(
        b'[project]\nname = "demo"\n[sandbox]\nmask_paths = ["/etc"]\n'
    )

    spec = init_cmd.current_interactive_spec(repo, None)
    captured = capsys.readouterr()

    assert captured.out == ""
    assert captured.err == ""
    assert not any("empty-mask" in str(m.source) for m in spec.bind_mounts)
