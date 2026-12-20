"""Sandbox e2e for Verible lint: ``booley.flows.lint`` run inside the image.

Covers the image's ``verible-verilog-lint``, the patched Edalize node, FuseSoC Target
resolution, Booley's warning parser, the verdict and the ``lint_report.json`` gate. Skips
without docker or the ``booley-sandbox`` image; an image without Verible fails.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from tests.docker.isolation.container_names import next_ci_container_name
from tests.fake_docker_executable import install_fake_docker
from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S, run_bounded_child
from tests.time_budget import hang_guard_s, scaled

from booley.core import doctor_selftest
from booley.harness.setup.scaffold import ScaffoldChoices, scaffold_files

_IMAGE = "booley-sandbox"

# One deliberate violation under Verible's default ruleset: a trailing space.
# (no-trailing-spaces is in the default set and is line-stable — immune to
# module/filename mapping done by the FuseSoC build-tree copy.)
_TOP_SV = (
    "module top;\n"
    "  logic clk;  \n"  # <- trailing spaces: [no-trailing-spaces]
    "endmodule\n"
)

_WAIVER = 'waive --rule=no-trailing-spaces --location=".*top\\.sv"\n'

_CORE_CLEAN_TMPL = """\
CAPI=2:
name: ::verible_e2e:0
filesets:
  rtl:
    files:
      - rtl/top.sv: {{file_type: systemVerilogSource}}
{waiver_files}
targets:
  default:
    filesets: [rtl]
  lint_style:
    flow: lint
    flow_options:
      tool: verible
    filesets: [rtl]
    toplevel: top
