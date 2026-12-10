"""FuseSoC's launcher roots Stealth core filesets at the Project Root (ADR 0099, #6322)."""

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
from fusesoc.coremanager import CoreManager
from fusesoc.library import Library

from tests.conftest import symlink_or_skip
from tests.path_tool_fake import PathToolFake
from tests.subprocess_budget import run_bounded_child

_PYTHON = json.dumps(Path(sys.executable).as_posix())  # FuseSoC expressions reject backslashes
_CORE = f"""\
CAPI=2:
name: ::toy:0
filesets:
  rtl:
    files:
      - rtl/top.v: {{file_type: verilogSource}}
      - inc/defs.vh: {{file_type: verilogSource, is_include_file: true, include_path: inc}}
      - rtl/data.hex: {{file_type: user, copyto: data.hex}}
generate: {{gen1: {{generator: gen}}}}
generators: {{gen: {{interpreter: {_PYTHON}, command: probe.py}}}}
scripts: {{hook: {{cmd: [{_PYTHON}, PROBE]}}}}
targets:
  default: {{default_tool: icarus, filesets: [rtl], generate: [gen1], hooks: {{pre_build: [hook]}}, toplevel: top}}
  plain: {{default_tool: icarus, filesets: [rtl], toplevel: top}}
  tool_verilator: {{default_tool: verilator, filesets: [rtl], toplevel: top, tools: {{verilator: {{verilator_options: [--coverage, -Wall]}}}}}}
  flow_verilator: {{flow: sim, filesets: [rtl], toplevel: top, flow_options: {{tool: verilator, verilator_options: [--coverage, -Wall]}}}}
  tool_icarus: {{default_tool: icarus, filesets: [rtl], toplevel: top, tools: {{icarus: {{iverilog_options: [-g2012]}}}}}}
  flow_icarus: {{flow: sim, filesets: [rtl], toplevel: top, flow_options: {{tool: icarus, iverilog_options: [-g2012]}}}}
"""
_PROBE = """\
import os, pathlib, sys, yaml; root = os.environ.get('FILES_ROOT') or yaml.safe_load(open(sys.argv[1]))['files_root']
pathlib.Path('hook.txt' if 'FILES_ROOT' in os.environ else 'files_root.txt').write_text(root)
"""
_FILES = {"rtl/top.v": "module top;\n", "inc/defs.vh": "`define W 8\n", "rtl/data.hex": "ab\n"}


class Project(NamedTuple):
    tmp: Path
    root: Path
    cores: Path

    def fusesoc(
        self, *args: str, launched: bool = True, option_patch: object = None
    ) -> subprocess.CompletedProcess[str]:
        launcher = import_module("booley.fusesoc.launcher")  # absent before the change
        extra = {} if option_patch is None else {"option_patch": option_patch}
        cmd = launcher.launcher_command(
            stealth_core_root=self.cores, project_root=self.root, **extra
        )
        # Without the roots the launcher is plain FuseSoC, loading simplesat on 3.15 (#7146).
        base = cmd if launched else launcher.launcher_command()
        config = ["--config", str(self.tmp / "fusesoc.conf"), "--cores-root", str(self.cores)]
        command = [*base, *config, "run", "--build-root", "build", *args, "::toy:0"]
        return run_bounded_child(command, cwd=self.tmp)


@pytest.fixture(params=["plain", "linked-cores", "relocated"])
def project(tmp_path: Path, request: pytest.FixtureRequest) -> Project:
    root, core_root = tmp_path / "proj", tmp_path / "proj" / ".booley" / "cores"
    for name, text in {**_FILES, "probe.py": _PROBE}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text.encode())
    if request.param == "relocated":
        core_root = tmp_path / "elsewhere" / "cores"
    elif request.param == "linked-cores":
        (root / ".booley").mkdir(parents=True)
        (tmp_path / "real-cores").mkdir(parents=True)
        symlink_or_skip(core_root, tmp_path / "real-cores", target_is_directory=True)
    core_root.mkdir(parents=True, exist_ok=True)
    (core_root / "toy.core").write_bytes(
        _CORE.replace("PROBE", (root / "probe.py").as_posix()).encode()
    )
    (tmp_path / "fusesoc.conf").write_bytes(f"[main]\ncache_root = {tmp_path / 'c'}\n".encode())
    return Project(tmp_path, root, core_root)


