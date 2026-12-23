"""Composition keeps report policy and effect ordering at Doctor's public entry."""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.audit import host_environment
from booley.audit.diagnostic_results import DiagnosticFinding, Severity
from booley.config.host_config import SandboxHostPolicy
from booley.core.host_shell import quote_arg
from booley.harness import auto_doctor, doctor, egress_probes, host_diagnostics, web_isolation
from booley.presentation import colors
from booley.runtime import handles, platform_paths
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import StaleTargetCatalogError
from tests.booley_checkouts_support import commit_all, init_repo
from tests.conftest import symlink_or_skip
from tests.diagnostic_helpers import _Rec
from tests.docker_cli_guard import (
    route_bounded_captures_through_subprocess_run,
    route_docker_helper_through_subprocess_run,
)
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_host_support import answer_doctor_commands, serve_healthy_doctor_host
from tests.harness.doctor_run_support import (
    patch_host_doctor_environment,
    run_doctor,
    run_host_doctor,
    runtime_setup,
    write_project,
)
from tests.harness.git_support import git_stdout
from tests.harness.network_fake import NetworkFake
from tests.sandbox_venue_fake import mount_booley_dir
from tests.subprocess_budget import run_bounded_child


@pytest.fixture(autouse=True)
def _docker_helper_uses_subprocess_run(monkeypatch):
    """This module fakes the Docker CLI through ``subprocess.run``."""
    route_docker_helper_through_subprocess_run(monkeypatch)


# The exact host-wide Sandbox inventory listing owned by session_admission.
_INVENTORY_ARGV = [
    "docker",
    "ps",
    "--filter",
    "label=booley.role=interactive",
    "--format",
    '{{.ID}}\t{{.Names}}\t{{.Label "devcontainer.local_folder"}}',
]


def _canonical_host_installation():
    return SimpleNamespace(
        version="0.2.15",
        revision="",
        payload_fingerprint="b" * 64,
        executable="/usr/local/bin/booley",
        interpreter="/usr/local/bin/python3",
        distribution_root="/opt/booley",
    )


def _use_real_host_checks(monkeypatch, root, booley_dir, bootstrap_result):
    """Run Doctor with the real host checks over a stubbed Bootstrap result."""
    # init_cmd binds reconcile_bootstrap at import; a first import under the patch below would
    # keep the stub for every later test in the process.
    importlib.import_module("booley.harness.init_cmd")
    inspect_host = host_diagnostics.inspect_host
    calls = patch_host_doctor_environment(monkeypatch, root, booley_dir)
    monkeypatch.setattr(host_diagnostics, "inspect_host", inspect_host)
    monkeypatch.setattr(host_diagnostics, "load_host_installation", _canonical_host_installation)
    monkeypatch.setattr(
        host_diagnostics,
        "current_host_installation",
        lambda _source: _canonical_host_installation(),
    )
    monkeypatch.setattr(
        host_diagnostics.bootstrap, "reconcile_bootstrap", lambda _intent: bootstrap_result
    )
    monkeypatch.setattr(
        host_environment, "probe_host_clock", lambda: DiagnosticFinding(Severity.SKIP, "offline")
    )
    return calls


def _sandbox_document(name: str, project_root: Path, *, egress: str | None) -> dict:
    """A running Booley Sandbox as `docker container inspect` reports it."""
    labels = {"booley.role": "interactive", "booley.project-id": f"id-{name}"}
    env = ["PATH=/usr/bin", "BOOLEY_CONTAINER=1"]
    if egress is not None:
        env.append(f"BOOLEY_EGRESS={egress}")
    return {
        "Id": f"id-{name}",
        "Name": f"/{name}",
        "Created": "2026-10-01T10:00:00Z",
        "State": {"Running": True, "StartedAt": "2026-10-01T10:00:01Z"},
        "Config": {"Labels": labels, "Env": env},
        "Mounts": [{"Type": "bind", "Source": str(project_root), "Destination": "/work"}],
    }


def _run_host_doctor(
    monkeypatch,
    root,
    *,
    egress: str,
    sandboxes: dict[str, dict],
    listing_fails: bool = False,
    devcontainers: dict[str, str] | None = None,
    setup_project: bool = True,
):
    """Run `booley host doctor` with the real host checks over a fixture Sandbox inventory."""
    booley_dir = write_project(root) if setup_project else root / ".booley"
    bootstrap = host_diagnostics.bootstrap
    result = bootstrap.BootstrapResult(
        host_diagnostics.Intent.CHECK,
        (bootstrap.BootstrapFinding("docker", bootstrap.BootstrapState.CURRENT, "ok"),),
        policy=SandboxHostPolicy(egress=egress),
    )
    _use_real_host_checks(monkeypatch, root, booley_dir, result)
    fixture_run = subprocess.run
    inventory_calls = []
    devc_argv = [
        "docker",
        "ps",
        "-a",
        "--filter",
        "label=booley.role=interactive",
        "--filter",
        "label=devcontainer.local_folder",
        "--format",
        '{{.Names}}\t{{.Label "devcontainer.local_folder"}}',
    ]

    def run(cmd, **kwargs):
        argv = [str(part) for part in cmd]
        if argv == devc_argv:
            if listing_fails:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="daemon unavailable")
            rows = "".join(f"{name}\t{folder}\n" for name, folder in (devcontainers or {}).items())
            return subprocess.CompletedProcess(cmd, 0, stdout=rows, stderr="")
        if argv[:4] == ["docker", "ps", "--filter", "label=booley.role=interactive"] and argv[
            4:5
        ] == ["--format"]:
            inventory_calls.append(argv)
            if listing_fails:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="daemon unavailable")
            with_folder = "devcontainer.local_folder" in argv[5]
            listing = "".join(
                f"id-{name}\t{name}\t\n" if with_folder else f"id-{name}\t{name}\n"
                for name in sandboxes
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=listing, stderr="")
        if argv[:3] == ["docker", "container", "inspect"] and argv[3].startswith("id-"):
            document = sandboxes[argv[3].removeprefix("id-")]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(document), stderr="")
        return fixture_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    route_bounded_captures_through_subprocess_run(monkeypatch)
    return run_host_doctor(monkeypatch, root), inventory_calls


@pytest.mark.parametrize("case", ["this-folder", "other-folder", "linked-worktree"])
def test_host_doctor_fails_once_for_a_devcontainers_container(tmp_path, monkeypatch, case):
    from tests.git_support import git, repository

    if case == "linked-worktree":
        main = repository(tmp_path / "main")
        write_project(main)
        git(main, "add", "-A")
        git(main, "commit", "-q", "-m", "init")
        target = tmp_path / "wt"
        git(main, "worktree", "add", "-q", str(target), "-b", "wt-branch")
        if not (target / ".booley").exists():
            shutil.copytree(main / ".booley", target / ".booley")
        devcontainers, setup_project = {"editor": str(main)}, False
    else:
        target = tmp_path / "project"
        target.mkdir()
        folder = target if case == "this-folder" else tmp_path / "other"
        folder.mkdir(exist_ok=True)
        devcontainers, setup_project = {"editor": str(folder)}, True

    result, _ = _run_host_doctor(
        monkeypatch,
        target,
        egress="proxy",
        sandboxes={},
        devcontainers=devcontainers,
        setup_project=setup_project,
    )
    stop_cmd = "docker stop editor"
    rm_cmd = "docker rm editor"
    expected_fix = f"on the host run `{stop_cmd}` and `{rm_cmd}`, then run `booley session up`"
    if case == "other-folder":
        assert not [f for f in result.findings if "editor" in f.message]
        passed = [f.message for f in result.findings if f.severity == Severity.PASS]
        assert "no container that Dev Containers created for this Project" in passed
    else:
        failures = [f for f in result.findings if f.severity == Severity.FAIL]
        editor_fails = [f for f in failures if "editor" in f.message]
        assert len(editor_fails) == 1, result.findings
        assert editor_fails[0].fix == expected_fix
        assert len(failures) == 1, failures


