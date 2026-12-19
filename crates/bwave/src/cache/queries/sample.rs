use std::borrow::Cow;
use std::io::{self, BufWriter, Write};

use crate::format::{values_match, TriggerMode};
use crate::ExtractConfig;

use super::super::config::query_config;
use super::super::grid::{
    edge_on_multi_bit_only, multi_bit_edge_note, run_count, sampled_event_runs, sampled_value,
    union_cycle_runs, value_at_tick,
};
use super::super::streams::{build_radix_map_for_streams, stored_scope_prefix};
use super::super::{
    exit_no_signal_match, select_streams, ColumnCache, SignalStream, SyncGrid, VirtualBank,
};

/// Run sample-at query from cache.
pub fn sample_at_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let sa_pattern = match cfg.sample_at_pattern.as_ref() {
        Some(p) => p,
        None => return,
    };
    let sa_value = cfg.sample_at_value.as_deref().unwrap_or("");

    let bank = VirtualBank::new(cache, cfg);
    let mut triggers = select_streams(cache, &bank, std::slice::from_ref(sa_pattern), true).streams;
    let mut trigger_groups = std::collections::HashSet::new();
    triggers.retain(|stream| match stream.stored_index() {
        Some(idx) => trigger_groups.insert(cache.signals[idx].group_id),
        None => true,
    });
    let watched = select_streams(cache, &bank, &cfg.patterns, true).streams;

    if triggers.is_empty() {
        // Same class of failure as the other total-miss exits — unified to 2
        // (was 1) so every "your pattern matched nothing" ends the same way.
        eprintln!(
            "ERROR: --sample: no signals match trigger pattern '{}'",
            sa_pattern
        );
        std::process::exit(2);
    }

    if !cfg.count_only && watched.is_empty() {
        exit_no_signal_match(&cfg.patterns, cache);
    }

    let mode = TriggerMode::classify(sa_value);
    let level_mode = mode == TriggerMode::Literal;

    let sync_mode = !cfg.async_mode;
    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    let grid = SyncGrid::new(cache, cfg, effective_start);
    let sampled = sync_mode && cache.clock_period_ticks > 0;
    let trigger_transitions: Vec<Cow<'_, [(u64, String)]>> =
        triggers.iter().map(SignalStream::transitions).collect();
    let watched_transitions: Vec<Cow<'_, [(u64, String)]>> =
        if !cfg.count_only || (level_mode && !sync_mode) {
            watched.iter().map(SignalStream::transitions).collect()
        } else {
            Vec::new()
        };

    // Read trigger signal transitions and identify trigger ticks.
    // Synchronous predicates compare observations on the eligible clock grid.
    let mut trigger_ticks: Vec<u64> = Vec::new();
    let mut compressed_sample_count = None;
    // The output limit counts watched rows, not trigger events. Retain the
    // first event containing a row beyond the limit to prove truncation.
    let rows_per_event = watched.len();
    let discovery_limit = cfg.max_lines / rows_per_event.max(1);

    if sampled {
        let runs = union_cycle_runs(
            triggers
                .iter()
                .zip(&trigger_transitions)
                .flat_map(|(stream, transitions)| {
                    sampled_event_runs(cache, cfg, &grid, transitions, stream.width(), sa_value)
                })
                .collect(),
        );
        if cfg.count_only {
            let count = run_count(&runs);
            compressed_sample_count = Some(if cfg.first_match || cfg.last_match {
                count.min(1)
            } else {
                count
            });
        } else {
            let selected: Vec<u64> = if cfg.first_match {
                runs.first().map(|r| r.0).into_iter().collect()
            } else if cfg.last_match {
                runs.last().map(|r| r.1).into_iter().collect()
            } else {
                runs.iter()
                    .flat_map(|&(lo, hi)| lo..=hi)
                    .take(discovery_limit.saturating_add(1))
                    .collect()
            };
            trigger_ticks.extend(selected);
        }
    } else if level_mode && !sync_mode {
        // Async level mode: trigger at every watched-signal-change timestamp
        // where the settled trigger value matches.
        let mut change_ticks: std::collections::BTreeSet<u64> = std::collections::BTreeSet::new();
        for transitions in &watched_transitions {
            for (tick, _) in transitions.as_ref() {
                if *tick >= effective_start {
                    change_ticks.insert(*tick);
                }
            }
        }
        for tick in &change_ticks {
            for trig_trans in &trigger_transitions {
                if values_match(&value_at_tick(trig_trans, *tick), sa_value) {
                    trigger_ticks.push(*tick);
                    break;
                }
            }
        }
    } else {
        for (stream, transitions) in triggers.iter().zip(&trigger_transitions) {
            let mut previous = None;
            for (tick, val) in transitions.as_ref() {
                let triggered = mode.matches(previous, val, stream.width(), sa_value);
                previous = Some(val.as_str());
                if *tick >= effective_start && triggered {
                    trigger_ticks.push(*tick);
                }
            }
        }
    }

    // Every discovery path feeds the same ordered event stream. Apply the
    // query window before directional selection so --first means the first
    // trigger in the requested range, not the first trigger in the store.
    trigger_ticks.sort_unstable();
    trigger_ticks.dedup();
    let read = |transitions: &[(u64, String)], trigger: u64| {
        if sampled {
            grid.value(transitions, trigger)
        } else {
            sampled_value(cfg, transitions, trigger)
        }
    };
    trigger_ticks.retain(|&tick| {
        let time = tick as i64;
        time >= cfg.time_min && cfg.time_max.is_none_or(|max| time <= max)
    });
    if cfg.first_match {
        trigger_ticks.truncate(1);
    } else if cfg.last_match {
        if let Some(last) = trigger_ticks.last().copied() {
            trigger_ticks.clear();
            trigger_ticks.push(last);
        }
    }

    // For each trigger tick, sample all watched signals
    let (radix_map, _) = build_radix_map_for_streams(cache, &watched, cfg);
    let prefix = stored_scope_prefix(&watched);

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    if !prefix.is_empty() {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }
    let _ = writeln!(err, "# sample: {} trigger signal(s)", triggers.len());

    let mut sample_count = compressed_sample_count.unwrap_or(0u64);
    let mut line_count: usize = 0;

    'samples: for &trigger_tick in &trigger_ticks {
        sample_count += 1;
        if cfg.count_only {
            continue;
        }

        let time_label = trigger_tick.to_string();

        for (stream, transitions) in watched.iter().zip(&watched_transitions) {
            if line_count >= cfg.max_lines {
                let _ = writeln!(
                    err,
                    "# WARNING: limit ({}) reached, output truncated",
                    cfg.max_lines
                );
                break 'samples;
            }
            let val = read(transitions, trigger_tick);
            let dval = stream.format_value(&val, &radix_map);
            let _ = writeln!(
                out,
                "{} {} {}",
                time_label,
                stream.display_name(&prefix),
                dval
            );
            line_count += 1;
        }
    }

    if cfg.count_only {
        let _ = writeln!(out, "{}", sample_count);
    } else {
        let _ = writeln!(err, "# {} trigger events", sample_count);
    }
    if edge_on_multi_bit_only(&triggers, mode) {
        let _ = writeln!(
            err,
            "# {}",
            multi_bit_edge_note("sample", sa_pattern, sa_value)
        );
    }
    let _ = out.flush();
    let _ = err.flush();
}

// -- Snapshot query (--at-cycle / --at-time) from cache ------------------
