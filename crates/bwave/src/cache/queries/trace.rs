use std::io::{self, BufWriter, Write};

use crate::ExtractConfig;

use super::super::config::{query_config, query_reset_deassert_tick};
use super::super::diagnostics::{emit_query_json, record_limit};
use super::super::grid::{observation_boundaries, sampled_cycle_window, sampled_value};
use super::super::streams::{build_radix_map, fmt_val};
use super::super::{exit_no_signal_match, ColumnCache, SyncGrid};

pub fn trace_from_cache(cache: &ColumnCache, original: &ExtractConfig) {
    let cfg = query_config(cache, original);
    let selection = cache.select_signals_with_names(&cfg.patterns, &[], true);
    let matched = selection.stored;
    if matched.is_empty() {
        exit_no_signal_match(&cfg.patterns, cache);
    }
    let (radixes, radix_warnings) = build_radix_map(cache, &matched, &cfg);
    let mut warnings = if cfg.json_format {
        selection.warnings
    } else {
        Vec::new()
    };
    warnings.extend(radix_warnings);
    let names: Vec<_> = matched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&names);
    if !cfg.json_format && !prefix.is_empty() {
        eprintln!("# scope: {}", &prefix[..prefix.len() - 1]);
    }
    let sync = !cfg.async_mode && cache.clock_period_ticks > 0;
    let reset = query_reset_deassert_tick(cache, &cfg).unwrap_or(0);
    let grid = SyncGrid::new(cache, &cfg, reset);
    let (start, end) = sampled_cycle_window(cache, &cfg, &grid);
    let bound = if sync {
        grid.edge(end.max(1)).unwrap_or(u64::MAX)
    } else {
        cfg.time_max.map_or(cache.sim_end_tick, |t| t.max(0) as u64)
    };
    cache.prefetch_window(&matched, bound);
    let data: Vec<_> = matched
        .iter()
        .map(|&i| cache.read_transitions_range(i, 0, bound).1)
        .collect();
    let mut positions = std::collections::BTreeSet::new();
    if sync && start <= end {
        for transitions in &data {
            positions.extend(observation_boundaries(&cfg, &grid, transitions, start, end));
        }
        for stop in &cfg.clock_stopped {
            positions.insert(start.max(stop.from_cycle));
        }
    } else if !sync {
        for transitions in &data {
            positions.extend(transitions.iter().map(|(t, _)| *t).filter(|&t| {
                (t as i128) >= i128::from(cfg.time_min)
                    && cfg
                        .time_max
                        .is_none_or(|end| (t as i128) <= i128::from(end))
            }));
        }
    }
    let mut previous: Vec<_> = if sync && start > 1 {
        data.iter()
            .map(|t| Some(grid.value(t, start - 1)))
            .collect()
    } else {
        vec![None; matched.len()]
    };
    let mut records = Vec::new();
    let mut value_rows = 0;
    for position in positions {
        if sync {
            for r in &cfg.clock_stopped {
                if position == start.max(r.from_cycle) {
                    records.push(crate::output::SignalRecord::ClockStopped {
                        from_cycle: r.from_cycle,
                        to_cycle: r.to_cycle,
                    });
                }
            }
        }
        for (index, &signal) in matched.iter().enumerate() {
            let value = if sync {
                grid.value(&data[index], position)
            } else {
                sampled_value(&cfg, &data[index], position)
            };
            if !sync || previous[index].as_ref() != Some(&value) {
                records.push(crate::output::SignalRecord::Value {
                    time: position,
                    name: cache.signals[signal]
                        .name
                        .strip_prefix(&prefix)
                        .unwrap_or(&cache.signals[signal].name)
                        .into(),
                    value: fmt_val(&value, signal, cache.signals[signal].width, &radixes),
                });
                value_rows += 1;
            }
            previous[index] = Some(value);
        }
        if records.len() > cfg.max_lines {
            break;
        }
    }
    if value_rows == 0 && (!sync || start <= end) {
        let position = if sync {
            start
        } else {
            cfg.time_min.max(0) as u64
        };
        let mut held: Vec<_> = matched
            .iter()
            .enumerate()
            .take(cfg.max_lines + 1)
            .map(|(index, &signal)| {
                let value = if sync {
                    grid.value(&data[index], position)
                } else {
                    sampled_value(&cfg, &data[index], position)
                };
                crate::output::SignalRecord::Value {
                    time: position,
                    name: cache.signals[signal]
                        .name
                        .strip_prefix(&prefix)
                        .unwrap_or(&cache.signals[signal].name)
                        .into(),
                    value: fmt_val(&value, signal, cache.signals[signal].width, &radixes),
                }
            })
            .collect();
        held.append(&mut records);
        records = held;
        if !cfg.json_format {
            eprintln!(
                "# no transitions in range — showing held values at {} {}",
                if sync { "cycle" } else { "time" },
                position
            );
        }
    }
    let truncated = records.len() > cfg.max_lines;
    warnings.extend(record_limit(&cfg, records.len()));
    records.truncate(cfg.max_lines);
    if cfg.json_format {
        emit_query_json(
            &cfg,
            "signal",
            crate::output::SignalData {
                mode: if sync { "sync" } else { "async" }.into(),
                records,
                truncated,
            },
            warnings,
        );
    } else {
        let stdout = io::stdout();
        let mut out = BufWriter::new(stdout.lock());
        if sync {
            eprintln!(
                "# sync: period={}",
                crate::format::format_tick_time(cache.clock_period_ticks, cache.timescale_exponent)
            );
        }
        for record in records {
            match record {
                crate::output::SignalRecord::Value { time, name, value } => {
                    let _ = writeln!(out, "{} {} {}", time, name, value);
                }
                crate::output::SignalRecord::ClockStopped {
                    from_cycle,
                    to_cycle,
                } => {
                    let _ = writeln!(out, "# clk stopped {}:{}", from_cycle, to_cycle);
                }
            }
        }
        let _ = out.flush();
    }
}

// -- List signals from cache ----------------------------------------------