@pytest.mark.parametrize("egress", ["proxy", "unproxied"])
def test_host_doctor_reports_host_egress_mode(egress, tmp_path, monkeypatch):
    result, inventory_calls = _run_host_doctor(monkeypatch, tmp_path, egress=egress, sandboxes={})
    passed = [f.message for f in result.findings if f.severity == "pass"]
    assert f"host Sandbox egress mode: {egress}" in passed
    assert not [f for f in result.findings if f.check_id == "host.sandbox-egress-mismatch"]
    assert f"0 running Booley Sandbox(es) match host egress mode {egress}" in passed
    assert inventory_calls == [_INVENTORY_ARGV]


_MISMATCH_CASES = [
    # (host egress, stale Sandbox egress, recreate commands)
    ("unproxied", None, (["booley", "session", "refresh", "--project"],)),
    ("proxy", "unproxied", (["booley", "session", "refresh", "--project"],)),
]


def test_host_doctor_reports_each_mismatched_running_sandbox(tmp_path, monkeypatch):
    """Another Project's mismatched Sandbox is a NOTE; this Project's own stays a WARN."""
    for number, (owner, case) in enumerate(
        (owner, case) for owner in ("other", "this") for case in _MISMATCH_CASES
    ):
        host, stale, fix_commands = case
        doctor_root = tmp_path / f"doctor-{number}"
        doctor_root.mkdir()
        stale_root = doctor_root if owner == "this" else tmp_path / f"stale-{number}"
        stale_root.mkdir(exist_ok=True)
        current_root = tmp_path / f"current-{number}"
        current_egress = "unproxied" if host == "unproxied" else None
        sandboxes = {
            "stale-sandbox": _sandbox_document("stale-sandbox", stale_root, egress=stale),
            "current-sandbox": _sandbox_document(
                "current-sandbox", current_root, egress=current_egress
            ),
        }
        with monkeypatch.context() as case_patch:
            result, inventory_calls = _run_host_doctor(
                case_patch, doctor_root, egress=host, sandboxes=sandboxes
            )
        sandbox_mode = "proxy" if stale is None else stale
        message = (
            f"Sandbox stale-sandbox (Project {stale_root.resolve()}) runs with egress "
            f"'{sandbox_mode}' but host [sandbox] egress = '{host}'"
        )
        mismatches = [f for f in result.findings if "stale-sandbox" in f.message]
        assert len(mismatches) == 1, result.findings
        finding = mismatches[0]
        assert finding.message == message
        if owner == "this":
            assert (finding.severity, finding.check_id) == ("warn", "host.sandbox-egress-mismatch")
            assert finding.subject == str(stale_root.resolve())
        else:
            assert (finding.severity, finding.check_id) == ("note", None)
            assert not [f for f in result.findings if f.check_id == "host.sandbox-egress-mismatch"]
        # Each recreate command names the stale Project, quoted for the host shell
        # (POSIX shells or PowerShell on Windows).
        for command in fix_commands:
            words = " ".join(command)
            assert f"`{words} {quote_arg(str(stale_root.resolve()))}`" in finding.fix
        assert "Rebuild Container" not in finding.fix
        assert "--seed" not in finding.fix
        assert inventory_calls == [_INVENTORY_ARGV]


def test_host_doctor_fails_when_sandbox_inventory_is_unreadable(tmp_path, monkeypatch):
    result, inventory_calls = _run_host_doctor(
        monkeypatch, tmp_path, egress="unproxied", sandboxes={}, listing_fails=True
    )
    failures = [
        f
        for f in result.findings
        if f.severity == "fail"
        and f.message.startswith("cannot check running Sandboxes against host egress mode")
    ]
    assert len(failures) == 1, result.findings
    assert "daemon unavailable" in failures[0].message
    assert any(
        f.severity == "fail" and "cannot list containers that Dev Containers created" in f.message
        for f in result.findings
    )
    assert result.exit_code != 0
    assert inventory_calls == [_INVENTORY_ARGV]


_OBSERVATIONS = [
    ("config", lambda f: f.message in {"booley.toml parses", "booley.toml missing"}),
    ("upgrade", lambda f: f.message.startswith("Booley release review current")),
    ("guidance", lambda f: f.check_id == "guidance.links-unhealthy"),
    ("prune", lambda f: "gc.worktreePruneExpire" in f.message),
    ("line-endings", lambda f: "working tree is container-safe" in f.message),
    ("shadow", lambda f: f.check_id == "fusesoc.worktree-core-shadow"),
]


@pytest.mark.parametrize("valid", [False, True])
def test_project_observations_keep_the_existing_order(tmp_path, monkeypatch, valid):
    booley_dir = write_project(tmp_path)
    (booley_dir / "config" / "AGENTS.md").write_text("# Project guidance\n")
    if not valid:
        (booley_dir / "config" / "booley.toml").unlink()
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)

    result = run_doctor(tmp_path, record_clean=True)

    first_rows = {}
    for name, matches in _OBSERVATIONS:
        index = next((i for i, f in enumerate(result.findings) if matches(f)), None)
        if index is not None:
            first_rows[name] = index
    expected = [name for name, _matches in _OBSERVATIONS]
    if not valid:
        expected = ["config", "upgrade", "prune", "line-endings"]
    assert sorted(first_rows, key=first_rows.__getitem__) == expected
    assert not (tmp_path / "AGENTS.md").exists()


# Doctor's own evidence and scratch output stay writable; nothing else may change.
_DOCTOR_WRITABLE_PREFIXES = (".git/", ".booley/common/runtime/", ".booley/tmp/")


def _project_files(root: Path) -> dict[str, bytes]:
    files = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    # Doctor's scratch moved below build/, which its first write there creates
    # holding a .gitignore of "*" (ADR 0111): that file alone is allowed.
    gitignore = files.pop(".booley/build/.gitignore", None)
    if gitignore is not None:
        assert gitignore == b"*\n"
        assert (root / ".booley" / "build" / "doctor").is_dir()
    # Doctor's state below common/ likewise creates it holding a .gitignore of "*".
    common_gitignore = files.pop(".booley/common/.gitignore", None)
    if common_gitignore is not None:
        assert common_gitignore == b"*\n"
    return {
        name: data
        for name, data in files.items()
        if not name.startswith(_DOCTOR_WRITABLE_PREFIXES)
    }


