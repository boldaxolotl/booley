"""``metrics.toml``: loading, load errors and the effective rules of each table."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.flows.metric_declarations import Better
from booley.flows.sim.custom_metrics import CustomSimMetric
from booley.measurement.metrics_file import (
    MetricsFileError,
    MetricsLoadError,
    MetricsRules,
    TableRules,
    load_metrics_rules,
    parse_metrics_as_written,
)
from tests.conftest import FeatureFlagHelper
from tests.measurement.metrics_project_support import (
    EXAMPLE_METRICS,
    write_fpga_project,
    write_metrics_project,
)


def _load(root: Path, text: str) -> MetricsRules:
    write_metrics_project(root, text)
    return load_metrics_rules(root)


def _errors(root: Path, text: str) -> tuple[MetricsLoadError, ...]:
    with pytest.raises(MetricsFileError) as raised:
        _load(root, text)
    return raised.value.errors


def _table(rules: MetricsRules, target: str, flow: str) -> TableRules:
    (found,) = (t for t in rules.tables if (t.target, t.flow) == (target, flow))
    return found


def _bounds(table: TableRules) -> dict[str, float]:
    return {bound.key: bound.value for bound in table.bounds}


def test_example_file_from_issue_3045_loads(tmp_path: Path) -> None:
    rules = _load(tmp_path, EXAMPLE_METRICS)
    assert [(t.target, t.flow) for t in rules.tables] == [
        ("synth_core", "synth"),
        ("synth_core", "fpga"),
        ("sim_core", "lint"),
        ("sim_core", "sim"),
        ("sim_core", "coverage"),
        ("sim_fifo", "sim"),
    ]
    assert _table(rules, "synth_core", "synth").identity == "::synth_core:0#synth_core"
    assert _bounds(_table(rules, "sim_core", "coverage")) == {"line_coverage_min": 90}
    fifo = _table(rules, "sim_fifo", "sim")
    assert fifo.bounds == ()
    assert [tracked.key for tracked in fifo.tracked] == ["tests_failed"]


# (toml, table, key, fragment of the message)
LOAD_ERRORS = {
    "invalid-toml": ("[sim_core.sim\n", "", None, "not valid TOML"),
    "unknown-target": ("[nope.sim]\ntests_failed_max = 0\n", "[nope.sim]", None, "nope"),
    "ambiguous-target": (
        "[shared.sim]\ntests_failed_max = 0\n",
        "[shared.sim]",
        None,
        "declared by 2 cores",
    ),
    "duplicate-target-table": (
        '[sim_core.sim]\ntests_failed_max = 0\n["::sim_core:0#sim_core".sim]\n'
        "tests_failed_max = 0\n",
        '["::sim_core:0#sim_core".sim]',
        None,
        "[sim_core.sim]",
    ),
    "not-a-flow-table": ("[sim_core]\nx = 1\n", "[sim_core]", "x", "holds only"),
    "target-not-a-table": ("sim_core = 3\n", "", "sim_core", "holds only"),
    "unknown-flow": ("[sim_core.elab]\ntests_failed_max = 0\n", "[sim_core.elab]", None, "Flow"),
    "review-flow": (
        "[sim_core.review]\ntests_failed_max = 0\n",
        "[sim_core.review]",
        None,
        "Flow",
    ),
    "unknown-metric": (
        "[sim_core.sim]\nbogus_max = 1\n",
        "[sim_core.sim]",
        "bogus_max",
        "unknown",
    ),
    "unknown-tracked-metric": (
        '[sim_core.sim]\ntrack = ["bogus"]\n',
        "[sim_core.sim]",
        "bogus",
        "unknown metric",
    ),
    "mutation-count-auto": (
        '[sim_core.mutation]\nmutation_score_min = 50\ncount = "auto"\n',
        "[sim_core.mutation]",
        "count",
        "must be an integer",
    ),
    "mutation-count-zero": (
        "[sim_core.mutation]\nmutation_score_min = 50\ncount = 0\n",
        "[sim_core.mutation]",
        "count",
        "at least 1",
    ),
    "mutation-count-float": (
        "[sim_core.mutation]\nmutation_score_min = 50\ncount = 2.5\n",
        "[sim_core.mutation]",
        "count",
        "must be an integer",
    ),
    "mutation-seed-negative": (
        "[sim_core.mutation]\nmutation_score_min = 50\nseed = -1\n",
        "[sim_core.mutation]",
        "seed",
        "at least 0",
    ),
    "mutation-unknown-key": (
        "[sim_core.mutation]\nmutation_score_min = 50\nmin_detected = 3\n",
        "[sim_core.mutation]",
        "min_detected",
        "settings: count, seed",
    ),
    "mutation-default-count-auto": (
        '[defaults.mutation]\ncount = "auto"\n',
        "[defaults.mutation]",
        "count",
        "must be an integer",
    ),
    "not-a-bound": (
        "[sim_core.sim]\ntests_failed = 0\n",
        "[sim_core.sim]",
        "tests_failed",
        "`_max` or `_min`",
    ),
    "non-number": (
        '[sim_core.sim]\ntests_failed_max = "zero"\n',
        "[sim_core.sim]",
        "tests_failed_max",
        "finite number",
    ),
    "bool-number": (
        "[sim_core.sim]\ntests_failed_max = true\n",
        "[sim_core.sim]",
        "tests_failed_max",
        "finite number",
    ),
    "track-not-a-list": (
        '[sim_core.sim]\ntrack = "tests_failed"\n',
        "[sim_core.sim]",
        "track",
        "list of strings",
    ),
    "notes-not-a-table": (
        '[sim_core.sim]\ntests_failed_max = 0\nnotes = "x"\n',
        "[sim_core.sim]",
        "notes",
        "table",
    ),
    "note-not-a-string": (
        "[sim_core.sim]\ntests_failed_max = 0\nnotes = { tests_failed_max = 3 }\n",
        "[sim_core.sim]",
        "tests_failed_max",
        "string",
    ),
    "prefix-on-plain": (
        '[sim_core.sim]\n"clk_i.tests_failed_max" = 0\n',
        "[sim_core.sim]",
        "clk_i.tests_failed_max",
        "takes no prefix",
    ),
    "unprefixed-per-test-several-runs": (
        "[sim_two.sim]\ncycle_count_max = 5\n",
        "[sim_two.sim]",
        "cycle_count_max",
        "name a test",
    ),
    "unknown-test-prefix": (
        '[sim_core.sim]\n"nope.cycle_count_max" = 5\n',
        "[sim_core.sim]",
        "nope.cycle_count_max",
        "Declared Tests: smoke",
    ),
    "single-random-seed-prefix": (
        '[sim_core.sim]\n"smoke@x1.cycle_count_max" = 5\n',
        "[sim_core.sim]",
        "smoke@x1.cycle_count_max",
        "random seeds",
    ),
    "duplicate-track": (
        '[sim_core.sim]\ntrack = ["tests_total", "tests_total"]\n',
        "[sim_core.sim]",
        "tests_total",
        "same address",
    ),
    "duplicate-note": (
        "[sim_core.sim]\ntests_failed_max = 0\n"
        'notes = { "smoke.cycle_count_max" = "a", "smoke@1.cycle_count_max" = "b" }\n'
        "cycle_count_max = 5\n",
        "[sim_core.sim]",
        "smoke@1.cycle_count_max",
        "same address",
    ),
    "nested-table": (
        "[synth_core.synth]\nclk_i.fmax_mhz_min = 400\n",
        "[synth_core.synth]",
        "clk_i",
        "nested",
    ),
    "nested-table-non-finite-value": (
        "[synth_core.synth]\nclk_i.fmax_mhz_min = 1979-05-27\n",
        "[synth_core.synth]",
        "clk_i.fmax_mhz_min",
        "finite number",
    ),
    "unquoted-selector": (
        "[sim_core.sim]\nsmoke+fast.cycle_count_max = 10\n",
        "[sim_core.sim]",
        "smoke+fast.cycle_count_max",
        "quote",
    ),
    "only-off": (
        '[defaults.sim]\ntests_failed_max = 0\n[sim_fifo.sim]\noff = ["tests_failed_max"]\n',
        "[sim_fifo.sim]",
        None,
        "no reported metric",
    ),
    "no-reported-metric": ("[sim_core.lint]\n", "[sim_core.lint]", None, "no reported metric"),
    "off-names-no-default": (
        '[sim_core.sim]\ntrack = ["tests_total"]\noff = ["tests_failed_max"]\n',
        "[sim_core.sim]",
        "tests_failed_max",
        "no default bound",
    ),
    "note-names-no-bound": (
        '[sim_core.sim]\ntests_failed_max = 0\nnotes = { tests_total_max = "x" }\n',
        "[sim_core.sim]",
        "tests_total_max",
        "no effective bound",
    ),
    "tracked-and-bounded": (
        '[sim_core.sim]\ntests_failed_max = 0\ntrack = ["tests_failed"]\n',
        "[sim_core.sim]",
        "tests_failed",
        "also bounded",
    ),
    "same-address-twice": (
        '[sim_core.sim]\n"smoke.cycle_count_max" = 1\n"smoke@1.cycle_count_max" = 2\n',
        "[sim_core.sim]",
        "smoke@1.cycle_count_max",
        "same address",
    ),
    "defaults-track": (
        '[defaults.sim]\ntrack = ["tests_failed"]\n',
        "[defaults.sim]",
        "track",
        "bounds only",
    ),
    "defaults-test-prefix": (
        '[defaults.sim]\n"smoke.cycle_count_max" = 1\n',
        "[defaults.sim]",
        "smoke.cycle_count_max",
        "test prefix",
    ),
    "defaults-unknown-flow": (
        "[defaults.elab]\ntests_failed_max = 0\n",
        "[defaults.elab]",
        None,
        "Flow",
    ),
    "defaults-not-a-table": ("defaults = 1\n", "", "defaults", "holds only"),
    "sim-metric-better": (
        '[sim_metrics.ipc]\nbetter = "up"\n',
        "[sim_metrics.ipc]",
        "better",
        "must be 'lower' or 'higher'",
    ),
    "sim-metrics-not-a-table": ("sim_metrics = 1\n", "", "sim_metrics", "must be a table"),
    "sim-metric-cycle-sentinel": (
        '[sim_metrics.ipc]\nbetter = "higher"\nsentinel = "[SIM_CYCLES]"\n',
        "[sim_metrics.ipc]",
        "sentinel",
        "cycle sentinel",
    ),
    "custom-metric-in-defaults": (
        '[sim_metrics.ipc]\nbetter = "higher"\n[defaults.sim]\n"smoke.ipc_min" = 1\n',
        "[defaults.sim]",
        "smoke.ipc_min",
        "test prefix",
    ),
    "custom-metric-in-coverage": (
        '[sim_metrics.ipc]\nbetter = "higher"\n[sim_core.coverage]\n"smoke.ipc_min" = 1\n',
        "[sim_core.coverage]",
        "smoke.ipc_min",
        "unknown metric",
    ),
}


def test_load_error_names_table_and_key(tmp_path: Path) -> None:
    """Every error class: a file that has it reports it, naming its table and key."""
    for case, (text, table, key, fragment) in LOAD_ERRORS.items():
        errors = _errors(tmp_path, text)
        matching = [error for error in errors if fragment in error.message]
        assert matching, (case, [error.render() for error in errors])
        error = matching[0]
        assert (error.table, error.key) == (table, key), case
        assert error.render().startswith(f"{table} " if table else ""), case
        if key is not None:
            assert key in error.render(), case


_MUTATION_SETTINGS_TOML = """\
[defaults.mutation]
count = 20
seed = 5
mutation_score_min = 60

