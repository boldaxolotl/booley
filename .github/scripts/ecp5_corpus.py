#!/usr/bin/env python3
"""Compare Booley's nextpnr builds of the parity corpus with their native golden builds.

Each ECP5 or iCE40 project of ``tests/ecp5_corpus/corpus.toml`` is fetched at its pinned
commits and built in the Sandbox Image by this checkout's ``fpga`` Flow. ``--refresh`` also
runs the project's ``native.sh`` there and stores its nextpnr report as the golden copy before
comparing.
"""

from __future__ import annotations

import argparse
import difflib
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

_REPOSITORY = Path(__file__).resolve().parents[2]
_CORPUS = _REPOSITORY / "tests" / "ecp5_corpus"
_RETRY = _REPOSITORY / ".github" / "scripts" / "retry.sh"
_CONFIG = b'[flows.fpga]\n\n[features]\nenable = ["fpga-nextpnr"]\n'
# How far a ``band`` project may be from its golden, as a share of the golden value.
_USED_BAND = 0.02
_FMAX_BAND = 0.10
# Seconds. The container stops its own build: killing the docker client would leave it running.
_BUILD_LIMIT = 900
_FETCH_LIMIT = 600
# Run in the container. .booley/build is private to the image's user, so copy the results out.
_BUILD = """\
set -e
python3 -m booley.flows.fpga --target "$1" --project /work --report-dir /work/reports
cd /work/.booley/build/edalize/fpga
cp "$1/report.json" "$1/versions.txt" /work/
[ "$2" = refresh ] || exit 0
mkdir native
cd native
SRC=$(echo ../"$1"-fusesoc/*/"$1"/src/*) sh /work/native.sh
cp report.json /work/golden-report.json
{ yosys -V; "$3" --version; } > /work/golden-versions.txt 2>&1
"""

Report = dict[str, Any]


def _fetch(upstream: dict[str, Any], clone: Path, project: Path) -> None:
    """Copy the listed files of one pinned commit, byte for byte, below *project*."""
    clone.mkdir()
    git = ["git", "-C", str(clone)]
    subprocess.run([*git, "init", "-q"], check=True, timeout=_FETCH_LIMIT)
    fetch = [*git, "fetch", "-q", "--depth", "1", upstream["repository"], upstream["ref"]]
    subprocess.run(["bash", str(_RETRY), *fetch], check=True, timeout=_FETCH_LIMIT)
    for name in upstream["paths"]:
        # ``show`` reads the commit itself: no checkout, so no symlink or line-end conversion.
        blob = subprocess.run(
            [*git, "show", f"FETCH_HEAD:{name}"],
            check=True,
            capture_output=True,
            timeout=_FETCH_LIMIT,
        )
        target = project / upstream["into"] / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob.stdout)


def _stage(entry: dict[str, Any], source: Path, work: Path) -> Path:
    """Make a new Booley Project for *entry* in *work*."""
    project = work / entry["name"]
    shutil.copytree(source, project, ignore=shutil.ignore_patterns("golden"))
    for index, upstream in enumerate(entry["upstream"]):
        _fetch(upstream, work / f"{entry['name']}.upstream{index}", project)
    config = project / ".booley" / "config" / "booley.toml"
    config.parent.mkdir(parents=True)
    config.write_bytes(_CONFIG)
    # The image runs as another user than the one that made these directories.
    for directory in (project, *(path for path in project.rglob("*") if path.is_dir())):
        directory.chmod(0o777)
    return project


def _build(image: str, project: Path, entry: dict[str, Any], *, refresh: bool) -> tuple[int, str]:
    command = ["docker", "run", "--rm", "--init", "--network", "none"]
    command += ["-v", f"{project}:/work", "-v", f"{_REPOSITORY / 'src'}:/bsrc:ro"]
    command += ["-e", "PYTHONPATH=/bsrc", image, "timeout", str(_BUILD_LIMIT)]
    command += ["bash", "-c", _BUILD, "build", entry["target"]]
    command += ["refresh" if refresh else "compare", f"nextpnr-{entry['family']}"]
    run = subprocess.run(
        command,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        errors="replace",
        timeout=_BUILD_LIMIT + 60,
    )
    return run.returncode, run.stdout


def _within(value: float, golden: float, band: float) -> bool:
    return abs(value - golden) <= band * golden