def test_manual_and_automatic_doctor_agree_and_write_no_project_file(tmp_path, monkeypatch):
    booley_dir = write_project(tmp_path)
    (booley_dir / "config" / "AGENTS.md").write_text("# Project guidance\n")
    (booley_dir / "config" / "cores").mkdir()
    (booley_dir / "config" / "cores" / "hidden.core").write_text("CAPI=2:\nname: ::hidden:0\n")
    run_bounded_child(["git", "init", "-q", str(tmp_path)], check=True)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    before = _project_files(tmp_path)

    automatic = auto_doctor.run_if_due(tmp_path, trigger="test")
    assert _project_files(tmp_path) == before
    manual = run_doctor(tmp_path, record_clean=True)
    assert _project_files(tmp_path) == before

    assert automatic is not None
    graded = [f for f in manual.findings if f.severity in {"warn", "fail"}]
    links = next(f for f in graded if f.check_id == "guidance.links-unhealthy")
    assert "booley init" in links.fix
    assert [
        (f["severity"], f["check_id"], f["message"], f["fix"])
        for f in automatic["findings"]
        if f["severity"] in {"warn", "fail"}
    ] == [(f.severity, f.check_id, f.message, f.fix) for f in graded]
    assert {k: automatic["counts"][k] for k in ("warn", "fail")} == {
        k: manual.counts[k] for k in ("warn", "fail")
    }


_COCOTB_CORE = """\
CAPI=2:
name: ::demo:0
filesets:
  rtl: {files: [rtl/dut.sv]}
  tb: {files: [tb/test_a.py], tags: [tb]}
  tb_untagged: {files: [tb/test_b.py]}
targets:
  sim_a:
    flow: sim
    flow_options: {tool: verilator, cocotb_module: test_a, booley: {doctor: [sim]}}
    filesets: [rtl, tb]
    toplevel: dut
  sim_b:
    flow: sim
    flow_options: {tool: verilator, cocotb_module: test_b}
    filesets: [rtl, tb_untagged]
    toplevel: dut
"""


@pytest.mark.parametrize("cocotb", [False, True], ids=["plain", "cocotb"])
def test_doctor_reports_cocotb_targets(tmp_path, monkeypatch, cocotb):
    """The cocotb rows keep their text, severity, IDs, subjects, order, waiver and exit code.

    ``sim_a`` has a tagged module that defines only ``test_reset`` yet a qualified
    tests.toml section names ``test_typo`` too and declares ``select``; ``sim_b`` sits
    in an untagged fileset and its module is not on disk. Without a cocotb Target Doctor
    neither checks the container for cocotb nor reports a cocotb row.
    """
    booley_dir = write_project(tmp_path)
    if cocotb:
        (tmp_path / "demo.core").write_text(_COCOTB_CORE, encoding="utf-8", newline="\n")
        (tmp_path / "tb" / "test_a.py").write_text(
            "import cocotb\n\n@cocotb.test()\nasync def test_reset(dut):\n    pass\n",
            encoding="utf-8",
            newline="\n",
        )
        tests_toml = '["demo#sim_a"]\nselect = "+t={name}"\ntests = ["test_reset", "test_typo"]\n'
        (booley_dir / "config" / "tests.toml").write_text(
            tests_toml, encoding="utf-8", newline="\n"
        )
        (booley_dir / "config" / "doctor-waivers.toml").write_text(
            'version = 1\n[[waiver]]\ncheck = "cocotb.tb-tag-missing"\nsubject = "sim_b"\n'
            'reason = "Accepted for this fixture"\npermanent = true\n',
            encoding="utf-8",
            newline="\n",
        )
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)

    result = run_doctor(tmp_path, record_clean=True)

    rows = [
        (f.severity, f.message, f.fix, f.check_id, f.subject)
        for f in result.findings
        if f.message.startswith("cocotb")
    ]
    if not cocotb:
        assert rows == []
        return
    assert rows == [
        (Severity.PASS, "cocotb in container (a Cocotb Target exists)", "", None, None),
        (
            Severity.FAIL,
            "cocotb Target 'sim_a' declares a tests.toml `select` plusarg template",
            "remove `select` — cocotb test selection is the COCOTB_TEST_FILTER env var "
            "built from the `tests` list",
            None,
            None,
        ),
        (Severity.PASS, "cocotb Target 'sim_a' module file present (test_a.py)", "", None, None),
        (
            Severity.WARN,
            "cocotb Target 'sim_a': tests.toml names not found as functions decorated with "
            "@cocotb.test in test_a.py: test_typo (static, advisory)",
            "check the names against the @cocotb.test functions — a mismatch surfaces at "
            "run time as inconclusive",
            "cocotb.test-name-missing",
            "sim_a",
        ),
        (
            Severity.WAIVED,
            "cocotb Target 'sim_b': the fileset carrying test_b.py is not tagged tags:[tb]",
            "Accepted for this fixture",
            "cocotb.tb-tag-missing",
            "sim_b",
        ),
        (
            Severity.WARN,
            f"cocotb Target 'sim_b': module file {tmp_path / 'tb' / 'test_b.py'} not found on disk",
            "author the Python testbench (or fix the fileset path)",
            "cocotb.module-file-missing",
            "sim_b",
        ),
    ]
    assert result.counts["waived"] == 1
    assert result.exit_code == 1


_CORE_TREE_SECTION_HEADER = "FuseSoC .core checks"


