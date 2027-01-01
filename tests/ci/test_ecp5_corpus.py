"""The nextpnr parity corpus and the script that compares its builds (#8305)."""

from __future__ import annotations

import json
import re
import runpy
import subprocess
import tomllib
from pathlib import Path

import pytest
from tests.path_tool_fake import PathToolFake

from booley.config.feature_flags import readable_features

_ROOT = Path(__file__).parents[2]
_CORPUS = _ROOT / "tests" / "ecp5_corpus"
# The image's Flow and native build: one cell per source file the Project's core lists.
_DOCKER = """
import json, re
from pathlib import Path
project = Path(next(a for a in args if a.endswith(":/work")).removesuffix(":/work"))
cells = (project / "corpus.core").read_text().count("verilogSource")
def write(prefix, achieved, paths, versions):
    report = {"utilization": {"TRELLIS_COMB": {"available": 9, "used": cells}},
              "fmax": {"clk": {"achieved": achieved, "constraint": 50}}, "critical_paths": paths}
    (project / (prefix + "report.json")).write_text(json.dumps(report))
    (project / (prefix + "versions.txt")).write_bytes(versions)
write("", ACHIEVED, PATHS, VERSIONS)
if "refresh" in args:  # the native build: version 2 of the nextpnr the container is told to ask
    nextpnr = re.search(r"nextpnr-\\w+", " ".join(args[args.index("bash"):]))
    write("golden-", 100, [], nextpnr[0].encode() + b" 2")
"""


def _golden(achieved: float) -> dict:
    return {
        "utilization": {"TRELLIS_COMB": {"available": 9, "used": 2}},
        "fmax": {"clk": {"achieved": achieved, "constraint": 50}},
        "critical_paths": [],
    }


def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *options: str,
    family: str = "ecp5",
    comparison: str = "exact",
    sources: int = 2,
    achieved: float = 100,
    paths: tuple[str, ...] = (),
    failure: str = "",
    versions: str = "tools 1",
    stored: float = 100,
) -> int:
    """Run the script on a one-project corpus whose upstream is a local repository."""
    upstream, corpus = tmp_path / "upstream", tmp_path / "corpus"
    upstream.mkdir()
    (upstream / "top.v").write_bytes(b"module top; endmodule\n")
    git = ["git", "-C", str(upstream), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "top"]):
        subprocess.run([*git, *command], check=True)
    ref = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    (corpus / "p" / "golden").mkdir(parents=True)
    (corpus / "p" / "corpus.core").write_bytes(b"verilogSource\n" * sources)
    (corpus / "p" / "golden" / "report.json").write_text(json.dumps(_golden(stored)))
    (corpus / "p" / "golden" / "versions.txt").write_bytes(b"tools 1")
    (corpus / "corpus.toml").write_text(
        f'[[project]]\nname = "p"\nfamily = "{family}"\ntarget = "fpga_p"\n'
        f'comparison = "{comparison}"\n'
        f"[[project.upstream]]\nrepository = '{upstream.as_uri()}'\nref = '{ref}'\n"
        "into = '.'\npaths = ['top.v']\n"
    )
    docker = PathToolFake.install(tmp_path / "bin", "docker", monkeypatch)
    if failure:
        docker.answer(returncode=1, stdout=failure)
    else:
        script = _DOCKER.replace("ACHIEVED", str(achieved)).replace("PATHS", str(list(paths)))
        script = script.replace("VERSIONS", repr(versions.encode()))
        docker.answer(script=script)
    work = str(tmp_path / "work")
    main = runpy.run_path(str(_ROOT / ".github/scripts/ecp5_corpus.py"))["main"]
    return main(["--image", "img", "--work-dir", work, "--corpus", str(corpus), *options])


@pytest.mark.parametrize(
    ("build", "code", "printed"),
    [
        ({}, 0, "p: OK (exact)"),
        ({"paths": ("lut_a",)}, 1, "the reports differ elsewhere"),
        ({"sources": 1}, 1, "-TRELLIS_COMB 2\n+TRELLIS_COMB 1\n"),
        ({"failure": "ERROR: no module"}, 1, "+no report: the Flow failed (exit 1)\nERROR: no"),
        ({"comparison": "band", "achieved": 105}, 0, "p: OK (band)"),
        ({"comparison": "band", "achieved": 120}, 1, "+clock clk: 120.000 MHz"),
        ({"comparison": "band", "versions": "tools 2"}, 1, "refresh the goldens\np: FAIL"),
        ({"versions": ""}, 1, "nothing to compare"),
        ({"comparison": "Exact"}, 1, "unknown comparison 'Exact'"),
    ],
    ids=[
        "equal",
        "other-path",
        "dropped-source",
        "failed-build",
        "in-band",
        "out-of-band",
        "other-tools",
        "no-versions",
        "bad-comparison",
    ],
)
def test_run_compares_with_the_golden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    build: dict,
    code: int,
    printed: str,
) -> None:
    assert _run(tmp_path, monkeypatch, **build) == code

    assert printed in capsys.readouterr().out
    project = tmp_path / "work" / "p"
    assert "fpga-nextpnr" in readable_features(project)
    if "paths" in build:
        assert "lut_a" in (project / "report.diff").read_text(encoding="utf-8")


@pytest.mark.parametrize("family", ["ecp5", "ice40"])
def test_refresh_stores_the_native_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    family: str,
) -> None:
    build = {"family": family, "versions": f"nextpnr-{family} 2", "achieved": 120}
    assert _run(tmp_path, monkeypatch, "--refresh", stored=90, **build) == 1

    printed = capsys.readouterr().out
    assert "-clock clk: 100.000 MHz" in printed
    assert "tool versions differ" not in printed

    golden = tmp_path / "corpus" / "p" / "golden"
    assert json.loads((golden / "report.json").read_text(encoding="utf-8")) == _golden(100)
    assert (golden / "versions.txt").read_bytes() == f"nextpnr-{family} 2".encode()


def test_a_project_that_cannot_be_built_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "work" / "p").mkdir(parents=True)  # left over from an earlier run

    assert _run(tmp_path, monkeypatch) == 1

    assert "failed: p" in capsys.readouterr().err


def test_every_project_records_licence_and_provenance() -> None:
    entries = tomllib.loads((_CORPUS / "corpus.toml").read_text(encoding="utf-8"))["project"]

    assert {e["name"] for e in entries} == {p.name for p in _CORPUS.iterdir() if p.is_dir()}
    for entry in entries:
        project = _CORPUS / entry["name"]
        # The script asks this family's nextpnr for its version: it must be the Target part's.
        core = (project / "corpus.core").read_text(encoding="utf-8")
        assert entry.get("family") == ("ice40" if "part: iCE40" in core else "ecp5")
        committed = entry.get("committed", [])
        assert all(re.fullmatch(r"[0-9a-f]{40}", u["ref"]) for u in entry["upstream"])
        for source in (*entry["upstream"], *committed):
            assert source["license"] in {"MIT", "ISC", "Apache-2.0", "BSD-2-Clause"}
            assert source["license_file"]
        assert all(c["origin"] for c in committed)
        assert all((_ROOT / c["license_file"]).is_file() for c in committed)
        third_party = {
            path.relative_to(project).as_posix()
            for path in project.rglob("*")
            if path.is_file() and not path.name.startswith(("LICENSE", "COPYING"))
        } - {"corpus.core", "native.sh", "golden/report.json", "golden/versions.txt"}
        assert third_party == {c["path"] for c in committed}
