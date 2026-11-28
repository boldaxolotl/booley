"""``booley feedback list`` renders an aligned table in the harness view."""

from __future__ import annotations

import sys

import pytest

from booley.feedback.findings import Finding, append, read_log
from booley.harness import booley
from booley.presentation import colors
from booley.runtime import booley_dir as booley_dir_mod

_CREATED = "2026-01-01T00:00:00Z"
_EMOJI = "🔴🟡🔵💬📣✅"


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A Project with a Findings Log, and no ambient colour or Booley dir."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.setattr(colors, "COLORS_ENABLED", False)
    root = tmp_path / "project"
    (root / ".booley").mkdir(parents=True)
    (root / ".booley" / "booley.toml").write_text(
        '[project]\nname = "project"\n', encoding="utf-8"
    )
    booley_dir_mod.reset_cache()
    yield root
    booley_dir_mod.reset_cache()


def _log(project, *findings: Finding) -> None:
    for finding in findings:
        finding.created = _CREATED
        append(finding, project / ".booley")


@pytest.fixture
def run_list(project, capsys, monkeypatch):
    """Run ``booley -C <project> feedback list <flags>``; return what it wrote."""

    def run(*flags: str):
        monkeypatch.setattr(
            sys, "argv", ["booley", "-C", str(project), "feedback", "list", *flags]
        )
        capsys.readouterr()
        assert booley.main() == 0
        return capsys.readouterr()

    return run


def _mixed_log(project) -> None:
    _log(
        project,
        Finding(title="boom", severity="blocker", bucket="booley"),
        Finding(title="confusing", kind="friction", bucket="project"),
        Finding(title="genuinely useful on a real SoC", kind="impression"),
        Finding(title="doctor was clean", kind="win"),
        Finding(
            title="x" * 60, severity="note", bucket="booley", filed="https://example.invalid/3"
        ),
    )


def test_list_renders_an_aligned_table_with_words_not_emoji(project, run_list):
    _mixed_log(project)

    out = run_list().out

    lines = out.splitlines()
    assert lines[:7] == [
        "  ID    Kind            Bucket    Title" + " " * 46 + "Status",
        "  ───   ─────────────   ───────   " + "─" * 48 + "   " + "─" * 32,
        "  F-1   bug (blocker)   booley    boom" + " " * 44 + "   needs evidence",
        "  F-2   friction        project   confusing",
        "  F-3   impression      unknown   genuinely useful on a real SoC",
        "  F-4   win             —         doctor was clean",
        "  F-5   bug (note)      booley    " + "x" * 47 + "…   filed: https://example.invalid/3",
    ]
    assert lines[7:] == [
        "",
        "  bugs 2 (blocker 1 · workaround 0 · note 1)   friction 1   impressions 1   wins 1",
    ]
    title_column = lines[0].index("Title")
    assert all(line[title_column] != " " for line in lines[2:7])
    assert not any(char in out for char in _EMOJI)
    assert "|" not in out


def test_list_colors_bug_kind_by_severity_and_strips_to_plain(project, run_list, monkeypatch):
    _log(
        project,
        Finding(title="a", severity="blocker", bucket="project"),
        Finding(title="b", severity="workaround", bucket="project"),
        Finding(title="c", severity="note", bucket="project"),
        Finding(title="d", kind="friction", bucket="booley"),
    )
    plain = run_list().out

    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    colored = run_list().out

    assert "\x1b[31mbug (blocker)\x1b[0m" in colored
    assert "\x1b[38;5;208mbug (workaround)\x1b[0m" in colored
    assert "\x1b[2mbug (note)\x1b[0m" in colored
    assert "\x1b[38;5;208mneeds evidence\x1b[0m" in colored
    assert colors.strip_ansi(colored) == plain


_JSON_GOLDEN = """[
  {
    "title": "boom",
    "kind": "finding",
    "severity": "blocker",
    "bucket": "booley",
    "exposed_by": "",
    "step": "",
    "component": "",
    "repro": "",
    "observed": "",
    "expected": "",
    "notes": "",
    "sentiment": "",
    "verified_against_source": false,
    "origin": "setup",
    "attachments": [],
    "filed": "",
    "filed_at": "",
    "id": "F-1",
    "created": "2026-01-01T00:00:00Z"
  },
  {
    "title": "doctor was clean",
    "kind": "win",
    "severity": "note",
    "bucket": "unknown",
    "exposed_by": "",
    "step": "",
    "component": "",
    "repro": "",
    "observed": "",
    "expected": "",
    "notes": "",
    "sentiment": "",
    "verified_against_source": false,
    "origin": "setup",
    "attachments": [],
    "filed": "",
    "filed_at": "",
    "id": "F-2",
    "created": "2026-01-01T00:00:00Z"
  }
]
"""


def test_list_json_is_byte_identical(project, run_list):
    _log(
        project,
        Finding(title="boom", severity="blocker", bucket="booley"),
        Finding(title="doctor was clean", kind="win"),
    )

    assert run_list("--json").out == _JSON_GOLDEN


def test_list_keeps_one_row_per_entry_for_control_characters_in_user_text(project, run_list):
    _log(
        project,
        Finding(title="two\nlines\tand \x1b[31mred", bucket="project"),
        Finding(title="after", bucket="project", filed="a\nb"),
    )

    out = run_list().out

    rows = out.splitlines()[2:4]
    assert rows[0].endswith("two lines and red")
    assert rows[1].split() == ["F-2", "bug", "(note)", "project", "after", "filed:", "a", "b"]
    assert "\x1b[" not in out


def test_list_filters_by_kind_and_bucket_but_totals_count_the_whole_log(project, run_list):
    _mixed_log(project)

    by_kind = run_list("--kind", "win").out
    by_bucket = run_list("--bucket", "project").out

    assert [line.split()[0] for line in by_kind.splitlines()[2:3]] == ["F-4"]
    assert "F-1" not in by_kind
    assert [line.split()[0] for line in by_bucket.splitlines()[2:3]] == ["F-2"]
    assert "F-4" not in by_bucket
    for out in (by_kind, by_bucket):
        assert out.splitlines()[-1].strip() == (
            "bugs 2 (blocker 1 · workaround 0 · note 1)   friction 1   impressions 1   wins 1"
        )


def test_list_says_nothing_is_logged_for_an_empty_log(run_list):
    out = run_list().out

    assert out.startswith("Nothing logged yet (")
    assert "ID" not in out


def test_list_warns_on_stderr_about_unparseable_lines(project, run_list):
    _log(project, Finding(title="boom", bucket="booley"))
    log_path = read_log(project / ".booley").path
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("{not json\n")

    captured = run_list()

    assert "boom" in captured.out
    assert "1 unparseable line(s) skipped" in captured.err