def _core_tree_project(root: Path) -> Path:
    """A Project whose ``.core`` tree trips every moved rule once."""
    booley_dir = write_project(root)
    # Owned (a Doctor-selected sim Target) and schema-invalid: one schema FAIL.
    (root / "design.core").write_text(
        "CAPI=2:\n"
        "name: ::bad_depend:0\n"
        "filesets:\n"
        "  tb:\n"
        "    files: [tb/tb.sv: {file_type: systemVerilogSource}]\n"
        "    depend: not_a_list\n"
        "targets:\n"
        "  sim_bad:\n"
        "    flow: sim\n"
        "    flow_options: {tool: verilator, booley: {doctor: [sim]}}\n"
        "    filesets: [tb]\n"
        "    toplevel: tb\n",
        encoding="utf-8",
        newline="\n",
    )
    # An `expression` parameter is a hard structural security FAIL; generator scripts
    # no longer emit `core.security-scope-advisory`, so the waiver below goes unmatched.
    (root / "sec.core").write_text(
        "CAPI=2:\n"
        "name: ::sec:0\n"
        "filesets:\n"
        "  rtl: {files: [rtl/dut.sv: {file_type: systemVerilogSource}]}\n"
        "  tb: {files: [tb/tb.sv: {file_type: systemVerilogSource}], tags: [tb]}\n"
        "parameters:\n"
        "  width: {datatype: expression, paramtype: vlogparam}\n"
        "generators:\n"
        "  gen: {command: rtl/gen.py}\n"
        "targets:\n"
        "  sim_sec:\n"
        "    flow: sim\n"
        "    flow_options: {tool: verilator, booley: {doctor: [sim]}}\n"
        "    filesets: [rtl, tb]\n"
        "    toplevel: tb\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "rtl" / "gen.py").write_text("print('generated')\n", encoding="utf-8", newline="\n")
    # Vendored (no Doctor Target) with a provider block, at the root so its
    # relative path has no separator: a NOTE.
    (root / "upstream.core").write_text(
        "CAPI=2:\n"
        "name: ::upstream:0\n"
        "provider: {name: github, user: acme, repo: demo}\n"
        "targets:\n"
        "  default: {}\n",
        encoding="utf-8",
        newline="\n",
    )
    (booley_dir / "config" / "doctor-waivers.toml").write_text(
        'version = 1\n[[waiver]]\ncheck = "core.security-scope-advisory"\n'
        'subject = "sec.core:-"\nreason = "Accepted for this fixture"\npermanent = true\n',
        encoding="utf-8",
        newline="\n",
    )
    library = root / "lib00"
    library.mkdir()
    symlink_or_skip(library / "self", "..", target_is_directory=True)
    return booley_dir


def _core_tree_section(output: str, root: Path) -> str:
    """The ``.core`` checks section with machine-specific paths normalized."""
    lines = output.splitlines()
    start = lines.index(_CORE_TREE_SECTION_HEADER)
    end = next((i for i in range(start, len(lines)) if not lines[i].strip()), len(lines))
    return "\n".join(lines[start:end]).replace(str(root.resolve()), "<root>").replace("\\", "/")


_CORE_TREE_SECTION = """\
FuseSoC .core checks
  ·  vendored .core upstream.core has a provider block, but no Doctor Target selects it
  ✗  FuseSoC recursive symlinks: 1 link resolves to ancestor <root> (lib00/self)
     → add a FUSESOC_IGNORE marker in each link's containing directory or an enclosing subtree (excludes all cores there); ensure markers are present in worktrees too, or remove the links
    recursive symlink lib00/self: directory link resolves to ancestor <root>
  ✗  .core schema design.core: filesets.tb.depend must be array — FuseSoC ignores this whole .core, so none of its Targets resolve
     → fix the .core — FuseSoC's CAPI2 schema requires this (caught here so it does not only surface under --deep)
  ✗  .core schema sec.core: parameters.width.datatype must be one of ['bool', 'file', 'int', 'real', 'str'] — FuseSoC ignores this whole .core, so none of its Targets resolve
     → fix the .core — FuseSoC's CAPI2 schema requires this (caught here so it does not only surface under --deep)
  ·  .core schema upstream.core: provider cannot be validated by any definition — FuseSoC ignores this whole .core, so none of its Targets resolve — vendored core, no Doctor Target selects it; FuseSoC skips it at resolve, so only that core's own Targets are unusable
  ✓  .core Targets enumerated: lint_fast, sim_bad, sim_fast, sim_sec, synth_fast
  ✓  Doctor Target matrix valid: 5 Target/Flow pair(s)
  ✓  synth Target 'synth_fast' (yosys) declares flow_options.arch
  ✓  sim Target 'sim_fast' TB fileset tagged
  !  2 .core-referenced file(s) exist on disk but are untracked by git (rtl/dut.sv, tb/tb.sv) — if gitignored (vendored firmware / build artifact), force-add with `git add -f <file>` and verify with `git ls-files <file>`; a fresh clone or CI checkout will lack them  project.core-file-untracked:rtl/dut.sv,tb/tb.sv
  ✗  .core security [expr_param] sec.core: parameter 'width' declares datatype 'expression', which is not a CAPI2 literal (bool/file/int/real/str). An HDL expression cannot be a faithful -G vlogparam and Booley ships no evaluator.
     → give parameter 'width' a literal datatype (bool, file, int, real or str) and the literal value as its default
  ·  tests.toml not present (each sim Target runs its testbench's default test)
"""


def test_core_tree_section_output_is_pinned(tmp_path, monkeypatch, capsys):
    """The .core checks section keeps its text, order, check IDs and exit code.

    The literals were captured from Doctor's own core-tree checks before they
    moved to their owner and are unchanged by the move.
    """
    booley_dir = _core_tree_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    result = run_doctor(tmp_path, verbose=True, record_clean=True)
    output = capsys.readouterr().out
    section = _core_tree_section(output, tmp_path)
    assert section == _CORE_TREE_SECTION.rstrip("\n")
    assert result.counts["waived"] == 0
    assert (
        "Doctor waiver did not match an active warning: "
        "core.security-scope-advisory subject='sec.core:-'"
    ) in output
    assert result.exit_code == 1


def _core_hygiene_project(root: Path) -> Path:
    """A real Git Project that trips each hygiene rule once.

    ``tb/tb.sv`` (a ``.core``-referenced file) and ``fw/boot.vmem`` (its
    ``$readmemh`` target, listed in no ``.core``) are untracked; the committed
    ``firmware/firmware.hex`` sits next to its ``hello.c`` source.
    """
    run_bounded_child(["git", "init", "-q"], cwd=root, check=True)
    booley_dir = write_project(root)
    core = root / "unit.core"
    text = core.read_text(encoding="utf-8")
    text = text.replace(
        "targets:\n",
        "  fw:\n    files:\n      - firmware/firmware.hex: {file_type: user}\ntargets:\n",
        1,
    ).replace("    filesets: [rtl, tb]\n", "    filesets: [rtl, tb, fw]\n", 1)
    core.write_text(text, encoding="utf-8", newline="\n")
    (root / "tb" / "tb.sv").write_text(
        'module tb; reg [7:0] mem[0:255];\n  initial $display("[SIM_RESULT] PASSED");\n'
        '  initial $readmemh("fw/boot.vmem", mem);\nendmodule\n',
        encoding="utf-8",
        newline="\n",
    )
    (root / "fw").mkdir()
    (root / "fw" / "boot.vmem").write_text("00\n", encoding="utf-8", newline="\n")
    (root / "firmware").mkdir()
    (root / "firmware" / "firmware.hex").write_text("00\n", encoding="utf-8", newline="\n")
    (root / "firmware" / "hello.c").write_text("int main(){}\n", encoding="utf-8", newline="\n")
    run_bounded_child(
        [
            "git",
            "add",
            "-f",
            "unit.core",
            "rtl/dut.sv",
            "firmware/firmware.hex",
            "firmware/hello.c",
        ],
        cwd=root,
        check=True,
    )
    # The index is exactly the tracked set the pin below relies on.
    index = run_bounded_child(["git", "ls-files"], cwd=root, check=True).stdout.split()
    assert sorted(index) == [
        "firmware/firmware.hex",
        "firmware/hello.c",
        "rtl/dut.sv",
        "unit.core",
    ]
    return booley_dir


_CORE_HYGIENE_SECTION = """\
FuseSoC .core checks
  ✓  .core tree has no provider or recursive-symlink setup hazards
  ✓  .core CAPI2 schema valid
  ✓  .core Targets enumerated: lint_fast, sim_fast, synth_fast
  ✓  Doctor Target matrix valid: 3 Target/Flow pair(s)
  ✓  synth Target 'synth_fast' (yosys) declares flow_options.arch
  ✓  sim Target 'sim_fast' TB fileset tagged
  !  1 .core-referenced file(s) exist on disk but are untracked by git (tb/tb.sv) — if gitignored (vendored firmware / build artifact), force-add with `git add -f <file>` and verify with `git ls-files <file>`; a fresh clone or CI checkout will lack them  project.core-file-untracked:tb/tb.sv
  !  1 $readmemh/$readmemb memory image(s) exist on disk but are untracked by git (fw/boot.vmem) — if gitignored (vendored firmware / build output), force-add with `git add -f <file>`; a fresh clone or CI checkout will lack them and the sim boots uninitialized RAM  project.memory-image-untracked:fw/boot.vmem
  !  1 committed artifact(s) look built from in-repo source (firmware/firmware.hex) — ship the toolchain in the sandbox image and rebuild on demand (project Dockerfile + post-setup hook) instead of committing a frozen blob (booley-setup SKILL.md)  project.committed-build-artifact:firmware/firmware.hex
  ✓  .core security validation passed (no fpga hooks / expr-params)
  ·  tests.toml not present (each sim Target runs its testbench's default test)
"""


def test_core_repository_hygiene_section_output_is_pinned(
    tmp_path, monkeypatch, capsys, isolated_git_attributes
):
    """The hygiene lines keep their text, order, check IDs, position and exit code.

    The literals were captured from Doctor's own hygiene checks before they moved
    to their owner and are unchanged by the move. Only the owner's Git queries reach
    real Git; the fixture's fake answers every other Doctor command.
    """
    real_run = subprocess.run
    real_bounded = platform_paths.run_captured_bounded
    booley_dir = _core_hygiene_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    owner = importlib.import_module("booley.runtime.core_repository_hygiene")
    monkeypatch.setattr(
        owner,
        "subprocess",
        SimpleNamespace(run=real_run, SubprocessError=subprocess.SubprocessError),
    )
    monkeypatch.setattr(
        owner, "platform_paths", SimpleNamespace(run_captured_bounded=real_bounded)
    )
    result = run_doctor(tmp_path, verbose=True, record_clean=True)
    section = _core_tree_section(capsys.readouterr().out, tmp_path)
    assert section == _CORE_HYGIENE_SECTION.rstrip("\n")
    assert result.exit_code == 0


def _target_metadata_project(root: Path) -> Path:
    """A Project whose Targets trip a Doctor-compatibility, a staging and an arch rule."""
    booley_dir = write_project(root)
    core = root / "unit.core"
    text = core.read_text(encoding="utf-8")
    text += (
        "  sim_bad:\n"
        "    flow: sim\n"
        "    flow_options: {tool: verilator, booley: {doctor: [synth]}}\n"
        "    filesets: [rtl, tb]\n"
        "    toplevel: tb\n"
        "  sim_empty:\n"
        "    flow: sim\n"
        "    flow_options: {tool: verilator}\n"
        "    filesets: []\n"
        "    toplevel: tb\n"
        "  synth_noarch:\n"
        "    flow: generic\n"
        "    flow_options: {tool: yosys, booley: {doctor: [synth]}}\n"
        "    filesets: [rtl]\n"
        "    toplevel: dut\n"
    )
    core.write_text(text, encoding="utf-8", newline="\n")
    return booley_dir


_TARGET_METADATA_SECTION = """\
FuseSoC .core checks
  ✓  .core tree has no provider or recursive-symlink setup hazards
  ✓  .core CAPI2 schema valid
  ✓  .core Targets enumerated: lint_fast, sim_bad, sim_empty, sim_fast, synth_fast, synth_noarch
  ✗  Target 'sim_bad' selects incompatible Doctor Flow 'synth' (CAPI2 flow=sim, EDA tool=verilator)
     → remove 'synth' from flow_options.booley.doctor or fix the Target's `flow` and `flow_options.tool` fields
  ✓  Doctor Target matrix valid: 5 Target/Flow pair(s)
  ✓  synth Target 'synth_fast' (yosys) declares flow_options.arch
  !  synth Target 'synth_noarch' (yosys) has no flow_options.arch — edalize's yosys backend requires it and --deep resolution will fail with "yosys requires tool option 'arch'"; add e.g. flow_options: {tool: yosys, arch: xilinx}  core.yosys-arch-missing:synth_noarch
  ✓  sim Target 'sim_bad' TB fileset tagged
  ✗  sim Target 'sim_empty' stages zero files — no testbench (or design) ever reaches the simulator
     → list the rtl + tb filesets in the Target's filesets: entry (the tb fileset tagged tags:[tb])
  ✓  sim Target 'sim_fast' TB fileset tagged
  !  2 .core-referenced file(s) exist on disk but are untracked by git (rtl/dut.sv, tb/tb.sv) — if gitignored (vendored firmware / build artifact), force-add with `git add -f <file>` and verify with `git ls-files <file>`; a fresh clone or CI checkout will lack them  project.core-file-untracked:rtl/dut.sv,tb/tb.sv
  ✓  .core security validation passed (no fpga hooks / expr-params)
  ·  tests.toml not present (each sim Target runs its testbench's default test)
"""


def test_target_metadata_section_output_is_pinned(tmp_path, monkeypatch, capsys):
    """The Target metadata lines keep their text, order, check IDs and exit code.

    The literal was captured from Doctor's own Target checks before they moved to
    their owners and is unchanged by the move.
    """
    booley_dir = _target_metadata_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    result = run_doctor(tmp_path, verbose=True, record_clean=True)
    section = _core_tree_section(capsys.readouterr().out, tmp_path)
    assert section == _TARGET_METADATA_SECTION.rstrip("\n")
    assert result.exit_code == 1


@pytest.mark.parametrize("case", ["no-core", "enumeration-error"])
def test_core_audit_stops_when_targets_cannot_be_enumerated(tmp_path, monkeypatch, case):
    """With no enumerated Target the audit reports a FAIL and runs no Target check.

    That is a Project with no ``.core`` at all, and a Target listing that raises. Private:
    `_run_core_audit` is called directly so both cases share one stop assertion on its
    recorder; the no-core case alone could run through ``run_doctor_result``.
    """
    booley_dir = write_project(tmp_path)
    project = doctor.ProjectAudit(
        project_root=tmp_path, booley_dir=booley_dir, booley_toml={}, first_target="x"
    )
    if case == "no-core":
        (tmp_path / "unit.core").unlink()
    else:
        # Patched: no public entry point reaches this branch. A `.core` that makes
        # `TargetCatalog.build` raise crashes Doctor earlier, in the core-tree owner, and
        # `list` fails alone only when the Target inputs change between `build` and `list`.
        def stale(_catalog, **_kwargs):
            raise StaleTargetCatalogError("catalog unavailable")

        monkeypatch.setattr(TargetCatalog, "list", stale)
    rec = _Rec()
    reports = []

    doctor._run_core_audit(project, rec.p, rec.w, rec.s, rec.f, _diagnostics=reports.append)

    failure = "project has no .core" if case == "no-core" else ".core enumeration failed"
    assert any(failure in message for level, message in rec.events if level == "fail")
    if case == "enumeration-error":
        # Only the core-tree report was rendered before the audit stopped.
        assert len(reports) == 1


_CORE_RESOLUTION_BLOCK = [
    "  ✓  .core Target 'lint_fast' resolves",
    "  ✗  .core Target 'sim_fast' fails to resolve" + " " * 34 + "core.resolve:sim_fast",
    "     → fix unit.core (declares Target 'sim_fast') or its depends graph",
    "      Parse error. Ignoring file /work/unit.core:",
    "      filesets.tb.depend must be array",
    "      second line",
    "  ✓  .core Target 'synth_fast' resolves",
]


def test_core_resolution_deep_output_is_pinned(tmp_path, monkeypatch, capsys):
    """The deep ``.core`` resolution rows keep their text, order and excerpt.

    The literal was captured from Doctor's own resolution before it moved to its
    owner; only the failing Target's fix changed (it names the ``.core``). The
    excerpt is shown without ``--verbose``.
    """
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    err = "Parse error. Ignoring file /work/unit.core:\nfilesets.tb.depend must be array\nsecond line"

    def sandbox_resolves_all_but_sim_fast(argv, _env):
        if "CORE_RESOLVE_JSON" not in " ".join(argv):
            return None
        verdicts = [
            {"selector": item["selector"], "ok": item["selector"] != "sim_fast", "err": err}
            for item in json.loads(argv[-1])
        ]
        return subprocess.CompletedProcess(
            argv, 0, "[[CORE_RESOLVE_JSON]]" + json.dumps(verdicts), ""
        )

    answer_doctor_commands(monkeypatch, sandbox_resolves_all_but_sim_fast)

    result = run_doctor(tmp_path, deep=True, record_clean=True)

    lines = colors.strip_ansi(capsys.readouterr().out).splitlines()
    start = lines.index(_CORE_RESOLUTION_BLOCK[0])
    assert lines[start : start + len(_CORE_RESOLUTION_BLOCK)] == _CORE_RESOLUTION_BLOCK
    failing = [f for f in result.findings if f.message.endswith("fails to resolve")]
    assert [(f.message, f.check_id, f.subject) for f in failing] == [
        (".core Target 'sim_fast' fails to resolve", "core.resolve", "sim_fast")
    ]
    assert not result.clean


_FPGA_CORE = (
    "CAPI=2:\nname: ::design:0\ntargets:\n  fpga_board:\n    flow: generic\n"
    "    flow_options: {tool: verilator, part: xc7a35tcsg324-1, booley: {doctor: [fpga]}}\n"
)
_BAKE_REMEDY = (
    "run `booley session refresh` on the host; with your own image, follow the "
    "steps in https://booley.dev/docs/sandbox/#applying-sandbox-changes"
)
_RUNTIME_ROWS = {
    "binary missing": (
        "lint",
        1,
        [
            "  ✓  lint executes in the Sandbox",
            "  ✗  lint: 'verilator' is not on this container's PATH",
            "     → bake verilator into the Sandbox Image, then recreate the Sandbox: "
            + _BAKE_REMEDY,
            "  ✓  lint dry-run [lint_fast] passed",
        ],
    ),
    "vivado inner timeout": (
        "fpga",
        1,
        [
            "  ✓  fpga executes in the Sandbox",
            "  ✗  fpga: Vivado batch startup: Vivado did not start within 27s",
            "     → verify Vivado runtime dependencies in the Sandbox Image",
            "  ✓  fpga dry-run [fpga_board] passed",
        ],
    ),
}


@pytest.mark.parametrize("scenario", _RUNTIME_ROWS)
def test_flow_runtime_rows_render_unchanged(tmp_path, monkeypatch, capsys, scenario):
    """The Flow runtime rows keep their text, position and exit code.

    Each scenario sits between the Flow's ``executes in the Sandbox``
    row and its dry-run row, and the exit code follows the severity.
    """
    flow, exit_code, rows = _RUNTIME_ROWS[scenario]
    booley_dir = write_project(tmp_path)
    if flow == "fpga":
        (tmp_path / "design.core").write_text(_FPGA_CORE, encoding="utf-8", newline="\n")
        with (booley_dir / "config" / "booley.toml").open(
            "a", encoding="utf-8", newline="\n"
        ) as stream:
            stream.write("\n[flows.fpga]\n")
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    if scenario == "binary missing":
        which = shutil.which
        monkeypatch.setattr(
            shutil, "which", lambda name: None if name == "verilator" else which(name)
        )
    else:
        answer_doctor_commands(
            monkeypatch,
            lambda argv, _env: (
                subprocess.CompletedProcess(argv, 124, "", "")
                if "BOOLEY_VIVADO_STARTUP_" in " ".join(argv)
                else None
            ),
        )

    result = run_doctor(tmp_path, record_clean=True)

    lines = colors.strip_ansi(capsys.readouterr().out).splitlines()
    start = lines.index(f"  ✓  {flow} executes in the Sandbox")
    end = next(i for i in range(start, len(lines)) if " dry-run" in lines[i])
    assert lines[start : end + 1] == rows
    assert result.exit_code == exit_code


_REFRESH = (
    "run `booley session refresh` on the host; with your own image, follow the "
    "steps in https://booley.dev/docs/sandbox/#applying-sandbox-changes"
)
_UNSET_MEMORY = [
    "·  sandbox swap skipped - no swap limit without a parseable [sandbox].memory",
    "",
]
_UNSET_MEMORY_FIX = '→ set [sandbox] memory = "<size>" (booley resources shows Job peaks)'
_SANDBOX_RESOURCE_ROWS = {
    "faults": (
        1,
        [
            "!  container detected only via the /.dockerenv fallback — BOOLEY_CONTAINER=1 is "
            "missing; the image predates the Sandbox runtime marker; recreate the Sandbox: "
            f"{_REFRESH}  sandbox.runtime-marker",
            "✗  Memory Reservation store root not writable: <tmp>/file-not-dir/slots (<oserror>)",
            "→ fix ownership/permissions on <tmp>/file-not-dir/slots",
            "!  [sandbox] memory = '2290m' is not in effect: the Sandbox's memory limit is "
            "still 16g, and the Memory Budget comes from it  sandbox.memory-drift",
            f"→ recreate the Sandbox: {_REFRESH}",
            "!  [sandbox].swap = 20g is more than the 16g of swap the Docker host has     "
            "sandbox.swap-unbacked",
            '→ lower [sandbox].swap ("0" disables swap) or add host swap, '
            "then run `booley session refresh`",
            "✗  vivado has no Seat Cap: every licensed EDA tool the Project uses needs one",
            "→ add [jobs.seats] vivado = <seats you own> to booley.toml; "
            "only you know how many seats you own",
            "",
        ],
    ),
    "unset-warn": (
        0,
        [
            "✓  BOOLEY_CONTAINER=1 set (authoritative runtime detection)",
            "✓  Memory Reservation store root writable: <tmp>/slots",
            "!  [sandbox].memory is unset: the Memory Budget falls back to installed memory  "
            "sandbox.memory-unset",
            _UNSET_MEMORY_FIX,
            *_UNSET_MEMORY,
        ],
    ),
    "unset-note": (
        0,
        [
            "✓  BOOLEY_CONTAINER=1 set (authoritative runtime detection)",
            "✓  Memory Reservation store root writable: <tmp>/slots",
            "·  [sandbox].memory is unset: the Memory Budget falls back to installed memory",
            _UNSET_MEMORY_FIX,
            *_UNSET_MEMORY,
        ],
    ),
}


@pytest.mark.parametrize("scenario", _SANDBOX_RESOURCE_ROWS)
def test_sandbox_resource_rows_render_unchanged(tmp_path, monkeypatch, capsys, scenario):
    """The Sandbox resource rows keep their text, order, check IDs and exit code.

    Each scenario sits between the runtime marker row and the ``Container checks``
    header. ``faults`` has a missing marker, an unwritable slot store, a
    ``[sandbox].memory`` below the Sandbox's live limit, a swap setting the host
    cannot back and a licensed tool with no Seat Cap.
    """
    exit_code, rows = _SANDBOX_RESOURCE_ROWS[scenario]
    faults = scenario == "faults"
    if faults:
        (tmp_path / "file-not-dir").write_text("", encoding="utf-8")  # mkdir under a file fails
    runtime_setup(
        tmp_path, monkeypatch, marker=not faults, slots="file-not-dir/slots" if faults else "slots"
    )
    config = tmp_path / ".booley" / "config" / "booley.toml"
    text = config.read_text(encoding="utf-8")
    if faults:
        (tmp_path / "design.core").write_text(_FPGA_CORE, encoding="utf-8", newline="\n")
        text = text.replace('memory = "16g"', 'memory = "2290m"\nswap = "20g"')
        text += "\n[flows.fpga]\n"
    else:
        text = text.replace('memory = "16g"\n', "")
        if scenario == "unset-note":
            text = text.replace("[flows.synth]\n", "")
    config.write_text(text, encoding="utf-8", newline="\n")

    result = run_doctor(tmp_path, record_clean=True)

    out = colors.strip_ansi(capsys.readouterr().out).replace(str(tmp_path), "<tmp>")
    out = re.sub(r"\(\[(?:Errno|WinError) [^\n]*\)", "(<oserror>)", out.replace("\\", "/"))
    lines = [line.strip() for line in out.splitlines()]
    start = next(i for i, line in enumerate(lines) if "BOOLEY_CONTAINER" in line)
    end = lines.index("Container checks")
    assert lines[start:end] == rows
    assert result.exit_code == exit_code


_DIRECT_BLOCKED = (
    "1.1.1.1:443: timed out, 1.1.1.1:53: timed out, 198.41.0.4:53: timed out, "
    "[2606:4700:4700::1111]:443: timed out, [2606:4700:4700::1111]:53: timed out, "
    "[2001:503:ba3e::2:30]:53: timed out"
)
_REBUILD = "→ rebuild sandbox image"
_CONTAINER_ROWS: dict[str, tuple[int, list[str]]] = {
    "faults": (
        1,
        [
            "!  Git commits in this Sandbox will not use the [agent.git] identity "
            "Dev <dev@localhost>: user.name is not set by GIT_CONFIG_*; git has no value; "
            "user.email is not set by GIT_CONFIG_*; git has no value  "
            "sandbox.git-identity-override",
            "→ in a Booley-issued Sandbox, recreate the Sandbox so it picks up the current "
            "[agent.git] (run `booley session refresh` on the host; with your own image, "
            "follow the steps in https://booley.dev/docs/sandbox/#applying-sandbox-changes); "
            "in a hand-written Sandbox spec, set GIT_CONFIG_COUNT=2, GIT_CONFIG_KEY_0=user.name, "
            "GIT_CONFIG_VALUE_0=<name>, GIT_CONFIG_KEY_1=user.email, "
            "GIT_CONFIG_VALUE_1=<email> in both containerEnv and remoteEnv, then rebuild",
            "✓  system and global gitconfig set no identity other than Dev <dev@localhost>",
            "✓  system and global gitconfig set no Git credential helper",
            "✗  egress proxy booley-proxy:8080 is not reachable (refused); agent and "
            "model-service calls cannot leave this Sandbox  sandbox.egress-proxy",
            "→ start the proxy that HTTPS_PROXY or HTTP_PROXY names in the Sandbox spec's "
            "containerEnv (for a Booley-issued Sandbox, run `booley bootstrap` on the host), "
            "or declare an Unproxied Sandbox with BOOLEY_EGRESS=unproxied in a hand-written "
            "spec's containerEnv",
            "✗  container agent uid <uid+1> != .booley owner uid <uid>; bind-mounted files are "
            "unwritable in the sandbox",
            "→ rebuild the sandbox image with the agent user pinned to host uid <uid>",
            "✗  verilator (timeout/error)",
            _REBUILD,
            "✓  yosys",
            "✓  iverilog",
            "✓  sv2v",
            "✓  ripgrep",
            "✓  pdftotext",
            "✓  pdftoppm",
            "✗  bwave binary (native)",
            _REBUILD,
            "✓  `bwave gui` runs from PATH",
            "✓  booley package in container",
            "✗  agent provider-side web access is not disabled: no policy file",
            "→ rebuild the sandbox image, then rebuild/reopen the Sandbox",
            "",
        ],
    ),
    "healthy": (
        0,
        [
            "✓  Git identity override matches [agent.git] (Dev <dev@localhost>)",
            "✓  system and global gitconfig set no identity other than Dev <dev@localhost>",
            "✓  system and global gitconfig set no Git credential helper",
            "✓  egress proxy booley-proxy:8080 accepts connections; direct connects blocked "
            f"({_DIRECT_BLOCKED})",
            "✓  container agent uid <uid> matches .booley owner",
            "✓  verilator",
            "✓  yosys",
            "✓  iverilog",
            "✓  sv2v",
            "✓  ripgrep",
            "✓  pdftotext",
            "✓  pdftoppm",
            "✓  bwave binary (native)",
            "✓  `bwave gui` runs from PATH",
            "✓  booley package in container",
            "✓  agent provider-side web access disabled",
            "",
        ],
    ),
}


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="the uid check is POSIX-only")
@pytest.mark.parametrize("scenario", _CONTAINER_ROWS)
def test_container_rows_render_unchanged(tmp_path, monkeypatch, capsys, scenario):
    """The ``Container checks`` rows keep their text, order, check IDs and exit code.

    ``faults`` has a uid other than the Booley Directory's owner on a native mount, a
    failing web policy, no command-scope Git identity, a proxy that refuses, a failing
    native bwave check and a missing ``verilator``. ``healthy`` passes every row.
    The uid lines depend on the test host's account, so they are formatted from the
    owner read here; every other line is a literal.
    """
    exit_code, expected = _CONTAINER_ROWS[scenario]
    faults = scenario == "faults"
    runtime_setup(tmp_path, monkeypatch)
    booley_dir = tmp_path / ".booley"
    mount_booley_dir(monkeypatch, booley_dir, "ext4")
    owner = booley_dir.stat().st_uid
    monkeypatch.delenv("BOOLEY_EGRESS")
    network = NetworkFake().install(monkeypatch)
    network.resolve = {"booley-proxy": ["127.0.0.1"]}
    network.answers = {
        ("127.0.0.1", 8080): ConnectionRefusedError() if faults else "accept",
        **dict.fromkeys(egress_probes.DIRECT_TARGETS, TimeoutError()),
    }
    if faults:
        monkeypatch.setattr(os, "getuid", lambda: owner + 1)  # boundary: Sandbox user uid
        monkeypatch.setattr(  # boundary: the policy files a Sandbox Image installs
            web_isolation, "policy_error", lambda _root=None: "no policy file"
        )

        def answer(argv, _env):
            if argv == ["verilator", "--version"]:
                raise FileNotFoundError(2, "no verilator")
            if argv[:1] == ["git"] and "--get" in argv and argv[-1].startswith("user."):
                return subprocess.CompletedProcess(argv, 1, "", "")  # no command-scope identity
            if argv[:2] == ["python3", "-c"] and "native_bwave_binary" in argv[2]:
                return subprocess.CompletedProcess(argv, 1, "", "")
            return None

        answer_doctor_commands(monkeypatch, answer)

    result = run_doctor(tmp_path, record_clean=True)

    out = colors.strip_ansi(capsys.readouterr().out).replace(str(tmp_path), "<tmp>")
    out = re.sub(r"\(\[(?:Errno|WinError) [^\n]*\)", "(<oserror>)", out.replace("\\", "/"))
    lines = [line.strip() for line in out.splitlines()]
    start = lines.index("Container checks")
    end = lines.index("Sandbox setup checks")
    assert lines[start + 1 : end] == [
        line.replace("<uid>", str(owner)).replace("<uid+1>", str(owner + 1)) for line in expected
    ]
    assert result.exit_code == exit_code


