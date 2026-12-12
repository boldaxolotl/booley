"""Tests for cheatsheet sectioning (`booley cheat --<section>`)."""

from __future__ import annotations

import itertools
import os
import re
import shutil
import sys
from pathlib import Path

import pytest

from booley.harness import booley as tlr
from booley.harness import cheatsheet
from booley.presentation import colors
from booley.runtime.paths import cheatsheet_path, skills_dir
from booley.runtime.runtime_context import RuntimeLocation
from tests.sandbox_venue_fake import place

SECTION_FLAGS = tuple(cheatsheet.section_flags(slug)[0] for slug in cheatsheet.section_slugs())
SAMPLE = """## Booley: Quick Reference

preamble line

### Metric-Driven Development

metrics body

### Booley Flows

flows body

### Sandbox & Docker

sandbox body
"""


def test_split_sections_keeps_each_body_under_its_own_heading():
    preamble, bodies = cheatsheet.split_sections(SAMPLE)
    assert "## Booley: Quick Reference" in preamble
    assert "preamble line" in preamble
    assert set(bodies) == {"Booley Flows", "Metric-Driven Development", "Sandbox & Docker"}
    assert bodies["Metric-Driven Development"].startswith("### Metric-Driven Development")
    assert "metrics body" in bodies["Metric-Driven Development"]
    assert "sandbox body" not in bodies["Metric-Driven Development"]
    assert cheatsheet.split_sections("just text\n") == ("just text", {})


def test_select_follows_the_cheatsheet_order_and_skips_missing_sections():
    assert cheatsheet.select(SAMPLE, []) == SAMPLE
    out = cheatsheet.select(SAMPLE, ["sandbox", "missing", "flows"])
    assert out.index("flows body") < out.index("sandbox body")
    assert "metrics body" not in out
    assert "## Booley: Quick Reference" not in out  # filtered view drops the title


class TestSectionsMatchCheatsheet:
    @staticmethod
    def _headings() -> list[str]:
        text = cheatsheet_path().read_text(encoding="utf-8")
        return [ln[len("### ") :].strip() for ln in text.splitlines() if ln.startswith("### ")]

    def test_declared_order_matches_file_order(self):
        """Every `### ` heading has a Section entry (else unreachable by flag), in file order."""
        assert [section.heading for section in cheatsheet.SECTIONS] == self._headings()

    def test_architecture_is_not_a_section(self):
        assert "architecture" not in cheatsheet.section_slugs()
        assert "Architecture" not in self._headings()


