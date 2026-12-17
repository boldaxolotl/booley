"""Readiness preserves useful findings when Project files cannot be inspected or repaired."""

from pathlib import Path

import pytest

from booley.audit.diagnostic_results import Severity
from booley.harness.setup import readiness
from tests.harness.doctor_run_support import write_project


@pytest.mark.parametrize(
    ("filename", "text", "message"),
    [
        ("config/booley.toml", "[broken", "booley.toml does not parse"),
        ("config/booley.toml", None, "unsupported EDA"),
    ],
    ids=["malformed-booley-toml", "unsupported-eda"],
)
def test_project_load_fails_on_bad_configuration_and_keeps_the_directory(
    tmp_path, filename, text, message
):
    booley_dir = write_project(tmp_path)
    config = booley_dir / filename
    config.write_text(text or config.read_text() + "\n[eda.unknown]\n")
    (booley_dir / "config" / "configs.toml").write_text("[broken", encoding="utf-8")
    result = readiness.load_project(tmp_path)
    assert result.project is None
    assert result.booley_dir == booley_dir
    assert any(
        f.severity is Severity.FAIL and message in f.message for f in result.report.findings
    )
    assert [f.check_id for f in result.report.findings if "configs.toml" in f.message] == [
        "config.configs-toml-ignored"
    ]


def test_project_load_reports_unreadable_configuration(tmp_path, monkeypatch):
    booley_dir = write_project(tmp_path)
    original = Path.open

    def open_file(path, *args, **kwargs):
        if path == booley_dir / "config" / "booley.toml":
            raise PermissionError("unreadable project config")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    result = readiness.load_project(tmp_path)
    assert result.project is None
    assert any(
        f.severity is Severity.FAIL and "booley.toml unreadable" in f.message
        for f in result.report.findings
    )


def test_project_load_has_no_first_target_when_no_core_is_available(tmp_path):
    write_project(tmp_path)
    (tmp_path / "unit.core").unlink()
    result = readiness.load_project(tmp_path)
    assert result.project is not None
    assert result.project.first_target == ""


def test_guidance_read_error_retains_scope_warning_identity(tmp_path, monkeypatch):
    booley_dir = write_project(tmp_path)
    canon = booley_dir / "config" / "AGENTS.md"
    canon.write_text("booley_status\n")
    project = readiness.load_project(tmp_path).project
    assert project is not None
    original = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == canon:
            raise PermissionError("guidance denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    report = readiness.check_guidance(project)
    scope = next(f for f in report.findings if f.check_id == "guidance.session-runtime-scope")
    assert scope.severity is Severity.WARN and scope.subject == str(canon)
    assert "could not read" in scope.message


@pytest.mark.parametrize(
    "settings",
    [
        '[notifications]\nntfy_topic = "probe"\nevents = ["done"]',
        "[notifications]\nntfy_topic = 42\nevents = false",
    ],
)
def test_legacy_notifications_do_not_block_project_readiness(tmp_path, settings):
    booley_dir = write_project(tmp_path)
    config = booley_dir / "config" / "booley.toml"
    baseline = readiness.load_project(tmp_path)
    config.write_text(config.read_text() + "\n" + settings)
    result = readiness.load_project(tmp_path)
    assert result.project is not None
    assert [f for f in result.report.findings if f.severity is Severity.FAIL] == [
        f for f in baseline.report.findings if f.severity is Severity.FAIL
    ]
    warning = next(f for f in result.report.findings if f.subject == "notifications")
    assert warning.severity is Severity.WARN
    assert "ignored" in warning.message


def test_project_load_skips_ignored_and_missing_fileset_targets(tmp_path: Path) -> None:
    write_project(tmp_path)
    cores = {
        "cond_target.core": (
            "CAPI=2:\nname: ::aa_cond:0\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\ntargets:\n"
            '  "flag_x ? (sim_cond)": {flow: sim, flow_options: {tool: verilator},'
            " filesets: [rtl], toplevel: dut}\n"
        ),
        "qa_broken.core": (
            "CAPI=2:\nname: ::qa_broken:0\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\n"
            "targets:\n  sim_qa_broken: {flow: sim, flow_options: {tool: verilator},"
            " filesets: [rtl, missing_fileset], toplevel: dut}\n"
        ),
        "bad_schema.core": (
            "CAPI=2:\nname: ::aaa_bad:0\nfilesets:\n"
            "  rtl: {files: [rtl/dut.sv], depend: not_a_list}\n"
            "targets:\n  sim_bad: {flow: sim, flow_options: {tool: verilator},"
            " filesets: [rtl], toplevel: dut}\n"
        ),
        "a_top.core": (
            'CAPI=2:\nname: ::a_top:0\nfilesets:\n  rtl: {files: [rtl/dut.sv], depend: ["::dep:0"]}\n'
            "targets:\n  sim_bad_dep: {flow: sim, flow_options: {tool: verilator},"
            " filesets: [rtl], toplevel: dut}\n"
        ),
        "dep.core": (
            "CAPI=2:\nname: ::dep:0\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\n"
            "targets:\n  default: {filesets: [missing_dep_fs]}\n"
        ),
    }
    for name, body in cores.items():
        (tmp_path / name).write_text(body, encoding="utf-8", newline="\n")

    result = readiness.load_project(tmp_path)
    assert result.project is not None and result.project.first_target == "lint_fast"
    assert any(
        f.severity is Severity.PASS and f.message == "first deep-check config: lint_fast"
        for f in result.report.findings
    )

    (tmp_path / "unit.core").unlink()
    only_broken = readiness.load_project(tmp_path)
    assert only_broken.project is not None and only_broken.project.first_target == ""
    assert not any("first deep-check config" in f.message for f in only_broken.report.findings)

    (tmp_path / "dep.core").write_text(
        cores["dep.core"].replace("missing_dep_fs", "rtl"), encoding="utf-8", newline="\n"
    )
    fixed_dep = readiness.load_project(tmp_path)
    assert fixed_dep.project is not None and fixed_dep.project.first_target == "sim_bad_dep"