_PROJECT_REPOSITORY_ROWS: dict[str, tuple[int, list[str]]] = {
    "faults": (
        1,
        [
            "!  <root>/.booley/stray.txt has no Booley Directory classification: a "
            "Snapshot does not copy it, and it is not protected as Common Booley State  "
            "project-data.unclassified-path:stray.txt",
            "→ move it out of the Booley Directory if you put it there, or commit it if "
            "Git versions the Booley Directory and it belongs there; if Booley wrote it, "
            "report it with the booley-feedback skill",
            "!  job handle map <root>/.booley/common/runtime/job-handles/map.json is 16.0 "
            "MiB of its 16 MiB cap  handles.map-size:job",
            "→ restart the Sandbox so its MCP server prunes expired handles at start: "
            "stop the Sandbox container with `docker stop`, then run `booley session up` "
            "on the host",
            "·  <root>/.booley/.gitignore still lists Booley state patterns; common/, "
            "build/, and t3-worktrees/ now ignore themselves",
            "→ remove any leftover __pycache__/ or *.pyc under <root>/.booley/config, "
            "then delete Booley's old pattern list from <root>/.booley/.gitignore (or "
            "remove the file if it has no project-specific rules)",
            "!  Git exclusion hides new/untracked durable inputs in RTL repository: "
            ".booley/.gitignore, .booley/FUSESOC_IGNORE, .booley/config/booley.toml, "
            ".booley/config/tests.toml (4 path(s)). Exclusion: .gitignore:1:/.booley/  "
            "project.inputs-ignored:RTL repository:.gitignore:/.booley/",
            "→ edit the reported exclusion (including excluded ancestors) to allow the "
            "named paths, then rerun booley init on the host or booley doctor",
            "✓  git repository detected",
            "·  git working tree has 1 modified file(s)",
            "✗  git operation in progress: merge",
            "→ resolve git state",
            "!  1 Booley scaffolding file(s) committed into the repo (README.booley.md) — "
            "Booley state belongs under the gitignored .booley/; move any notes there and "
            "`git rm --cached` the strays (booley-setup SKILL.md: minimal-footprint rule) "
            " project.scaffolding-tracked",
        ],
    ),
    "clean": (
        0,
        [
            "✓  every path in <root>/.booley has a Booley Directory classification",
            "✓  git repository detected",
            "✓  no git merge/rebase/cherry-pick in progress",
            "✓  no Booley scaffolding files tracked in the repo",
        ],
    ),
}


