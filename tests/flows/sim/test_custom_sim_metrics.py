"""Unit tests for project-declared custom simulation-log metrics (issue #6958)."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.flows.metric_declarations import Better, CostTier, MetricKind


def test_load_custom_sim_metrics_valid_absent_and_ignores_unrelated_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.custom_metrics import (
        CustomSimMetric,
        custom_metric_declarations,
        load_custom_sim_metrics,
    )

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    assert load_custom_sim_metrics(tmp_path) == ()

    booley_dir = tmp_path / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    assert load_custom_sim_metrics(tmp_path) == ()

    (booley_dir / "config" / "metrics.toml").write_text(
        "[sim_0.sim]\n"
        'bad_field = "ignored_by_sim_metrics_loader"\n'
        "[sim_metrics.loop_cycles]\n"
        'better = "lower"\n'
        'unit = "cycles"\n'
        "[sim_metrics.ipc]\n"
        'better = "higher"\n'
        'sentinel = "IPC:"\n',
        encoding="utf-8",
        newline="\n",
    )
    loaded = load_custom_sim_metrics(tmp_path)
    assert loaded == (
        CustomSimMetric(name="loop_cycles", better=Better.LOWER, unit="cycles", sentinel=None),
        CustomSimMetric(name="ipc", better=Better.HIGHER, unit="", sentinel="IPC:"),
    )
    decls = custom_metric_declarations(loaded)
    assert [
        (d.name, d.better, d.unit, d.cost_tier, d.kind, d.minimum, d.maximum) for d in decls
    ] == [
        ("loop_cycles", Better.LOWER, "cycles", CostTier.MEDIUM, MetricKind.PER_TEST, None, None),
        ("ipc", Better.HIGHER, "", CostTier.MEDIUM, MetricKind.PER_TEST, None, None),
    ]

    # External BOOLEY_DIR booley.toml cycle_sentinels are honored and non-strings filtered.
    ext_root = tmp_path / "ext-project"
    ext_root.mkdir()
    ext_dir = tmp_path / "external-booley"
    (ext_dir / "config").mkdir(parents=True)
    (ext_dir / "config" / "booley.toml").write_text(
        '[flows.sim]\ncycle_sentinels = ["EXT_CYC:", 123]\n', encoding="utf-8", newline="\n"
    )
    (ext_dir / "config" / "metrics.toml").write_text(
        '[sim_metrics.ok]\nbetter = "lower"\nsentinel = "OK:"\n', encoding="utf-8", newline="\n"
    )
    monkeypatch.setenv("BOOLEY_DIR", str(ext_dir))
    from booley.flows.sim.config import resolve_cycle_sentinels

    assert resolve_cycle_sentinels(ext_root) == ["EXT_CYC:"]
    assert load_custom_sim_metrics(ext_root) == (
        CustomSimMetric(name="ok", better=Better.LOWER, unit="", sentinel="OK:"),
    )


def test_load_custom_sim_metrics_rejects_invalid_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.custom_metrics import (
        CustomSimMetricsError,
        load_custom_sim_metrics,
        parse_sim_metrics_section,
    )

    monkeypatch.delenv("BOOLEY_DIR", raising=False)

    # Non-mapping [sim_metrics] section.
    decls, errors = parse_sim_metrics_section("not-a-table")
    assert decls == () and len(errors) == 1

    # Invalid names, reserved/builtin collisions, bad fields, and sentinel collisions.
    bad_section: dict[str, object] = {
        "BadCase": {"better": "lower"},
        "1digit": {"better": "lower"},
        "foo_max": {"better": "lower"},
        "bar_min": {"better": "higher"},
        "cycle_count": {"better": "lower"},
        "tests_failed": {"better": "lower"},
        "tests_total": {"better": "lower"},
        "track": {"better": "lower"},
        "off": {"better": "lower"},
        "notes": {"better": "lower"},
        "not_a_table": "oops",
        "bad_fields": {"better": "sideways", "unit": 123, "extra": True},
        "missing_better": {"unit": "ms"},
        "empty_sent": {"better": "lower", "sentinel": "   "},
        "newline_sent": {"better": "lower", "sentinel": "A\nB"},
        "default_sent": {"better": "lower", "sentinel": "[SIM_METRIC]"},
        "cycle_default_sent": {"better": "lower", "sentinel": "[SIM_CYCLES]"},
        "cycle_cfg_sent": {"better": "lower", "sentinel": "CoreMark:"},
        "dup_a": {"better": "lower", "sentinel": "DUP:"},
        "dup_b": {"better": "higher", "sentinel": "DUP:"},
        "valid_one": {"better": "higher", "unit": "ops/s"},
    }
    decls, errors = parse_sim_metrics_section(bad_section, cycle_sentinels=("CoreMark:",))
    assert [d.name for d in decls] == ["dup_a", "valid_one"]
    error_tables = {e.table for e in errors}
    for bad_name in (
        "BadCase",
        "1digit",
        "foo_max",
        "bar_min",
        "cycle_count",
        "tests_failed",
        "tests_total",
        "track",
        "off",
        "notes",
        "not_a_table",
        "bad_fields",
        "missing_better",
        "empty_sent",
        "newline_sent",
        "default_sent",
        "cycle_default_sent",
        "cycle_cfg_sent",
        "dup_b",
    ):
        assert f"sim_metrics.{bad_name}" in error_tables

    # TOML syntax error and invalid UTF-8 raise CustomSimMetricsError.
    booley_dir = tmp_path / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "metrics.toml").write_text(
        "[sim_metrics.x\n", encoding="utf-8", newline="\n"
    )
    with pytest.raises(CustomSimMetricsError):
        load_custom_sim_metrics(tmp_path)

    (booley_dir / "config" / "metrics.toml").write_bytes(b"\xff\xfe[sim_metrics.x]\n")
    with pytest.raises(CustomSimMetricsError):
        load_custom_sim_metrics(tmp_path)

    # Configured cycle_sentinels collision via external BOOLEY_DIR.
    ext_root = tmp_path / "ext-project"
    ext_root.mkdir()
    ext_dir = tmp_path / "ext"
    (ext_dir / "config").mkdir(parents=True)
    (ext_dir / "config" / "booley.toml").write_text(
        '[flows.sim]\ncycle_sentinels = ["EXT_CYC:"]\n', encoding="utf-8", newline="\n"
    )
    (ext_dir / "config" / "metrics.toml").write_text(
        '[sim_metrics.bad]\nbetter = "lower"\nsentinel = "EXT_CYC:"\n',
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv("BOOLEY_DIR", str(ext_dir))
    with pytest.raises(CustomSimMetricsError, match="EXT_CYC:"):
        load_custom_sim_metrics(ext_root)


def test_extract_custom_metrics_handles_values_sentinels_and_statuses() -> None:
    from booley.flows.sim.custom_metrics import (
        CustomMetricObservation,
        CustomSimMetric,
        extract_custom_metrics,
    )

    assert extract_custom_metrics("[SIM_METRIC] smoke a 1\n", "smoke", ()) == {}

    declared = (
        CustomSimMetric("loop_cycles", Better.LOWER),
        CustomSimMetric("ipc", Better.HIGHER),
        CustomSimMetric("sci", Better.HIGHER),
        CustomSimMetric("unnamed_m", Better.LOWER),
        CustomSimMetric("dup_m", Better.LOWER),
        CustomSimMetric("wrong_m", Better.LOWER),
        CustomSimMetric("missing_m", Better.LOWER),
        CustomSimMetric("nan_m", Better.LOWER),
        CustomSimMetric("inf_m", Better.LOWER),
        CustomSimMetric("bad_m", Better.LOWER),
        CustomSimMetric("trail_named", Better.LOWER),
        CustomSimMetric("trail_unnamed", Better.LOWER),
        CustomSimMetric("short_s", Better.LOWER, sentinel="METRIC:"),
        CustomSimMetric("long_s", Better.LOWER, sentinel="METRIC:EXT:"),
        CustomSimMetric("cyc_guard", Better.LOWER, sentinel="CYCLES]"),
        CustomSimMetric("cfg_cyc_guard", Better.LOWER, sentinel="completed in:"),
    )
    log = "\n".join(
        [
            "[SIM_CYCLES] smoke 999",
            "CoreMark completed in: smoke 888",
            "[SIM_METRIC] smoke loop_cycles -42",
            "[SIM_METRIC] smoke ipc 1.25",
            "[SIM_METRIC] smoke sci 1e3",
            "[SIM_METRIC] unnamed_m 7",
            "[SIM_METRIC] smoke dup_m 1",
            "[SIM_METRIC] smoke dup_m 2",
            "[SIM_METRIC] other_test wrong_m 5",
            "[SIM_METRIC] smoke nan_m NaN",
            "[SIM_METRIC] smoke inf_m -Inf",
            "[SIM_METRIC] smoke bad_m 1_000",
            "[SIM_METRIC] smoke trail_named 10 extra",
            "[SIM_METRIC] trail_unnamed 1.5 ops/cyc",
            "[SIM_METRIC] smoke undeclared 99",
            "[SIM_METRIC] smoke short_s 77",
            "[SIM_METRIC] ipc undeclared 1.25",
            "METRIC: smoke 12",
            "METRIC:EXT: 3.5",
        ]
    )
    obs = extract_custom_metrics(
        log, "smoke", declared, cycle_sentinels=("CoreMark completed in:",)
    )
    assert obs["loop_cycles"] == CustomMetricObservation("observed", -42)
    assert type(obs["loop_cycles"].value) is int
    assert obs["ipc"] == CustomMetricObservation("observed", 1.25)
    assert type(obs["ipc"].value) is float
    assert obs["sci"] == CustomMetricObservation("observed", 1000.0)
    assert type(obs["sci"].value) is float
    assert obs["unnamed_m"] == CustomMetricObservation("unnamed", 7)
    assert obs["dup_m"] == CustomMetricObservation("duplicate", None)
    assert obs["wrong_m"] == CustomMetricObservation("wrong_test", None)
    assert obs["missing_m"] == CustomMetricObservation("missing", None)
    assert obs["nan_m"] == CustomMetricObservation("malformed", None)
    assert obs["inf_m"] == CustomMetricObservation("malformed", None)
    assert obs["bad_m"] == CustomMetricObservation("malformed", None)
    assert obs["trail_named"] == CustomMetricObservation("malformed", None)
    assert obs["trail_unnamed"] == CustomMetricObservation("malformed", None)
    assert obs["short_s"] == CustomMetricObservation("observed", 12)
    assert obs["long_s"] == CustomMetricObservation("unnamed", 3.5)
    assert obs["cyc_guard"] == CustomMetricObservation("missing", None)
    assert obs["cfg_cyc_guard"] == CustomMetricObservation("missing", None)
    assert "undeclared" not in obs

    # Custom-sentinel error paths (trailing tokens, malformed, duplicate, wrong_test, missing).
    custom_err_decls = (
        CustomSimMetric("trail_n", Better.LOWER, sentinel="TN:"),
        CustomSimMetric("trail_u", Better.LOWER, sentinel="TU:"),
        CustomSimMetric("bad_v", Better.LOWER, sentinel="BV:"),
        CustomSimMetric("dup_v", Better.LOWER, sentinel="DV:"),
        CustomSimMetric("wrong_v", Better.LOWER, sentinel="WV:"),
        CustomSimMetric("miss_v", Better.LOWER, sentinel="MV:"),
    )
    custom_err_log = "\n".join(
        [
            "TN: smoke 1.25 extra",
            "TU: 1.5 ops/cyc",
            "BV: smoke NaN",
            "DV: smoke 1",
            "DV: smoke 2",
            "WV: other 3",
        ]
    )
    custom_err_obs = extract_custom_metrics(custom_err_log, "smoke", custom_err_decls)
    assert custom_err_obs == {
        "trail_n": CustomMetricObservation("malformed", None),
        "trail_u": CustomMetricObservation("malformed", None),
        "bad_v": CustomMetricObservation("malformed", None),
        "dup_v": CustomMetricObservation("duplicate", None),
        "wrong_v": CustomMetricObservation("wrong_test", None),
        "miss_v": CustomMetricObservation("missing", None),
    }

    # Empty test_name (unnamed Cocotb runs) still ignores undeclared [SIM_METRIC] lines.
    empty_name_obs = extract_custom_metrics(
        "[SIM_METRIC] ipc undeclared 1.25\n", "", (CustomSimMetric("ipc", Better.HIGHER),)
    )
    assert empty_name_obs == {"ipc": CustomMetricObservation("missing", None)}

    # Overlapping custom sentinel containing a cycle sentinel does not corrupt cycle_observation.
    from booley.flows.sim.execution.engine import cycle_observation

    overlap_log = "CYCLES: smoke 500\nLOOP_CYCLES: smoke 42\n"
    assert cycle_observation(
        overlap_log, "smoke", ("CYCLES:",), ignored_sentinels=("LOOP_CYCLES:",)
    ) == ("observed", 500)
    assert extract_custom_metrics(
        overlap_log,
        "smoke",
        (CustomSimMetric("loop_cycles", Better.LOWER, sentinel="LOOP_CYCLES:"),),
        cycle_sentinels=("CYCLES:",),
    ) == {"loop_cycles": CustomMetricObservation("observed", 42)}

    # Named missing value checked before unnamed fallback even when test_name == metric name.
    tricky = extract_custom_metrics(
        "[SIM_METRIC] ipc ipc\n[SIM_METRIC] bad_m \u0661\u0662\n",
        "ipc",
        (CustomSimMetric("ipc", Better.HIGHER), CustomSimMetric("bad_m", Better.LOWER)),
    )
    assert tricky["ipc"] == CustomMetricObservation("malformed", None)
    assert tricky["bad_m"] == CustomMetricObservation("malformed", None)

    # Lenient deserialization drops malformed entries and enforces the status/value invariant.
    from booley.flows.sim.custom_metrics import deserialize_custom_metrics

    assert deserialize_custom_metrics(
        {
            "ok": {"status": "observed", "value": 3},
            "miss": {"status": "missing", "value": None},
            "": {"status": "missing", "value": None},
            "bad_entry": "x",
            "bad_status": {"status": "bogus", "value": None},
            "bad_val": {"status": "observed", "value": True},
        }
    ) == {
        "ok": CustomMetricObservation("observed", 3),
        "miss": CustomMetricObservation("missing", None),
    }