class TestCheatCommand:
    @pytest.fixture
    def cheat(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        """Run ``booley -C <Project> cheat <flags>`` on the host; return the captured streams."""
        (tmp_path / "project" / ".booley").mkdir(parents=True)
        place(monkeypatch, RuntimeLocation.HOST)

        def run(*flags: str, code: int = 0) -> pytest.CaptureFixture[str]:
            argv = ["booley", "-C", str(tmp_path / "project"), "cheat", *flags]
            monkeypatch.setattr(sys, "argv", argv)
            try:
                result = tlr.main()
            except SystemExit as stopped:  # argparse exits for a rejected flag
                result = stopped.code
            assert result == code
            return capsys.readouterr()

        return run

    @pytest.mark.parametrize("alias", ["--docker", "--runtime"])
    def test_sandbox_aliases_print_the_sandbox_section(self, cheat, alias):
        sandbox = cheat("--sandbox").out
        assert "\nSandbox & Docker\n" in sandbox
        assert cheat(alias).out == sandbox

    @pytest.mark.parametrize(
        "flags", [["--tips"], ["--goals"], ["--criteria"], ["--all", "--list"]]
    )
    def test_retired_and_conflicting_flags_are_rejected(self, cheat, flags):
        assert "error:" in cheat(*flags, code=2).err

    def test_no_flags_matches_explicit_list(self, cheat, monkeypatch):
        # The packaged cheatsheet has no public override: this proves the index never reads it.
        monkeypatch.setattr(tlr, "cheatsheet_path", lambda: pytest.fail("index read cheatsheet"))
        default_out = cheat().out
        assert default_out == cheat("--list").out
        assert "Example: booley cheat --commands --project-files" in default_out
        assert "booley cheat --all" in default_out
        assert "alias: --runtime, --docker" in default_out
        assert "\nCommands\n" not in default_out
        flags = re.findall(r"^  --(\w+)", default_out, flags=re.MULTILINE)
        assert flags[:2] == ["commands", "metrics"]
        assert "goals" not in flags
        assert "Goal Mode" not in default_out

    @pytest.mark.parametrize("flags", (["--all"], ["--all", "--metrics"]))
    def test_all_prints_whole_sheet(self, cheat, flags):
        out = cheat(*flags).out
        assert "Sandbox & Docker" in out
        assert "Tips" not in out
        assert "Architecture" not in out
        assert (
            out.index("\nCommands\n")
            < out.index("\nMetric-Driven Development\n")
            < out.index("\nBooley Flows\n")
            < out.index("\nSpecialists\n")
            < out.index("\nProject Files\n")
        )

    def test_multiple_sections_print_only_requested_sections(self, cheat):
        out = cheat("--commands", "--project-files").out
        assert "\nCommands\n" in out
        assert "\nProject Files\n" in out
        assert "\nMetric-Driven Development\n" not in out
        assert "\nSandbox & Docker\n" not in out

    def test_commands_are_grouped_by_execution_location(self, cheat):
        out = cheat("--commands").out
        assert (
            out.index("Sandbox-only commands")
            < out.index("Either-location commands")
            < out.index("Host-only commands")
        )
        flat = " ".join(out.split())
        assert "booley either Show top-level help; on the host, add a getting-started hint" in flat
        for command in tlr.command_locations():
            assert f"booley {command}" in out
        for hidden in ("mcp-tool", "link-guidance", "tool", "shell"):
            assert f"booley {hidden}" not in out

    def test_flows_and_specialists_are_separate_views(self, cheat):
        flows_out = cheat("--flows").out
        assert "Booley Flows" in flows_out
        assert "\n  sim " in flows_out
        assert "\n  mutation " in flows_out
        assert "Bus/protocol rule compliance" not in flows_out

        specialists_out = cheat("--specialists").out
        assert "Specialists" in specialists_out
        assert "Bus/protocol rule compliance" in specialists_out
        assert "\n  mutation " not in specialists_out  # a Flow, not a Specialist
        assert "\n  sim " not in specialists_out

    def _stub_terminal(self, monkeypatch, *, tty: bool, columns: int = 100, color: bool = False):
        """Fix TTY, colour, and width detection; the host terminal never leaks in."""
        monkeypatch.setenv("COLUMNS", "300")  # misleading: the stubbed size must win
        monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
        monkeypatch.setattr(
            shutil, "get_terminal_size", lambda *_: os.terminal_size((columns, 24))
        )
        monkeypatch.setattr(colors, "COLORS_ENABLED", color)

    @pytest.mark.parametrize(
        "section", [pytest.param(name, id=f"{name}-tty80") for name in (*SECTION_FLAGS, "all")]
    )
    def test_every_section_fits_the_width_budget(self, cheat, monkeypatch, section):
        budget = 80
        self._stub_terminal(monkeypatch, tty=True, columns=budget, color=True)

        lines = cheat(f"--{section}").out.splitlines()

        assert lines
        widest = max(colors.len_visible(line) for line in lines)
        assert widest <= budget, f"--{section} has a {widest}-column line (budget {budget})"

    @pytest.mark.parametrize("section", (*SECTION_FLAGS, "all"))
    def test_no_trailing_whitespace_or_blank_runs(self, cheat, monkeypatch, section):
        self._stub_terminal(monkeypatch, tty=False)

        lines = cheat(f"--{section}").out.splitlines()

        assert all(line == line.rstrip() for line in lines)
        assert not any(not a and not b for a, b in itertools.pairwise(lines))
        headings = {sec.heading for sec in cheatsheet.SECTIONS}
        for index, line in enumerate(lines):
            if line in headings:
                assert lines[index + 1] == ""
                assert lines[index + 2] != ""

    def test_piped_output_is_never_cut_or_wrapped(self, cheat, monkeypatch):
        """Off a TTY every cell and line keeps its full text, whatever the terminal size."""
        self._stub_terminal(monkeypatch, tty=False, columns=40)

        everything = cheat("--all").out.splitlines()
        index = cheat().out.splitlines()

        assert not any("\u2026" in line for line in (*everything, *index))
        assert max(map(colors.len_visible, everything)) > 100  # nothing was fitted
        rows = [i for i, line in enumerate(index) if line.startswith("  --")]
        assert len(rows) == len(cheatsheet.section_slugs())
        assert all(not index[i + 1].startswith("   ") for i in rows)

    @pytest.mark.parametrize("columns", (60, 100), ids=("tty60", "tty100"))
    def test_index_is_an_aligned_two_column_list(self, cheat, monkeypatch, columns):
        self._stub_terminal(monkeypatch, tty=True, columns=columns, color=True)
        raw = cheat().out
        lines = [colors.strip_ansi(line) for line in raw.splitlines()]

        assert "`" not in raw
        assert colors.accent("booley targets") in raw
        flags = list(SECTION_FLAGS)
        column = 2 + len("--") + max(map(len, flags)) + 2
        rows = [i for i, line in enumerate(lines) if line.startswith("  --")]
        assert len(rows) == len(flags)
        for index, flag in zip(rows, flags, strict=True):
            assert colors.accent(f"--{flag}") in raw
            assert lines[index][:column] == f"  --{flag}".ljust(column)
            assert lines[index][column] != " "
        assert all(colors.len_visible(line) <= columns for line in lines)

        sandbox = rows[-1]
        continuation = lines[sandbox + 1].startswith(" " * column)
        if columns == 100:
            assert not continuation  # the styled flag does not make the row wrap early
        else:
            assert continuation and lines[sandbox + 1][column] != " "

    def test_project_files_separate_basic_and_custom_inputs(self, cheat):
        out = cheat("--project-files").out
        basic, custom = out.split("Custom tool files", maxsplit=1)
        for path in ("booley.toml", "tests.toml", "doctor-waivers.toml", "AGENTS.md"):
            assert path in basic
        assert "mcp_tools/*.py" not in basic
        assert "mcp_tools/*.py" in custom
        assert "criteria.toml" not in out
        assert "Most projects do not need these files" in " ".join(custom.split())
        assert "tickets/<state>/<slug>.md" not in out
        assert "SETUP-PLAN.md" not in out
        assert "guides/*.md" not in out

    def test_usage_advertises_cheatsheet(self):
        usage = (Path(__file__).resolve().parents[2] / "docs" / "user" / "USAGE.md").read_text(
            encoding="utf-8"
        )
        assert "start with `booley cheat`" in usage
        assert "booley cheat --commands --project-files" in usage

    def test_missing_cheatsheet_is_reported(self, cheat, monkeypatch):
        # The packaged cheatsheet has no public override, so a broken install needs this.
        monkeypatch.setattr(tlr, "cheatsheet_path", lambda: Path("/nonexistent/cheat.md"))
        assert "cheatsheet not found" in cheat("--all", code=1).err


def test_command_table_matches_locations():
    """All public commands and their venues agree with top-level help."""
    text = cheatsheet_path().read_text(encoding="utf-8").split("### Metric-Driven Development")[0]
    sections = re.split(r"^#### ", text, flags=re.MULTILINE)[1:]
    locations = {}
    for section in sections:
        heading = section.splitlines()[0]
        for command, tail in re.findall(r"^\| `booley (\w+)` \| (.*)", section, re.MULTILINE):
            if heading == "Host-only commands":
                location = "host"
            elif heading == "Sandbox-only commands":
                location = "Sandbox"
            else:
                location = tail.split("|")[0].strip()
            assert command not in locations
            locations[command] = location
    assert locations == {
        name: location.value for name, location in tlr.command_locations().items()
    }


def test_skills_table_lists_every_packaged_skill():
    """Every packaged skill directory has a row in the cheatsheet Skills table (#1427)."""
    from booley.runtime.skill_links import withheld_skills

    _, bodies = cheatsheet.split_sections(cheatsheet_path().read_text(encoding="utf-8"))
    listed = set(re.findall(r"^\| `/([\w-]+)`", bodies["Skills"], re.MULTILINE))
    packaged = {path.name for path in skills_dir().iterdir() if (path / "SKILL.md").is_file()}
    assert packaged, "no packaged skills found; skills_dir() is wrong"
    assert listed == packaged - withheld_skills(frozenset())
    assert "booley-reviewed-commit" not in listed


def test_init_force_row_matches_its_help(monkeypatch, capsys):
    """The `init --force` row keeps caches, as `init --help` says, not a no-cache rebuild."""
    monkeypatch.setattr(sys, "argv", ["booley", "init", "--help"])
    with pytest.raises(SystemExit):
        tlr.main()
    force_help = " ".join(capsys.readouterr().out.split()).split("--force ")[1].split(" --")[0]
    row = next(
        line
        for line in cheatsheet_path().read_text(encoding="utf-8").splitlines()
        if line.startswith("| `booley init --force` |")
    )
    assert "caches" in force_help
    assert "keep caches" in row
    assert "no cache" not in row
