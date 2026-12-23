use std::io::{self, Write};

use crate::output::{EnvelopeMeta, SignalValue, ValueData};
use crate::ExtractConfig;

use super::super::config::resolve_query_config;
use super::super::diagnostics::{
    beyond_range_message, limit_warnings, no_signal_match, sync_range_hint, Diagnostics,
    QueryError, Shown,
};
use super::super::render::{print_or_exit, query_meta, Failed, QueryResult};
use super::super::streams::{resolve_stream_radix_map, resolve_streams, stored_scope_prefix};
use super::super::{evaluate_streams_at_tick, ColumnCache, SyncGrid, VirtualBank};

/// The typed result of a `value` query.
pub(in crate::cache) struct ValueResult {
    data: ValueData,
    /// The radix-formatted text values, beside the raw ones in `data.signals`.
    shown: Vec<String>,
    meta: EnvelopeMeta,
}

impl QueryResult for ValueResult {
    const COMMAND: &'static str = "value";
    type Data = ValueData;

    fn write_text(&self, out: &mut dyn Write, _err: &mut dyn Write) -> io::Result<()> {
        // A failed row does not stop the later ones: stdout may recover.
        let mut written = writeln!(out, "# Snapshot at {}", self.data.time_label);
        for (signal, value) in self.data.signals.iter().zip(&self.shown) {
            written = written.and(writeln!(out, "{:<40} = {}", signal.name, value));
        }
        written
    }

    fn into_json(self) -> (ValueData, EnvelopeMeta) {
        (self.data, self.meta)
    }
}

pub fn snapshot_from_cache(cache: &ColumnCache, original: &ExtractConfig) {
    let mut diagnostics = Diagnostics::default();
    let result = value_result(cache, original, &mut diagnostics);
    print_or_exit(&diagnostics, original.json_format, result);
}

/// Compute a `value` query without I/O on stdout or stderr: the lines that
/// precede the result go to `diagnostics`. A total miss still owes JSON
/// consumers the empty result.
pub(in crate::cache) fn value_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> Result<ValueResult, Failed<ValueResult>> {
    let cfg = resolve_query_config(cache, original, diagnostics)?;
    let at_time = cfg.at_time.expect("`value` is dispatched only with --at");
    // Errors show the token as typed ("500ns"), not the resolved number.
    let requested = cfg
        .at_str
        .as_deref()
        .map_or_else(|| at_time.to_string(), |s| s.trim().to_string());

    let bank = VirtualBank::try_new(cache, &cfg)?;
    let selection = resolve_streams(cache, &bank, &cfg.patterns, diagnostics)?;
    let streams = selection.streams;
    if streams.is_empty() {
        return Err(total_miss(cache, &cfg, at_time));
    }

    // Sync mode requires both --at-cycle flag AND a detected clock
    let sync_mode = cfg.at_time_is_cycle && cache.clock_period_ticks > 0;

    let prefix = stored_scope_prefix(&streams);
    let scope_prefix = prefix.strip_suffix('.').unwrap_or(&prefix).to_string();
    // JSON publishes the scope in `data`, so the line is for text mode only.
    if !scope_prefix.is_empty() {
        diagnostics.push(Shown::TextUnchecked, format!("# scope: {scope_prefix}"));
    }

    // The tick cycle numbering starts from, in sync mode only.
    let sync_start = sync_mode.then(|| {
        let deassert = cache.reset_deassert_tick().filter(|_| !cfg.with_reset);
        deassert.unwrap_or(0)
    });
    let grid = SyncGrid::new(cache, &cfg, sync_start.unwrap_or(0));
    let unsigned_time = u64::try_from(at_time).map_err(|_| {
        out_of_range(format!(
            "value time {requested} is outside simulation range"
        ))
    })?;
    let (mode, at_unit) = mode_and_unit(&cfg, sync_mode);
    // A time past the end of the trace still owes JSON consumers the envelope
    // of the query that failed, marked `past_end`.
    let past_end = |error: QueryError| Failed {
        error,
        json: Some(Box::new(ValueResult {
            data: ValueData {
                scope_prefix: scope_prefix.clone(),
                mode: mode.to_string(),
                at: at_time,
                at_unit: at_unit.to_string(),
                target_tick: 0,
                sample_tick: None,
                time_label: String::new(),
                signals: Vec::new(),
                past_end: true,
            },
            shown: Vec::new(),
            meta: query_meta(&cfg, selection.warnings.clone()),
        })),
    };
    let target_tick = target_tick(
        cache,
        &cfg,
        &grid,
        sync_start,
        (unsigned_time, &requested),
        &past_end,
    )?;

    for r in &cfg.clock_stopped {
        diagnostics.push(
            Shown::Text,
            format!(
                "# cycle {} is stopped (clk stopped {}:{})",
                at_time, r.from_cycle, r.to_cycle
            ),
        );
    }
    let sample_tick = if sync_mode {
        grid.read(unsigned_time)
    } else {
        cfg.sample_tick(target_tick)
    };

    let (radix_map, radix_warnings) = resolve_stream_radix_map(cache, &streams, &cfg, diagnostics);
    let mut warnings = selection.warnings;
    warnings.extend(radix_warnings);
    let values = evaluate_streams_at_tick(cache, &streams, target_tick, sample_tick);
    warnings.extend(limit_warnings(&cfg, streams.len(), diagnostics));

    let mut signals = Vec::new();
    let mut shown = Vec::new();
    for (stream, value) in streams.iter().zip(values).take(cfg.max_lines) {
        shown.push(stream.format_value(&value, &radix_map));
        signals.push(SignalValue {
            name: stream.display_name(&prefix).to_string(),
            value,
        });
    }

    Ok(ValueResult {
        data: ValueData {
            scope_prefix,
            mode: mode.to_string(),
            at: at_time,
            at_unit: at_unit.to_string(),
            target_tick,
            sample_tick,
            time_label: time_label(at_time, sync_mode, sample_tick),
            signals,
            past_end: false,
        },
        shown,
        meta: query_meta(&cfg, warnings),
    })
}

