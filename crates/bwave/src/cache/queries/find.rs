use std::io::{self, BufWriter, Write};

use crate::format::{values_match, TriggerMode};
use crate::signal::compile_patterns;
use crate::ExtractConfig;

use super::super::config::query_config;
use super::super::diagnostics::{emit_query_json, limit_warning};
use super::super::grid::{
    edge_on_multi_bit_only, multi_bit_edge_note, run_count, sampled_cycle_window,
    sampled_event_runs, window_outside_trace,
};
use super::super::streams::build_radix_map_for_streams;
use super::super::{
    exit_no_signal_match, select_target_streams, ColumnCache, SignalStream, SyncGrid, VirtualBank,
};

/// Run find-value query from cache.
pub fn find_value_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let find_pattern = match cfg.find_pattern.as_ref() {
        Some(p) => p,
        None => return,
    };
    let find_value_str = match cfg.find_value.as_ref() {
        Some(v) => v,
        None => return,
    };

    let bank = VirtualBank::new(cache, cfg);
    let streams = select_target_streams(cache, &bank, find_pattern);

    // A missing target historically emits its error envelope before validating
    // watched selectors unless query_config already validated explicit selectors.
    let target_empty = streams.is_empty();
    let mut json_warnings = if cfg.json_format
        && (!target_empty || compile_patterns(&cfg.patterns, cache.scope_prefix()).is_ok())
    {
        cache
            .select_signals_with_names(&cfg.patterns, bank.names(), false)
            .warnings
    } else {
        Vec::new()
    };

    if streams.is_empty() {
        if cfg.json_format {
            // Emit an empty envelope so consumers get valid JSON to parse.
            let mode = if cfg.async_mode { "async" } else { "sync" };
            emit_query_json(
                cfg,
                "find",
                crate::output::FindData {
                    scope_prefix: String::new(),
                    pattern: find_pattern.clone(),
                    value: find_value_str.clone(),
                    mode: mode.to_string(),
                    unit: "tick".to_string(),
                    count: 0,
                    matches: Vec::new(),
                    truncated: false,
                    first_only: cfg.first_match,
                    last_only: cfg.last_match,
                    count_only: cfg.count_only,
                },
                {
                    let mut warnings = vec![format!("no signals match pattern '{}'", find_pattern)];
                    warnings.extend(json_warnings);
                    warnings
                },
            );
        }
        // Total miss is a hard error either way; JSON consumers got their
        // envelope above, the exit code says the pattern was wrong.
        exit_no_signal_match(std::slice::from_ref(find_pattern), cache);
    }

    let (radix_map, radix_warnings) = build_radix_map_for_streams(cache, &streams, cfg);
    json_warnings.extend(radix_warnings);
    let mode = TriggerMode::classify(find_value_str);
    let sync_mode = !cfg.async_mode;

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    // Strip the common scope prefix from matched names for display.
    let watched = cache.match_signals(&cfg.patterns);
    let all_names: Vec<String> = watched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    let json_format = cfg.json_format;
    if !prefix.is_empty() && !json_format {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }

    let mut find_count: usize = 0;
    let mut line_count: usize = 0;
    let mut last_result: Option<String> = None;
    let mut json_matches: Vec<crate::output::FindMatch> = Vec::new();
    let mut last_json: Option<crate::output::FindMatch> = None;
    let mut truncated = false;
    let grid = SyncGrid::new(cache, cfg, effective_start);

    let use_cycle_walk = sync_mode && cache.clock_period_ticks > 0;
    let held_window = (mode == TriggerMode::Literal && window_outside_trace(cache, cfg).is_none())
        .then(|| find_window_ticks(cache, cfg, &grid, effective_start, use_cycle_walk));
    let mut held = false;

    // Closure that records one match. In JSON mode it pushes to `json_matches`
    // (or `last_json` for --last); in text mode it streams writeln. `raw_val`
    // is the unformatted cache value (used for JSON); `dval` is the
    // radix-formatted display string (used for text).
    //
    // Returns true if the caller should break the outer signal loop because
    // the line limit was reached. (`first_match` short-circuit is handled by
    // the caller — it has additional flush/return logic.)
    macro_rules! record_match {
        ($time:expr, $dname:expr, $raw_val:expr, $dval:expr) => {{
            if !cfg.count_only && !cfg.last_match && line_count >= cfg.max_lines {
                truncated = true;
                if !json_format {
                    eprintln!("{}", limit_warning(cfg.max_lines));
                }
            } else {
                find_count += 1;
                let time_u64: u64 = $time;
                let name_str: String = $dname.to_string();
                let raw_str: String = $raw_val;
                if cfg.last_match {
                    if json_format {
                        last_json = Some(crate::output::FindMatch {
                            time: time_u64,
                            name: name_str.clone(),
                            value: raw_str.clone(),
                        });
                    }
                    let line = if sync_mode && cache.clock_period_ticks > 0 {
                        format!("cycle {} {} {}", time_u64, &name_str, $dval)
                    } else {
                        format!("{} {} {}", time_u64, &name_str, $dval)
                    };
                    last_result = Some(line);
                } else if !cfg.count_only {
                    if json_format {
                        json_matches.push(crate::output::FindMatch {
                            time: time_u64,
                            name: name_str.clone(),
                            value: raw_str.clone(),
                        });
                    } else if sync_mode && cache.clock_period_ticks > 0 {
                        let _ = writeln!(out, "cycle {} {} {}", time_u64, &name_str, $dval);
                    } else {
                        let _ = writeln!(out, "{} {} {}", time_u64, &name_str, $dval);
                    }
                    line_count += 1;
                }
            }
        }};
    }

    'outer: for stream in &streams {
        let transitions = stream.transitions();
        let dname = stream.display_name(&prefix);

        if use_cycle_walk {
            let runs = sampled_event_runs(
                cache,
                cfg,
                &grid,
                &transitions,
                stream.width(),
                find_value_str,
            );
            let (omitted, cycles) = find_run_selection(&runs, cfg, line_count);
            find_count = find_count
                .checked_add(omitted)
                .expect("find count overflow");
            for cycle in cycles {
                let val = grid.value(&transitions, cycle);
                let dval = stream.format_value(&val, &radix_map);
                record_match!(cycle, dname, val.clone(), dval);
                if truncated || cfg.first_match {
                    break 'outer;
                }
            }
        } else {
            // Edge mode or async: walk transitions only
            for (tick, val) in tick_window_matches(
                cfg,
                &transitions,
                effective_start,
                stream.width(),
                find_value_str,
            ) {
                let dval = stream.format_value(val, &radix_map);
                record_match!(tick, dname, val.to_string(), dval);
                if truncated || cfg.first_match {
                    break 'outer;
                }
            }
        }
        if let (0, Some(window)) = (find_count, held_window) {
            held |= holds_in_window(&transitions, window, find_value_str);
        }
    }

    // Why nothing matched, when it can be told.
    let no_match_note = if find_count > 0 {
        None
    } else if edge_on_multi_bit_only(&streams, mode) {
        Some((
            multi_bit_edge_note("find", find_pattern, find_value_str),
            false,
        ))
    } else {
        find_no_match_note(
            cfg,
            &streams,
            held_window,
            held,
            use_cycle_walk,
            find_value_str,
        )
        .map(|note| (note, true))
    };
    if let (Some((note, _)), true) = (&no_match_note, json_format) {
        json_warnings.push(note.clone());
    }

    // Emit results.
    if json_format {
        let scope_prefix = if prefix.is_empty() {
            String::new()
        } else {
            prefix[..prefix.len() - 1].to_string()
        };
        let mode = if sync_mode { "sync" } else { "async" };
        let unit = if sync_mode && cache.clock_period_ticks > 0 {
            "cycle"
        } else {
            "tick"
        };

        // For --last we still publish the single best match (if any) in
        // `matches`; downstream consumers don't need to special-case last_only.
        let mut final_matches = json_matches;
        if cfg.last_match {
            if let Some(m) = last_json.take() {
                final_matches.push(m);
            }
        }

        emit_query_json(
            cfg,
            "find",
            crate::output::FindData {
                scope_prefix,
                pattern: find_pattern.clone(),
                value: find_value_str.clone(),
                mode: mode.to_string(),
                unit: unit.to_string(),
                count: find_count,
                matches: final_matches,
                truncated,
                first_only: cfg.first_match,
                last_only: cfg.last_match,
                count_only: cfg.count_only,
            },
            {
                if truncated {
                    json_warnings.push(limit_warning(cfg.max_lines));
                }
                json_warnings
            },
        );
        return;
    }

    if cfg.last_match {
        if let Some(line) = last_result {
            let _ = writeln!(out, "{}", line);
        }
    }

    if cfg.count_only {
        let _ = writeln!(out, "{}", find_count);
    } else if find_count > 0 && !cfg.first_match && !cfg.last_match {
        let _ = writeln!(err, "# {} matches found", find_count);
    } else if find_count == 0 {
        match cfg.reset_report.as_ref().map(|r| r.skipped_cycles) {
            Some(n) if n > 0 => {
                let unit = if n == 1 { "cycle" } else { "cycles" };
                let _ = writeln!(
                    err,
                    "# No matches found; {n} {unit} skipped before reset deasserts (--with-reset to include)"
                );
            }
            _ => {
                let _ = writeln!(err, "# No matches found");
            }
        }
    }
    match no_match_note {
        Some((note, true)) => {
            let _ = writeln!(err, "# NOTE: {note}");
        }
        Some((note, false)) => {
            let _ = writeln!(err, "# {note}");
        }
        None => {}
    }
    let _ = out.flush();
    let _ = err.flush();
}