[sim_core.mutation]
seed = 7
mutants_survived_max = 2

[sim_fifo.mutation]
track = ["mutants_detected"]
"""


def test_mutation_table_takes_count_and_seed_over_the_defaults(tmp_path: Path) -> None:
    """AC2: a table's settings override the defaults, which override the built-in ones."""
    rules = _load(tmp_path, _MUTATION_SETTINGS_TOML)

    core, fifo = _table(rules, "sim_core", "mutation"), _table(rules, "sim_fifo", "mutation")
    assert core.settings == {"count": 20, "seed": 7}
    assert fifo.settings == {"count": 20, "seed": 5}
    assert _bounds(core) == {"mutation_score_min": 60, "mutants_survived_max": 2}
    written = parse_metrics_as_written(_MUTATION_SETTINGS_TOML.encode())
    assert [table.settings for table in written.tables] == [
        {"count": 20, "seed": 7},
        {"count": 20, "seed": 5},
    ]

    plain = _load(tmp_path, "[sim_core.mutation]\nmutation_score_min = 50\n")
    assert _table(plain, "sim_core", "mutation").settings == {"count": 10, "seed": 0}
    other = _load(tmp_path, "[sim_core.sim]\ntests_failed_max = 0\n")
    assert _table(other, "sim_core", "sim").settings == {}