/// The `mode` and `at_unit` the envelope reports.
fn mode_and_unit(cfg: &ExtractConfig, sync_mode: bool) -> (&'static str, &'static str) {
    let at_unit = if sync_mode {
        "cycle"
    } else if cfg.async_mode || cfg.at_time_is_cycle {
        "tick"
    } else {
        "ns"
    };
    (if sync_mode { "sync" } else { "async" }, at_unit)
}

/// Every pattern matched nothing: the empty envelope and the error.
fn total_miss(cache: &ColumnCache, cfg: &ExtractConfig, at_time: i64) -> Failed<ValueResult> {
    let mode = if cfg.async_mode { "async" } else { "sync" };
    let empty = ValueResult {
        data: ValueData {
            scope_prefix: String::new(),
            mode: mode.to_string(),
            at: at_time,
            at_unit: "cycle".to_string(),
            target_tick: 0,
            sample_tick: None,
            time_label: String::new(),
            signals: Vec::new(),
            past_end: false,
        },
        shown: Vec::new(),
        meta: query_meta(cfg, vec!["no signals match pattern".to_string()]),
    };
    Failed {
        error: no_signal_match(&cfg.patterns, cache),
        json: Some(Box::new(empty)),
    }
}

fn out_of_range(message: String) -> QueryError {
    QueryError::TimeOutOfRange {
        message,
        hint: None,
    }
}

/// The tick `--at` selects, or why the trace cannot answer it. `past_end`
/// builds the failure for a time beyond the end of the trace.
fn target_tick(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    sync_start: Option<u64>,
    (time, requested): (u64, &str),
    past_end: &dyn Fn(QueryError) -> Failed<ValueResult>,
) -> Result<u64, Failed<ValueResult>> {
    let beyond = |hint| {
        past_end(QueryError::TimeOutOfRange {
            message: beyond_range_message(requested),
            hint,
        })
    };
    let tick = if sync_start.is_some() {
        grid.edge(time).ok_or_else(|| beyond(None))?
    } else if cfg.async_mode || cfg.at_time_is_cycle {
        time
    } else {
        crate::format::nanoseconds_to_tick(time, cache.timescale_exponent)
            .map_err(|message| Failed::from(out_of_range(message)))?
    };
    if tick <= cache.sim_end_tick {
        return Ok(tick);
    }
    Err(beyond(
        sync_start.map(|start| sync_range_hint(cache, requested, start)),
    ))
}

fn time_label(at_time: i64, sync_mode: bool, sample_tick: Option<u64>) -> String {
    if !sync_mode {
        at_time.to_string()
    } else if at_time != 0 {
        format!("cycle {at_time}")
    } else if sample_tick.is_none() {
        "cycle 0 (omitted: no tick before the start)".to_string()
    } else {
        "cycle 0 (before reset deasserts)".to_string()
    }
}