"""


def _run_in_sandbox(
    args: list[str],
    mounts: list[str] | None = None,
    timeout: int = SUBPROCESS_TIMEOUT_S,
    env: dict[str, str] | None = None,
):
    cmd = [shutil.which("docker"), "run", "--rm"]
    container_name = next_ci_container_name()
    if container_name:
        cmd += ["--name", container_name]
    for m in mounts or []:
        cmd += ["-v", m]
    for key, value in (env or {}).items():
        cmd += ["-e", f"{key}={value}"]
    cmd += [_IMAGE, *args]
    return run_bounded_child(cmd, timeout=timeout)


# Image-probe bound per platform: Windows uses a short probe that skips when slow
# (a deadline); POSIX only stops a hang around a legitimately slow docker call.
_IMAGE_PROBE_TIMEOUT_S = {"nt": scaled(10), "posix": 2 * hang_guard_s()}


def _require_verible_sandbox() -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker not available")
    try:
        # Unbounded child: the test handles TimeoutExpired itself to skip on Windows
        probe = subprocess.run(
            [docker, "image", "inspect", _IMAGE],
            capture_output=True,
            text=True,
            timeout=_IMAGE_PROBE_TIMEOUT_S["nt" if os.name == "nt" else "posix"],
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        if os.name != "nt":
            raise
        pytest.skip(f"Sandbox Image probe unavailable: {error}")
    if probe.returncode != 0:
        pytest.skip(f"{_IMAGE} image not built")


def _write_fixture(root: Path, *, waived: bool) -> None:
    (root / "rtl").mkdir(parents=True, exist_ok=True)
    (root / "rtl" / "top.sv").write_text(_TOP_SV, encoding="utf-8")
    waiver_files = ""
    if waived:
        (root / "lint").mkdir(exist_ok=True)
        (root / "lint" / "waivers.txt").write_text(_WAIVER, encoding="utf-8")
        waiver_files = "      - lint/waivers.txt: {file_type: veribleLintWaiver}\n"
    (root / "verible_e2e.core").write_text(
        _CORE_CLEAN_TMPL.format(waiver_files=waiver_files), encoding="utf-8"
    )


def _open_to_image_user(project: Path) -> None:
    # The image runs as UID 1000; CI may own pytest's temporary directory with another UID.
    # Open every directory of this disposable project to it (scaffolds nest `.booley/`);
    # directories an earlier run created already belong to the image user.
    for directory in [project, *(d for d in project.rglob("*") if d.is_dir())]:
        try:
            directory.chmod(directory.stat().st_mode | stat.S_IRWXO)
        except PermissionError:
            continue


def _lint(project: Path, target: str, exit_code: int) -> dict:
    """Lint *target* in the image, expect *exit_code* (0 PASS, 1 WARN); return the report."""
    _open_to_image_user(project)
    run = _run_in_sandbox(
        [
            "python3",
            "-m",
            "booley.flows.lint",
            "--target",
            target,
            "-C",
            "/work",
            "--report-dir",
            "/work/rep",
        ],
        mounts=[f"{project.as_posix()}:/work"],
    )
    combined = run.stdout + run.stderr
    assert run.returncode == exit_code, (
        f"expected exit {exit_code}, got {run.returncode}:\n{combined}"
    )
    assert f"RESULT: {'WARN' if exit_code else 'PASS'}" in combined
    return json.loads((project / "rep" / "lint_report.json").read_text(encoding="utf-8"))


@pytest.mark.slow()
def test_verible_violation_warns_then_waiver_passes(tmp_path: Path) -> None:
    _require_verible_sandbox()

    # Round 1: known violation → WARN, criterion-shaped report says failed.
    project = tmp_path / "proj"
    _write_fixture(project, waived=False)
    report = _lint(project, "lint_style", 1)
    assert report["passed"] is False
    assert any(w["rule"] == "no-trailing-spaces" for w in report["warnings"])

    # Round 2: same RTL, waiver declared in the Target's fileset → PASS.
    _write_fixture(project, waived=True)
    report = _lint(project, "lint_style", 0)
    assert report["passed"] is True
    assert report["total_warnings"] == 0


@pytest.mark.slow()
def test_default_scaffold_lint_targets_pass_and_wall_reports_unused(tmp_path: Path) -> None:
    choices = ScaffoldChoices("my_ip", "verilator", "sv", "verilator", True, None, style_lint=True)
    files = scaffold_files(choices)
    _require_verible_sandbox()
    project = tmp_path / "proj"
    for rel, content in files.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())

    report = _lint(project, "lint_my_ip,lint_my_ip_style", 0)
    assert report["passed"] is True
    assert report["eda_tools"] == {"lint_my_ip": "verilator", "lint_my_ip_style": "verible"}

    # -Wall (only on the Verilator Target) reports a signal nothing uses.
    rtl = project / "rtl" / "my_ip.sv"
    source = rtl.read_bytes().decode()
    assert "localparam logic [WIDTH-1:0] STEP = 1;\n" in source
    rtl.write_bytes(
        source.replace(
            "localparam logic [WIDTH-1:0] STEP = 1;\n",
            "localparam logic [WIDTH-1:0] STEP = 1;\n  logic spare_q;\n",
        ).encode()
    )
    report = _lint(project, "lint_my_ip,lint_my_ip_style", 1)
    unused = [w for w in report["warnings"] if w["rule"] == "UNUSEDSIGNAL"]
    assert [w["targets"] for w in unused] == [["lint_my_ip"]]


@pytest.mark.slow()
@pytest.mark.parametrize("tool", ["verilator", "verible"])
def test_builtin_lint_fixture_fails_under_both_linters(tmp_path: Path, tool: str) -> None:
    """The packaged fixture fails even when the Project tolerates warnings."""
    files = scaffold_files(
        ScaffoldChoices("my_ip", "verilator", "sv", "verilator", True, None, style_lint=True)
    )
    _require_verible_sandbox()
    project = tmp_path / "proj"
    for rel, content in files.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())
    config = project / ".booley" / "config" / "booley.toml"
    text = config.read_bytes().decode()
    assert "[flows.lint]\n" in text
    config.write_bytes(
        text.replace("[flows.lint]\n", "[flows.lint]\nwarnings_as_errors = false\n").encode()
    )
    _open_to_image_user(project)

    # This checkout's Booley, which owns the fixture, not the image's installed one.
    source = Path(__file__).resolve().parents[2] / "src"
    run = _run_in_sandbox(
        [
            "python3",
            "-m",
            "booley.flows.lint",
            "--target",
            doctor_selftest.LINT_FIXTURE_SELECTORS[tool],
            "-C",
            "/work",
            "--report-dir",
            "/work/rep",
        ],
        mounts=[f"{project.as_posix()}:/work", f"{source.as_posix()}:/bsrc:ro"],
        env={
            "PYTHONPATH": "/bsrc",
            doctor_selftest.INTERNAL_KIND_ENV: doctor_selftest.LINT_FIXTURE_KIND,
        },
    )

    combined = run.stdout + run.stderr
    assert run.returncode == 1, combined
    assert "RESULT: FAIL" in combined
    assert "syntax error" in combined


def test_sandbox_runs_use_unique_ci_container_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parallel CI can identify and clean every nested Verible container."""
    docker = install_fake_docker(tmp_path, monkeypatch, {})
    monkeypatch.setenv("BOOLEY_DOCKER_NAME_PREFIX", "booley-ci-123-1-verible")

    _run_in_sandbox(["true"])
    _run_in_sandbox(["true"])

    names = [call[call.index("--name") + 1] for call in docker.calls]
    assert len(set(names)) == 2
    assert all(name.startswith("booley-ci-123-1-verible-") for name in names)


@pytest.mark.parametrize("failure", ["timeout", "unavailable"])
@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_unavailable_image_probe_respects_platform_requirement(monkeypatch, failure, platform):
    monkeypatch.setattr(shutil, "which", lambda _name: "docker")

    def fail_probe(command, **kwargs):
        assert command == ["docker", "image", "inspect", _IMAGE]
        assert kwargs["timeout"] == _IMAGE_PROBE_TIMEOUT_S[platform]
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        raise OSError("docker unavailable")

    monkeypatch.setattr(subprocess, "run", fail_probe)
    expected = (
        pytest.skip.Exception
        if platform == "nt"
        else (subprocess.TimeoutExpired if failure == "timeout" else OSError)
    )
    with monkeypatch.context() as probe:
        probe.setattr(os, "name", platform)
        with pytest.raises(expected):
            _require_verible_sandbox()