@pytest.mark.parametrize("scenario", _PROJECT_REPOSITORY_ROWS)
def test_project_repository_rows_render_unchanged(tmp_path, monkeypatch, capsys, scenario):
    """The Project repository rows keep their text, order, check IDs and exit code.

    They open ``Project checks``, before the custom endpoint row. ``faults`` has a path no
    classification covers, a Job handle map above its warning size, a retired gitignore line,
    a Booley Directory Git ignores, a modified file, an unfinished merge and a committed
    Booley scaffolding file.
    """
    exit_code, rows = _PROJECT_REPOSITORY_ROWS[scenario]
    root = tmp_path / "project"
    root.mkdir()
    booley_dir = write_project(root)
    if scenario == "faults":
        (root / ".gitignore").write_bytes(b"/.booley/\n")
        (root / "README.booley.md").write_bytes(b"notes\n")
        (booley_dir / ".gitignore").write_bytes(b"flow-reports/\n")
        (booley_dir / "stray.txt").write_bytes(b"stray\n")
        handle_map = handles.HandleStore(booley_dir).path
        handle_map.parent.mkdir(parents=True)
        with handle_map.open("wb") as stream:
            stream.truncate(handles.MAX_MAP_BYTES)
    init_repo(root)
    # Set, so the exit code comes from the Project repository rows alone.
    git_stdout(root, "config", "gc.worktreePruneExpire", "never")
    commit_all(root)
    if scenario == "faults":
        (root / "rtl" / "dut.sv").write_bytes(b"module dut; wire w; endmodule\n")
        (root / ".git" / "MERGE_HEAD").write_bytes(b"0" * 40 + b"\n")
    serve_healthy_doctor_host(monkeypatch, root)

    result = run_doctor(root)

    out = colors.strip_ansi(capsys.readouterr().out).replace(str(root), "<root>")
    lines = [line.strip() for line in out.replace("\\", "/").splitlines()]
    start = lines.index("Project checks") + 1
    end = next(i for i, line in enumerate(lines) if "custom endpoints validated" in line)
    assert lines[start:end] == rows
    assert result.exit_code == exit_code


