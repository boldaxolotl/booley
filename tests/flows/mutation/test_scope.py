"""The Mutation Flow's ``--scope`` handling: rejections, repeats and fitting hints.

An unusable scope is an input error: it ends ``ERROR`` (exit 2) before any Mutant is
generated or built, in ``--dry-run`` and in a real run alike.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from booley.flows.mutation.flow import MutationFlow
from booley.runtime.endpoint_execution import EXIT_ERROR, EXIT_SUCCESS, EndpointOutcome
from booley.runtime.runtime_context import RuntimeLocation
from tests.adapter_call_support import adapter_call
from tests.flows.mutation.test_flow import (
    _DEFAULT_SCOPE_CORE,
    _SCOPE,
    _VERILATED,
    _campaign,
    _detects_every_mutant,
    _fake_proc,
    _flow_env,
    _make_endpoint,
    _mutant_keys,
    _prepare_scope_files,
    _run_count_preview,
    _write_tests_toml,
)
from tests.sandbox_venue_fake import place

# Every file of ``_DEFAULT_SCOPE_CORE`` plus one ``.sv`` file the Target does not name.
_CORE_FILES = (
    "rtl/a.sv",
    "rtl/b.v",
    "rtl/defs.svh",
    "rtl/notes.cpp",
    "rtl/table.mem",
    "rtl/other.sv",
    "vendor/v.sv",
    "gen/g.sv",
    "tb/tb_top.sv",
)


def _author_project(root: Path, core: str = _DEFAULT_SCOPE_CORE) -> None:
    """Write *core* and a stub for each file it (or ``_CORE_FILES``) names."""
    (root / "design.core").write_text(core, encoding="utf-8")
    for rel in _CORE_FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// stub\n", encoding="utf-8")
    _write_tests_toml(root, '[sim]\ntests = ["smoke"]\n')


def _main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *args: str,
    target: str = "sim",
    reserved: list[bool] | None = None,
) -> tuple[int, str, dict[str, Any]]:
    """Run ``booley flow mutation`` on the project at ``tmp_path/project``.

    Returns the exit code, everything the run printed and the flat ``mutation.json``
    report (``{}`` when none was written).  Generation is stubbed, so a scope that gets past
    validation ends the run there instead of building anything.  *reserved* records
    whether an invocation directory still without its report existed by then.
    """
    root = tmp_path / "project"
    reports = tmp_path / "reports"
    for key, value in _flow_env(tmp_path / "common" / "logs").items():
        monkeypatch.setenv(key, value)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    reached = EndpointOutcome(exit_code=EXIT_SUCCESS, report_text="reached generation")
    (reports / "mutation.json").unlink(missing_ok=True)  # never read a previous run's report

    def _reach(*_args: object) -> EndpointOutcome:
        if reserved is not None:
            runs = (reports / "mutation").glob("[0-9]*")
            reserved.append(any(not (run / "report.json").exists() for run in runs))
        return reached

    # Private seam: the fake build stages only `rtl/*.sv`, so a faked campaign cannot
    # materialize the vendored and generated scope entries the passing cases name.
    with patch.object(MutationFlow, "_generate", side_effect=_reach):
        code = adapter_call(MutationFlow()).main(
            ["--work-dir", str(root), "--report-dir", str(reports), "--target", target, *args]
        )
    captured = capsys.readouterr()
    report = reports / "mutation.json"
    parsed: dict[str, Any] = json.loads(report.read_text("utf-8")) if report.is_file() else {}
    return code, captured.out + captured.err, parsed


def _assert_real_report(code: int, report: dict[str, Any], label: str) -> None:
    """A real run that refused its input exits 2 and records exactly that."""
    assert code == EXIT_ERROR, label
    assert report.get("exit_code") == EXIT_ERROR, label
    assert report.get("passed") is False, label


_UNUSABLE_SCOPE_CASES: tuple[tuple[str, str | None, str], ...] = (
    ("../outside/foo.sv", "../outside/foo.sv", "is outside the Project"),
    ("../outside.sv", "../outside.sv", "is outside the Project"),
    ("./rtl/missing.sv", "./rtl/missing.sv", "does not exist"),
    ("./a.sv", "./a.sv", "does not exist. Did you mean 'rtl/a.sv'?"),
    ("./rtl/", "./rtl/", "is a directory"),
    ("./rtl/table.mem", "./rtl/table.mem", "not an HDL RTL mutation source"),
    ("./rtl/other.sv", "./rtl/other.sv", "does not match any source file"),
    (
        "./tb/tb_top.sv",
        "./tb/tb_top.sv",
        "is a testbench file of Target 'sim'; testbench files are never mutated",
    ),
    ("rtl/a.sv,../outside/foo.sv", "../outside/foo.sv", "is outside the Project"),
    ("rtl/a.sv,./rtl/missing.sv", "./rtl/missing.sv", "does not exist"),
    ("", None, "--scope is empty"),
    (",", None, "--scope is empty"),
)


def _assert_scope_error_output(
    dry_out: str, report: dict[str, Any], echoed: str | None, reason: str, label: str
) -> None:
    last_line = dry_out.rstrip().splitlines()[-1]
    first_line = report["report_text"].splitlines()[0]
    if echoed is None:  # an option refusal, before planning
        assert last_line.startswith(f"RESULT: ERROR (scope: {reason}"), label
        return
    assert last_line.startswith(f"Dry-run planning failed: --scope entry '{echoed}' "), label
    assert first_line.startswith(f"mutation planning failed: --scope entry '{echoed}' "), label
    agg = report["detail"]["plan"]["aggregate_errors"][0]
    assert agg.startswith(f"--scope entry '{echoed}' ") and reason in agg, label


def test_unusable_scope_entries_end_as_error_in_dry_and_real_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC1, AC4, AC6: each rejected ``--scope`` is ``ERROR`` (exit 2), dry and real."""
    root = tmp_path / "project"
    root.mkdir()
    core = (
        _DEFAULT_SCOPE_CORE + "  tb_only:\n    default_tool: verilator\n    flow: sim\n"
        "    flow_options: {tool: verilator}\n    filesets: [tb]\n    toplevel: tb_top\n"
    )
    _author_project(root, core)
    _write_tests_toml(root, '[sim]\ntests = ["smoke"]\n[tb_only]\ntests = ["smoke"]\n')
    (tmp_path / "outside.sv").write_text("// stub\n", encoding="utf-8")
    canonical_outside = (tmp_path / "outside/foo.sv").resolve().as_posix()

    for scope, echoed, reason in _UNUSABLE_SCOPE_CASES:
        label = f"--scope {scope!r}: {reason}"
        dry_code, dry_out, _ = _main(
            tmp_path, monkeypatch, capsys, "--scope", scope, "--count", "3", "--dry-run"
        )
        code, out, report = _main(tmp_path, monkeypatch, capsys, "--scope", scope, "--count", "3")
        assert dry_code == EXIT_ERROR and reason in dry_out and reason in out, label
        _assert_real_report(code, report, label)
        _assert_scope_error_output(dry_out, report, echoed, reason, label)
        if echoed == "../outside/foo.sv":
            assert canonical_outside not in dry_out and canonical_outside not in out, label

    for extra in (("--dry-run",), ()):
        code, out, report = _main(
            tmp_path,
            monkeypatch,
            capsys,
            "--scope",
            "./rtl/a.sv",
            "--count",
            "3",
            *extra,
            target="tb_only",
        )
        expected = "Target 'tb_only' has no RTL sources for scope ['./rtl/a.sv']"
        assert code == EXIT_ERROR and expected in out, extra
        if not extra:
            _assert_real_report(code, report, "tb_only")
            assert expected in report["detail"]["plan"]["aggregate_errors"][0]

    # Vendored and generated files may be named explicitly: both runs get past validation.
    for extra in (("--dry-run",), ()):
        reserved: list[bool] = []
        code, _, _ = _main(
            tmp_path,
            monkeypatch,
            capsys,
            "--scope",
            "vendor/v.sv,gen/g.sv",
            "--count",
            "3",
            *extra,
            reserved=reserved,
        )
        assert code == EXIT_SUCCESS, extra
        assert reserved == ([] if extra else [True]), extra

    # A file the Target still lists but that is gone from disk is refused by both runs alike.
    (root / "rtl/a.sv").unlink()
    for extra in ((), ("--dry-run",)):
        code, out, report = _main(
            tmp_path, monkeypatch, capsys, "--scope", "rtl/a.sv", "--count", "3", *extra
        )
        assert code == EXIT_ERROR, extra
        assert "--scope entry 'rtl/a.sv' does not exist." in out, extra
        assert "Did you mean" not in out, extra
        if not extra:
            _assert_real_report(code, report, "deleted Target file")