def test_unquoted_prefix_shows_quoted_line(tmp_path: Path) -> None:
    """A selector with ``+``/``@`` is not a TOML bare key; a dotted one nests."""
    cases = [
        (
            "[synth_core.synth]",
            "area_kge_max = 5\nclk_i.fmax_mhz_min = 400",
            '"clk_i.fmax_mhz_min" = 400',
        ),
        (
            "[synth_core.synth]",
            "area_kge_max = 5\nsmoke+fast.cycle_count_max = 10",
            '"smoke+fast.cycle_count_max" = 10',
        ),
        (
            "[synth_core.synth]",
            "area_kge_max = 5\nsmoke@7.cycle_count_max = 10",
            '"smoke@7.cycle_count_max" = 10',
        ),
        ("[synth_core.fpga]", "clk_i.fmax_mhz_min = 200", '"clk_i.fmax_mhz_min" = 200'),
        ("[defaults.synth]", "clk_i.fmax_mhz_min = 400", '"clk_i.fmax_mhz_min" = 400'),
        ("[sim_core.sim]", "smoke.cycle_count_max = 10", '"smoke.cycle_count_max" = 10'),
        (
            "[sim_core.sim]",
            'smoke.ipc_min = 1.2\n[sim_metrics.ipc]\nbetter = "higher"',
            '"smoke.ipc_min" = 1.2',
        ),
    ]
    for table, body, corrected in cases:
        (error,) = _errors(tmp_path, f"{table}\n{body}\n")
        assert error.table == table, body
        assert error.corrected_line == corrected, body
        assert f"write instead: {corrected}" in error.render(), body


