use std::io::{self, BufWriter, Write};

use rayon::prelude::*;

use crate::ExtractConfig;

use super::super::config::resolve_query_config;
use super::super::diagnostics::{limit_warning, no_signal_match, Diagnostics, QueryError};
use super::super::render::{print_text_or_exit, write_line_or_panic, TextResult};
use super::super::streams::{fmt_val, resolve_radix_map};
use super::super::{ColumnCache, SyncGrid};

/// Convert a user-facing time value to a simulation tick.
/// In sync mode (is_cycle=true, clock present): time is a cycle number.
/// In async mode or no-clock fallback, native resolved points are raw ticks;
/// direct library points without string-token provenance retain nanoseconds.
/// Returns None if the time is out of simulation range, else the target
/// tick and the tick read there (`None` when nothing precedes the read).
pub(in crate::cache) fn resolve_time_to_tick(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    time: i64,
    effective_start: u64,
) -> Option<(u64, Option<u64>)> {
    let time = u64::try_from(time).ok()?;
    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;
    let (tick, read) = if sync_mode {
        let grid = SyncGrid::new(cache, cfg, effective_start);
        (grid.edge(time)?, grid.read(time))
    } else {
        let tick = if cfg.diff_strs.is_some() {
            time
        } else {
            crate::format::nanoseconds_to_tick(time, cache.timescale_exponent).ok()?
        };
        (tick, cfg.sample_tick(tick))
    };
    (tick <= cache.sim_end_tick).then_some((tick, read))
}

/// A `diff` query's result.
pub(in crate::cache) struct DiffResult {
    /// `cycle` in sync mode, else `time`.
    label: &'static str,
    points: (i64, i64),
    /// Differing signals in selection order, at most `limit`: display name
    /// (common scope stripped) and the formatted value at each point.
    rows: Vec<(String, String, String)>,
    /// More signals differ than `rows` holds.
    truncated: bool,
    limit: usize,
    /// The common scope without its trailing `.`; empty for none.
    scope: String,
    /// The radix collision lines; they follow the scope line on stderr.
    radix_lines: Vec<String>,
}

impl TextResult for DiffResult {
    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        // The scope line and the count are buffered and their failures
        // ignored. The radix lines (failures ignored) and the limit warning
        // (must be written) go around the buffer, so a scope that overflows it
        // reaches the stream before them.
        let mut quiet = BufWriter::new(err);
        if !self.scope.is_empty() {
            let _ = writeln!(quiet, "# scope: {}", self.scope);
        }
        for line in &self.radix_lines {
            let _ = writeln!(quiet.get_mut(), "{line}");
        }
        let (t1, t2) = self.points;
        let mut written = writeln!(out, "# diff {} {} vs {}", self.label, t1, t2);
        for (name, v1, v2) in &self.rows {
            written = written.and(writeln!(out, "{name:<40} @{t1}={v1:<12} @{t2}={v2}"));
        }
        if self.truncated {
            write_line_or_panic(quiet.get_mut(), &limit_warning(self.limit));
        }
        if self.rows.is_empty() {
            written = written.and(writeln!(out, "# no differences found"));
        } else {
            let _ = writeln!(quiet, "# {} signal(s) differ", self.rows.len());
        }
        written = written.and(out.flush());
        let _ = quiet.flush();
        written
    }
}

/// The signals whose values differ between the two `points`.
pub(in crate::cache) fn diff_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    points: (i64, i64),
    diagnostics: &mut Diagnostics,
) -> Result<DiffResult, QueryError> {
    let cfg = &resolve_query_config(cache, original, diagnostics)?;
    let matched = cache
        .select_signals(&cfg.patterns, &[], diagnostics)?
        .stored;
    if matched.is_empty() {
        return Err(no_signal_match(&cfg.patterns, cache));
    }

    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    let resolve = |time: i64| {
        resolve_time_to_tick(cache, cfg, time, effective_start).ok_or_else(|| {
            QueryError::InvalidInput(format!("--diff: time {time} is beyond simulation range"))
        })
    };
    let (t1, t2) = points;
    let tick1 = resolve(t1)?;
    let tick2 = resolve(t2)?;

    let all_names: Vec<String> = matched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);

    // Not `diagnostics`: these lines print after the scope line.
    let mut radix = Diagnostics::default();
    let (radix_map, _) = resolve_radix_map(cache, &matched, cfg, &mut radix);
    cache.prefetch_window(&matched, tick1.0.max(tick2.0));
    let values: Vec<(String, String)> = matched
        .par_iter()
        .map(|&sig_idx| {
            let v1 = tick1
                .1
                .map_or_else(|| "x".into(), |t| cache.value_at_tick_direct(sig_idx, t));
            let v2 = tick2
                .1
                .map_or_else(|| "x".into(), |t| cache.value_at_tick_direct(sig_idx, t));
            (v1, v2)
        })
        .collect();

    let mut rows = Vec::new();
    let mut truncated = false;
    for (idx, &sig_idx) in matched.iter().enumerate() {
        let (ref v1, ref v2) = values[idx];
        if v1 != v2 {
            if rows.len() >= cfg.max_lines {
                truncated = true;
                break;
            }
            let sig = &cache.signals[sig_idx];
            let dname = if !prefix.is_empty() && sig.name.starts_with(&prefix) {
                &sig.name[prefix.len()..]
            } else {
                &sig.name
            };
            let dv1 = fmt_val(v1, sig_idx, sig.width, &radix_map);
            let dv2 = fmt_val(v2, sig_idx, sig.width, &radix_map);
            rows.push((dname.to_string(), dv1, dv2));
        }
    }

    Ok(DiffResult {
        label: if sync_mode { "cycle" } else { "time" },
        points,
        rows,
        truncated,
        limit: cfg.max_lines,
        scope: prefix.strip_suffix('.').unwrap_or(&prefix).to_string(),
        radix_lines: radix.lines(false).into_iter().map(String::from).collect(),
    })
}

pub fn diff_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let Some(points) = cfg.diff_points else {
        return;
    };
    let mut diagnostics = Diagnostics::default();
    let result = diff_result(cache, cfg, points, &mut diagnostics);
    print_text_or_exit(&diagnostics, result);
}
