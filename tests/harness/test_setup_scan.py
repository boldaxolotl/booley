"""``booley setup scan``: Project Setup candidates from a Git repository's files."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from tests.git_support import commit_files, git, repository
from tests.harness.booley_cli_support import run_booley

_MIB = 1024 * 1024
_OVERSIZE = _MIB + 1


def _oversized(head: str) -> str:
    return head + "#" * (_OVERSIZE - len(head))


_MAKEFILE_SV: dict[str, str | None] = {
    ".gitignore": "out/\n",
    "rtl/top.sv": "module top; endmodule\n",
    "rtl/pkg.sv": "package pkg; endpackage\n",
    "rtl/defs.svh": "`define W 8\n",
    "rtl.f": "+incdir+rtl\n// sources\nrtl/pkg.sv\nrtl/top.sv\n",
    "Makefile": (
        "sim:\n"
        "\tverilator --binary --top-module tb -f rtl.f\n"
        "\tiverilog -g2012 -Itb -s tb -o sim.vvp rtl/top.sv tb/tb.sv\n"
    ),
    "notes.txt": "run verilator by hand\n",
    "big.mk": _oversized("yosys\n"),
}

_FUSESOC_CORE: dict[str, str | None] = {
    ".gitignore": "vendor/\n",
    "top.core": (
        "CAPI=2:\n"
        "name: ::top:0\n"
        "filesets:\n"
        "  rtl:\n"
        "    files:\n"
        "      - top.sv: {include_path: inc}\n"
        "    file_type: systemVerilogSource\n"
        "targets:\n"
        "  default:\n"
        "    filesets: [rtl]\n"
        "    toplevel: top\n"
        "  sim:\n"
        "    flow: sim\n"
        "    flow_options: {tool: icarus}\n"
        "    filesets: [rtl]\n"
        "    toplevel: tb\n"
    ),
    "top.sv": "module top; endmodule\n",
    "broken.core": "CAPI=2:\nname: [\n",
    "huge.core": _oversized("CAPI=2:\nname: ::huge:0\n"),
}

_NATIVE_SYNTHESIS: dict[str, str | None] = {
    "rtl/top.sv": "module top; endmodule\n",
    "Makefile": (
        'synth:\n\tyosys -p "synth -top top" rtl/top.sv\n\tvivado -mode batch -source syn.tcl\n'
    ),
    "syn.tcl": "synth_design -top top -part xc7a35t\n",
    "flow/synth.py": 'import subprocess\n\nsubprocess.run(["yosys", "-s", "syn.ys"])\n',
    # Quoted arguments, and scripts that synthesize without naming their tool.
    "flow/quoted.sh": """verilator --top-module "tb" -I'inc' +incdir+"a+b"\n""",
    "flow/args.py": 'cmd = ["verilator", "-I", "rtl"]\n',
    "syn.ys": "# synth later\nread_verilog rtl/top.sv; synth_xilinx\n",
}

_COCOTB_PYTEST: dict[str, str | None] = {
    "requirements.txt": "# pins\ncocotb==1.8.1\npytest\n",
    "docs/requirements-dev.txt": "# nothing pinned\n-r ../requirements.txt\n",
    "pyproject.toml": '[project]\nname = "adder"\ndependencies = ["cocotb"]\n',
    "tools/pyproject.toml": "[tool.ruff]\nline-length = 99\n",
    "poetry/pyproject.toml": "[tool.poetry.dependencies]\n",
    "dotted/pyproject.toml": '\ufeffproject.name = "x"\nproject."dependencies" = []\n',
    "groups/pyproject.toml": '[dependency-groups]\ndev = ["pytest"]\n',
    "inline/pyproject.toml": 'project = { dependencies = ["cocotb"] }\n',
    "dynamic/pyproject.toml": '[project]\ndynamic = ["dependencies"]\n',
    "broken/pyproject.toml": "[project\ndependencies = [\n",
    "junk/pyproject.toml": "[project\n",
    "rtl/adder.sv": "module adder; endmodule\n",
    "tests/test_adder.py": (
        "import os\n\nimport cocotb\nimport pytest\nfrom cocotb.triggers import Timer\n"
    ),
    "tests/test_bom.py": "\ufefffrom cocotb.clock import Clock\n",
    "tests/runner.py": "from cocotb_test.simulator import run\n",
    "tests/test_list.py": "import os, cocotb.handle as h, pytest  # both\n",
}

_SV_SENTINELS: dict[str, str | None] = {
    "tb/tb_top.sv": (
        "module tb_top;\n"
        '  // $display("PASS");\n'
        "  initial begin\n"
        '    #100 $display("TIMEOUT: watchdog expired");\n'
        "    $finish;\n"
        "  end\n"
        '  initial $display("*** TEST PASSED ***");\n'
        '  final $error("TEST FAILED: %0d mismatches", errors);\n'
        '  /* $display("FAIL in a block comment");\n'
        '     $display("still a comment: FAIL"); */\n'
        '  initial x = "a // b"; // $display("PASS in a trailing comment");\n'
        r'  initial $display("\nALL_TESTS_PASSED");'
        "\n"
        '  initial $display("bypass password passive");\n'
        "endmodule\n"
    ),
    "tb/uvm_top.sv": "module uvm_top;\n  initial run_test();\nendmodule\n",
    "rtl/core.sv": (
        "module core; // the testbench calls $finish\n"
        "/* run_test() */\n"
        '  initial $display("error-free");\n'
        '  initial $display("call $finish or run_test() to stop, $readmemh(x, y)");\n'
        # Unterminated and full of escaped quotes: scanned once, not once per quote.
        '  initial $display("' + '\\"' * 100_000 + "\n"
        "endmodule\n"
    ),
}

_SUBMODULES_FIRMWARE: dict[str, str | None] = {
    ".gitmodules": (
        '[submodule "riscv-tests"]\n'
        "\tpath = vendor/riscv-tests\n"
        "\turl = https://example.invalid/riscv-tests.git\n"
        '[submodule "fpu"]\n'
        '\tpath = "vendor/fpu" # pinned\n'
        "\turl = https://example.invalid/fpu.git\n"
    ),
    "firmware/start.S": "nop\n",
    "firmware/main.c": "int main(void) { return 0; }\n",
    "rtl/rom.sv": (
        "module rom;\n"
        "  logic [31:0] mem[4], boot[4];\n"
        '  initial $readmemh("firmware/firmware.hex", mem);\n'
        "  initial $readmemb(\n"
        '    "rom/boot.mem", boot);\n'
        '  // initial $readmemh("old.hex", mem);\n'
        '  initial $readmemh({`DIR, "data.hex"}, mem);\n'
        "endmodule\n"
    ),
    "docs/sw/notes.md": "software notes\n",
    "sw/rom/x.c": "int x;\n",
    "rtl/nested.sv": (
        '  initial $readmemh($sformatf("%s/a,).hex", get_root()), mem);\n'
        "  initial $readmemh(mem_file);\n"
        "  initial $readmemh(broken(, mem;\n"
    ),
}

# Files written after the commit: untracked ones count, ignored ones do not.
_UNCOMMITTED = {
    "makefile-sv": {"tb/tb.sv": "module tb; endmodule\n", "out/gen.mk": "yosys\n"},
    "fusesoc-core": {"vendor/ip.core": "CAPI=2:\nname: [\n"},
    "native-synthesis": {},
    "cocotb-pytest": {},
    "sv-sentinels": {},
    "submodules-firmware": {},
}


def _document(**found: object) -> dict[str, object]:
    empty: dict[str, object] = {
        "cores": [],
        "unreadable_cores": [],
        "filelists": [],
        "include_dirs": [],
        "hdl_sources": {},
        "eda_tools": [],
        "native_synthesis": [],
        "toplevels": [],
        "skipped": [],
        "testbenches": [],
        "sentinels": [],
        "python_requirements": [],
        "submodules": [],
        "firmware": [],
    }
    return {**empty, **found}


def _tool(tool: str, path: str, line: int) -> dict[str, object]:
    return {"tool": tool, "path": path, "line": line}


def _top(name: str, source: str, path: str, line: int) -> dict[str, object]:
    return {"name": name, "source": source, "path": path, "line": line}


def _testbench(flavor: str, path: str, line: int) -> dict[str, object]:
    return {"flavor": flavor, "path": path, "line": line}


def _sentinel(kind: str, text: str, line: int) -> dict[str, object]:
    return {"kind": kind, "text": text, "path": "tb/tb_top.sv", "line": line}


def _firmware(name: str, source: str, path: str, line: int) -> dict[str, object]:
    return {"name": name, "source": source, "path": path, "line": line}


_CASES = {
    "makefile-sv": (
        _MAKEFILE_SV,
        _document(
            filelists=[{"path": "rtl.f", "line": 3, "entries": 2}],
            include_dirs=[
                {"dir": "tb", "path": "Makefile", "line": 3},
                {"dir": "rtl", "path": "rtl.f", "line": 1},
            ],
            hdl_sources={".sv": 3, ".svh": 1},
            eda_tools=[_tool("verilator", "Makefile", 2), _tool("iverilog", "Makefile", 3)],
            toplevels=[_top("tb", "--top-module", "Makefile", 2), _top("tb", "-s", "Makefile", 3)],
            skipped=[{"path": "big.mk", "bytes": _OVERSIZE}],
        ),
    ),
    "fusesoc-core": (
        _FUSESOC_CORE,
        _document(
            cores=[
                {
                    "path": "top.core",
                    "line": 2,
                    "vlnv": "::top:0",
                    "targets": [
                        {"name": "default", "line": 9, "flow": None, "tool": None}
                        | {"toplevel": "top"},
                        {"name": "sim", "line": 12, "flow": "sim", "tool": "icarus"}
                        | {"toplevel": "tb"},
                    ],
                    "filesets": [{"name": "rtl", "line": 4, "files": 1}],
                }
            ],
            unreadable_cores=[{"path": "broken.core", "error": mock.ANY}],
            include_dirs=[{"dir": "inc", "path": "top.core", "line": 4}],
            hdl_sources={".sv": 1},
            toplevels=[_top("top", "core", "top.core", 9), _top("tb", "core", "top.core", 12)],
            skipped=[{"path": "huge.core", "bytes": _OVERSIZE}],
        ),
    ),
    "native-synthesis": (
        _NATIVE_SYNTHESIS,
        _document(
            include_dirs=[
                {"dir": directory, "path": "flow/quoted.sh", "line": 1}
                for directory in ("a", "b", "inc")
            ],
            hdl_sources={".sv": 1},
            eda_tools=[
                _tool("yosys", "Makefile", 2),
                _tool("vivado", "Makefile", 3),
                _tool("verilator", "flow/args.py", 1),
                _tool("verilator", "flow/quoted.sh", 1),
                _tool("yosys", "flow/synth.py", 3),
                _tool("synth_design", "syn.tcl", 1),
                _tool("synth_xilinx", "syn.ys", 2),
            ],
            native_synthesis=[
                _tool("yosys", "Makefile", 2),
                _tool("vivado", "Makefile", 3),
                _tool("yosys", "flow/synth.py", 3),
                _tool("synth_design", "syn.tcl", 1),
                _tool("synth_xilinx", "syn.ys", 2),
            ],
            toplevels=[
                _top("top", "-top", "Makefile", 2),
                _top("tb", "--top-module", "flow/quoted.sh", 1),
                _top("top", "-top", "syn.tcl", 1),
            ],
        ),
    ),
    "cocotb-pytest": (
        _COCOTB_PYTEST,
        _document(
            hdl_sources={".sv": 1},
            testbenches=[
                _testbench("cocotb", "tests/test_adder.py", 3),
                _testbench("pytest", "tests/test_adder.py", 4),
                _testbench("cocotb", "tests/test_bom.py", 1),
                _testbench("cocotb", "tests/test_list.py", 1),
                _testbench("pytest", "tests/test_list.py", 1),
            ],
            python_requirements=[
                {"path": "broken/pyproject.toml", "line": 2},
                {"path": "docs/requirements-dev.txt", "line": 1},
                {"path": "dotted/pyproject.toml", "line": 2},
                {"path": "groups/pyproject.toml", "line": 1},
                {"path": "inline/pyproject.toml", "line": 1},
                {"path": "poetry/pyproject.toml", "line": 1},
                {"path": "pyproject.toml", "line": 3},
                {"path": "requirements.txt", "line": 2},
            ],
        ),
    ),
    "sv-sentinels": (
        _SV_SENTINELS,
        _document(
            hdl_sources={".sv": 3},
            testbenches=[
                _testbench("hdl", "tb/tb_top.sv", 5),
                _testbench("hdl", "tb/uvm_top.sv", 2),
            ],
            sentinels=[
                _sentinel("timeout", "TIMEOUT: watchdog expired", 4),
                _sentinel("pass", "*** TEST PASSED ***", 7),
                _sentinel("fail", "TEST FAILED: %0d mismatches", 8),
                _sentinel("pass", r"\nALL_TESTS_PASSED", 12),
            ],
        ),
    ),
    "submodules-firmware": (
        _SUBMODULES_FIRMWARE,
        _document(
            hdl_sources={".sv": 2},
            submodules=[
                {"dir": "vendor/riscv-tests", "path": ".gitmodules", "line": 2},
                {"dir": "vendor/fpu", "path": ".gitmodules", "line": 5},
            ],
            firmware=[
                _firmware("firmware", "directory", "firmware/main.c", 1),
                _firmware('$sformatf("%s/a,).hex", get_root())', "$readmemh", "rtl/nested.sv", 1),
                _firmware("firmware/firmware.hex", "$readmemh", "rtl/rom.sv", 3),
                _firmware("rom/boot.mem", "$readmemb", "rtl/rom.sv", 4),
                _firmware('{`DIR, "data.hex"}', "$readmemh", "rtl/rom.sv", 7),
                _firmware("sw", "directory", "sw/rom/x.c", 1),
            ],
        ),
    ),
}


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())


def _enabled_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature_flags, files: dict[str, str | None]
) -> Path:
    repo = repository(tmp_path / "repo")
    commit_files(repo, files)
    feature_flags.enable(repo / ".booley", "setup-command")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.chdir(repo)
    return repo


def _scan(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> dict[str, object]:
    capsys.readouterr()
    assert run_booley(monkeypatch, "setup", "scan") == 0
    document: dict[str, object] = json.loads(capsys.readouterr().out)
    return document


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_setup_scan_exists_only_while_its_flag_is_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    feature_flags,
) -> None:
    repo = repository(tmp_path / "repo")
    commit_files(repo, _MAKEFILE_SV)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.chdir(repo)

    assert run_booley(monkeypatch, "setup", "scan") == 2
    assert "invalid choice: 'setup'" in capsys.readouterr().err
    assert run_booley(monkeypatch, "--help") == 0
    assert not re.search(r"^  setup\s", capsys.readouterr().out, re.M)

    feature_flags.enable(repo / ".booley", "setup-command")
    assert _scan(monkeypatch, capsys)
    assert run_booley(monkeypatch, "--help") == 0
    assert re.search(r"^  setup\s", capsys.readouterr().out, re.M)


@pytest.mark.parametrize("case", list(_CASES))
def test_setup_scan_reports_candidates_with_evidence(
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    feature_flags,
) -> None:
    files, expected = _CASES[case]
    repo = _enabled_repository(tmp_path, monkeypatch, feature_flags, files)
    _write(repo, _UNCOMMITTED[case])
    if case == "submodules-firmware":
        # A gitlink, as Git records a submodule that is not checked out.
        gitlink = f"160000,{git(repo, 'rev-parse', 'HEAD')},vendor/riscv-tests"
        git(repo, "update-index", "--add", "--cacheinfo", gitlink)
    # From a subdirectory the scan still covers the whole repository.
    below = repo / ".booley" / "config"
    monkeypatch.setenv("BOOLEY_DIR", str(repo / ".booley"))
    monkeypatch.chdir(below)

    before = _snapshot(repo)
    assert _scan(monkeypatch, capsys) == expected
    assert _snapshot(repo) == before


def test_setup_scan_reads_inherited_and_malformed_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    feature_flags,
) -> None:
    files: dict[str, str | None] = {
        "inherit.core": (
            "CAPI=2:\n"
            "base: &base\n"
            "  lint: {toplevel: [a, b], default_tool: verilator}\n"
            "targets:\n"
            "  <<: *base\n"
            "filesets: []\n"
        ),
        "bare.core": "CAPI=2:\nname:\t::bare:0\ntargets: []\n",
        "Makefile": "TOPLEVEL ?= $(DUT) # default\nx:\n\tvcs +incdir+a+b -top\n",
        "old.f": "# only options\n-sverilog\n",
    }
    repo = _enabled_repository(tmp_path, monkeypatch, feature_flags, files)
    (repo / "latin.sh").write_bytes(b"# caf\xe9\nverilator --top=dut\n")
    (repo / "gone.mk").write_bytes(b"yosys\n")
    git(repo, "add", "gone.mk")
    (repo / "gone.mk").unlink()

    document = _scan(monkeypatch, capsys)

    lint = {"name": "lint", "line": 4, "flow": None, "tool": "verilator", "toplevel": "a b"}
    assert document["cores"] == [
        {"path": "bare.core", "line": 2, "vlnv": "::bare:0", "targets": [], "filesets": []},
        {"path": "inherit.core", "line": 1, "vlnv": "", "targets": [lint], "filesets": []},
    ]
    assert document["filelists"] == [{"path": "old.f", "line": 1, "entries": 0}]
    assert document["include_dirs"] == [
        {"dir": "a", "path": "Makefile", "line": 3},
        {"dir": "b", "path": "Makefile", "line": 3},
    ]
    assert document["toplevels"] == [
        _top("$(DUT)", "TOPLEVEL", "Makefile", 1),
        _top("a b", "core", "inherit.core", 4),
        _top("dut", "--top", "latin.sh", 2),
    ]
    assert document["eda_tools"] == [
        _tool("vcs", "Makefile", 3),
        _tool("verilator", "latin.sh", 2),
    ]


def test_setup_scan_lists_an_unreadable_file_as_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    feature_flags,
) -> None:
    repo = _enabled_repository(tmp_path, monkeypatch, feature_flags, {"a.mk": "yosys\n"})
    (repo / "a.mk").chmod(0)
    try:
        (repo / "a.mk").read_bytes()
    except PermissionError:
        pass
    else:
        pytest.skip("this file system or user reads a file whose mode denies it")

    document = _scan(monkeypatch, capsys)

    assert document["skipped"] == [{"path": "a.mk", "bytes": 6}]
    assert document["eda_tools"] == []


def test_setup_scan_survives_files_changing_while_it_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    feature_flags,
) -> None:
    files: dict[str, str | None] = {"gone.mk": "yosys\n", "grown.mk": "yosys\n"}
    _enabled_repository(tmp_path, monkeypatch, feature_flags, files)
    real_open = Path.open

    def changing_open(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if mode == "rb" and path.name == "gone.mk":
            path.unlink()
        if mode == "rb" and path.name == "grown.mk":
            with real_open(path, "wb") as handle:
                handle.write(b"#" * (2 * _OVERSIZE))
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", changing_open)

    document = _scan(monkeypatch, capsys)

    assert document["skipped"] == [{"path": "grown.mk", "bytes": _OVERSIZE}]
    assert document["eda_tools"] == []


def test_setup_scan_does_not_follow_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    feature_flags,
) -> None:
    repo = _enabled_repository(tmp_path, monkeypatch, feature_flags, {"keep": ""})
    outside = tmp_path / "outside.mk"
    outside.write_bytes(b"yosys\n")
    try:
        (repo / "link.mk").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available")

    assert _scan(monkeypatch, capsys) == _document()


def test_setup_scan_reports_a_repository_git_cannot_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    feature_flags,
) -> None:
    repo = _enabled_repository(tmp_path, monkeypatch, feature_flags, {"a.mk": "yosys\n"})
    (repo / ".git" / "index").write_bytes(b"not an index")
    capsys.readouterr()

    assert run_booley(monkeypatch, "setup", "scan") == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot list the files" in captured.err


def test_setup_scan_outside_a_git_repository_fails_clearly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    feature_flags,
) -> None:
    feature_flags.enable(tmp_path / ".booley", "setup-command")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.chdir(tmp_path)

    assert run_booley(monkeypatch, "setup", "scan") == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "needs a Git repository" in captured.err
    assert f"{tmp_path.resolve()} is not inside one" in captured.err
