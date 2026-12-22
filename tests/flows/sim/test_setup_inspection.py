"""The Simulation Target owner: setup and run directory rules asserted on their reports."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Severity
from booley.fusesoc import core_schema
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle
from tests.subprocess_budget import run_bounded_child
from tests.test_target_catalog import _category_sim_core


def _handles(root: Path) -> tuple[TargetHandle, ...]:
    first: dict[str, TargetHandle] = {}
    for handle in TargetCatalog.build(root).list(include_rejected=True):
        first.setdefault(handle.name, handle)
    return tuple(first.values())


def _setup(root: Path, handles: tuple[TargetHandle, ...] | None = None) -> DiagnosticReport:
    # Imported here so a missing owner fails the test body, not collection.
    from booley.flows.sim import setup_inspection

    request = setup_inspection.SimTargetSetupRequest(root, handles or _handles(root))
    return setup_inspection.inspect_sim_target_setup(request)


def _fails(report: DiagnosticReport, text: str) -> list[DiagnosticFinding]:
    return [f for f in report.findings if f.severity is Severity.FAIL and text in f.message]


def _warnings(report: DiagnosticReport) -> dict[str, str]:
    return {
        str(f.subject): f.message
        for f in report.findings
        if f.severity is Severity.WARN and f.check_id == "sim.harness-untagged"
    }


def _category_core_without_broken_target(root: Path) -> Path:
    _category_sim_core(root)
    core = root / "design.core"
    core.write_text(
        core.read_text().replace(
            "  broken_synth:\n    default_tool: yosys\n    filesets: [undefined]\n", ""
        )
    )
    return core


@pytest.mark.parametrize("tagged", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_inferred_cpp_harness_does_not_mask_explicit_tb_tag_audit(
    tmp_path: Path, tagged: bool, legacy: bool
) -> None:
    core = _category_core_without_broken_target(tmp_path)
    text = core.read_text()
    if legacy:
        text = text.replace(
            "    flow: sim\n    flow_options: {tool: verilator}", "    default_tool: verilator"
        )
    if not tagged:
        text = text.replace(", tags: [tb]", "")
    core.write_text(text)

    report = _setup(tmp_path)

    assert any(
        "shared/main.cpp" in message and "tags:[tb]" in message
        for message in _warnings(report).values()
    )
    assert bool(_fails(report, "none tagged tags:[tb]")) == (not tagged and not legacy)


def test_conditional_dependency_tb_tags_do_not_report_untagged_harness(tmp_path: Path) -> None:
    (tmp_path / "dut.sv").write_text("module dut; endmodule\n")
    (tmp_path / "tb.sv").write_text('module tb; initial $display("PASS"); endmodule\n')
    (tmp_path / "design.core").write_text(
        "CAPI=2:\nname: ::conditional_top:0\nfilesets:\n"
        '  rtl: {files: [dut.sv], file_type: systemVerilogSource, depend: ["::conditional_tb:0"]}\n'
        "targets:\n  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        "    filesets: [rtl]\n    toplevel: tb\n"
    )
    (tmp_path / "dependency.core").write_text(
        "CAPI=2:\nname: ::conditional_tb:0\nfilesets:\n"
        "  tb: {files: [tb.sv], file_type: systemVerilogSource, tags: [tb]}\n"
        'targets:\n  default: {filesets: ["tool_verilator ? (tb)"]}\n'
    )

    report = _setup(tmp_path)

    assert not _fails(report, "none tagged tags:[tb]")
    assert not _warnings(report)


def test_untagged_cpp_warning_does_not_mislabel_hdl_from_another_target(tmp_path: Path) -> None:
    core = _category_core_without_broken_target(tmp_path)
    text = core.read_text().replace(
        "files: [shared/dut.sv]", "files: [shared/dut.sv, shared/tb.sv]"
    )
    text += (
        "  sim_other:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        "    filesets: [rtl, harness]\n    toplevel: tb\n"
    )
    core.write_text(text)

    harness = _warnings(_setup(tmp_path)).values()

    assert any("shared/main.cpp" in message for message in harness)
    assert all("shared/tb.sv" not in message for message in harness)


def test_explicitly_tagged_cpp_harness_is_not_reported_untagged(tmp_path: Path) -> None:
    core = _category_core_without_broken_target(tmp_path)
    (tmp_path / "shared" / "tagged.cpp").write_text("// source\n")
    core.write_text(
        core.read_text()
        .replace(
            "  harness:\n",
            "  tagged: {files: [shared/tagged.cpp], file_type: cppSource, tags: [tb]}\n  harness:\n",
        )
        .replace("filesets: [rtl, tb, harness]", "filesets: [rtl, tb, harness, tagged]")
    )

    harness = _warnings(_setup(tmp_path)).values()

    assert any("shared/main.cpp" in message for message in harness)
    assert all("shared/tagged.cpp" not in message for message in harness)


def test_sim_target_without_a_usable_testbench_fails(tmp_path: Path) -> None:
    (tmp_path / "design.core").write_text(
        "CAPI=2:\nname: ::design:0\nfilesets:\n"
        "  rtl: {files: [rtl/dut.sv]}\n"
        "  tb: {files: [tb/tb.sv], tags: [tb]}\n"
        "  all: {files: [rtl/dut.sv, tb/tb.sv]}\n"
        "targets:\n"
        "  sim_untagged:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        "    filesets: [all]\n    toplevel: tb\n"
        "  sim_empty:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        "    filesets: []\n    toplevel: tb\n"
        "  sim_ok:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        "    filesets: [rtl, tb]\n    toplevel: tb\n"
        "  lint_main:\n    flow: lint\n    flow_options: {tool: verilator}\n"
        "    filesets: [rtl]\n    toplevel: dut\n"
    )

    report = _setup(tmp_path)

    assert [(f.severity, f.message, f.fix) for f in report.findings] == [
        (
            Severity.FAIL,
            "sim Target 'sim_empty' stages zero files — no testbench "
            "(or design) ever reaches the simulator",
            "list the rtl + tb filesets in the Target's filesets: "
            "entry (the tb fileset tagged tags:[tb])",
        ),
        (Severity.PASS, "sim Target 'sim_ok' TB fileset tagged", ""),
        (
            Severity.FAIL,
            "sim Target 'sim_untagged' has files but none tagged tags:[tb]",
            "tag the testbench fileset tags:[tb] so Source Isolation can partition RTL vs TB",
        ),
    ]


def test_sim_target_with_a_malformed_core_is_left_to_the_schema_audit(tmp_path: Path) -> None:
    (tmp_path / "design.core").write_text(
        "CAPI=2:\nname: ::design:0\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\n"
        "targets:\n  sim_broken:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        "    filesets: [undefined]\n    toplevel: tb\n"
    )

    assert _setup(tmp_path).findings == ()


def test_sim_target_setup_reuses_one_target_source_inspector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = "".join(
        f"  sim_{index}:\n"
        "    flow: sim\n"
        "    flow_options: {tool: verilator}\n"
        "    filesets: [rtl]\n"
        "    toplevel: dut\n"
        for index in range(100)
    )
    (tmp_path / "design.core").write_text(
        "CAPI=2:\n"
        "name: acme:ip:design:1.0\n"
        "filesets:\n"
        "  rtl:\n"
        "    files: [rtl/dut.sv]\n"
        "targets:\n"
        f"{targets}",
        encoding="utf-8",
    )
    handles = _handles(tmp_path)
    managers: list[object] = []
    resolutions = 0
    real_manager = core_schema.IgnoringCoreManager
    real_get_depends = real_manager.get_depends

    def counting_manager(*args, **kwargs):
        manager = real_manager(*args, **kwargs)
        managers.append(manager)
        return manager

    def counting_get_depends(self, *args, **kwargs):
        nonlocal resolutions
        resolutions += 1
        return real_get_depends(self, *args, **kwargs)

    monkeypatch.setattr(core_schema, "IgnoringCoreManager", counting_manager)  # boundary: FuseSoC
    monkeypatch.setattr(real_manager, "get_depends", counting_get_depends)

    report = _setup(tmp_path, handles)

    assert len(_fails(report, "has files but none tagged tags:[tb]")) == 100
    assert len(managers) == 1
    assert resolutions == 1


# ---------------------------------------------------------------------------
# run_cwd: a literal [flows.sim].run_cwd must hold a committed file
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> None:
    run_bounded_child(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=root, check=True
    )


def _commit_all(root: Path, message: str = "add") -> None:
    _git(root, "commit", "-qm", message)


def _committed_repo(root: Path) -> None:
    """A git repo with one unrelated committed file, so HEAD exists."""
    _git(root, "init", "-q", str(root))
    (root / "README").write_text("x\n", encoding="utf-8")
    _git(root, "add", "README")
    _commit_all(root)


def _layout(root: Path, *steps: str) -> None:
    """Build `run` under *root*: a `file`, or a `dir` with a placeholder, `add`ed, `commit`ted."""
    for step in steps:
        if step == "file":
            (root / "run").write_text("file\n", encoding="utf-8")
        elif step == "dir":
            (root / "run").mkdir()
            (root / "run" / ".gitkeep").write_text("", encoding="utf-8")
        elif step == "add":
            _git(root, "add", "-f", "run/.gitkeep")
        else:
            _commit_all(root, "placeholder")


def _run_cwd(root: Path, sim: str) -> list[DiagnosticFinding]:
    """The run_cwd rows for a Project whose `[flows.sim]` table holds *sim*."""
    config = root / ".booley" / "config" / "booley.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f"[flows.sim]\n{sim}", encoding="utf-8", newline="\n")
    booley_toml = tomllib.loads(config.read_text(encoding="utf-8"))
    from booley.flows.sim import setup_inspection

    report = setup_inspection.inspect_sim_run_cwd(
        setup_inspection.SimRunCwdRequest(root, booley_toml)
    )
    return list(report.findings)


@pytest.mark.parametrize(
    ("steps", "sim", "expected"),
    [
        pytest.param(
            (), 'run_cwd = "run"\n', ("warn", "sim.run-cwd-missing", "run"), id="missing"
        ),
        pytest.param(
            ("file",),
            'run_cwd = "run"\n',
            ("warn", "sim.run-cwd-missing", "not a directory"),
            id="regular-file",
        ),
        pytest.param(
            ("dir",), 'run_cwd = "run"\n', ("warn", "sim.run-cwd-untracked", ""), id="untracked"
        ),
        # Only the committed tree counts: a placeholder staged in the index is not enough.
        pytest.param(
            ("dir", "add"), 'run_cwd = "run"\n', ("warn", "sim.run-cwd-untracked", ""), id="staged"
        ),
        pytest.param(
            ("dir", "add", "commit"),
            'run_cwd = "run"\n',
            ("pass", "", "sim run_cwd run is committed"),
            id="committed",
        ),
        pytest.param((), 'run_cwd = "."\n', None, id="current-directory"),
        pytest.param((), "", None, id="unset"),
        pytest.param((), 'run_cwd = "runs/{attempt}"\n', None, id="templated"),
        pytest.param((), 'run_cwd = "runs/{bogus}"\n', None, id="unknown-template"),
    ],
)
def test_sim_run_cwd(
    tmp_path: Path, steps: tuple[str, ...], sim: str, expected: tuple[str, str, str] | None
) -> None:
    _committed_repo(tmp_path)
    _layout(tmp_path, *steps)

    rows = _run_cwd(tmp_path, sim)

    if expected is None:
        assert rows == []
        return
    (row,) = rows
    severity, check_id, text = expected
    assert (str(row.severity), row.check_id or "") == (severity, check_id)
    assert text in row.message
    if check_id == "sim.run-cwd-missing":
        assert str(tmp_path / "run") in row.message and row.subject == "run"


def test_sim_run_cwd_inside_nested_project_repo_uses_the_innermost_repository(
    tmp_path: Path,
) -> None:
    """The host repo ignores ``.booley/``; its own repo owns the placeholder."""
    _committed_repo(tmp_path)
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    _committed_repo(booley_dir)
    (booley_dir / "runs" / "sim").mkdir(parents=True)
    (booley_dir / "runs" / "sim" / ".gitkeep").write_text("", encoding="utf-8")
    _git(booley_dir, "add", "-f", "runs/sim/.gitkeep")
    _commit_all(booley_dir, "placeholder")

    (row,) = _run_cwd(tmp_path, 'run_cwd = ".booley/runs/sim"\n')

    assert (str(row.severity), row.message) == (
        "pass",
        "sim run_cwd .booley/runs/sim is committed",
    )


def test_sim_run_cwd_outside_the_checkout_is_shared_by_every_worktree(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()

    (row,) = _run_cwd(project, f'run_cwd = "{shared.as_posix()}"\n')

    assert (str(row.severity), row.message) == (
        "pass",
        f"sim run_cwd {shared.as_posix()} is outside the checkout (shared by every worktree)",
    )


def test_sim_run_cwd_outside_a_repository_stays_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / ".gitkeep").write_text("", encoding="utf-8")

    assert _run_cwd(tmp_path, 'run_cwd = "run"\n') == []


def test_sim_run_cwd_without_git_stays_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _committed_repo(tmp_path)
    _layout(tmp_path, "dir", "add", "commit")
    monkeypatch.setenv("PATH", str(tmp_path / "no-git"))

    assert _run_cwd(tmp_path, 'run_cwd = "run"\n') == []
