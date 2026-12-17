"""FuseSoC's launcher applies one run's option patch and ignored directories (ADR 0099)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pytest
import yaml
from fusesoc import coremanager
from fusesoc.config import Config
from fusesoc.library import Library

from tests.conftest import symlink_or_skip
from tests.subprocess_budget import run_bounded_child

_CORE = """\
CAPI=2:
name: ::toy:0
filesets:
  rtl:
    files:
      - rtl/top.v: {file_type: verilogSource}
      - inc/defs.vh: {file_type: verilogSource, is_include_file: true, include_path: inc}
      - rtl/data.hex: {file_type: user, copyto: data.hex}
targets:
  tool_verilator: {default_tool: verilator, filesets: [rtl], toplevel: top, tools: {verilator: {verilator_options: [--coverage, -Wall]}}}
  flow_verilator: {flow: sim, filesets: [rtl], toplevel: top, flow_options: {tool: verilator, verilator_options: [--coverage, -Wall]}}
  tool_icarus: {default_tool: icarus, filesets: [rtl], toplevel: top, tools: {icarus: {iverilog_options: [-g2012]}}}
  flow_icarus: {flow: sim, filesets: [rtl], toplevel: top, flow_options: {tool: icarus, iverilog_options: [-g2012]}}
"""
_FILES = {"rtl/top.v": "module top;\n", "inc/defs.vh": "`define W 8\n", "rtl/data.hex": "ab\n"}


class Project(NamedTuple):
    tmp: Path
    root: Path

    def fusesoc(self, *args: str, option_patch: object) -> subprocess.CompletedProcess[str]:
        launcher = import_module("booley.fusesoc.launcher")
        config = ["--config", str(self.tmp / "fusesoc.conf"), "--cores-root", str(self.root)]
        command = [
            *launcher.launcher_command(option_patch=option_patch),
            *config,
            "run",
            "--build-root",
            "build",
            *args,
            "::toy:0",
        ]
        return run_bounded_child(command, cwd=self.tmp)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    root = tmp_path / "proj"
    for name, text in {**_FILES, "toy.core": _CORE}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text.encode())
    (tmp_path / "fusesoc.conf").write_bytes(f"[main]\ncache_root = {tmp_path / 'c'}\n".encode())
    return Project(tmp_path, root)


def test_fusesoc_is_the_pinned_version() -> None:
    launcher, v = import_module("booley.fusesoc.launcher"), version("fusesoc")
    assert v == "2.4.7", f"FuseSoC {v}: re-check {launcher.LAUNCHER.name} (ADR 0099)"


def test_main_leaves_retired_root_options_to_fusesoc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = coremanager.CoreDB
    monkeypatch.setitem(sys.modules, "fusesoc.main", SimpleNamespace(main=lambda: None))
    monkeypatch.setattr(coremanager, "CoreDB", coremanager.CoreDB)
    monkeypatch.setattr(sys, "argv", sys.argv)
    launcher = import_module("booley.fusesoc.launcher")
    argv = ["--stealth-core-root=.", f"--project-root={tmp_path}", "run"]
    launcher.main(argv)
    assert sys.argv == ["fusesoc", *argv]  # FuseSoC's own parser rejects them
    assert coremanager.CoreDB is database


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("api", ["tool", "flow"])
@pytest.mark.parametrize("simulator", ["verilator", "icarus"])
def test_launcher_applies_an_option_patch(project: Project, api: str, simulator: str) -> None:
    launcher = import_module("booley.fusesoc.launcher")
    spaced = project.tmp / "booley refs"  # a space in the path must survive into the EDAM
    if simulator == "verilator":
        files = (
            launcher.PatchFile(str(spaced / "bridge.cpp"), "cppSource"),
            launcher.PatchFile(str(spaced / "bridge.h"), "cppSource", str(spaced)),
        )
        patch = launcher.OptionPatch(
            add_options={"verilator_options": ("--trace",)},
            remove_options={"verilator_options": ("--coverage",)},
            files=files,
        )
        key, expected = "verilator_options", ["-Wall", "--trace"]
    else:
        files = (launcher.PatchFile(str(spaced / "dump.sv"), "systemVerilogSource"),)
        patch = launcher.OptionPatch(
            add_options={"iverilog_options": ("-sbooley_vcd_dump",)},
            remove_options={},
            files=files,
        )
        key, expected = "iverilog_options", ["-g2012", "-sbooley_vcd_dump"]
    before = _snapshot(project.root)
    result = project.fusesoc("--setup", "--target", f"{api}_{simulator}", option_patch=patch)
    assert result.returncode == 0, result.stderr
    edam = yaml.safe_load(next(project.tmp.glob("build/**/*.eda.yml")).read_bytes())
    options = edam["flow_options"] if api == "flow" else edam["tool_options"][simulator]
    assert options[key] == expected
    for patched in files:
        assert any(patched.entry().items() <= f.items() for f in edam["files"])
    assert patch.unconfirmed(edam) == []
    assert _snapshot(project.root) == before  # the Project tree stays unchanged


_TOY = "CAPI=2:\nname: ::toy:0\nfilesets:\n  rtl: {{files: [{file}], file_type: verilogSource}}\n"
_TOY += "targets:\n  plain: {{default_tool: icarus, filesets: [rtl], toplevel: top}}\n"


@pytest.mark.parametrize("configured", [False, True], ids=["cores-root", "configured-libraries"])
def test_launcher_prunes_booley_and_configured_ignored_dirs(
    tmp_path: Path, configured: bool
) -> None:
    """Directories named by ``--ignored-dirs-file`` and by the configuration are not walked."""
    launcher = import_module("booley.fusesoc.launcher")
    proj = tmp_path / "proj"
    for directory, file in {".": "rtl/top.v", "a": "gone.v", "b": "gone.v"}.items():
        (proj / directory).mkdir(parents=True, exist_ok=True)
        (proj / directory / "toy.core").write_bytes(_TOY.format(file=file).encode())
    (proj / "rtl").mkdir()
    (proj / "rtl" / "top.v").write_bytes(b"module top;\nendmodule\n")
    config = f"[main]\ncache_root = {tmp_path / 'c'}\nignored_dirs = {proj / 'b'}\n"
    if configured:  # configured walks come before --cores-root, so they must prune as well
        config += f"[library.p]\nlocation = {proj}\nsync-type = local\n"
        config += f"[library.stale]\nlocation = {proj / 'a'}\nsync-type = local\n"
    (tmp_path / "fusesoc.conf").write_bytes(config.encode())
    ignored = tmp_path / "ignored.json"  # outside the project, as Booley's setup writes it
    ignored.write_text(launcher.ignored_dirs_document({proj: [str(proj / "a")]}), encoding="utf-8")
    command = launcher.launcher_command(ignored_dirs_file=ignored)
    command += ["--config", str(tmp_path / "fusesoc.conf"), "--cores-root", str(proj)]
    command += ["run", "--build-root", "build", "--setup", "--target", "plain", "::toy:0"]

    result = run_bounded_child(command, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    edam = yaml.safe_load(next((tmp_path / "build").rglob("*.eda.yml")).read_bytes())
    assert [Path(f["name"]).name for f in edam["files"]] == ["top.v"]


def test_launcher_prunes_recursive_symlink_alias_without_pruning_root(tmp_path: Path) -> None:
    """An ignored recursive-symlink alias is skipped without pruning its ancestor root."""
    launcher = import_module("booley.fusesoc.launcher")
    proj = tmp_path / "proj"
    (proj / "rtl").mkdir(parents=True)
    (proj / "lib").mkdir()
    (proj / "rtl" / "top.v").write_bytes(b"module top;\nendmodule\n")
    (proj / "toy.core").write_bytes(_TOY.format(file="rtl/top.v").encode())
    alias = proj / "lib" / "self"
    symlink_or_skip(alias, proj, target_is_directory=True)
    up_alias = proj / "lib" / "up"
    symlink_or_skip(up_alias, tmp_path, target_is_directory=True)
    config = (
        f"[main]\ncache_root = {tmp_path / 'c'}\n"
        f"[library.alias]\nlocation = {alias}\nsync-type = local\n"
        f"[library.nested_alias]\nlocation = {up_alias / 'proj'}\nsync-type = local\n"
    )
    (tmp_path / "fusesoc.conf").write_bytes(config.encode())
    ignored = tmp_path / "ignored.json"
    doc = launcher.ignored_dirs_document({proj: [str(alias), str(up_alias)]})
    assert doc is not None
    ignored.write_text(doc, encoding="utf-8")
    command = launcher.launcher_command(ignored_dirs_file=ignored)
    command += ["--config", str(tmp_path / "fusesoc.conf"), "--cores-root", str(proj)]
    command += [
        "run",
        "--build-root",
        "build",
        "--setup",
        "--no-export",
        "--target",
        "plain",
        "::toy:0",
    ]

    result = run_bounded_child(command, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Replacing" not in result.stderr
    edam_path = next((tmp_path / "build").rglob("*.eda.yml"))
    edam = yaml.safe_load(edam_path.read_bytes())
    assert [(edam_path.parent / f["name"]).resolve() for f in edam["files"]] == [
        (proj / "rtl" / "top.v").resolve()
    ]
    assert all(
        "lib/self" not in f["name"].replace("\\", "/")
        and "lib/up" not in f["name"].replace("\\", "/")
        for f in edam["files"]
    )


def test_ignoring_core_manager_find_cores_handles_errors_and_skips(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """find_cores skips .git/FUSESOC_IGNORE/visited links and ignores CAPI1/bad cores."""
    launcher = import_module("booley.fusesoc.launcher")
    manager = launcher.IgnoringCoreManager(Config())
    with pytest.raises(OSError, match="is not a directory"):
        manager.find_cores(Library("missing", str(tmp_path / "missing")), [])
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".git" / "git.core").write_bytes(_TOY.format(file="top.v").encode())
    (proj / "ignored_dir").mkdir()
    (proj / "ignored_dir" / "FUSESOC_IGNORE").write_bytes(b"")
    (proj / "ignored_dir" / "ign.core").write_bytes(_TOY.format(file="top.v").encode())
    (proj / "good.core").write_bytes(_TOY.format(file="top.v").encode())
    (proj / "legacy.core").write_bytes(b"CAPI=1\n[main]\nname = ::legacy:0\n")
    (proj / "syntax.core").write_bytes(b"CAPI=2:\nname: [unterminated\n")
    (proj / "invalid.core").write_bytes(b"CAPI=2:\nname: \xff\n")
    symlink_or_skip(proj / "loop", proj, target_is_directory=True)
    with caplog.at_level("WARNING", logger="fusesoc.coremanager"):
        cores = manager.find_cores(Library("proj", str(proj)), [])
    assert [str(c.name) for c in cores] == ["::toy:0"]
    assert any("CAPI1 format" in rec.message for rec in caplog.records)
    assert any("Parse error" in rec.message for rec in caplog.records)


def test_ignored_dirs_option_is_scoped_per_library_root() -> None:
    launcher = import_module("booley.fusesoc.launcher")
    root, other = Path(os.path.realpath(Path.cwd())), Path(os.path.realpath(Path.cwd())) / "other"
    pruned = {root: [str(root / "build")], other: []}
    document = {str(root): [str(root / "build")], str(other): []}
    assert launcher.ignored_dirs_document(pruned) == json.dumps(
        document, sort_keys=True, separators=(",", ":")
    )
    assert launcher.ignored_dirs_document({root: []}) is None
    manager = launcher.IgnoringCoreManager(
        Config(),
        ignored_dirs={str(root): frozenset({str(root / "build")}), str(other): frozenset()},
    )
    seen: list[list[str]] = []
    manager._load_cores = lambda library, ignored: seen.append(list(ignored))  # pyright: ignore[reportAttributeAccessIssue]
    manager.add_library(Library("l", str(other)), ["cfg"])
    manager.add_library(Library("n", str(root / "build" / "x")), ["cfg"])
    manager.add_library(Library("m", str(root / "elsewhere")), ["cfg"])
    manager.add_library(Library("up", str(root.parent)), ["cfg"])  # walks the roots below it
    assert seen == [["cfg"], ["cfg", str(root / "build")], ["cfg", str(root / "build")]]


def test_library_inside_a_pruned_symlink_target_outside_every_root_is_skipped() -> None:
    launcher = import_module("booley.fusesoc.launcher")
    root = Path(os.path.realpath(Path.cwd()))
    target = root.parent / "cache"  # what a ``build`` link in the root points at
    manager = launcher.IgnoringCoreManager(
        Config(), ignored_dirs={str(root): frozenset({str(target)})}
    )
    seen: list[list[str]] = []
    manager._load_cores = lambda library, ignored: seen.append(list(ignored))  # pyright: ignore[reportAttributeAccessIssue]
    manager.add_library(Library("stale", str(target / "stale")), ["cfg"])
    manager.add_library(Library("other", str(root.parent / "other")), ["cfg"])
    assert seen == [["cfg", str(target)]]


@pytest.mark.parametrize("argument", ['--option-patch={"add_options":{}}'], ids=["bad"])
def test_main_rejects_malformed_leading_options(argument: str) -> None:
    with pytest.raises(SystemExit):
        import_module("booley.fusesoc.launcher").main([argument, "run"])


@pytest.mark.parametrize(
    "contents",
    [None, b"[]", b'{"rel":[]}', b"ABS", b"nope", b"\xff", b"[" * 100_000],
    ids=["missing", "list", "relative-root", "relative-dir", "not-json", "not-utf8", "nested"],
)
def test_main_rejects_an_unreadable_ignored_dirs_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], contents: bytes | None
) -> None:
    file = tmp_path / "ignored.json"
    if contents is not None:
        file.write_bytes(contents.replace(b"ABS", json.dumps({str(tmp_path): ["rel"]}).encode()))
    with pytest.raises(SystemExit) as excinfo:
        import_module("booley.fusesoc.launcher").main([f"--ignored-dirs-file={file}", "run"])
    assert excinfo.value.code == 2
    error = capsys.readouterr().err
    assert "--ignored-dirs-file" in error
    assert str(file) in error


def test_option_patch_boundary_and_confirmation() -> None:
    launcher = import_module("booley.fusesoc.launcher")
    root = Path(sys.executable).anchor
    patch = launcher.OptionPatch({"o": ("-a",)}, {"o": ("-b",)}, (launcher.PatchFile(root, "x"),))
    assert launcher.OptionPatch.from_json(patch.to_json()) == patch
    for text in ("[]", '{"add_options":{"o":"-a"},"remove_options":{},"files":[]}'):
        with pytest.raises(ValueError, match="malformed option patch"):
            launcher.OptionPatch.from_json(text)
    relative = patch.to_json().replace(json.dumps(root)[1:-1], "rel")
    with pytest.raises(ValueError, match="not absolute"):
        launcher.OptionPatch.from_json(relative)
    edam = {"tool_options": {"t": {"o": ["-b"]}}}
    assert len(patch.unconfirmed(edam)) == 3  # no -a, still -b, no file
    assert patch.unconfirmed({}) == ["the build description has no single tool to patch"]
    with pytest.raises(RuntimeError, match="no single tool"):
        patch.apply({})