_NO_RTL = (
    "Target 'sim' has no mutable RTL "
    "(only testbench, vendored, generated or non-Verilog inputs); pass --scope."
)


@pytest.mark.parametrize(
    ("target", "dry_result", "result"),
    [
        pytest.param(
            "sim",
            f"Dry-run planning failed: {_NO_RTL}",
            f"mutation planning failed: {_NO_RTL}",
            id="no-mutable-rtl",
        ),
        pytest.param(
            "nosuch",
            *["mutation Target selection failed: Unknown target 'nosuch'"] * 2,
            id="unknown",
        ),
        pytest.param(
            "lint",
            *["mutation Target selection failed: Target 'lint' cannot be driven by the 'sim'"] * 2,
            id="not-a-sim-target",
        ),
    ],
)
def test_target_refusals_without_scope_name_their_own_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    dry_result: str,
    result: str,
) -> None:
    """AC1-AC3: with no ``--scope``, each Target refusal names its own cause, dry and real."""
    root = tmp_path / "project"
    root.mkdir()
    core = _DEFAULT_SCOPE_CORE.replace(
        "filesets: [rtl, imported, built, tb]", "filesets: [imported, built, tb]"
    )
    assert core != _DEFAULT_SCOPE_CORE
    core += (
        "  lint:\n"
        "    flow: lint\n"
        "    flow_options: {tool: verilator}\n"
        "    filesets: [tb]\n"
        "    toplevel: tb_top\n"
    )
    _author_project(root, core)

    dry_code, dry_out, _ = _main(
        tmp_path, monkeypatch, capsys, "--count", "3", "--dry-run", target=target
    )
    code, out, report = _main(tmp_path, monkeypatch, capsys, "--count", "3", target=target)

    assert dry_code == EXIT_ERROR
    _assert_real_report(code, report, target)
    assert dry_result in dry_out
    assert report["report_text"].startswith(result), out