@pytest.mark.parametrize("extra", [[], ["--no-export"]], ids=["export", "no-export"])
def test_launcher_resolves_a_stealth_core_in_place(
    project: Project, extra: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    toolbin = project.tmp / "toolbin"
    PathToolFake.install(toolbin, "iverilog" if os.name == "nt" else "make", monkeypatch).answer()
    if os.name == "nt":  # CreateProcess skips make.cmd, so the real make runs: fake its compiler
        (toolbin / "iverilog").write_bytes(b"#!/bin/sh\nexit 0\n")  # for make's sh
    result = project.fusesoc("--build", "--target", "default", *extra)
    assert result.returncode == 0, result.stderr
    work, real = project.tmp / "build/toy_0/default-icarus", project.root.resolve()
    files = yaml.safe_load(next(work.glob("*.eda.yml")).read_bytes())["files"]
    names = [f["name"] for f in files]
    if not extra:
        assert "src/toy_0/rtl/top.v" in [Path(n).as_posix() for n in names]
        assert (work / "src/toy_0/rtl/top.v").read_bytes() == (real / "rtl/top.v").read_bytes()
    else:
        assert {real / "rtl/top.v", real / "inc/defs.vh"} <= {(work / n).resolve() for n in names}
        incs = {(work / f["include_path"]).resolve() for f in files if "include_path" in f}
        assert incs == {real / "inc"}
    assert (work / "data.hex").read_bytes() == (real / "rtl/data.hex").read_bytes()
    assert [Path(p.read_text()) for p in work.rglob("files_root.txt")] == [real]
    expected = real if extra else (work / "src/toy_0").resolve()
    assert (work / (work / "hook.txt").read_text()).resolve() == expected


def test_fusesoc_without_the_launcher_cannot_find_stealth_core_files(project: Project) -> None:
    stderr = project.fusesoc("--setup", "--target", "plain", launched=False).stderr
    assert "Cannot find rtl/top.v" in stderr, "the launcher may be obsolete (ADR 0099)"


def test_core_database_roots_only_local_stealth_cores(tmp_path: Path) -> None:
    project, core_root, ip, out = (tmp_path / n for n in ("proj", "proj/cores", "proj/ip", "out"))
    for place in (core_root, ip, out):
        place.mkdir(parents=True)
    symlink_or_skip(core_root / "vendor", out, target_is_directory=True)  # leads outside the root
    provider = "provider: {name: github, user: a, repo: b, version: v}\n"
    spelled = Path(str(core_root).swapcase())
    for path in (core_root / "toy", core_root / "prov", ip / "native", out / "linked", ip / "toy"):
        text = f"CAPI=2:\nname: ::{path.name}:0\n" + (provider if path.name == "prov" else "")
        path.with_suffix(".core").write_bytes(text.encode())
    retired = ip / ".booley-projected-retired.core"  # a copy older versions left
    retired.write_bytes(b"CAPI=2:\n# Booley stealth core projection: x\nname: ::retired:0\n")
    (ip / ".booley-projected-user.core").write_bytes(b"CAPI=2:\nname: ::user:0\n")  # not a copy
    (tmp_path / "fusesoc.conf").write_bytes(f"[main]\ncache_root = {tmp_path / 'c'}\n".encode())
    manager = CoreManager(Config(str(tmp_path / "fusesoc.conf")))
    manager.db = import_module("booley.fusesoc.launcher").StealthCoreDB(
        stealth_core_root=spelled if spelled.exists() else core_root, project_root=project
    )
    for place in (core_root, ip):
        manager.add_library(Library(place.name, str(place)), [])
    cores = manager.get_cores()
    toy = cores["::toy:0"]
    assert (Path(toy.files_root), Path(toy.core_root)) == (project.resolve(), core_root)
    assert (
        Path(toy.core_file).parent == core_root
    )  # not replaced by ``ip/toy.core``, scanned later
    assert "::retired:0" not in cores
    assert "::user:0" in cores
    assert Path(cores["::prov:0"].files_root) == tmp_path / "c" / "prov_0"
    assert Path(cores["::native:0"].files_root) == ip
    assert Path(cores["::linked:0"].files_root) == core_root / "vendor"


def test_fusesoc_is_the_pinned_version() -> None:
    launcher, v = import_module("booley.fusesoc.launcher"), version("fusesoc")
    assert v == "2.4.7", f"FuseSoC {v}: re-check {launcher.LAUNCHER.name} (ADR 0099)"


def test_main_roots_the_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "fusesoc.main", SimpleNamespace(main=lambda: None))
    monkeypatch.setattr(coremanager, "CoreDB", coremanager.CoreDB)
    monkeypatch.setattr(sys, "argv", sys.argv)
    launcher = import_module("booley.fusesoc.launcher")
    launcher.main(["--stealth-core-root=.", f"--project-root={tmp_path}", "run"])
    assert sys.argv == ["fusesoc", "run"] and coremanager.CoreDB is not launcher.CoreDB


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("project", ["plain"], indirect=True)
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


@pytest.mark.parametrize(
    "argument", ["--stealth-core-root=.", '--option-patch={"add_options":{}}'], ids=["lone", "bad"]
)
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