def test_unquoted_dotted_key_omits_invalid_write_instead(tmp_path: Path) -> None:
    """Unquoted dotted keys omit ``write instead:`` when the quoted key would fail validation."""
    no_suggestion = [
        ("[sim_core.coverage]\ngap.toggle_coverage_min = 50", "toggle_coverage takes no prefix"),
        ("[defaults.coverage]\ngap.line_coverage_min = 80", "line_coverage takes no prefix"),
        ('[sim_core.coverage]\n"".tests_failed_max = 0', "coverage metrics only"),
        ("[synth_core.synth]\nfoo.area_kge_max = 50", "area_kge takes no prefix"),
        ("[synth_core.fpga]\nfoo.lut_count_max = 5000", "lut_count takes no prefix"),
        ("[sim_core.lint]\nfoo.warnings_max = 0", "warnings takes no prefix"),
        ("[sim_core.mutation]\nfoo.mutation_score_min = 50", "mutation_score takes no prefix"),
        ("[sim_core.sim]\nfoo.tests_failed_max = 0", "tests_failed takes no prefix"),
        ("[sim_core.coverage]\nfoo.bogus_max = 1", "unknown metric 'bogus'"),
        ("[sim_core.sim]\nsmoke.bogus_max = 1", "unknown metric 'bogus'"),
        ("[sim_core.sim]\nnope.cycle_count_max = 10", "unknown test prefix"),
        ("[defaults.sim]\nsmoke.cycle_count_max = 10", "per test"),
        ("[sim_core.coverage]\ngap.toggle_coverage_increase_at_most = 5", "only absolute bounds"),
        (
            '[sim_core.sim]\n"smoke@1.cycle_count_max" = 20\nsmoke.cycle_count_max = 10',
            "same address",
        ),
        (
            '[sim_core.sim]\nsmoke.cycle_count_max = 10\n"smoke@1.cycle_count_max" = 20',
            "same address",
        ),
        (
            '[synth_core.synth]\n"clk_i.fmax_mhz_min" = 300\nclk_i.fmax_mhz_min = 400',
            "same address",
        ),
        (
            '[sim_core.sim]\ntrack = ["smoke.cycle_count"]\nsmoke.cycle_count_max = 10',
            "also tracked",
        ),
        ("[synth_core.synth.clk_i]", "nested"),
    ]
    for text, fragment in no_suggestion:
        (error,) = _errors(tmp_path, text + "\n")
        assert fragment in error.message, (text, error.render())
        assert error.corrected_line is None, (text, error.render())
        assert "write instead:" not in error.render(), (text, error.render())

    area_err, nested_err = _errors(
        tmp_path, "[synth_core.synth]\nclk_i.fmax_mhz_min = 400\nclk_i.area_kge_max = 50\n"
    )
    assert "area_kge takes no prefix" in area_err.message
    assert area_err.corrected_line is None
    assert nested_err.corrected_line == '"clk_i.fmax_mhz_min" = 400'
    assert _bounds(
        _table(
            _load(tmp_path, f"[synth_core.synth]\n{nested_err.corrected_line}\n"),
            "synth_core",
            "synth",
        )
    ) == {"clk_i.fmax_mhz_min": 400}

    for line, expected in (
        ('"😀".fmax_mhz_min = 400', '"😀.fmax_mhz_min" = 400'),
        ('"😀".fmax_mhz_min = -5', '"😀.fmax_mhz_min" = 0'),
        ('"\\u007f".fmax_mhz_min = 400', '"\\u007f.fmax_mhz_min" = 400'),
        ('"\\u2028".fmax_mhz_min = 400', '"\\u2028.fmax_mhz_min" = 400'),
    ):
        (err,) = _errors(tmp_path, f"[synth_core.synth]\n{line}\n")
        assert err.corrected_line == expected, line
        (suggestion,) = [
            ln.removeprefix("  write instead: ")
            for ln in err.render().splitlines()
            if ln.startswith("  write instead: ")
        ]
        assert suggestion == expected, line
        _load(tmp_path, f"[synth_core.synth]\n{suggestion}\n")

    # Nested-vs-nested, invalid-existing, and range-clamped alias collisions omit write instead:.
    for text, first_frag, second_frag in (
        (
            '[synth_core.synth]\n"clk_i.fmax_mhz_min" = -5\nclk_i.fmax_mhz_min = 400\n',
            "must be at least",
            "same address",
        ),
        (
            '[sim_core.sim]\nsmoke.cycle_count_max = -5\n"smoke@1".cycle_count_max = 10\n',
            "must be at least",
            "same address",
        ),
        (
            '[sim_core.sim]\nsmoke.cycle_count_max = 10\n"smoke@1".cycle_count_max = 20\n',
            "nested",
            "same address",
        ),
    ):
        first, second = _errors(tmp_path, text)
        assert first_frag in first.message and second_frag in second.message, (text, first, second)
        assert first.corrected_line is not None and second.corrected_line is None, text

    for raw, frag in (
        (
            b"[sim_core.coverage]\ngap.toggle_coverage_min = 50\n",
            "toggle_coverage takes no prefix",
        ),
        (
            b'[synth_core.synth]\n"clk_i.fmax_mhz_min" = 300\nclk_i.fmax_mhz_min = 400\n',
            "same address",
        ),
    ):
        with pytest.raises(MetricsFileError) as raised:
            parse_metrics_as_written(raw)
        (written_err,) = raised.value.errors
        assert frag in written_err.message
        assert written_err.corrected_line is None