def test_repeated_scope_path_is_scoped_once_and_scope_flags_accumulate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3, AC5: ``--scope a.sv,a.sv`` is ``--scope a.sv``, dry and real; repeated flags add."""
    outcomes: dict[str, tuple[int, list[tuple[Any, ...]]]] = {}
    for name, scope in (("twice", f"{_SCOPE},{_SCOPE}"), ("once", _SCOPE)):
        _, result, _ = _campaign(
            tmp_path / name, monkeypatch, scope=scope, run=_detects_every_mutant, count=3
        )
        assert result.exit_code == EXIT_SUCCESS, f"{name}: {result.report_text}"
        outcomes[name] = (result.exit_code, _mutant_keys(result))
    assert outcomes["twice"] == outcomes["once"]

    # The dry run goes last; repeated `--scope` flags accumulate like one comma list.
    _prepare_scope_files(tmp_path, [_SCOPE, "rtl/mod_b.sv"])
    for scope, extra, expected in (
        (f"{_SCOPE},{_SCOPE}", [], [_SCOPE]),
        (_SCOPE, [], [_SCOPE]),
        (None, ["--scope", _SCOPE, "--scope", "rtl/mod_b.sv"], [_SCOPE, "rtl/mod_b.sv"]),
    ):
        endpoint = _make_endpoint(
            tmp_path, monkeypatch, scope=scope, extra_args=[*extra, "--dry-run"]
        )
        result, unit = _run_count_preview(endpoint, monkeypatch)
        assert result.exit_code == EXIT_SUCCESS, scope
        assert unit["sources"] == expected, scope


@pytest.mark.parametrize("section", ["mutation", "sim"])
@pytest.mark.parametrize("extra", [("--dry-run",), ()], ids=["dry", "real"])
def test_only_mutation_enablement_turns_mutation_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
    section: str,
) -> None:
    """``[flows.mutation].enabled`` turns Mutation off; the sim Flow's switch does not."""
    root = tmp_path / "project"
    root.mkdir()
    _author_project(root)
    toml = root / ".booley" / "config" / "booley.toml"
    toml.write_text(
        toml.read_text("utf-8") + f"[flows.{section}]\nenabled = false\n", encoding="utf-8"
    )
    args = ("--scope", "vendor/v.sv", "--count", "3", *extra)
    if section == "sim":  # `_main` stops a real run at generation
        code, out, _ = _main(tmp_path, monkeypatch, capsys, *args)
        assert code == EXIT_SUCCESS, out
        return
    for key, value in _flow_env(tmp_path / "common" / "logs").items():
        monkeypatch.setenv(key, value)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    argv = ["--work-dir", str(root), "--report-dir", str(tmp_path / "reports")]

    outcome = adapter_call(MutationFlow()).execute_cli([*argv, "--target", "sim", *args]).outcome

    assert outcome.report_text == "mutation is disabled ([flows.mutation].enabled = false)."
    assert (outcome.exit_code, outcome.refused) == (EXIT_ERROR, True)


