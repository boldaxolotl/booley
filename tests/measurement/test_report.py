"""The Measurement Report renderers: Markdown and terminal text from the view JSON (#3748)."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from booley.flows.metric_declarations import Better, FlowMetricValues
from booley.flows.sim.custom_metrics import CustomSimMetric
from booley.measurement import run_store
from booley.measurement.flow_metrics import flows_with_metric_declarations, metric_declarations
from booley.measurement.report import (
    agent_summary,
    markdown_report,
    terminal_report,
    write_markdown_report,
)
from booley.measurement.run_document import RunStatus, Verdict
from booley.measurement.run_store import FlowReport, MeasurementStore, StoredRun
from booley.presentation import colors
from tests.measurement.metrics_project_support import AREA, SYNTH
from tests.measurement.test_base_run import Entry, Table, build_run, values
from tests.measurement.test_run_store import (
    fingerprint,
    in_tree_repository,
    key_of,
    make_run,
    no_ambient_booley_dir,  # noqa: F401  autouse: no ambient Booley Directory in these tests
)
from tests.measurement.test_run_view import feature_repo, synth_entries, tree_of, view_of
from tests.runtime.test_commit_export import add_gitlink, commit_all, git, write


def section(markdown: str, title: str) -> str:
    """The body of the Markdown section *title*; empty when the report has none."""
    marker = f"## {title}\n"
    if marker not in markdown:
        return ""
    return markdown.split(marker, 1)[1].split("\n## ", 1)[0]


def state_line(markdown: str, terminal: str) -> str:
    """The Markdown state line; no colour word is left in either report."""
    assert not re.search(r"\b(Red|Amber|Green)\b", markdown + terminal)
    return markdown.splitlines()[2]


def metric_row(markdown: str, metric: str) -> list[str]:
    """The cells of the metric table row for *metric*."""
    (row,) = [
        line
        for line in section(markdown, "Metrics").splitlines()
        if line.startswith("|") and f"| {metric} |" in line
    ]
    return [cell.strip() for cell in row.strip("|").split("|")]


def failing_world(tmp_path: Path) -> tuple[Path, MeasurementStore, StoredRun, str, str]:
    """Two commits on ``feature`` and a run of the head with one unmet and one error result."""
    repo, _, first = feature_repo(tmp_path)
    write(repo / "extra.v", "module e; endmodule\n")
    head = commit_all(repo, "second")
    store = MeasurementStore(repo / ".booley")
    table = Table("synth", synth_entries(), target="core")
    stored = store.write(build_run(key_of(repo, head), "r1", (table,)), [])
    return repo, store, stored, head, first


def test_reports_render_from_the_view_json_alone(tmp_path: Path) -> None:
    repo, store, stored, head, first = failing_world(tmp_path)
    view = view_of(repo, store, stored, head)
    other = view_of(repo, store, stored, head, base=first)
    kept = {path.name for path in stored.path.parent.iterdir()}

    written = write_markdown_report(view)
    first_text = written.read_text(encoding="utf-8")
    write_markdown_report(other)

    assert written == Path(view["view"]["paths"]["markdown"])
    assert first_text == markdown_report(view)
    assert written.read_text(encoding="utf-8") == markdown_report(other) != first_text
    assert {path.name for path in stored.path.parent.iterdir()} == kept | {written.name}

    # The JSON round trip is the whole input: no repository, store or clock is read.
    copied = json.loads(json.dumps(view))
    before = (markdown_report(copied), terminal_report(copied, width=100))
    repo.rename(tmp_path / "gone")
    assert (markdown_report(copied), terminal_report(copied, width=100)) == before
    assert before[0] == first_text


def test_unmet_and_error_rows_lead_with_excerpt_and_rerun_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, store, stored, head, _ = failing_world(tmp_path)
    view = view_of(repo, store, stored, head)

    assert view["view"]["counts"] == {
        "met": 1,
        "unmet": 1,
        "error": 1,
        "tracked": 1,
        "not_evaluated": 1,
        "enforced": 4,
        "enforced_error": 1,
        "tracked_error": 0,
        "enforced_not_evaluated": 1,
        "tracked_not_evaluated": 0,
    }
    assert [(e["key"], e["verdict"], e["excerpt"]) for e in view["view"]["excerpts"]] == [
        ("area_um2_max", "unmet", "too big"),
        ("area_kge_max", "error", "boom"),
    ]
    markdown = markdown_report(view)

    assert state_line(markdown, terminal_report(view)) == "**Failed metrics: not accepted**"
    assert markdown.splitlines()[3:5] == [
        "",
        "**1 unmet, 1 error, 1 not evaluated of 4 enforced**",
    ]
    assert markdown.index("## Failing") < markdown.index("## Metrics")
    failing = section(markdown, "Failing")
    assert "core synth area_um2_max: 9 vs ≤ 5, unmet" in failing
    assert "core synth area_kge_max: — vs ≤ 5.0, error" in failing
    assert "too big" in failing
    assert "boom" in failing
    assert "booley measure --target core\nbooley measure\n" in failing
    assert "Run r1: failing" in markdown

    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    terminal = terminal_report(view)
    assert colors.red("unmet") in terminal
    assert colors.red("error") in terminal
    assert colors.green("met") in terminal
    assert colors.red("Run r1: failing") in terminal
    assert colors.red("1 unmet, 1 error, 1 not evaluated of 4 enforced") in terminal


_TIMEOUT = "lite: synthesis execution timeout"


@pytest.mark.parametrize(
    ("entries", "status", "counts", "line"),
    [
        pytest.param(
            (
                Entry("cell_count_max", "cell_count", 90, bound=100),
                Entry("area_kge_max", "area_kge", 4, bound=5),
                Entry("area_um2", "area_um2", None, verdict=Verdict.ERROR, detail=_TIMEOUT),
                Entry("wns_ns", "wns_ns", None, verdict=Verdict.ERROR, detail=_TIMEOUT),
            ),
            RunStatus.COMPLETED,
            {"error": 2, "enforced_error": 0, "tracked_error": 2},
            "2 of 2 enforced met; 2 tracked errors",
            id="errors",
        ),
        pytest.param(
            (
                Entry("cell_count_max", "cell_count", 90, bound=100),
                Entry("area_um2", "area_um2", None, verdict=Verdict.NOT_EVALUATED),
                Entry("wns_ns", "wns_ns", None, verdict=Verdict.NOT_EVALUATED),
            ),
            RunStatus.CANCELLED,
            {"enforced_not_evaluated": 0, "tracked_not_evaluated": 2},
            "1 of 1 enforced met; 2 tracked not evaluated",
            id="not-evaluated",
        ),
    ],
)
def test_verdict_line_counts_tracked_problems_apart_from_enforced_bounds(
    tmp_path: Path,
    entries: tuple[Entry, ...],
    status: RunStatus,
    counts: dict[str, int],
    line: str,
) -> None:
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    run = build_run(key_of(repo, head), "r1", (Table("synth", entries),), status=status)
    view = view_of(repo, store, store.write(run, []), head)

    assert {name: view["view"]["counts"][name] for name in counts} == counts
    assert f"**{line}**" in markdown_report(view)
    assert line in terminal_report(view)


def test_agent_summary_is_bounded_and_keeps_verdict_and_paths(tmp_path: Path) -> None:
    repo, store, stored, head, _ = failing_world(tmp_path)
    view = view_of(repo, store, stored, head)
    paths = view["view"]["paths"]

    short = agent_summary(view).splitlines()

    assert short[0] == "1 unmet, 1 error, 1 not evaluated of 4 enforced"
    assert short[1].startswith("Run ") and short[1].endswith(": failing")
    assert short[2:4] == [
        "core synth area_um2_max: 9 vs ≤ 5, unmet",
        "core synth area_kge_max: — vs ≤ 5.0, error",
    ]
    assert short[4:] == [f"Markdown: {paths['markdown']}", f"JSON: {paths['json']}"]

    view["view"]["excerpts"] = (view["view"]["excerpts"] * 13)[:25]  # 25 failing rows
    long = agent_summary(view).splitlines()

    assert long[0] == short[0]
    assert len(long) == 2 + 20 + 1 + 2  # verdict, header, 20 rows, the remainder, paths
    assert long[22] == "... and 5 more failing rows in the Markdown report"
    assert long[-2:] == short[-2:]
    assert "too big" not in "\n".join(long)  # no excerpt, no suggested command
    assert "booley measure" not in "\n".join(long)


def test_identical_tree_commit_reports_measured_as_and_its_own_base(tmp_path: Path) -> None:
    repo, _ = in_tree_repository(tmp_path / "repo")
    write(repo / ".booley" / "config" / "metrics.toml", SYNTH + AREA)
    base_a = commit_all(repo, "rules")
    git(repo, "checkout", "-q", "-b", "feature")
    write(repo / "rtl.v", "module b; endmodule\n")
    write(repo / ".booley" / "config" / "metrics.toml", SYNTH + "area_kge_max = 80\n")
    first = commit_all(repo, "first")
    git(repo, "checkout", "-q", "main")
    write(repo / "rtl.v", "module b; endmodule\n")
    write(repo / ".booley" / "config" / "metrics.toml", SYNTH + "area_kge_max = 70\n")
    new_base = commit_all(repo, "main moved on")
    second = git(repo, "commit-tree", tree_of(repo, first), "-p", new_base, "-m", "same tree")
    store = MeasurementStore(repo / ".booley")
    stored = store.write(make_run(key_of(repo, first), "r1", flow="synth"), [])

    other_view = view_of(repo, store, stored, second)
    own_view = view_of(repo, store, stored, first)
    other, own = markdown_report(other_view), markdown_report(own_view)

    seen, mine = other_view["view"], own_view["view"]
    assert seen["commit"]["measured_as"] == first
    assert (seen["commit"]["sha"], seen["commit"]["tree"]) == (second, tree_of(repo, first))
    assert seen["base"]["commit"] == new_base
    assert [f["path"] for f in seen["changed"]["files"]] == [".booley/config/metrics.toml"]
    assert seen["amber"] == ["metrics.toml changed"]
    assert mine["commit"]["measured_as"] is None
    assert mine["base"]["commit"] == base_a
    assert sorted(f["path"] for f in mine["changed"]["files"]) == [
        ".booley/config/metrics.toml",
        "rtl.v",
    ]
    assert mine["amber"] == ["metrics.toml changed"]

    assert f"measured as `{first[:7]}`, identical tree" in other
    assert f"Base `{new_base[:7]}`" in other
    assert "1 file changed (1 modified), 0 submodules" in other
    assert "- M .booley/config/metrics.toml (protected)" in other
    assert "- M rtl.v" not in other
    assert "measured as" not in own
    assert f"Base `{base_a[:7]}`" in own
    assert "- M rtl.v" in own


def test_two_bases_give_two_base_sections_and_the_same_verdicts(tmp_path: Path) -> None:
    repo, store, stored, head, first = failing_world(tmp_path)
    main = git(repo, "rev-parse", "main")

    default_view = view_of(repo, store, stored, head)
    chosen_view = view_of(repo, store, stored, head, base=first)
    default, chosen = markdown_report(default_view), markdown_report(chosen_view)

    assert chosen_view["view"]["base"] == {
        "commit": first,
        "choice": "--base, used as given",
        "requested": first,
        "no_base": None,
        "subject": "feature work",
        "head": {"ahead": 0, "behind": 1},
    }
    for same_key in ("counts", "excerpts"):
        assert default_view["view"][same_key] == chosen_view["view"][same_key]
    assert default_view["tables"] == chosen_view["tables"]

    assert f"Base `{main[:7]}` " in default
    used = "(--base, used as given; 1 commit behind HEAD)"
    assert f"- Base `{first[:7]}` feature work {used}" in chosen
    assert f"`booley measure --all {main[:12]}`" in default
    assert f"`booley measure --all {first[:12]}`" in chosen
    assert default_view["view"]["base_run"]["command"] == f"booley measure --all {main}"
    assert section(default, "Changed files") != section(chosen, "Changed files")
    assert default.splitlines()[:5] == chosen.splitlines()[:5]  # the state and verdict lines
    for same in ("Failing", "Metrics"):
        assert section(default, same) == section(chosen, same) != ""


def test_loosened_rule_turns_header_amber_and_lists_its_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = in_tree_repository(tmp_path / "repo")
    write(
        repo / ".booley" / "config" / "metrics.toml",
        SYNTH + "area_kge_max = 60\ncell_count_max = 100\n",
    )
    commit_all(repo, "rules")
    git(repo, "checkout", "-q", "-b", "feature")
    write(
        repo / ".booley" / "config" / "metrics.toml",
        SYNTH
        + 'cell_count_max = 90\narea_kge_max = 80\nnotes = { area_kge_max = "after DSP sharing" }\n',
    )
    head = commit_all(repo, "loosen")
    entries = (
        Entry("cell_count_max", "cell_count", 85, bound=90),
        Entry("area_kge_max", "area_kge", 70, bound=80),
    )
    store = MeasurementStore(repo / ".booley")
    table = Table("synth", entries, target="synth_core")
    stored = store.write(build_run(key_of(repo, head), "r1", (table,)), [])
    view = view_of(repo, store, stored, head)

    markdown = markdown_report(view)

    summary = agent_summary(view).splitlines()
    assert summary[:2] == ["2 of 2 enforced met", "Run r1: metrics.toml changed"]
    assert "Run r1: metrics.toml changed" in markdown
    assert state_line(markdown, terminal_report(view)) == (
        "**No failed metrics, needs review (metrics.toml changed)**"
    )
    assert "- metrics.toml changed" in section(markdown, "Warnings")
    assert "- protected edits: .booley/config/metrics.toml" in section(markdown, "Changed files")
    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    terminal = terminal_report(view)
    assert colors.amber("Run r1: metrics.toml changed") in terminal
    assert colors.green("Run r1: metrics.toml changed") not in terminal
    assert colors.green("2 of 2 enforced met") not in terminal  # not an all-green verdict
    assert colors.amber("2 of 2 enforced met") in terminal


def test_thirty_changed_files_show_twenty_and_a_remainder(tmp_path: Path) -> None:
    repo, _, _ = feature_repo(tmp_path)
    for index in range(27):
        write(repo / f"f{index:02d}.v", "module m; endmodule\n")
    write(repo / "z.sdc", "create_clock\n")
    write(repo / ".booley" / "config" / "metrics.toml", SYNTH + AREA)
    head = commit_all(repo, "many")
    store = MeasurementStore(repo / ".booley")
    run = make_run(key_of(repo, head), "r1", flow="synth")
    stored = store.write(run, [])

    changed = section(markdown_report(view_of(repo, store, stored, head)), "Changed files")

    lines = changed.strip().splitlines()
    assert "- 30 files changed" in lines[0]  # rtl.v from feature_repo counts too
    assert (
        len([line for line in lines if line.startswith("- A ") or line.startswith("- M ")]) == 20
    )
    assert "- ... and 10 more" in lines
    assert "- constraint edits: z.sdc" in lines
    assert "- protected edits: .booley/config/metrics.toml" in lines


def test_delta_reads_no_base_run_then_no_base_value(tmp_path: Path) -> None:
    repo, _, head = feature_repo(tmp_path)
    base = git(repo, "rev-parse", "main")
    store = MeasurementStore(repo / ".booley")
    entries = (
        Entry("cell_count_max", "cell_count", 90, bound=100),
        Entry("area_um2", "area_um2", 12.0),
        Entry("area_kge", "area_kge", 12.3),
    )
    table = Table("synth", entries, values(plain={"cell_count": 90, "tests_total": 5}))
    ipc = (CustomSimMetric("ipc", Better.HIGHER, "instr/cycle"),)
    sim = Table(
        "sim",
        (Entry("smoke.ipc", "ipc", 1.1, prefix="smoke", test_run="smoke@1"),),
        values(per_test={"ipc": {"smoke@1": 1.1}}),
        custom=ipc,
    )
    stored = store.write(build_run(key_of(repo, head), "head", (table, sim)), [])
    document = json.loads(stored.path.read_text(encoding="utf-8"))
    assert document["rules"][1]["custom_metrics"] == [
        {"name": "ipc", "better": "higher", "unit": "instr/cycle", "sentinel": None}
    ]

    without = markdown_report(view_of(repo, store, stored, head))

    assert section(without, "Metrics").count("no base run") == 4
    assert f"no base run; create it with `booley measure --all {base[:12]}`" in without

    base_values = values(plain={"cell_count": 80, "area_kge": 12.0, "tests_total": 5})
    base_sim = Table("sim", values=values(per_test={"ipc": {"smoke@1": 1.3}}), custom=ipc)
    store.write(
        build_run(
            key_of(repo, base),
            "base",
            (Table("synth", values=base_values), base_sim),
            toolchain=fingerprint("sha256:b"),
        ),
        [],
    )
    compared = markdown_report(view_of(repo, store, stored, head))

    assert metric_row(compared, "area_um2")[6] == "no base value"
    assert metric_row(compared, "cell_count")[6] == "+10"
    assert metric_row(compared, "area_kge")[6] == "+0.3"  # not 0.3000000000000007
    assert "base run `base`" in compared
    assert "toolchain differs from the base run: booley" in compared
    assert "worse than base: core synth cell_count_max 80 → 90" in compared
    assert metric_row(compared, "ipc (instr/cycle)")[6] == "-0.2"
    assert "worse than base: core sim smoke.ipc 1.3 → 1.1" in compared

    # The commit on ``main`` is its own base: no Base, no Δ, nothing compared.
    own = store.write(make_run(key_of(repo, base), "own", flow="synth"), [])
    own_view = view_of(repo, store, own, base)
    assert own_view["view"]["changed"] is None
    alone = markdown_report(own_view)
    assert metric_row(alone, "cell_count")[6] == "no base"
    assert "- no base: the measured commit" in alone
    assert "create it with" not in alone


def test_tests_total_drop_is_warned_once(tmp_path: Path) -> None:
    repo, _, head = feature_repo(tmp_path)
    base = git(repo, "rev-parse", "main")
    store = MeasurementStore(repo / ".booley")
    head_table = Table(
        "sim",
        (Entry("tests_total_min", "tests_total", 8, bound=5),),
        values(plain={"tests_total": 8}),
    )
    base_table = Table(
        "sim",
        (Entry("tests_total_min", "tests_total", 10, bound=5),),
        values(plain={"tests_total": 10}),
    )
    store.write(build_run(key_of(repo, base), "base", (base_table,)), [])
    stored = store.write(build_run(key_of(repo, head), "head", (head_table,)), [])
    view = view_of(repo, store, stored, head)

    markdown = markdown_report(view)

    assert [w["key"] for w in view["view"]["base_run"]["worsened"]] == ["tests_total_min"]
    warnings = section(markdown, "Warnings")
    assert warnings.count("tests_total") == 1
    assert "- `tests_total` dropped: core sim 10 → 8" in warnings
    assert "worse than base" not in markdown


def test_stopped_and_cancelled_runs_say_so_in_the_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    entries = (
        Entry("cell_count_max", "cell_count", None, bound=100),
        Entry("area_um2_max", "area_um2", None, bound=100),
    )
    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    for status, headline, line in (
        (
            RunStatus.STOPPED,
            "Run r-stopped: stopped",
            "stopped early: 2 not evaluated, use `--all`",
        ),
        (RunStatus.CANCELLED, "Run r-cancelled: cancelled", "cancelled"),
    ):
        run = build_run(
            key_of(repo, head),
            f"r-{status.value}",
            (Table("synth", entries),),
            status=status,
            verdict=Verdict.NOT_EVALUATED,
        )
        view = view_of(repo, store, store.write(run, []), head)

        markdown = markdown_report(view)
        terminal = terminal_report(view)

        assert headline in section(markdown, "Run")
        assert f"- {line}" in section(markdown, "Run")
        assert f"**No failed metrics, needs review ({status.value})**" in markdown
        assert "**2 not evaluated of 2 enforced**" in markdown
        assert colors.amber(headline) in terminal
        assert colors.green(headline) not in terminal


def test_markdown_needs_no_path_to_understand_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    monkeypatch.setattr(run_store, "REPORT_CAP_BYTES", 10)
    sources = tmp_path / "sources"
    for name, size in (("a.rpt", 4), ("big.rpt", 20)):
        write(sources / name, "x" * size)
    reports = [FlowReport("acme:core:1.0#top", "synth", sources / n) for n in ("a.rpt", "big.rpt")]
    table = Table("synth", synth_entries())
    stored = store.write(build_run(key_of(repo, head), "r1", (table,)), reports)

    markdown = markdown_report(view_of(repo, store, stored, head))

    root = str(stored.path.parent)
    assert "too big" in section(markdown, "Failing")
    assert "boom" in section(markdown, "Failing")
    assert markdown.count(root) >= 2
    assert root not in markdown.split("## Files")[0]
    assert "core synth: big.rpt (20 bytes, not kept)" in section(markdown, "Files")
    assert "a.rpt" in section(markdown, "Files")


def test_targets_without_metrics_are_named_on_one_line(tmp_path: Path) -> None:
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    table = Table("synth", (Entry("cell_count_max", "cell_count", 90, bound=100),))
    targets = ("acme:b:1.0#x", "acme:core:1.0#top", "acme:other:1.0#top", "acme:a:1.0#x")
    run = replace(build_run(key_of(repo, head), "r1", (table,)), targets=targets)
    stored = store.write(run, [])

    view = view_of(repo, store, stored, head)

    line = "Targets with no metrics: acme:b:1.0#x, acme:other:1.0#top, acme:a:1.0#x"
    assert state_line(markdown_report(view), terminal_report(view)) == "**Accepted**"
    for text in (markdown_report(view), terminal_report(view)):
        assert text.count("Targets with no metrics") == 1
        assert line in text
    only_tabled = replace(run, run_id="r2", targets=("acme:core:1.0#top",))
    every = view_of(repo, store, store.write(only_tabled, []), head)
    assert "Targets with no metrics" not in markdown_report(every)
    assert "Targets with no metrics" not in terminal_report(every)


def test_a_stored_view_from_an_older_release_still_renders(tmp_path: Path) -> None:
    """A stored 0.5.x ``measure`` Job report can name a separate Booley Directory."""
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    stored = store.write(make_run(key_of(repo, head), "r1", flow="synth"), [])
    full = view_of(repo, store, stored, head)
    view = full["view"]
    view["commit"].update(booley_tree="a" * 40, booley_commit="b" * 40, measured_as="d" * 40)
    view["base"]["requested"] = "e" * 40
    view["rules_base"] = {"commit": "c" * 40, "choice": "merge-base with local main"}
    view["protected_edits"]["booley_directory"] = ["booley.toml", "metrics.toml"]

    markdown = markdown_report(full)

    header = section(markdown, "Run")
    assert f"Booley Directory commit `{'b' * 7}`" in header
    assert f"rules Base `{'c' * 7}` (merge-base with local main)" in header
    assert f"requested `{'e' * 7}`" in header
    for text in (markdown.split("## Files")[0], terminal_report(full).split("\nFiles\n")[0]):
        assert not re.search(r"\b[0-9a-f]{40}\b", text)
        assert "tree `" not in text
    for block, keys in ((view["commit"], ("head",)), (view["base"], ("subject", "head"))):
        for key in keys:
            block.pop(key, None)
    assert "HEAD" not in section(markdown_report(full), "Run")
    assert "protected edits in the Booley Directory: booley.toml, metrics.toml" in markdown
    view["rules_base"] = {"commit": None, "no_base": "neither origin/HEAD nor local main exists"}
    assert "- rules: no base: neither origin/HEAD nor local main exists" in markdown_report(full)


def busy_view(tmp_path: Path) -> dict[str, Any]:
    """A view with submodule bumps, a tests diff, a failing and a never-started table."""
    repo, _ = in_tree_repository(tmp_path / "repo")
    write(repo / ".booley" / "config" / "tests.toml", "a = 1\n")
    git(repo, "add", "-f", ".booley/config/tests.toml")
    add_gitlink(repo, "ip/sub", "a" * 40)
    add_gitlink(repo, "ip/gone", "d" * 40)
    commit_all(repo, "base", staged_only=True)
    git(repo, "checkout", "-q", "-b", "feature")
    write(repo / ".booley" / "config" / "tests.toml", "a = 2\n")
    write(repo / ".booley" / "config" / "metrics.toml", "[broken\n")
    write(repo / "top.sdc", "create_clock\n")
    git(repo, "add", "-f", ".booley/config/tests.toml", ".booley/config/metrics.toml", "top.sdc")
    add_gitlink(repo, "ip/sub", "b" * 40)
    add_gitlink(repo, "ip/new", "c" * 40)
    git(repo, "update-index", "--force-remove", "ip/gone")
    head = commit_all(repo, "head\n\nbody with a fence\n```\ncode\n```", staged_only=True)
    keyed = key_of(repo, head)
    store = MeasurementStore(repo / ".booley")
    store.write(make_run(keyed, "r0", minute=-5, verdict="unmet", flow="synth"), [])
    sim = Table(
        "sim",
        (
            Entry(
                "tests_failed_max",
                "tests_failed",
                2,
                bound=0,
                verdict=Verdict.UNMET,
                detail="2 bad",
            ),
        ),
        values(plain={"tests_failed": 2, "tests_total": 9}),
    )
    never = Entry("cell_count_max", "cell_count", None, bound=100, verdict=Verdict.NOT_EVALUATED)
    synth = Table("synth", (never,))
    toolchain = replace(fingerprint(), image="sha256:img", booley_note="dev install")
    run = build_run(keyed, "r1", (sim, synth), toolchain=toolchain)
    run = replace(run, tables=(run.tables[0], replace(run.tables[1], wall_time_s=None)))
    run = replace(run, protected_paths=(".booley/config/tests.toml", "ip/sub"))
    stored = store.write(run, [])
    (stored.path.parent / "rX.json").write_bytes(b"{not json")
    return view_of(repo, store, stored, head)


def test_submodules_tests_diff_and_failing_tests_render(tmp_path: Path) -> None:
    view = busy_view(tmp_path)

    markdown = markdown_report(view)
    terminal = terminal_report(view, width=120)

    changed = section(markdown, "Changed files")
    assert f"- submodule ip/sub {'a' * 7}..{'b' * 7}" in changed
    assert f"- submodule ip/new added {'c' * 7}" in changed
    assert f"- submodule ip/gone removed {'d' * 7}" in changed
    assert "- protected edits: .booley/config/metrics.toml, .booley/config/tests.toml" in changed
    assert "- constraint edits: top.sdc" in changed
    assert "- 3 files changed (2 added, 1 modified), 3 submodules" in changed
    data = view["view"]["changed"]
    rows = [(f["path"], f["status"], f["protected"], f["constraint"]) for f in data["files"]]
    assert rows == [
        (".booley/config/metrics.toml", "A", True, False),
        (".booley/config/tests.toml", "M", True, False),
        ("top.sdc", "A", False, True),
    ]
    (bumped,) = [s for s in data["submodules"] if s["path"] == "ip/sub"]
    assert (bumped["old"], bumped["new"]) == ("a" * 40, "b" * 40)
    assert (bumped["files"], bumped["protected"]) == (None, False)
    assert (data["file_count"], data["submodule_count"]) == (3, 3)
    assert view["view"]["protected_edits"]["repository"] == [
        ".booley/config/metrics.toml",
        ".booley/config/tests.toml",
    ]
    assert view["view"]["amber"] == ["metrics.toml changed", "tests.toml changed"]
    assert "````\n" in markdown  # the body's fence is shorter than the one around it
    assert "body with a fence" in section(markdown, "Run")
    assert "- core sim: 2 failed of 9 tests" in section(markdown, "Failing tests")
    assert "- core synth: not started" in section(markdown, "Wall time")
    assert "- core sim: 1s" in section(markdown, "Wall time")
    header = section(markdown, "Run")
    assert "earlier: unmet" in header
    assert "- history:" in header
    assert "rX.json" in header
    assert "- Toolchain: Booley sha256:a (build); dev install\n" in header
    assert view["toolchain"]["image"] == "sha256:img" and view["toolchain"]["tools"]
    titles = "Run,Changed files,Failing,Metrics,Wall time,Warnings,Failing tests,Files"
    assert re.findall(r"^## (.+)$", markdown, flags=re.M) == titles.split(",")
    assert "metrics.toml changed" in terminal
    assert "tests.toml changed" in terminal
    assert "ip/sub" in terminal
    assert "not started" in terminal


def test_failing_tests_list_test_runs_first_lines_and_the_report(tmp_path: Path) -> None:
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    reason = "booley: git rev-parse HEAD: the measurement checkout is not a git repository"
    failing = [f"t00: {reason}", "t01", *(f"t{index:02d}: boom" for index in range(2, 20))]
    unmet = Entry(
        "tests_failed_max", "tests_failed", 23, bound=0, verdict=Verdict.UNMET, detail="23 bad"
    )
    listed = FlowMetricValues(
        plain={"tests_failed": 23, "tests_total": 25},
        per_clock={},
        counted_items={"tests_failed": failing},
    )
    table = Table("sim", (unmet,), listed)
    source = tmp_path / "sources" / "report.json"
    write(source, "{}")
    stored = store.write(
        build_run(key_of(repo, head), "r1", (table,)),
        [FlowReport("acme:core:1.0#top", "sim", source)],
    )
    view = view_of(repo, store, stored, head)

    markdown = markdown_report(view)
    terminal = terminal_report(view, width=200)

    tests = section(markdown, "Failing tests")
    assert "- core sim: 23 failed of 25 tests" in tests
    assert f"t00: {reason}\n" in tests
    assert "\nt01\n" in tests
    assert "... and 3 more" in tests
    assert f"- core sim report: `{stored.path.parent / 'r1' / '0-sim' / 'report.json'}`" in tests
    assert f"    t00: {reason}" in terminal
    assert "**1 unmet of 1 enforced**" in markdown
    old: dict[str, Any] = json.loads(json.dumps(view))
    del old["tables"][0]["values"]["counted_items"]
    for text in (markdown_report(old), terminal_report(old)):
        assert "core sim: 23 failed of 25 tests" in text
        assert "t00" not in text


def test_unmet_lint_and_mutation_tables_list_their_items_and_report(tmp_path: Path) -> None:
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    errors = [f"rtl/x.v:{line}: bad {line}" for line in range(1, 21)]
    warnings = ["rtl/a.v:3 WIDTH: wide", "rtl/b.v:4 UNUSED: unused"]
    survivors = ["MUT-1 negate a.v:4: 'a' -> 'b'", "MUT-2 swap a.v:9: '+' -> '-'"]
    lint = Table(
        "lint",
        (
            Entry("errors_max", "errors", 23, bound=0, verdict=Verdict.UNMET),
            Entry("warnings_max", "warnings", 2, bound=0, verdict=Verdict.UNMET),
        ),
        FlowMetricValues(
            {"errors": 23, "warnings": 2},
            {},
            counted_items={"errors": errors, "warnings": warnings},
        ),
    )
    mutation = Table(
        "mutation",
        (
            Entry("mutation_score_min", "mutation_score", 50, bound=80, verdict=Verdict.UNMET),
            Entry("mutants_survived_max", "mutants_survived", 2, bound=1, verdict=Verdict.UNMET),
        ),
        FlowMetricValues(
            {"mutation_score": 50, "mutants_survived": 2},
            {},
            counted_items={"mutants_survived": survivors},
        ),
    )
    other = Table(
        "lint",
        (Entry("warnings_max", "warnings", 1, bound=5),),
        FlowMetricValues({"warnings": 1}, {}, counted_items={"warnings": ["rtl/o.v:1 W: met"]}),
        identity="acme:other:1.0#top",
        target="other",
    )
    sources = {"acme:core:1.0#top": ["lint", "mutation"], "acme:other:1.0#top": ["lint"]}
    reports = []
    for identity, flows in sources.items():
        for flow in flows:
            source = (
                tmp_path
                / "sources"
                / identity.replace(":", "_").replace("#", "_")
                / flow
                / "report.json"
            )
            write(source, "{}")
            reports.append(FlowReport(identity, flow, source))
    stored = store.write(build_run(key_of(repo, head), "r1", (lint, mutation, other)), reports)
    view = view_of(repo, store, stored, head)

    markdown = markdown_report(view)
    terminal = terminal_report(view, width=200)

    found = section(markdown, "Lint findings")
    assert "- core lint: 23 errors" in found
    assert errors[0] in found
    assert "... and 3 more" in found
    assert "- core lint: 2 warnings" in found
    assert all(line in found for line in warnings)
    assert f"- core lint report: `{stored.path.parent / 'r1' / '0-lint' / 'report.json'}`" in found
    assert "other" not in found
    survived = section(markdown, "Survived Mutants")
    assert all(line in survived for line in survivors)
    assert "... and" not in survived
    assert survived.count("core mutation report: `") == 1
    assert (
        survived.count("- core mutation: 2 survived Mutants") == 1
    )  # both bounds unmet, one list
    assert found.count("core lint report: `") == 1  # errors and warnings unmet, one path
    assert f"    {errors[0]}" in terminal
    assert all(f"    {line}" in terminal for line in survivors)
    assert "**4 unmet of 5 enforced**" in markdown
    old: dict[str, Any] = json.loads(json.dumps(view))
    for table in old["tables"]:
        del table["values"]["counted_items"]
    for text in (markdown_report(old), terminal_report(old)):
        assert "core lint: 23" not in text
        assert "Survived Mutants" not in text
        assert "unmet of 5 enforced" in text


def test_wordings_numbers_and_markdown_escaping_of_user_text(tmp_path: Path) -> None:
    repo, store, stored, head, first = failing_world(tmp_path)
    view: dict[str, Any] = json.loads(json.dumps(view_of(repo, store, stored, head, base=first)))
    view["view"]["base"]["requested"] = "e" * 40  # a --base replaced by its merge-base
    view["view"]["base_run"]["problem"] = "unreadable run file"
    view["view"]["commit"]["subject"] = "<!-- hide * the rest"
    view["view"]["changed"]["files"][0]["path"] = "tests/__init__.py"
    (unmet,) = [r for r in view["tables"][0]["results"] if r["key"] == "area_um2_max"]
    unmet["value"] = 1234567  # 7 digits
    (bound,) = [b for b in view["rules"][0]["bounds"] if b["key"] == "area_um2_max"]
    bound["value"] = 1234566

    markdown = markdown_report(view)

    assert f"requested `{'e' * 7}`" in section(markdown, "Run")
    assert "- base run unreadable: unreadable run file" in section(markdown, "Run")
    assert f"- Commit `{head[:7]}` \\<!-- hide \\* the rest (HEAD)" in section(markdown, "Run")
    assert "A tests/\\_\\_init\\_\\_.py" in section(markdown, "Changed files")
    assert "1234567 vs ≤ 1234566, unmet" in section(markdown, "Failing")


def test_a_target_run_is_never_reported_as_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, head = feature_repo(tmp_path)
    (tmp_path / "job").mkdir()
    store = MeasurementStore(tmp_path / "job")
    table = Table("synth", (Entry("cell_count_max", "cell_count", 90, bound=100),))
    stored = store.write(build_run(key_of(repo, head), "scoped", (table,)), [])
    project_store = MeasurementStore(repo / ".booley")
    base = git(repo, "rev-parse", "main")
    project_store.write(make_run(key_of(repo, base), "base", flow="synth"), [])
    view = view_of(repo, project_store, stored, head, target="acme:ip:core:1#core")
    in_project = project_store.write(make_run(key_of(repo, head), "full", flow="synth"), [])
    full = view_of(repo, project_store, in_project, head)["view"]

    seen = view["view"]
    assert (seen["history"], seen["target"]) == (None, "acme:ip:core:1#core")
    assert seen["base_run"]["base_run_id"] == "base"
    assert seen["paths"]["json"] == str(stored.path)
    assert str(tmp_path / "job") in seen["paths"]["markdown"]
    assert full["target"] is None and full["history"] is not None

    markdown = markdown_report(view)
    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    terminal = terminal_report(view)

    assert "Run scoped: not stored" in section(markdown, "Run")
    assert "`--target` `acme:ip:core:1#core`: only its tables" in section(markdown, "Run")
    assert "for this tree" not in markdown
    assert "measured" not in section(markdown, "Run").replace("never makes the commit", "")
    assert "**No failed metrics, needs review (not stored)**" in markdown
    assert "**1 of 1 enforced met**" in markdown
    assert colors.green("Run scoped: not stored") not in terminal
    assert colors.amber("Run scoped: not stored") in terminal


# 1234.56789 as the report shows it in each unit a built-in Booley Flow declares.
SHOWN_BY_UNIT = {
    "ns": "1234.568",
    **dict.fromkeys(("%", "MHz", "kGE", "BRAM tiles"), "1234.6"),
    **dict.fromkeys(("ps", "μm²", "cells", "LUTs", "FFs", "DSPs"), "1235"),
    **dict.fromkeys(("cycles", "tests", "Mutants", "errors", "warnings"), "1235"),
}


@pytest.mark.parametrize("flow", flows_with_metric_declarations())
def test_every_declared_metric_shows_in_the_precision_of_its_unit(
    tmp_path: Path, flow: str
) -> None:
    """Fails when a built-in Booley Flow declares a unit that has no precision rule."""
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    declared = metric_declarations(flow)
    table = Table(flow, tuple(Entry(item.name, item.name, 1234.56789) for item in declared))
    stored = store.write(build_run(key_of(repo, head), "r1", (table,)), [])

    markdown = markdown_report(view_of(repo, store, stored, head))

    shown = {item.name: metric_row(markdown, item.name)[4] for item in declared}
    assert shown == {item.name: SHOWN_BY_UNIT[item.unit] for item in declared}


@pytest.mark.parametrize(
    ("key", "value", "bound", "met", "base", "shown", "move"),
    [
        pytest.param(
            "area_kge_max",
            17.1022178874,
            17.25,
            True,
            17.0982178874,
            ("17.1", "≤ 17.25", "+0.004"),
            "17.098 → 17.102",
            id="written-bound-and-small-delta",
        ),
        pytest.param(
            "wns_ns_min",
            -0.0004,
            0,
            False,
            -0.0004,
            ("-0.0004", "≥ 0.000", "+0.000"),
            None,
            id="unmet-would-look-met",
        ),
        pytest.param(
            "area_kge_min",
            17.25,
            17.25,
            True,
            17.0,
            ("17.25", "≥ 17.25", "+0.2"),
            "17.0 → 17.2",
            id="met-would-look-unmet",
        ),
        pytest.param(
            "ipc_min",
            0.12345649,
            0.1234567,
            False,
            0.12345678,
            ("0.123456", "≥ 0.1234567", "-2.9e-07"),
            "0.123457 → 0.123456",
            id="custom",
        ),
        pytest.param(
            "ipc_max",
            1.0000000000000001e18,
            1000000000000000110,
            False,
            1.0000000000000001e18,
            ("1000000000000000128", "≤ 1000000000000000110", "+0"),
            None,
            id="custom-whole",
        ),
        pytest.param(
            "ipc_min",
            0.5,
            2**-24,  # "g" formatting never produces its shortest digits
            True,
            0.5,
            ("0.5", "≥ 5.960464477539063e-08", "+0"),
            None,
            id="custom-shortest-digits",
        ),
    ],
)
def test_rounding_never_hides_a_reported_fact(
    tmp_path: Path,
    key: str,
    value: float,
    bound: float,
    met: bool,
    base: float,
    shown: tuple[str, str, str],
    move: str | None,
) -> None:
    repo, _, head = feature_repo(tmp_path)
    store = MeasurementStore(repo / ".booley")
    metric = key.rpartition("_")[0]

    def table(number: float) -> Table:
        entry = Entry(key, metric, number, bound, verdict=Verdict.MET if met else Verdict.UNMET)
        if metric == "ipc":
            entry = replace(entry, prefix="smoke", test_run="smoke@1")
            custom = (CustomSimMetric("ipc", Better.HIGHER, ""),)
            measured = values(per_test={"ipc": {"smoke@1": number}})
            return Table("sim", (entry,), measured, custom=custom)
        if metric == "wns_ns":
            return Table("synth", (entry,), values(per_clock={metric: {"clk": number}}))
        return Table("synth", (entry,), values(plain={metric: number}))

    store.write(build_run(key_of(repo, git(repo, "rev-parse", "main")), "b", (table(base),)), [])
    stored = store.write(build_run(key_of(repo, head), "h", (table(value),)), [])
    view = view_of(repo, store, stored, head)
    before = json.dumps(view)

    markdown = markdown_report(view)

    assert tuple(metric_row(markdown, metric)[4:7]) == shown
    terminal = terminal_report(view, width=200)
    assert all(text in terminal for text in shown)
    flow = "sim" if metric == "ipc" else "synth"
    warned = "worse than base" if move is None else f"worse than base: core {flow} {key} {move}"
    assert (warned in markdown) == (warned in terminal) == (move is not None)
    failing = f"{key}: {shown[0]} vs {shown[1]}, unmet"
    assert (failing in markdown) == (failing in agent_summary(view)) == (not met)
    assert view["tables"][0]["results"][0]["value"] == value
    assert json.dumps(view) == before  # the JSON keeps full precision
