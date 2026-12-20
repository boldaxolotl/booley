use std::io::{self, BufWriter, Write};

use rayon::prelude::*;

use crate::output::{EnvelopeMeta, WaveData};
use crate::ExtractConfig;

use super::super::config::resolve_query_config;
use super::super::diagnostics::{
    limit_warning, limit_warnings, no_signal_match, Diagnostics, QueryError, Shown,
};
use super::super::grid::wave_bound_tick;
use super::super::render::{print_or_exit, query_meta, QueryResult};
use super::super::streams::{
    prefetch_streams, resolve_stream_radix_map, resolve_streams, stored_scope_prefix,
};
use super::super::{value_in_window, ColumnCache, SyncGrid, VirtualBank};

/// Widest value cell `wave` renders before eliding. 24 chars keeps every
/// signal up to 96 bits intact; beyond that one 1920-bit bus (480 hex chars)
/// sets the column width for the whole table and the output degenerates into
/// a wall of padding that blows the caller's output budget.
const WAVE_CELL_MAX: usize = 24;
/// Chars kept from each end of an elided cell (`WAVE_CELL_MAX` minus the
/// two-char ".." marker, split evenly).
const WAVE_CELL_KEEP: usize = (WAVE_CELL_MAX - 2) / 2;

/// Elide over-wide value cells in place: `0011..99AA`. The RLE `×N` suffix,
/// when present, is preserved — it carries the run length, not the value.
/// ASCII ".." (not "…") so byte length still equals column width.
fn elide_wide_cells(display_names: &[String], grid: &mut [Vec<String>], err: &mut dyn Write) {
    let mut elided: Vec<&str> = Vec::new();
    for (ri, row) in grid.iter_mut().enumerate() {
        let mut row_elided = false;
        for cell in row.iter_mut() {
            let (value, suffix) = match cell.find('×') {
                Some(p) => (cell[..p].to_string(), cell[p..].to_string()),
                None => (cell.clone(), String::new()),
            };
            if value.chars().count() <= WAVE_CELL_MAX {
                continue;
            }
            let chars: Vec<char> = value.chars().collect();
            let head: String = chars[..WAVE_CELL_KEEP].iter().collect();
            let tail: String = chars[chars.len() - WAVE_CELL_KEEP..].iter().collect();
            *cell = format!("{}..{}{}", head, tail, suffix);
            row_elided = true;
        }
        if row_elided {
            if let Some(name) = display_names.get(ri) {
                elided.push(name);
            }
        }
    }
    if !elided.is_empty() {
        let _ = writeln!(
            err,
            "# NOTE: values elided to {} chars ({}) — use `value --at CYCLE` \
             or `signal` for full width",
            WAVE_CELL_MAX,
            elided.join(", ")
        );
    }
}

fn long_wave_hint(columns: usize) -> String {
    format!("# hint: {columns} columns — pass --rle to collapse identical runs")
}

fn wave_column_position(sync_mode: bool, header: &str, tick: u64) -> Option<i64> {
    if sync_mode {
        header.parse::<i64>().ok()
    } else {
        i64::try_from(tick).ok()
    }
}