_WORKTREE_ROWS: dict[str, tuple[int, list[str]]] = {
    "faults": (
        1,
        [
            "!  <worktree>/.booley holds Common Booley State (common); Booley reads it from the "
            "Main Booley Directory, so these copies are stale  "
            "project-data.common-state-in-worktree:<worktree>/.booley",
            "→ save anything you still need from these paths, then delete them from "
            "<worktree>/.booley; to remove this worktree, run `chmod -R u+w <worktree>` (if it "
            "holds a read-only build a Simulation Record kept), then `git worktree remove "
            "<worktree>`, not delete its directory",
            "✗  gc.worktreePruneExpire is unset — a host-side `git gc` can prune legacy or "
            "fallback worktree registrations in <root>",
            "→ git -C <root> config gc.worktreePruneExpire never",
            "✓  Project Root (<root>): working tree is container-safe (no CRLF checkouts, "
            "autocrlf off)",
            "!  .booley/FUSESOC_IGNORE missing and 1 .core file(s) under .booley/ can shadow the "
            "source at the Project Root in FuseSoC runs started by hand; Booley's own setup "
            "skips them; run `booley init` on the host to add the marker  "
            "fusesoc.worktree-core-shadow",
        ],
    ),
    "clean": (
        0,
        [
            "✓  no Common Booley State in 1 worktree Booley Directories",
            "✓  gc.worktreePruneExpire=never in 1 worktree repository/repositories",
            "✓  Project Root (<root>): working tree is container-safe (no CRLF checkouts, "
            "autocrlf off)",
            "✓  FUSESOC_IGNORE present (worktree .core copies can't shadow source at the "
            "Project Root in FuseSoC runs started by hand)",
        ],
    ),
}


