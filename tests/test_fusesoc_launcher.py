"""FuseSoC's launcher roots Stealth core filesets at the Project Root (ADR 0099, #6322)."""

from __future__ import annotations

import importlib.metadata
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml
from fusesoc.config import Config
from fusesoc.coremanager import CoreManager
from fusesoc.library import Library

from tests.conftest import symlink_or_skip
from tests.path_tool_fake import PathToolFake
from tests.subprocess_budget import run_bounded_child

_CORE = f"""\
CAPI=2:
name: ::toy:0
filesets:
  rtl:
    files:
      - rtl/top.v: {{file_type: verilogSource}}
      - inc/defs.vh: {{file_type: verilogSource, is_include_file: true, include_path: inc}}
      - rtl/data.hex: {{file_type: user, copyto: data.hex}}
generate:
  gen1: {{generator: gen}}
generators:
  gen: {{interpreter: {sys.executable!r}, command: probe.py}}
scripts:
  hook: {{cmd: [{sys.executable!r}, PROBE]}}
targets:
  default:
    default_tool: icarus
    filesets: [rtl]
    generate: [gen1]
    hooks: {{pre_build: [hook]}}
    toplevel: top
  plain: {{default_tool: icarus, filesets: [rtl], toplevel: top}}
"""
_FILES = {
    "rtl/top.v": "module top; endmodule\n",
    "inc/defs.vh": "`define W 8\n",
    "rtl/data.hex": "deadbeef\n",
    "probe.py": (
        "import os, pathlib, sys, yaml\n"
        "root = os.environ.get('FILES_ROOT') or yaml.safe_load(open(sys.argv[1]))['files_root']\n"
        "pathlib.Path('hook.txt' if 'FILES_ROOT' in os.environ else 'files_root.txt').write_text(root)\n"
    ),
}


class Project(NamedTuple):
    tmp: Path
    root: Path
    core_root: Path

    def fusesoc(self, *args: str, launched: bool = True) -> subprocess.CompletedProcess[str]:
        from booley.fusesoc.launcher import launcher_command

        launcher = launcher_command(stealth_core_root=self.core_root, project_root=self.root)
        base = launcher if launched else [sys.executable, "-P", "-m", "fusesoc.main"]
        command = [*base, "--config", str(self.tmp / "fusesoc.conf")]
        command += ["--cores-root", str(self.core_root), "run", "--build-root", "build", *args]
        return run_bounded_child([*command, "::toy:0"], cwd=self.tmp)


@pytest.fixture(params=["plain", "symlinked", "relocated"])
def project(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Project:
    monkeypatch.delenv("FUSESOC_CORES", raising=False)
    root, core_root = tmp_path / "proj", tmp_path / "proj" / ".booley" / "cores"
    for name, text in _FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text.encode())
    if request.param == "relocated":
        core_root = tmp_path / "elsewhere" / "cores"
    elif request.param == "symlinked":
        (tmp_path / "real" / "cores").mkdir(parents=True)
        symlink_or_skip(root / ".booley", tmp_path / "real", target_is_directory=True)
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
    PathToolFake.install(project.tmp / "toolbin", "make", monkeypatch).answer()
    result = project.fusesoc("--build", "--target", "default", *extra)
    assert result.returncode == 0, result.stderr
    work, real = project.tmp / "build/toy_0/default-icarus", project.root.resolve()
    (edam_file,) = work.glob("*.eda.yml")
    files = yaml.safe_load(edam_file.read_bytes())["files"]
    names = [f["name"] for f in files]
    if not extra:
        assert "src/toy_0/rtl/top.v" in names
        assert (work / "src/toy_0/rtl/top.v").read_bytes() == (real / "rtl/top.v").read_bytes()
    else:
        assert {real / "rtl/top.v", real / "inc/defs.vh"} <= {(work / n).resolve() for n in names}
        include = next(f["include_path"] for f in files if "include_path" in f)
        assert (work / include).resolve() == real / "inc"
    assert "data.hex" in names
    assert (work / "data.hex").read_bytes() == (real / "rtl/data.hex").read_bytes()
    assert [Path(p.read_text()) for p in work.rglob("files_root.txt")] == [real]
    hook_root = (work / (work / "hook.txt").read_text()).resolve()
    assert hook_root == ((work / "src/toy_0").resolve() if not extra else real)


def test_fusesoc_without_the_launcher_cannot_find_stealth_core_files(project: Project) -> None:
    result = project.fusesoc("--setup", "--target", "plain", launched=False)
    assert "Cannot find rtl/top.v" in result.stderr, (
        "FuseSoC resolved a Stealth core without the launcher's rule: the launcher may no "
        "longer be needed (ADR 0099)"
    )


@pytest.mark.parametrize("swap", [False, True], ids=["exact", "swapped-case"])
def test_core_database_roots_only_local_stealth_cores(tmp_path: Path, swap: bool) -> None:
    from booley.fusesoc.launcher import StealthCoreDB

    project, core_root = tmp_path / "proj", tmp_path / "proj" / "cores"
    ip = project / "ip"
    for place in (core_root, ip):
        place.mkdir(parents=True)
    swapped = Path(str(core_root).swapcase() if swap else core_root)
    if not swapped.exists():
        pytest.skip("case-sensitive file system")
    provider = "provider: {name: github, user: acme, repo: demo, version: v1}\n"
    for path, extra in (
        (core_root / "toy", ""),
        (core_root / "prov", provider),
        (ip / "native", ""),
    ):
        path.with_suffix(".core").write_bytes(f"CAPI=2:\nname: ::{path.name}:0\n{extra}".encode())
    (tmp_path / "fusesoc.conf").write_bytes(f"[main]\ncache_root = {tmp_path / 'c'}\n".encode())
    manager = CoreManager(Config(str(tmp_path / "fusesoc.conf")))
    manager.db = StealthCoreDB(stealth_core_root=swapped, project_root=project)
    for place in (core_root, ip):
        manager.add_library(Library(place.name, str(place)), [])
    cores = manager.get_cores()
    toy = cores["::toy:0"]
    assert (Path(toy.files_root), Path(toy.core_root)) == (project.resolve(), core_root)
    assert Path(cores["::prov:0"].files_root) == tmp_path / "c" / "prov_0"
    assert Path(cores["::native:0"].files_root) == ip


def test_fusesoc_is_the_pinned_version() -> None:
    from booley.fusesoc import launcher

    assert importlib.metadata.version("fusesoc") == "2.4.7", (
        "FuseSoC is no longer 2.4.7: re-check the launcher's CoreDB patch "
        f"({launcher.LAUNCHER.name}, ADR 0099) against the new version"
    )