/// Write the grid rows to `out`, with the elision note and the footer to
/// `err`. A failed `out` write does not stop the later writes and is returned.
fn render_wave_grid(
    data: &WaveData,
    markers: &[(String, i64)],
    rle: bool,
    out: &mut dyn Write,
    err: &mut dyn Write,
) -> io::Result<()> {
    let sync_mode = data.mode == "sync";
    let display_names = data.names.as_slice();
    let col_headers = data.columns.as_slice();
    let col_ticks = data.ticks.as_slice();
    let grid = data.values.as_slice();
    let label = if sync_mode { "cycle" } else { "time" };
    let name_width = display_names
        .iter()
        .map(|n| n.len())
        .max()
        .unwrap_or(0)
        .max(label.len());

    // Run-length encoding: collapse contiguous columns where every signal in
    // the grid holds the same value as the previous column. The header for a
    // collapsed run shows the first cycle; the value cell shows `val×N`. A
    // run of length 1 is rendered as the plain value (no `×1` noise). Marker
    // columns are never collapsed away — they always start a new run so the
    // label remains aligned with the cycle it points to.
    let (col_headers, grid, col_ticks) = if rle && !col_headers.is_empty() {
        let n_cols = col_headers.len();
        let mut keep: Vec<bool> = vec![true; n_cols];
        let marker_positions: std::collections::HashSet<i64> =
            markers.iter().map(|(_, c)| *c).collect();
        for j in 1..n_cols {
            let same = grid.iter().all(|row| row[j] == row[j - 1]);
            let is_marker_col = wave_column_position(sync_mode, &col_headers[j], col_ticks[j])
                .map(|position| marker_positions.contains(&position))
                .unwrap_or(false);
            if same
                && !is_marker_col
                && !col_headers[j].starts_with("clk stopped ")
                && !col_headers[j - 1].starts_with("clk stopped ")
            {
                keep[j] = false;
            }
        }
        // Build runs: each kept column anchors a run that extends until the
        // next kept column.
        let kept_indices: Vec<usize> = (0..n_cols).filter(|j| keep[*j]).collect();
        let mut new_headers: Vec<String> = Vec::with_capacity(kept_indices.len());
        let mut new_ticks: Vec<u64> = Vec::with_capacity(kept_indices.len());
        let mut runs: Vec<usize> = Vec::with_capacity(kept_indices.len());
        for (i, &start) in kept_indices.iter().enumerate() {
            let end = kept_indices.get(i + 1).copied().unwrap_or(n_cols);
            new_headers.push(col_headers[start].clone());
            new_ticks.push(col_ticks[start]);
            runs.push(end - start);
        }
        let new_grid: Vec<Vec<String>> = grid
            .iter()
            .map(|row| {
                kept_indices
                    .iter()
                    .enumerate()
                    .map(|(i, &j)| {
                        if runs[i] > 1 {
                            format!("{}×{}", row[j], runs[i])
                        } else {
                            row[j].clone()
                        }
                    })
                    .collect()
            })
            .collect();
        (new_headers, new_grid, new_ticks)
    } else {
        (col_headers.to_vec(), grid.to_vec(), col_ticks.to_vec())
    };
    let mut grid = grid;
    elide_wide_cells(display_names, &mut grid, err);
    let col_headers = col_headers.as_slice();
    let grid = grid.as_slice();
    let col_ticks = col_ticks.as_slice();

    let mut col_widths: Vec<usize> = col_headers.iter().map(|h| h.len()).collect();
    for row in grid {
        for (j, val) in row.iter().enumerate() {
            col_widths[j] = col_widths[j].max(val.len());
        }
    }

    // Build marker labels per column
    let marker_labels: Vec<String> = if !markers.is_empty() {
        col_headers
            .iter()
            .zip(col_ticks.iter())
            .map(|(header, tick)| {
                let Some(position) = wave_column_position(sync_mode, header, *tick) else {
                    return String::new();
                };
                markers
                    .iter()
                    .filter(|(_, marker_position)| *marker_position == position)
                    .map(|(name, _)| name.as_str())
                    .collect::<Vec<_>>()
                    .join(",")
            })
            .collect()
    } else {
        Vec::new()
    };

    // Update col_widths to account for marker labels
    let has_markers = marker_labels.iter().any(|l| !l.is_empty());
    if has_markers {
        for (j, lbl) in marker_labels.iter().enumerate() {
            col_widths[j] = col_widths[j].max(lbl.len());
        }
    }

    let mut written = Ok(());

    // Marker row (above cycle header)
    if has_markers {
        written = written.and(write!(out, "{:>width$}", "", width = name_width));
        for (j, lbl) in marker_labels.iter().enumerate() {
            written = written.and(write!(out, "  {:>width$}", lbl, width = col_widths[j]));
        }
        written = written.and(writeln!(out));
    }

    written = written.and(write!(out, "{:>width$}", label, width = name_width));
    for (j, hdr) in col_headers.iter().enumerate() {
        written = written.and(write!(out, "  {:>width$}", hdr, width = col_widths[j]));
    }
    written = written.and(writeln!(out));

    for (i, name) in display_names.iter().enumerate() {
        written = written.and(write!(out, "{:>width$}", name, width = name_width));
        for (j, val) in grid[i].iter().enumerate() {
            written = written.and(write!(out, "  {:>width$}", val, width = col_widths[j]));
        }
        written = written.and(writeln!(out));
    }

    let _ = writeln!(
        err,
        "# {} signals, {} columns",
        display_names.len(),
        col_ticks.len()
    );
    written
}