def test_relative_bound_shows_absolute_line(tmp_path: Path) -> None:
    cases = [
        ("tests_failed_increase_at_most = 1", "tests_failed_max = <absolute number>"),
        ("tests_failed_reduce_at_least = 1", "tests_failed_max = <absolute number>"),
        ("tests_failed_increase_at_least = 1", "tests_failed_min = <absolute number>"),
        ("tests_failed_reduce_at_most = 1", "tests_failed_min = <absolute number>"),
        (
            '"smoke.cycle_count_increase_at_most_cycles" = 5',
            '"smoke.cycle_count_max" = <absolute number>',
        ),
    ]
    for line, corrected in cases:
        (error,) = _errors(tmp_path, f"[sim_core.sim]\n{line}\n")
        assert "only absolute bounds exist" in error.message, line
        assert error.corrected_line == corrected, line

    # A declared metric's own absolute bound is not relative syntax, whatever its name.
    text = (
        '[sim_metrics.tail_increase_at_most]\nbetter = "lower"\n'
        '[sim_core.sim]\n"smoke.tail_increase_at_most_max" = 4\n'
    )
    (bound,) = _table(_load(tmp_path, text), "sim_core", "sim").bounds
    assert (bound.metric, bound.test_run) == ("tail_increase_at_most", "smoke@1")
    (written,) = parse_metrics_as_written(text.encode()).tables
    assert [b.metric for b in written.bounds] == ["tail_increase_at_most"]


