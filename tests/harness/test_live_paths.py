"""Absolute paths into a live root are found in the spellings tools and configs use."""

import os
from pathlib import Path

import pytest

from booley.measurement.live_paths import LiveRoot, input_findings

# The runner runs only in the POSIX Sandbox; the cases spell POSIX paths.
pytestmark = pytest.mark.skipif(os.name != "posix", reason="live roots are POSIX Sandbox paths")


def scan(tmp_path: Path, name: str, text: str, root: str = "live") -> tuple[list[str], Path]:
    """The findings for a checkout whose *name* holds *text*; ``{live}`` spells the live root."""
    live = (tmp_path / root).resolve()
    live.mkdir()
    path = tmp_path / "checkout" / name
    path.parent.mkdir(parents=True)
    path.write_text(text.replace("{live}", str(live)), encoding="utf-8")
    return input_findings(tmp_path / "checkout", [LiveRoot("live working tree", live)]), live


@pytest.mark.parametrize(
    "text",
    [
        "files: [{live}/rtl/top.v]",
        "-I{live}/include",
        "+incdir+{live}/include",
        'cd "{live}" && make',
        "cd {live}\\nmake",
        "true&&{live}/gen.sh",
        "x @{live}/args.f",
        "vlib ${SIM:-{live}/lib}",
        "vlib ${SIM-{live}/lib}",
        "cd sim\\n{live}/gen.sh",
        "x {live}\x00junk",  # a committed binary must not crash the scan: the path ends at NUL
    ],
)
def test_input_findings_name_an_absolute_live_path_in_each_spelling(
    tmp_path: Path, text: str
) -> None:
    findings, live = scan(tmp_path, "fusesoc.conf", text)

    assert len(findings) == 1
    assert findings[0].startswith("fusesoc.conf names ")
    assert f"inside the live working tree {live}" in findings[0]


# A legacy ``pipeline.toml`` is the Project configuration while no ``booley.toml`` exists.
@pytest.mark.parametrize("name", ["ip.core", ".booley/pipeline.toml", ".booley/metrics.toml"])
def test_input_findings_name_the_whole_path_not_the_root(tmp_path: Path, name: str) -> None:
    findings, live = scan(tmp_path, name, "files: [{live}/rtl/top.v]\n")

    assert findings == [f"{name} names {live}/rtl/top.v, inside the live working tree {live}"]


PLACEHOLDERS = ["${BUILD}", "$(pwd)", "%OUT%", "{root}", "!x!"]


@pytest.mark.parametrize(
    ("root", "text"),
    [
        # Another directory, and paths that only start with the root's spelling.
        ("live", "files: [rtl/top.v, /elsewhere/x.v, make-{live}]\n"),
        ("live", "-I{live}2/inc {live}space/x.v {live}-old\n"),
        # ``work`` is the usual HDL library directory: after a placeholder it is relative to it.
        ("work", "".join(f"vlib {spelling}{{live}}\n" for spelling in PLACEHOLDERS)),
    ],
)
def test_input_findings_ignore_paths_outside_every_live_root(
    tmp_path: Path, root: str, text: str
) -> None:
    assert scan(tmp_path, "ip.core", text, root)[0] == []


@pytest.mark.parametrize("root", ["my proj", "a+b"])
def test_input_findings_match_a_live_root_spelled_with_a_delimiter(
    tmp_path: Path, root: str
) -> None:
    text = 'cmd = "make -I{live}/inc"\nlib = "${SIM-{live}/lib}"\n'
    findings, _ = scan(tmp_path, "booley.toml", text, root)

    assert len(findings) == 2
    assert all(finding.startswith("booley.toml names ") for finding in findings)