/// The `wave` query's typed result.
pub(in crate::cache) struct WaveResult {
    /// Raw-formatted values, neither run-length encoded nor elided; every
    /// vector is empty when the window holds no data.
    data: WaveData,
    /// The stderr lines that belong to the grid: scope, async limit, hint.
    notes: Diagnostics,
    /// No column in the window.
    empty: bool,
    markers: Vec<(String, i64)>,
    rle: bool,
    meta: EnvelopeMeta,
}

impl WaveResult {
    fn no_data(cfg: &ExtractConfig, mode: &str, notes: Diagnostics) -> Self {
        Self {
            data: WaveData {
                mode: mode.into(),
                columns: Vec::new(),
                ticks: Vec::new(),
                names: Vec::new(),
                values: Vec::new(),
            },
            notes,
            empty: true,
            markers: Vec::new(),
            rle: false,
            meta: query_meta(cfg, Vec::new()),
        }
    }

    fn write_notes(&self, json_format: bool, err: &mut dyn Write) -> io::Result<()> {
        for line in self.notes.lines(json_format) {
            writeln!(err, "{line}")?;
        }
        if self.empty {
            writeln!(err, "# No data in range")?;
        }
        Ok(())
    }
}

impl QueryResult for WaveResult {
    const COMMAND: &'static str = "wave";
    type Data = WaveData;
    const TEXT_STDERR_PANICS: bool = false;
    const JSON_STDERR_PANICS: bool = false;

    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        // Buffered, so the stderr lines follow the grid in a combined stream
        // unless they overflow the buffer. Failed stderr writes are ignored.
        let mut err = BufWriter::new(err);
        let _ = self.write_notes(false, &mut err);
        let written = if self.empty {
            Ok(())
        } else {
            let grid = render_wave_grid(&self.data, &self.markers, self.rle, out, &mut err);
            let flushed = out.flush();
            grid.and(flushed)
        };
        let _ = err.flush();
        written
    }

    fn write_json_err(&self, err: &mut dyn Write) -> io::Result<()> {
        if self.empty {
            self.write_notes(true, err)
        } else {
            Ok(())
        }
    }

    fn json_trailer(&self) -> Option<String> {
        let lines = self.notes.lines(true);
        (!self.empty && !lines.is_empty()).then(|| lines.join("\n"))
    }

    fn into_json(self) -> (WaveData, EnvelopeMeta) {
        (self.data, self.meta)
    }
}

pub fn wave_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let mut diagnostics = Diagnostics::default();
    let result = wave_result(cache, cfg, &mut diagnostics);
    print_or_exit(&diagnostics, cfg.json_format, result);
}