def test_bound_outside_its_metric_range_shows_in_range_line(tmp_path: Path) -> None:
    cases = [
        (
            "[sim_core.coverage]\nline_coverage_min = 100.01",
            "line_coverage must be within [0, 100], got 100.01",
            "line_coverage_min = 100",
        ),
        (
            "[sim_core.coverage]\nline_coverage_min = -1",
            "line_coverage must be within [0, 100], got -1",
            "line_coverage_min = 0",
        ),
        (
            "[sim_core.sim]\ntests_failed_max = -1",
            "tests_failed must be at least 0, got -1",
            "tests_failed_max = 0",
        ),
        (
            '[synth_core.synth]\n"clk_i.fmax_mhz_min" = -5',
            "fmax_mhz must be at least 0, got -5",
            '"clk_i.fmax_mhz_min" = 0',
        ),
        (
            "[defaults.coverage]\nline_coverage_min = 101",
            "line_coverage must be within [0, 100], got 101",
            "line_coverage_min = 100",
        ),
    ]
    for text, message, corrected in cases:
        (error,) = _errors(tmp_path, text + "\n")
        assert error.message == message, text
        assert error.corrected_line == corrected, text
        assert f"write instead: {corrected}" in error.render(), text

    rules = _load(
        tmp_path,
        "[sim_core.coverage]\nline_coverage_min = 100\nbranch_coverage_min = 0\n"
        "[sim_core.sim]\ntests_failed_max = 0\n"
        '[synth_core.synth]\n"clk_i.wns_ns_min" = -0.5\n"clk_i.whs_ns_min" = -0.1\n'
        'track = ["reg2reg_fmax_mhz"]\n',
    )
    assert _bounds(_table(rules, "sim_core", "coverage")) == {
        "line_coverage_min": 100,
        "branch_coverage_min": 0,
    }
    assert _bounds(_table(rules, "sim_core", "sim")) == {"tests_failed_max": 0}
    assert _bounds(_table(rules, "synth_core", "synth")) == {
        "clk_i.wns_ns_min": -0.5,
        "clk_i.whs_ns_min": -0.1,
    }
    assert _table(rules, "synth_core", "synth").tracked[0].key == "reg2reg_fmax_mhz"
    (neg,) = _errors(tmp_path, "[synth_core.synth]\nreg2reg_fmax_mhz_min = -1\n")
    assert neg.corrected_line == "reg2reg_fmax_mhz_min = 0"
    with pytest.raises(MetricsFileError):
        parse_metrics_as_written(b"[sim_core.coverage]\nline_coverage_min = 100.01\n")


def test_sim_metric_sentinel_may_not_reuse_a_configured_cycle_sentinel(tmp_path: Path) -> None:
    text = '[sim_metrics.ipc]\nbetter = "higher"\nsentinel = "Cycles:"\n'
    project = write_metrics_project(tmp_path, text)
    config = b'[flows.sim]\ncycle_sentinels = ["Cycles:"]\n'
    (project / ".booley" / "config" / "booley.toml").write_bytes(config)

    with pytest.raises(MetricsFileError) as excinfo:
        load_metrics_rules(project)

    (error,) = excinfo.value.errors
    assert (error.table, error.key) == ("[sim_metrics.ipc]", "sentinel")


def test_every_load_error_is_reported(tmp_path: Path) -> None:
    text = (
        '[sim_metrics.ipc]\nbetter = "up"\n'
        "[nope.sim]\ntests_failed_max = 0\n"
        "[sim_core.sim]\nbogus_max = 1\ntests_failed_increase_at_most = 1\n"
        "[sim_core.lint]\n"
    )
    errors = _errors(tmp_path, text)
    assert [(error.table, error.key) for error in errors] == [
        ("[sim_metrics.ipc]", "better"),
        ("[nope.sim]", None),
        ("[sim_core.sim]", "bogus_max"),
        ("[sim_core.sim]", "tests_failed_increase_at_most"),
        ("[sim_core.lint]", None),
    ]


def test_sim_defaults_reach_every_sim_table_and_no_coverage_table(tmp_path: Path) -> None:
    text = (
        "[defaults.sim]\ntests_failed_max = 0\n"
        '[sim_core.sim]\ntrack = ["tests_total"]\n'
        '[sim_fifo.sim]\ntrack = ["tests_total"]\n'
        "[sim_core.coverage]\nline_coverage_min = 90\n"
    )
    rules = _load(tmp_path, text)
    assert _bounds(_table(rules, "sim_core", "sim")) == {"tests_failed_max": 0}
    assert _bounds(_table(rules, "sim_fifo", "sim")) == {"tests_failed_max": 0}
    assert _bounds(_table(rules, "sim_core", "coverage")) == {"line_coverage_min": 90}


def test_defaults_create_no_table(tmp_path: Path) -> None:
    text = "[defaults.sim]\ntests_failed_max = 0\n[defaults.coverage]\nline_coverage_min = 90\n"
    assert _load(tmp_path, text).tables == ()