def test_mutation_errors_carry_hints_that_fit_their_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC7: each failure names its own fix; "pass --scope" only follows a default scope."""
    pass_scope = "pass --scope to choose the files to mutate"
    parse_error = "module m(;\n  assign = ;\nendmodule\n"
    no_site = "module m;\nendmodule\n"
    dead = "module m;\n  assign y = a + b; // dead\nendmodule\n"
    cases: list[tuple[str, dict[str, Any], str, list[str], list[str]]] = [
        # (name, campaign arguments, scope file text, must contain, must not contain)
        ("parse-error", {}, parse_error, [_SCOPE, "defines", "include directories"], [pass_scope]),
        ("no-site explicit", {}, no_site, ["name RTL files that hold logic"], [pass_scope]),
        ("no-site default", {"scope": None}, no_site, [pass_scope], []),
        (
            "all-equivalent explicit",
            {"simulation": _VERILATED, "count": 2},
            dead,
            [
                "none of the Mutants of",
                _SCOPE,
                "choose files whose modules 'design_top_tb' elaborates",
            ],
            [pass_scope, "; scope files whose modules"],
        ),
        (
            "all-equivalent default",
            {"simulation": _VERILATED, "count": 2, "scope": None},
            dead,
            [
                "none of the Mutants of",
                "choose files whose modules 'design_top_tb' elaborates",
                pass_scope,
            ],
            ["; scope files whose modules"],
        ),
        (
            "all-invalid explicit",
            {"build": lambda index: _fake_proc(rc=0 if index is None else 2, stderr="error: bad")},
            dead,
            ["failed to build for Target 'lite'", "failed candidate specs and build logs"],
            [pass_scope, "; scope files whose modules", "changes what the Target builds"],
        ),
        (
            "all-invalid default",
            {
                "build": lambda index: _fake_proc(
                    rc=0 if index is None else 2, stderr="error: bad"
                ),
                "scope": None,
            },
            dead,
            ["failed to build for Target 'lite'", pass_scope],
            ["; scope files whose modules", "changes what the Target builds"],
        ),
    ]

    for name, arguments, text, expected, forbidden in cases:
        case_dir = tmp_path / name.replace(" ", "-")
        (case_dir / "rtl").mkdir(parents=True)
        (case_dir / _SCOPE).write_text(text, encoding="utf-8")
        _, result, _ = _campaign(case_dir, monkeypatch, **{"count": 3, **arguments})
        assert result.exit_code == EXIT_ERROR, name
        for fragment in expected:
            assert fragment in result.report_text, f"{name}: {fragment}"
        for fragment in forbidden:
            assert fragment not in result.report_text, f"{name}: {fragment}"
