use std::io::{self, BufWriter, Write};

use rayon::prelude::*;

use crate::ExtractConfig;

use super::super::config::query_config;
use super::super::diagnostics::{emit_query_json, record_limit};
use super::super::grid::wave_bound_tick;
use super::super::streams::{build_radix_map_for_streams, prefetch_streams, stored_scope_prefix};
use super::super::{
    exit_no_signal_match, select_streams, value_in_window, ColumnCache, SyncGrid, VirtualBank,
};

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
fn elide_wide_cells(
    display_names: &[String],
    grid: &mut [Vec<String>],
    err: &mut BufWriter<io::StderrLock>,
) {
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

fn wave_column_position(sync_mode: bool, header: &str, tick: u64) -> Option<i64> {
    if sync_mode {
        header.parse::<i64>().ok()
    } else {
        i64::try_from(tick).ok()
    }
}

fn render_wave_grid(
    display_names: &[String],
    col_headers: &[String],
    col_ticks: &[u64],
    grid: &[Vec<String>],
    sync_mode: bool,
    markers: &[(String, i64)],
    rle: bool,
    err: &mut BufWriter<io::StderrLock>,
) {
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

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());

    // Marker row (above cycle header)
    if has_markers {
        let _ = write!(out, "{:>width$}", "", width = name_width);
        for (j, lbl) in marker_labels.iter().enumerate() {
            let _ = write!(out, "  {:>width$}", lbl, width = col_widths[j]);
        }
        let _ = writeln!(out);
    }

    let _ = write!(out, "{:>width$}", label, width = name_width);
    for (j, hdr) in col_headers.iter().enumerate() {
        let _ = write!(out, "  {:>width$}", hdr, width = col_widths[j]);
    }
    let _ = writeln!(out);

    for (i, name) in display_names.iter().enumerate() {
        let _ = write!(out, "{:>width$}", name, width = name_width);
        for (j, val) in grid[i].iter().enumerate() {
            let _ = write!(out, "  {:>width$}", val, width = col_widths[j]);
        }
        let _ = writeln!(out);
    }

    let _ = writeln!(
        err,
        "# {} signals, {} columns",
        display_names.len(),
        col_ticks.len()
    );
    let _ = out.flush();
    let _ = err.flush();
}

// -- Wave (horizontal waveform) from cache -----------------------------------

/// Report an empty wave window: the stderr note, plus an empty envelope in JSON
/// mode so `warnings[]` still reaches the caller.
fn no_wave_data(cfg: &ExtractConfig, mode: &str, err: &mut impl Write) {
    let _ = writeln!(err, "# No data in range");
    let _ = err.flush();
    if cfg.json_format {
        emit_query_json(
            cfg,
            "wave",
            crate::output::WaveData {
                mode: mode.into(),
                columns: &[],
                ticks: &[],
                names: &[],
                values: &[],
            },
            Vec::new(),
        );
    }
}

pub fn wave_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    if !cfg.wave_mode {
        return;
    }
    let range_start = cfg.time_min;
    let range_end_opt = cfg.time_max;

    // Resolve every virtual so later definitions can depend on unselected
    // helpers, then apply the same row-selection rule as value and sample.
    let bank = VirtualBank::new(cache, cfg);
    let selection = select_streams(cache, &bank, &cfg.patterns, true);
    let streams = selection.streams;
    if streams.is_empty() {
        exit_no_signal_match(&cfg.patterns, cache);
    }
    let selection_warnings = selection.warnings;
    let (radix_map, _) = build_radix_map_for_streams(cache, &streams, cfg);

    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;

    let prefix = stored_scope_prefix(&streams);

    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    if !prefix.is_empty() {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    // Build column headers and target ticks (BEFORE reading transitions for range decode)
    if sync_mode {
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

        if cycle_start >= cycle_end && range_start != range_end_opt.unwrap_or(-1) as i64 {
            // Range but no valid cycles
        }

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
        record_limit(cfg, col_headers.len() + usize::from(c <= cycle_end));

        if col_ticks.is_empty() {
            no_wave_data(cfg, "sync", &mut err);
            return;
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
        if cfg.json_format {
            emit_query_json(
                cfg,
                "wave",
                crate::output::WaveData {
                    mode: "sync".into(),
                    columns: &col_headers,
                    ticks: &col_ticks,
                    names: &display_names,
                    values: &grid,
                },
                selection_warnings,
            );
            return;
        }
        // Hint when the wave is long and the user didn't ask for compression
        // — agents and humans both get blasted by 1000-column rows otherwise.
        if !cfg.wave_rle && col_headers.len() > 200 {
            let _ = writeln!(
                err,
                "# hint: {} columns — pass --rle to collapse identical runs",
                col_headers.len()
            );
        }
        render_wave_grid(
            &display_names,
            &col_headers,
            &col_ticks,
            &grid,
            sync_mode,
            &cfg.markers,
            cfg.wave_rle,
            &mut err,
        );
    } else {
        // Async: need range-bounded decode, then collect tick set from results
        if range_end_opt.is_some_and(|end| end < 0) {
            no_wave_data(cfg, "async", &mut err);
            return;
        }
        let bound_tick = |value: i64| wave_bound_tick(cache, cfg, value);
        let range_start_tick = bound_tick(range_start).unwrap_or_else(|error| {
            eprintln!("ERROR: cannot convert wave start: {error}");
            std::process::exit(2);
        });
        let range_end_tick = range_end_opt
            .map(bound_tick)
            .transpose()
            .unwrap_or_else(|error| {
                eprintln!("ERROR: cannot convert wave end: {error}");
                std::process::exit(2);
            })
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
                let _ = writeln!(
                    err,
                    "# WARNING: limit ({}) reached, output truncated",
                    cfg.max_lines
                );
                break;
            }
            col_headers.push(t.to_string());
            col_ticks.push(t);
        }

        if col_ticks.is_empty() {
            no_wave_data(cfg, "async", &mut err);
            return;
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
            let _ = writeln!(
                err,
                "# hint: {} columns — pass --rle to collapse identical runs",
                col_headers.len()
            );
        }
        if cfg.json_format {
            emit_query_json(
                cfg,
                "wave",
                crate::output::WaveData {
                    mode: "async".into(),
                    columns: &col_headers,
                    ticks: &col_ticks,
                    names: &display_names,
                    values: &grid,
                },
                selection_warnings,
            );
            return;
        }
        render_wave_grid(
            &display_names,
            &col_headers,
            &col_ticks,
            &grid,
            sync_mode,
            &cfg.markers,
            cfg.wave_rle,
            &mut err,
        );
    }
}

// -- Tests ----------------------------------------------------------------