def test_unknown_clock_prefix_loads(tmp_path: Path) -> None:
    rules = _load(tmp_path, '[synth_core.synth]\n"no_such_clk.fmax_mhz_min" = 400\n')
    (bound,) = _table(rules, "synth_core", "synth").bounds
    assert (bound.metric, bound.limit, bound.prefix, bound.test_run) == (
        "fmax_mhz",
        "min",
        "no_such_clk",
        None,
    )


def test_effective_rules_apply_defaults_off_track_and_notes(tmp_path: Path) -> None:
    text = """\
[defaults.synth]
area_kge_max = 100
"clk_i.fmax_mhz_min" = 300
"clk_i.wns_ns_min" = 0

[synth_core.synth]
off = ["clk_i.wns_ns_min"]
area_kge_max = 50
reg2reg_fmax_mhz_min = 250
track = ["cell_count", "clk_i.critical_path_ps"]
notes = { area_kge_max = "after sharing", "clk_i.fmax_mhz_min" = "from the library" }

[synth_core.fpga]
track = ["fmax_mhz"]

[sim_core.sim]
"smoke@1.cycle_count_max" = 9
"smoke.queue_depth_max" = 4
track = ["smoke.ipc"]

[sim_core.sim.notes]
"smoke.cycle_count_max" = "one cycle per beat"
"smoke.queue_depth_max" = "the FIFO holds four"

[sim_metrics.queue_depth]
better = "lower"
unit = "entries"

[sim_metrics.ipc]
better = "higher"
"""
    rules = _load(tmp_path, text)
    synth = _table(rules, "synth_core", "synth")
    # A list, not a dict by key: the table's own area bound must replace the default, not join it.
    assert [(bound.key, bound.value, bound.note) for bound in synth.bounds] == [
        ("clk_i.fmax_mhz_min", 300, "from the library"),
        ("area_kge_max", 50, "after sharing"),
        ("reg2reg_fmax_mhz_min", 250, None),
    ]
    assert [(m.key, m.metric, m.prefix) for m in synth.tracked] == [
        ("cell_count", "cell_count", None),
        ("clk_i.critical_path_ps", "critical_path_ps", "clk_i"),
    ]
    fpga = _table(rules, "synth_core", "fpga")
    assert fpga.bounds == ()
    assert [m.key for m in fpga.tracked] == ["fmax_mhz"]
    sim = _table(rules, "sim_core", "sim")
    cycles, queue = sim.bounds
    assert (cycles.metric, cycles.limit, cycles.value) == ("cycle_count", "max", 9)
    assert (cycles.test_run, cycles.note) == ("smoke@1", "one cycle per beat")
    assert (queue.test_run, queue.note) == ("smoke@1", "the FIFO holds four")
    assert [(m.metric, m.test_run) for m in sim.tracked] == [("ipc", "smoke@1")]
    assert sim.custom_metrics == (
        CustomSimMetric("queue_depth", Better.LOWER, "entries"),
        CustomSimMetric("ipc", Better.HIGHER),
    )
    assert synth.custom_metrics == ()


def test_unprefixed_per_test_bound_resolves_a_single_test_run(tmp_path: Path) -> None:
    rules = _load(
        tmp_path, "[sim_core.sim]\ncycle_count_max = 9\n[sim_fifo.sim]\ncycle_count_max = 3\n"
    )
    assert _table(rules, "sim_core", "sim").bounds[0].test_run == "smoke@1"
    assert _table(rules, "sim_fifo", "sim").bounds[0].test_run == "<default>@1"


def test_a_quoted_vlnv_target_key_resolves_like_a_bare_name(tmp_path: Path) -> None:
    rules = _load(tmp_path, '["vendor:a:x:1.0#shared".sim]\ntests_failed_max = 0\n')
    (table,) = rules.tables
    assert (table.target, table.identity) == ("vendor:a:x:1.0#shared", "vendor:a:x:1.0#shared")


def test_missing_file_declares_nothing(tmp_path: Path) -> None:
    write_metrics_project(tmp_path)
    rules = load_metrics_rules(tmp_path)
    assert rules.tables == ()
    assert rules.path.name == "metrics.toml"
    assert not rules.path.exists()