def _matches(golden: Report, report: Report, comparison: str) -> bool:
    if comparison == "exact":
        return golden == report
    if comparison != "band":
        raise ValueError(f"unknown comparison {comparison!r}: use exact or band")
    bels, clocks = golden["utilization"], golden["fmax"]
    if bels.keys() != report["utilization"].keys() or clocks.keys() != report["fmax"].keys():
        return False
    return all(
        report["utilization"][name]["available"] == bel["available"]
        and _within(report["utilization"][name]["used"], bel["used"], _USED_BAND)
        for name, bel in bels.items()
    ) and all(
        report["fmax"][name]["constraint"] == clock["constraint"]
        and _within(report["fmax"][name]["achieved"], clock["achieved"], _FMAX_BAND)
        for name, clock in clocks.items()
    )


def _summary(report: Report, versions: str) -> list[str]:
    lines = versions.splitlines()
    lines += [
        f"{name} {bel['used']}"
        for name, bel in sorted(report["utilization"].items())
        if bel["used"]
    ]
    lines += [
        f"clock {name}: {clock['achieved']:.3f} MHz (constraint {clock['constraint']:.3f} MHz)"
        for name, clock in sorted(report["fmax"].items())
    ]
    return lines


def _read(report: Path, versions: Path) -> tuple[Report, str, list[str]]:
    data: Report = json.loads(report.read_text(encoding="utf-8"))
    tools = versions.read_text(encoding="utf-8").strip()
    if not (data["utilization"] and data["fmax"] and tools):
        raise ValueError(f"nothing to compare: empty report or tool versions in {report.parent}")
    return data, tools, _summary(data, tools)


def _diff(golden: list[str], booley: list[str]) -> str:
    return "\n".join(difflib.unified_diff(golden, booley, "golden", "booley", lineterm=""))


def _check(entry: dict[str, Any], args: argparse.Namespace, work: Path) -> bool:
    """Build one project; return whether it matches its golden copy."""
    name, source = entry["name"], args.corpus / entry["name"]
    golden_report = source / "golden" / "report.json"
    golden_versions = source / "golden" / "versions.txt"
    project = _stage(entry, source, work)
    code, output = _build(args.image, project, entry, refresh=args.refresh)
    if code != 0:
        stage = "native build" if (project / "report.json").is_file() else "Flow"
        print(f"{name}: FAIL")
        golden_lines = _read(golden_report, golden_versions)[2] if golden_report.is_file() else []
        print(_diff(golden_lines, [f"no report: the {stage} failed (exit {code})"]))
        print("\n".join(output.splitlines()[-30:]))
        return False
    if args.refresh:
        golden_report.parent.mkdir(exist_ok=True)
        golden_report.write_bytes((project / "golden-report.json").read_bytes())
        golden_versions.write_bytes((project / "golden-versions.txt").read_bytes())
    golden, golden_tools, golden_lines = _read(golden_report, golden_versions)
    report, tools, lines = _read(project / "report.json", project / "versions.txt")
    if golden_tools != tools:
        print("the tool versions differ from the golden's: refresh the goldens")
    if _matches(golden, report, entry["comparison"]) and golden_tools == tools:
        print(f"{name}: OK ({entry['comparison']})")
        return True
    print(f"{name}: FAIL ({entry['comparison']})")
    print(_diff(golden_lines, lines) or "the summaries are equal; the reports differ elsewhere")
    whole = [json.dumps(data, indent=2, sort_keys=True).splitlines() for data in (golden, report)]
    (project / "report.diff").write_text(_diff(*whole) + "\n", encoding="utf-8", newline="\n")
    print(f"whole reports: {project / 'report.diff'}")
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Sandbox Image to build in")
    parser.add_argument("--refresh", action="store_true", help="store new golden copies")
    parser.add_argument("--work-dir", type=Path, help="keeps the Projects and report.diff files")
    parser.add_argument("--corpus", type=Path, default=_CORPUS)
    parser.add_argument("projects", nargs="*", help="default: every project")
    args = parser.parse_args(argv)
    corpus = tomllib.loads((args.corpus / "corpus.toml").read_text(encoding="utf-8"))
    entries = {entry["name"]: entry for entry in corpus["project"]}
    if unknown := sorted(set(args.projects) - entries.keys()):
        parser.error(f"unknown project: {', '.join(unknown)}")
    work = (args.work_dir or Path(tempfile.mkdtemp(prefix="ecp5-corpus-"))).resolve()
    work.mkdir(parents=True, exist_ok=True)
    failed: list[str] = []
    for name in args.projects or entries:
        try:
            passed = _check(entries[name], args, work)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"{name}: FAIL\n{error}")
            passed = False
        if not passed:
            failed.append(name)
        sys.stdout.flush()
    if failed:
        print(f"failed: {', '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