/// Matches of `value` inside the query window for walks off the cycle grid
/// (async, or sync on a store with no usable clock), where the window bounds
/// and the reported times are raw ticks, compared in `i128` because ticks
/// reach `u64::MAX`. Transitions before `start` or the window still seed the
/// previous value that edge and change triggers compare.
fn tick_window_matches<'a>(
    cfg: &'a ExtractConfig,
    transitions: &'a [(u64, String)],
    start: u64,
    width: u32,
    value: &'a str,
) -> impl Iterator<Item = (u64, &'a str)> + 'a {
    let mode = TriggerMode::classify(value);
    let mut previous: Option<&str> = None;
    transitions
        .iter()
        .take_while(|(tick, _)| {
            cfg.time_max
                .is_none_or(|max| i128::from(*tick) <= i128::from(max))
        })
        .filter_map(move |(tick, current)| {
            let matched = mode.matches(previous, current, width, value);
            previous = Some(current.as_str());
            let in_window = *tick >= start && i128::from(*tick) >= i128::from(cfg.time_min);
            (matched && in_window).then_some((*tick, current.as_str()))
        })
}

/// Select only records required by find's signal-ordered renderer, while
/// accounting for suppressed records in count/last modes without expansion.
fn find_run_selection(
    runs: &[(u64, u64)],
    cfg: &ExtractConfig,
    line_count: usize,
) -> (usize, Vec<u64>) {
    if cfg.first_match {
        return (0, runs.first().map(|r| r.0).into_iter().collect());
    }
    if cfg.last_match {
        let count = run_count(runs);
        return (
            usize::try_from(count.saturating_sub(1)).expect("find count exceeds platform size"),
            runs.last().map(|r| r.1).into_iter().collect(),
        );
    }
    if cfg.count_only {
        return (
            usize::try_from(run_count(runs)).expect("find count exceeds platform size"),
            Vec::new(),
        );
    }
    (
        0,
        runs.iter()
            .flat_map(|&(lo, hi)| lo..=hi)
            .take(cfg.max_lines.saturating_sub(line_count).saturating_add(1))
            .collect(),
    )
}

/// The tick span `find` searches for a literal: the ticks of the selected
/// cycles in sync mode with a clock (cycle `n` spans `[edge(n), edge(n + 1))`),
/// the ticks `-t` selects in async mode, and everything from the effective
/// start for sync mode without a clock.
fn find_window_ticks(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    effective_start: u64,
    use_cycle_walk: bool,
) -> (u64, u64) {
    let end_tick = cache.sim_end_tick;
    if use_cycle_walk {
        let edge = |cycle: u64| grid.edge(cycle).unwrap_or(u64::MAX);
        let (start, end) = sampled_cycle_window(cache, cfg, grid);
        let lo = if cfg.time_min <= 0 {
            effective_start
        } else {
            edge(start)
        };
        let hi = if cfg.time_max.is_some() {
            edge(end + 1).saturating_sub(1).min(end_tick)
        } else {
            end_tick
        };
        (lo, hi)
    } else if !cfg.async_mode {
        (effective_start, end_tick)
    } else {
        let lo = u64::try_from(cfg.time_min).unwrap_or(0);
        match cfg.time_max {
            None => (lo, end_tick),
            // A window wholly before tick 0 is empty, not clamped to tick 0.
            Some(max) => u64::try_from(max).map_or((1, 0), |hi| (lo, hi)),
        }
    }
}

/// True when the signal holds a value matching `value` at some tick in
/// `lo..=hi` (false for an empty span), counting the value held before `lo`.
fn holds_in_window(transitions: &[(u64, String)], (lo, hi): (u64, u64), value: &str) -> bool {
    if lo > hi {
        return false;
    }
    // Writes at `lo` itself count individually: they are inside the window.
    let first = transitions.partition_point(|(tick, _)| *tick < lo);
    let at_start = first.checked_sub(1).map(|i| &transitions[i]);
    at_start
        .into_iter()
        .chain(
            transitions[first..]
                .iter()
                .take_while(|(tick, _)| *tick <= hi),
        )
        .any(|(_, v)| values_match(v, value))
}

/// Why a literal `find` matched nothing, when it can be told (unprefixed).
/// `window` is the searched tick span and `held` whether any target held the
/// value in it. Only the width warning that names every target suppresses it.
fn find_no_match_note(
    cfg: &ExtractConfig,
    streams: &[SignalStream<'_>],
    window: Option<(u64, u64)>,
    held: bool,
    use_cycle_walk: bool,
    value: &str,
) -> Option<String> {
    window?;
    let literal = cfg.value_literals.first().map(|(_, literal)| literal);
    let widest = streams.iter().map(SignalStream::width).max().unwrap_or(0);
    if literal
        .and_then(|literal| literal.bits())
        .is_some_and(|bits| bits > widest)
    {
        return None;
    }
    let text = literal.map_or(value, |literal| literal.text.as_str());
    if !held {
        Some(format!("{text} was never held in this window"))
    } else if use_cycle_walk {
        Some(format!(
            "{text} was held in this window but no sampled cycle matched; \
             --async matches raw transitions"
        ))
    } else {
        None
    }
}