def test_as_written_mode_needs_no_checkout() -> None:
    text = (
        "[defaults.sim]\ntests_failed_max = 0\n"
        '[nope.sim]\n"nosuchtest.cycle_count_max" = 10\n"smoke.cycle_count_max" = 5\n'
        'notes = { "smoke@1.cycle_count_max" = "respelled" }\n'
        '[other.sim]\noff = ["tests_failed_max"]\ntrack = ["tests_failed"]\n'
        '[sim_metrics.ipc]\nbetter = "higher"\n'
        '[custom.sim]\n"smoke.ipc_min" = 1\ntrack = ["nosuchtest.ipc"]\n'
    )

    written = parse_metrics_as_written(text.encode())

    nope = next(table for table in written.tables if table.target == "nope")
    assert {bound.key for bound in nope.bounds} == {
        "tests_failed_max",
        "nosuchtest.cycle_count_max",
        "smoke.cycle_count_max",
    }
    assert all(bound.note is None for bound in nope.bounds)  # the respelled note is dropped
    custom = next(table for table in written.tables if table.target == "custom")
    assert [bound.key for bound in custom.bounds] == ["tests_failed_max", "smoke.ipc_min"]
    assert [tracked.key for tracked in custom.tracked] == ["nosuchtest.ipc"]
    assert custom.custom_metrics == (CustomSimMetric("ipc", Better.HIGHER),)
    assert nope.custom_metrics == ()
    assert written.switched_off[("other", "sim")] == {("tests_failed", "max", None)}
    for bad, fragment in (
        ('[nope.sim]\n"smoke@x3.cycle_count_max" = 1\n', "random seeds"),
        ('[defaults.sim]\n"smoke.cycle_count_max" = 1\n', "per test"),
    ):
        with pytest.raises(MetricsFileError) as raised:
            parse_metrics_as_written(bad.encode())
        assert fragment in raised.value.errors[0].message


def test_coverage_table_unknown_metric_omits_test_counts(tmp_path: Path) -> None:
    text = '[sim_core.coverage]\nbogus_max = 1\ntests_failed_max = 0\ntrack = ["tests_total"]\n'
    unknown, failed, total = _errors(tmp_path, text)
    tail = "branch_coverage, expression_coverage, toggle_coverage, cover_property_coverage"
    assert unknown.message == f"unknown metric 'bogus'; coverage declares: line_coverage, {tail}"
    assert {failed.message, total.message} == {"a `coverage` table declares coverage metrics only"}
    assert failed.corrected_line == "[sim_core.sim]\ntests_failed_max = 0"
    assert total.corrected_line == '[sim_core.sim]\ntrack = ["tests_total"]'


def test_a_default_the_eda_tool_never_reports_is_turned_off_per_target(
    tmp_path: Path, feature_flags: FeatureFlagHelper
) -> None:
    """A nextpnr Target needs ``off`` for a hold slack default, which still binds a Vivado Target."""
    write_fpga_project(tmp_path)
    feature_flags.enable(tmp_path / ".booley", "fpga-nextpnr")
    path = tmp_path / ".booley" / "config" / "metrics.toml"
    defaults = '[defaults.fpga]\nlut_count_max = 9\n"clk.whs_ns_min" = 0.1\n'
    tables = "[fpga_artix.fpga]\n[fpga_hx8k.fpga]\n"
    path.write_bytes((defaults + tables).encode())
    with pytest.raises(MetricsFileError) as raised:
        load_metrics_rules(tmp_path)
    (error,) = raised.value.errors
    assert (error.table, error.key) == ("[fpga_hx8k.fpga]", "clk.whs_ns_min")
    assert "nextpnr reports no hold slack" in error.message
    assert error.corrected_line == 'off = ["clk.whs_ns_min"]'

    path.write_bytes((defaults + tables + error.corrected_line + "\n").encode())
    rules = load_metrics_rules(tmp_path)
    assert _bounds(_table(rules, "fpga_hx8k", "fpga")) == {"lut_count_max": 9}
    vivado = _bounds(_table(rules, "fpga_artix", "fpga"))
    assert vivado == {"lut_count_max": 9, "clk.whs_ns_min": 0.1}

    # A table has one `off`: the line keeps what the table already turns off.
    # An entry that names no default bound is left out of it.
    path.write_bytes((defaults + tables + 'off = ["lut_count_max", "whs_ns_min"]\n').encode())
    with pytest.raises(MetricsFileError) as raised:
        load_metrics_rules(tmp_path)
    assert raised.value.errors[0].corrected_line == 'off = ["lut_count_max", "clk.whs_ns_min"]'