@pytest.mark.parametrize("scenario", _WORKTREE_ROWS)
def test_worktree_rows_render_unchanged(tmp_path, monkeypatch, capsys, scenario):
    """The worktree rows keep their text, order, check IDs and exit code.

    They follow the guidance rows, with the line-ending row between them. ``faults`` has a
    linked worktree that holds untracked Common Booley State and a copy of the Project's
    ``.core`` file, no prune guard and no ``FUSESOC_IGNORE``.
    """
    exit_code, rows = _WORKTREE_ROWS[scenario]
    root = tmp_path / "project"
    root.mkdir()
    booley_dir = write_project(root)
    if scenario == "clean":
        (booley_dir / "FUSESOC_IGNORE").touch()
    init_repo(root)
    git_stdout(root, "config", "core.autocrlf", "false")
    if scenario == "clean":
        git_stdout(root, "config", "gc.worktreePruneExpire", "never")
    commit_all(root)
    worktree = booley_dir / "t3-worktrees" / "t1"
    git_stdout(root, "worktree", "add", "-q", "--detach", str(worktree))
    if scenario == "faults":
        (worktree / ".booley" / "common" / "plans").mkdir(parents=True)
        (worktree / ".booley" / "common" / "plans" / "p.md").write_bytes(b"plan\n")
    serve_healthy_doctor_host(monkeypatch, root)

    result = run_doctor(root)

    out = colors.strip_ansi(capsys.readouterr().out).replace(str(worktree), "<worktree>")
    lines = [line.strip() for line in out.replace(str(root), "<root>").splitlines()]
    start = next(i for i, line in enumerate(lines) if "project guidance file missing" in line)
    end = next(i for i, line in enumerate(lines) if "no authored .core stranded" in line)
    assert lines[start + 1 : end] == rows
    assert result.exit_code == exit_code
