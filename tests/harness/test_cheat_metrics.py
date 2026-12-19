"""``booley cheat --metrics``: the live metrics listing, in a Project only."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from booley.harness import booley as cli
from booley.runtime.runtime_context import RuntimeLocation
from tests.measurement.metrics_project_support import fill_listing, write_listing_project
from tests.sandbox_venue_fake import place

FALLBACK = "Run booley cheat --metrics in a Project to list its Targets' metrics."  # as rendered


@pytest.fixture(autouse=True)
def sandboxed_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the real entry point as if inside a Sandbox, without an ambient Booley Directory."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")  # no proxy restoration into os.environ


def run_cli(monkeypatch: pytest.MonkeyPatch, project: Path, *arguments: str) -> int:
    """``booley -C <project> <arguments>`` through ``main()``."""
    monkeypatch.setattr(sys, "argv", ["booley", "-C", str(project), *arguments])
    return cli.main()


def listing_lines(output: str) -> list[str]:
    """The raw ``metrics.toml`` lines of the output: the headers, keys, settings and comments."""
    return [
        line
        for line in output.splitlines()
        if line.startswith(("[", "# ")) or " =  #" in line or "  # setting: " in line
    ]


def test_printed_listing_with_numbers_passes_measure_validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = write_listing_project(tmp_path)
    assert run_cli(monkeypatch, project, "cheat", "--metrics") == 0
    out = capsys.readouterr().out
    assert out.startswith("\nMetric-Driven Development\n")
    assert "[sim_core.sim]\ntests_failed_max =  # tests, plain\n" in out
    assert "reg2reg_fmax_mhz_min =  # MHz, plain\n# Clock names" in out
    assert "[sim_core.mutation]\nmutation_score_min =  # %, plain\n" in out
    assert FALLBACK not in out
    assert "\nBooley Flows\n" not in out  # only the requested section
    printed = listing_lines(out)
    headers = [line for line in printed if line.startswith("[")]
    assert len(headers) >= 8
    assert "[sim_core.mutation]" in headers
    assert "count = 10  # setting: Mutants to score" in printed
    coverage = [b for b in "\n".join(printed).split("\n[") if ".coverage]\n" in b]
    assert coverage
    assert not any("tests_" in block for block in coverage)
    assert "[sim_core.coverage]\nline_coverage_min =  # %, plain\n" in out

    (project / ".booley" / "config" / "metrics.toml").write_bytes(
        fill_listing("\n".join(printed)).encode()
    )
    assert run_cli(monkeypatch, project, "measure", "--validate") == 0

    out = capsys.readouterr().out
    assert f"metrics.toml is valid: {len(headers)} tables" in out


def test_all_without_metrics_does_not_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = write_listing_project(tmp_path)

    assert run_cli(monkeypatch, project, "cheat", "--all") == 0

    out = capsys.readouterr().out
    assert "[sim_core.sim]" not in out
    assert FALLBACK in " ".join(out.split())


@pytest.mark.parametrize("directory", ["plain", "source"])
def test_cheat_metrics_outside_a_project_fails_like_targets(
    directory: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    if directory == "source":
        (root / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    monkeypatch.chdir(root)
    for variable in ("RTL_PROJECT_ROOT", "BOOLEY_CONTAINER"):
        monkeypatch.delenv(variable, raising=False)

    results: list[tuple[int, str]] = []
    for command in (["targets"], ["cheat", "--metrics"]):
        monkeypatch.setattr(sys, "argv", ["booley", *command])
        code = cli.main()
        results.append((code, capsys.readouterr().err))

    assert results[0][0] == 2
    assert results[1] == results[0]


def test_unbuildable_test_plan_prints_a_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = write_listing_project(tmp_path)
    (project / ".booley" / "config" / "tests.toml").write_bytes(b"[sim_core\n")

    assert run_cli(monkeypatch, project, "cheat", "--metrics") == 0

    out = capsys.readouterr().out
    assert "# cycle_count (cycles, per-test): no test selector: " in out
    assert "[synth_core.synth]" in out  # the other Targets are still listed


@pytest.mark.parametrize("name", ["defaults", "sim_metrics"])
def test_a_target_named_like_a_reserved_key_is_printed_by_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    project = write_listing_project(tmp_path)
    (project / f"{name}.core").write_bytes(
        f"CAPI=2:\nname: ::{name}:0\ntargets:\n  {name}:\n"
        "    flow_options: {tool: yosys}\n    toplevel: top\n".encode()
    )

    assert run_cli(monkeypatch, project, "cheat", "--metrics") == 0

    out = capsys.readouterr().out
    assert f'["::{name}:0#{name}".synth]' in out
    assert f"\n[{name}." not in out
    printed = listing_lines(out)
    (project / ".booley" / "config" / "metrics.toml").write_bytes(
        fill_listing("\n".join(printed)).encode()
    )
    assert run_cli(monkeypatch, project, "measure", "--validate") == 0
    assert f"[{name}" not in capsys.readouterr().err


def test_catalog_failure_with_metrics_exits_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from booley.targets.domain import FuseSocError

    def refuse(_root: Path) -> str:
        raise FuseSocError("core files changed")

    monkeypatch.setattr("booley.measurement.metrics_listing.render_metrics_listing", refuse)
    project = write_listing_project(tmp_path)

    assert run_cli(monkeypatch, project, "cheat", "--metrics") == 2

    assert "ERROR: cannot list metrics: core files changed" in capsys.readouterr().err


def test_cheat_metrics_skips_fusesoc_rejected_core_and_passes_validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = write_listing_project(tmp_path)
    (project / "bad.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:broken:1.0\nfilesets:\n  tb:\n    depend:\n"
        b"targets:\n"
        b"  bad_sim_a:\n    flow: sim\n    flow_options: {tool: verilator}\n    filesets: [tb]\n"
        b"  bad_sim_b:\n    flow: sim\n    flow_options: {tool: verilator}\n    filesets: [tb]\n"
    )
    note = "# bad.core: FuseSoC rejects this .core (Targets unusable): filesets.tb.depend must be array"

    assert run_cli(monkeypatch, project, "cheat", "--metrics") == 0
    out = capsys.readouterr().out
    assert "[sim_core.sim]" in out
    assert "[bad_sim_a." not in out and "[bad_sim_b." not in out
    assert out.count(note) == 1

    printed = listing_lines(out)
    (project / ".booley" / "config" / "metrics.toml").write_bytes(
        fill_listing("\n".join(printed)).encode()
    )
    assert run_cli(monkeypatch, project, "measure", "--validate") == 0