/// The `wave` query without terminal I/O: the lines that precede the result
/// go to `diagnostics`, the lines that belong to it stay in the result.
pub(in crate::cache) fn wave_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> Result<WaveResult, QueryError> {
    let cfg = &resolve_query_config(cache, original, diagnostics)?;
    let range_start = cfg.time_min;
    let range_end_opt = cfg.time_max;

    // Resolve every virtual so later definitions can depend on unselected
    // helpers, then apply the same row-selection rule as value and sample.
    let bank = VirtualBank::try_new(cache, cfg)?;
    let selection = resolve_streams(cache, &bank, &cfg.patterns, diagnostics)?;
    let streams = selection.streams;
    if streams.is_empty() {
        return Err(no_signal_match(&cfg.patterns, cache));
    }
    let selection_warnings = selection.warnings;
    let (radix_map, _) = resolve_stream_radix_map(cache, &streams, cfg, diagnostics);

    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;

    let prefix = stored_scope_prefix(&streams);

    let mut notes = Diagnostics::default();
    if !prefix.is_empty() {
        let scope = format!("# scope: {}", &prefix[..prefix.len() - 1]);
        notes.push(Shown::Both, scope);
    }

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    // Build column headers and target ticks (BEFORE reading transitions for range decode)
    let (mode, columns, ticks, names, values) = if sync_mode {
        // Sync: compute tick range, then range-decode only what's needed
        let grid = SyncGrid::new(cache, cfg, effective_start);
        let cb = grid.base;
        let total_cycles = if cache.clock_period_ticks > 0 {
            (cache.sim_end_tick.saturating_sub(cb)) / cache.clock_period_ticks + 1
        } else {
            1
        };

        let cycle_start = (range_start.max(0) as u64).max(grid.first_cycle());
        let cycle_end = match range_end_opt {
            Some(e) => (e as u64).min(total_cycles),
            None => total_cycles,
        };

        let mut col_headers = Vec::new();
        let mut col_ticks = Vec::new();
        let mut col_reads = Vec::new();
        let mut c = cycle_start;
        while c <= cycle_end && col_headers.len() < cfg.max_lines {
            if let Some(stop) = cfg
                .clock_stopped
                .iter()
                .find(|r| r.from_cycle <= c && c <= r.to_cycle)
            {
                let marker_names: Vec<_> = cfg
                    .markers
                    .iter()
                    .filter(|(_, m)| *m >= stop.from_cycle as i64 && *m <= stop.to_cycle as i64)
                    .map(|(n, _)| n.as_str())
                    .collect();
                col_headers.push(format!(
                    "clk stopped {}:{}{}",
                    stop.from_cycle,
                    stop.to_cycle,
                    if marker_names.is_empty() {
                        String::new()
                    } else {
                        format!(" [{}]", marker_names.join(","))
                    }
                ));
                col_ticks.push(cb + (c - 1) * cache.clock_period_ticks);
                col_reads.push(grid.read(c));
                c = stop.to_cycle.saturating_add(1);
            } else {
                col_headers.push(c.to_string());
                col_ticks.push(grid.edge(c).unwrap_or(u64::MAX));
                col_reads.push(grid.read(c));
                c += 1;
            }
        }
        let count = col_headers.len() + usize::from(c <= cycle_end);
        limit_warnings(cfg, count, diagnostics);

        if col_ticks.is_empty() {
            return Ok(WaveResult::no_data(cfg, "sync", notes));
        }

        let tick_min = col_reads[0].unwrap_or(0);
        let tick_max = col_reads.last().unwrap().unwrap_or(0);

        // Range-bounded read: only decode transitions in [tick_min, tick_max]
        prefetch_streams(cache, &streams, tick_max);
        if streams.iter().any(|s| s.is_virtual()) {
            bank.ensure_materialized(cache);
        }
        let range_results: Vec<(Option<String>, Vec<(u64, String)>)> = streams
            .par_iter()
            .map(|stream| stream.read_range(tick_min, tick_max))
            .collect();

        // Build grid using range results
        let display_names: Vec<String> = streams
            .iter()
            .map(|stream| stream.display_name(&prefix).to_string())
            .collect();

        let mut grid: Vec<Vec<String>> = streams
            .iter()
            .zip(&range_results)
            .map(|(stream, (before_val, transitions))| {
                col_reads
                    .iter()
                    .map(|&t| {
                        let Some(t) = t else {
                            return "x".into();
                        };
                        let v = value_in_window(
                            before_val.as_deref(),
                            transitions,
                            t,
                            stream.initial_value(),
                        );
                        stream.format_value(v, &radix_map)
                    })
                    .collect()
            })
            .collect();

        for (column, header) in col_headers.iter().enumerate() {
            if header.starts_with("clk stopped ") {
                for row in &mut grid {
                    row[column] = "—".into();
                }
            }
        }
        // Hint when the wave is long and the user didn't ask for compression
        // — agents and humans both get blasted by 1000-column rows otherwise.
        if !cfg.wave_rle && col_headers.len() > 200 {
            notes.push(Shown::TextUnchecked, long_wave_hint(col_headers.len()));
        }
        ("sync", col_headers, col_ticks, display_names, grid)
    } else {
        // Async: need range-bounded decode, then collect tick set from results
        if range_end_opt.is_some_and(|end| end < 0) {
            return Ok(WaveResult::no_data(cfg, "async", notes));
        }
        let bound_tick = |value: i64| wave_bound_tick(cache, cfg, value);
        let bad_bound = |bound: &str, error: String| {
            QueryError::InvalidInput(format!("cannot convert wave {bound}: {error}"))
        };
        let range_start_tick =
            bound_tick(range_start).map_err(|error| bad_bound("start", error))?;
        let range_end_tick = range_end_opt
            .map(bound_tick)
            .transpose()
            .map_err(|error| bad_bound("end", error))?
            .unwrap_or(cache.sim_end_tick);

        prefetch_streams(cache, &streams, range_end_tick);
        if streams.iter().any(|s| s.is_virtual()) {
            bank.ensure_materialized(cache);
        }
        let range_results: Vec<(Option<String>, Vec<(u64, String)>)> = streams
            .par_iter()
            .map(|stream| stream.read_range(range_start_tick, range_end_tick))
            .collect();

        // Build tick set from range results (stored + selected virtuals).
        // Unselected helpers remain available to composition without changing
        // the rendered grid.
        let mut tick_set = std::collections::BTreeSet::new();
        for (_, transitions) in &range_results {
            for (tick, _) in transitions {
                tick_set.insert(*tick);
            }
        }
        // A marker is itself a requested observation point. Keep an in-window
        // column even when no selected signal transitions at that exact tick.
        for (_, marker_tick) in &cfg.markers {
            if let Ok(tick) = u64::try_from(*marker_tick) {
                if tick >= range_start_tick && tick <= range_end_tick {
                    tick_set.insert(tick);
                }
            }
        }

        let mut col_headers = Vec::new();
        let mut col_ticks = Vec::new();
        for (i, &t) in tick_set.iter().enumerate() {
            if i >= cfg.max_lines {
                notes.push(Shown::Both, limit_warning(cfg.max_lines));
                break;
            }
            col_headers.push(t.to_string());
            col_ticks.push(t);
        }

        if col_ticks.is_empty() {
            return Ok(WaveResult::no_data(cfg, "async", notes));
        }

        let display_names: Vec<String> = streams
            .iter()
            .map(|stream| stream.display_name(&prefix).to_string())
            .collect();

        let grid: Vec<Vec<String>> = streams
            .iter()
            .zip(&range_results)
            .map(|(stream, (before_val, transitions))| {
                col_ticks
                    .iter()
                    .map(|&t| {
                        let v = value_in_window(
                            before_val.as_deref(),
                            transitions,
                            t,
                            stream.initial_value(),
                        );
                        stream.format_value(v, &radix_map)
                    })
                    .collect()
            })
            .collect();

        // Hint when the wave is long and the user didn't ask for compression
        // — agents and humans both get blasted by 1000-column rows otherwise.
        if !cfg.wave_rle && col_headers.len() > 200 {
            notes.push(Shown::Both, long_wave_hint(col_headers.len()));
        }
        ("async", col_headers, col_ticks, display_names, grid)
    };

    Ok(WaveResult {
        data: WaveData {
            mode: mode.into(),
            columns,
            ticks,
            names,
            values,
        },
        notes,
        empty: false,
        markers: cfg.markers.clone(),
        rle: cfg.wave_rle,
        meta: query_meta(cfg, selection_warnings),
    })
}
