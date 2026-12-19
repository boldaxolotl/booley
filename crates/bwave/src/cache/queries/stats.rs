use std::collections::HashMap;
use std::io::{self, BufWriter, Write};

use serde::Serialize;

use crate::format::format_value_with_radix;
use crate::ExtractConfig;

use super::super::config::{query_config, query_reset_deassert_tick};
use super::super::diagnostics::{emit_query_json, no_match_message, record_limit};
use super::super::grid::{observation_boundaries, sampled_cycle_window};
use super::super::streams::build_radix_map_for_streams;
use super::super::{exit_no_signal_match, ColumnCache, SignalStream, SyncGrid, VirtualBank};

/// Compute value coverage: unique values observed / 2^width.
fn compute_value_pct(n_unique: usize, width: u32) -> f64 {
    if width == 0 || width > 20 {
        return 0.0;
    }
    let possible = 1u64 << width;
    (n_unique as f64 / possible as f64) * 100.0
}

/// Compute toggle coverage: percentage of bits that were observed as both 0 and 1.
fn compute_toggle_pct(value_hist: &HashMap<String, u64>, width: u32) -> f64 {
    if width == 0 {
        return 0.0;
    }
    let n_nibbles = ((width + 3) / 4) as usize;
    let padded: Vec<Vec<Option<u8>>> = value_hist
        .keys()
        .map(|v| {
            let nibs: Vec<Option<u8>> = v
                .chars()
                .map(|c| c.to_digit(16).map(|digit| digit as u8))
                .collect();
            let padding = if nibs.first() == Some(&None) {
                None
            } else {
                Some(0u8)
            };
            let mut p = vec![padding; n_nibbles.saturating_sub(nibs.len())];
            p.extend(nibs);
            p
        })
        .collect();
    let mut toggled = 0u32;
    for bit_pos in 0..width {
        let nib_idx = n_nibbles - 1 - (bit_pos / 4) as usize;
        let bit_in_nib = bit_pos % 4;
        let (mut s0, mut s1) = (false, false);
        for val in &padded {
            if let Some(Some(nibble)) = val.get(nib_idx) {
                if nibble & (1 << bit_in_nib) != 0 {
                    s1 = true;
                } else {
                    s0 = true;
                }
            }
            if s0 && s1 {
                break;
            }
        }
        if s0 && s1 {
            toggled += 1;
        }
    }
    (toggled as f64 / width as f64) * 100.0
}

/// Stats entry from cache analysis.
#[derive(Serialize)]
pub struct CacheStatsEntry {
    pub name: String,
    pub width: u32,
    pub transitions: u64,
    pub toggle_pct: f64,
    pub value_pct: f64,
    pub value_hist: HashMap<String, u64>,
    pub time_in_state: HashMap<String, u64>,
}

/// Scan actual changes separately from positive-duration occupied runs.
pub(in crate::cache) fn scan_stats(
    transitions: &[(u64, String)],
    start: u64,
    end: u64,
    strict_boundary: bool,
    initial: &str,
    name: String,
    width: u32,
) -> CacheStatsEntry {
    let mut stats = CacheStatsEntry {
        name,
        width,
        transitions: 0,
        toggle_pct: 0.0,
        value_pct: 0.0,
        value_hist: HashMap::new(),
        time_in_state: HashMap::new(),
    };
    let mut last_tick = start;
    let mut last_value = initial.to_string();
    for (tick, value) in transitions {
        // Initialization at zero establishes a state, not a transition.
        if *tick < start || (*tick == start && (start == 0 || strict_boundary)) {
            last_value = value.clone();
            continue;
        }
        if *tick > end {
            break;
        }
        if *value == last_value {
            continue;
        }
        record_occupied_run(&mut stats, &last_value, tick.saturating_sub(last_tick));
        stats.transitions += 1;
        last_value = value.clone();
        last_tick = *tick;
    }
    record_occupied_run(&mut stats, &last_value, end.saturating_sub(last_tick));
    stats.toggle_pct = compute_toggle_pct(&stats.value_hist, width);
    let known_values = stats
        .value_hist
        .keys()
        .filter(|value| value.chars().all(|digit| digit.is_ascii_hexdigit()))
        .count();
    stats.value_pct = compute_value_pct(known_values, width);
    stats
}

fn record_occupied_run(stats: &mut CacheStatsEntry, value: &str, elapsed: u64) {
    if elapsed > 0 {
        *stats.time_in_state.entry(value.to_string()).or_insert(0) += elapsed;
        *stats.value_hist.entry(value.to_string()).or_insert(0) += 1;
    }
}

fn stats_window(cache: &ColumnCache, cfg: &ExtractConfig, reset_start: u64) -> (u64, u64) {
    let grid = SyncGrid::new(cache, cfg, reset_start);
    let resolve = |time: i64| {
        let time = time.max(0) as u64;
        if !cfg.async_mode && cache.clock_period_ticks > 0 {
            grid.edge(time).unwrap_or(u64::MAX)
        } else {
            time.max(reset_start)
        }
    };
    let start = resolve(cfg.time_min)
        .max(reset_start)
        .min(cache.sim_end_tick);
    let end = cfg
        .time_max
        .map(resolve)
        .unwrap_or(cache.sim_end_tick)
        .min(cache.sim_end_tick)
        .max(start);
    (start, end)
}

/// Cycle count of a stats window: sync counts the cycles `wave` shows; async
/// counts whole elapsed periods of the tick window.
fn stats_total_cycles(cache: &ColumnCache, cfg: &ExtractConfig, total_ticks: u64) -> Option<u64> {
    if cache.clock_period_ticks == 0 {
        return None;
    }
    if cfg.async_mode {
        return Some(total_ticks / cache.clock_period_ticks);
    }
    let grid = SyncGrid::new(
        cache,
        cfg,
        query_reset_deassert_tick(cache, cfg).unwrap_or(0),
    );
    let (start, end) = sampled_cycle_window(cache, cfg, &grid);
    Some(if start <= end { end - start + 1 } else { 0 })
}

type Occupancy = std::collections::BTreeMap<String, u64>;
fn sampled_occupancy(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    transitions: &[(u64, String)],
) -> (Occupancy, Occupancy) {
    if cfg.async_mode || cache.clock_period_ticks == 0 {
        return (Occupancy::new(), Occupancy::new());
    }
    let reset_start = query_reset_deassert_tick(cache, cfg).unwrap_or(0);
    let grid = SyncGrid::new(cache, cfg, reset_start);
    let (first, end) = sampled_cycle_window(cache, cfg, &grid);
    let (mut clocked, mut stopped) = (Occupancy::new(), Occupancy::new());
    if first == 0 {
        *clocked.entry(grid.value(transitions, 0)).or_insert(0) += 1;
    }
    let start = first.max(1);
    if start > end {
        return (clocked, stopped);
    }
    let boundaries = observation_boundaries(cfg, &grid, transitions, start, end);
    for (index, &lo) in boundaries.iter().enumerate() {
        let hi = boundaries.get(index + 1).map_or(end, |next| next - 1);
        let value = grid.value(transitions, lo);
        let stopped_count = crate::clock::stopped_count(&cfg.clock_stopped, lo, hi);
        *clocked.entry(value.clone()).or_insert(0) += hi - lo + 1 - stopped_count;
        *stopped.entry(value).or_insert(0) += stopped_count;
    }
    clocked.retain(|_, n| *n > 0);
    stopped.retain(|_, n| *n > 0);
    (clocked, stopped)
}

/// Run stats query from cache.
pub fn stats_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let bank = VirtualBank::new(cache, cfg);
    let matched = cache.match_signals(&cfg.patterns);
    let mut streams: Vec<SignalStream<'_>> = matched
        .iter()
        .map(|&idx| SignalStream::stored(cache, idx))
        .collect();
    streams.extend((0..bank.len()).map(|idx| SignalStream::virtual_signal(cache, &bank, idx)));

    let mut json_warnings = if cfg.json_format {
        cache
            .select_signals_with_names(&cfg.patterns, bank.names(), false)
            .warnings
    } else {
        Vec::new()
    };

    let sync_mode = !cfg.async_mode;
    let reset_deassert_tick = query_reset_deassert_tick(cache, cfg);
    let reset_start = reset_deassert_tick.unwrap_or(0);
    let (effective_start, window_end) = stats_window(cache, cfg, reset_start);
    let total_ticks = window_end.saturating_sub(effective_start);
    let total_ns = (total_ticks as f64 * cache.ticks_to_ns) as i64;

    if streams.is_empty() {
        if cfg.json_format {
            // JSON consumers (coverage_analyst) still get a parseable empty
            // envelope on stdout; the exit code carries the failure.
            let total_cycles = stats_total_cycles(cache, cfg, total_ticks);
            let clock_period_ns = if cache.clock_period_ticks > 0 {
                Some((cache.clock_period_ticks as f64 * cache.ticks_to_ns) as i64)
            } else {
                None
            };
            emit_query_json(
                cfg,
                "stats",
                crate::output::StatsData::<crate::output::JsonStatsEntry> {
                    simulation_ns: total_ns,
                    total_ticks,
                    total_cycles,
                    clock_period_ns,
                    signals: Vec::new(),
                },
                vec![no_match_message(&cfg.patterns, cache)],
            );
        }
        exit_no_signal_match(&cfg.patterns, cache);
    }
    let (radix_map, radix_warnings) = build_radix_map_for_streams(cache, &streams, cfg);
    json_warnings.extend(radix_warnings);
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    if !cfg.json_format && !cfg.async_mode {
        if let Some(verdict) = &cfg.clock_regularity {
            let _ = writeln!(out, "{}", crate::clock::verdict_text(verdict));
        }
    }
    // Header (skip in JSON mode — JSON output is self-describing)
    if !cfg.json_format {
        let total_time = crate::format::format_tick_time(total_ticks, cache.timescale_exponent);
        if sync_mode && cache.clock_period_ticks > 0 {
            let total_cycles = stats_total_cycles(cache, cfg, total_ticks).unwrap_or(0);
            let period =
                crate::format::format_tick_time(cache.clock_period_ticks, cache.timescale_exponent);
            let _ = writeln!(
                out,
                "# Simulation: {}, {} cycles ({} period)",
                total_time, total_cycles, period
            );
        } else {
            let _ = writeln!(out, "# Simulation: {}", total_time);
        }
        let _ = writeln!(out, "# {} signals analyzed", streams.len());
        let _ = writeln!(out, "");
    }

    // VCD file-order at the deassert tick determines which events count.
    // The cache stores a flag indicating whether clock came before reset
    // at the deassert tick. Signals sharing clock's data_offset use > T
    // when clock_before_reset is true; all others use >= T.
    let mut entries: Vec<CacheStatsEntry> = Vec::with_capacity(streams.len());
    let mut occupancy: HashMap<String, _> = HashMap::with_capacity(streams.len());

    // Find clock signal data_offset for boundary disambiguation
    let clock_group_id: Option<u64> = if reset_deassert_tick.is_some() {
        cache
            .signals
            .iter()
            .find(|s| s.name == cache.clock_id)
            .map(|s| s.group_id)
    } else {
        None
    };

    for stream in &streams {
        let transitions = stream.transitions();
        let strict_boundary = stream.is_clock_group(clock_group_id)
            && cache.clock_before_reset_at_deassert
            && reset_deassert_tick == Some(effective_start);
        entries.push(scan_stats(
            &transitions,
            effective_start,
            window_end,
            strict_boundary,
            stream.initial_value(),
            stream.name().to_string(),
            stream.width(),
        ));
        occupancy.insert(
            stream.name().to_string(),
            sampled_occupancy(cache, cfg, &transitions),
        );
    }

    // Sort by transitions descending
    entries.sort_by(|a, b| b.transitions.cmp(&a.transitions).then(a.name.cmp(&b.name)));

    json_warnings.extend(record_limit(cfg, entries.len()));
    entries.truncate(cfg.max_lines);

    // JSON output mode — wrap in envelope and return early.
    // v0.2 bugfix: keys are now Verilog literals (matching the text-mode
    // rendering), and `time_in_state` is renamed to `time_in_state_ticks`
    // with a companion `_ns` map. Previously keys were raw cache values
    // ("3", "ff") and the unit on the duration map was ticks but not in
    // the name, which let callers confuse it with nanoseconds.
    if cfg.json_format {
        use crate::format::format_as_verilog_literal;
        let total_cycles = stats_total_cycles(cache, cfg, total_ticks);
        let clock_period_ns = if cache.clock_period_ticks > 0 {
            Some((cache.clock_period_ticks as f64 * cache.ticks_to_ns) as i64)
        } else {
            None
        };

        // Build name→sig_idx lookup so we can resolve the per-signal radix
        // for histogram key formatting. Virtuals default to Hex.
        let name_to_idx: HashMap<&str, usize> = streams
            .iter()
            .filter_map(|stream| stream.stored_index().map(|i| (stream.name(), i)))
            .collect();

        let json_entries: Vec<crate::output::JsonStatsEntry> = entries
            .iter()
            .map(|e| {
                let radix = name_to_idx
                    .get(e.name.as_str())
                    .and_then(|i| radix_map.get(i).copied())
                    .unwrap_or(crate::format::Radix::Hex);
                let value_hist: std::collections::BTreeMap<String, u64> = e
                    .value_hist
                    .iter()
                    .map(|(k, v)| (format_as_verilog_literal(k, e.width, radix), *v))
                    .collect();
                let time_in_state_ticks: std::collections::BTreeMap<String, u64> = e
                    .time_in_state
                    .iter()
                    .map(|(k, v)| (format_as_verilog_literal(k, e.width, radix), *v))
                    .collect();
                let time_in_state_ns = if cache.ticks_to_ns > 0.0 {
                    Some(
                        time_in_state_ticks
                            .iter()
                            .map(|(k, ticks)| {
                                (k.clone(), (*ticks as f64 * cache.ticks_to_ns) as i64)
                            })
                            .collect(),
                    )
                } else {
                    None
                };
                crate::output::JsonStatsEntry {
                    name: e.name.clone(),
                    width: e.width,
                    transitions: e.transitions,
                    toggle_pct: e.toggle_pct,
                    value_pct: e.value_pct,
                    value_hist,
                    time_in_state_ticks,
                    time_in_state_ns,
                    time_in_state_clocked_cycles: (!cfg.async_mode && cache.clock_period_ticks > 0)
                        .then(|| {
                            occupancy[&e.name]
                                .0
                                .iter()
                                .map(|(v, n)| (format_as_verilog_literal(v, e.width, radix), *n))
                                .collect()
                        }),
                    time_in_state_stopped_cycles: (!cfg.async_mode && cache.clock_period_ticks > 0)
                        .then(|| {
                            occupancy[&e.name]
                                .1
                                .iter()
                                .map(|(v, n)| (format_as_verilog_literal(v, e.width, radix), *n))
                                .collect()
                        }),
                }
            })
            .collect();

        emit_query_json(
            cfg,
            "stats",
            crate::output::StatsData {
                simulation_ns: total_ns,
                total_ticks,
                total_cycles,
                clock_period_ns,
                signals: json_entries,
            },
            json_warnings,
        );
        return;
    }

    // Common scope prefix
    let all_names: Vec<String> = entries.iter().map(|e| e.name.clone()).collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);
    if !prefix.is_empty() {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }

    for entry in &entries {
        let dname = if !prefix.is_empty() && entry.name.starts_with(&prefix) {
            &entry.name[prefix.len()..]
        } else {
            &entry.name
        };
        let width_str = if entry.width == 1 {
            "1-bit".to_string()
        } else {
            format!("{}-bit", entry.width)
        };
        let n_unique = entry.value_hist.len();
        let _ = writeln!(
            out,
            "{}  {};  {} transitions;  {} unique values;",
            dname, width_str, entry.transitions, n_unique
        );
        let _ = writeln!(out, "");

        // Coverage lines
        let _ = writeln!(out, "Toggle coverage: {:.0}%", entry.toggle_pct);
        if entry.value_pct > 0.0 {
            let _ = writeln!(out, "Value coverage: {:.0}%", entry.value_pct);
        }
        let _ = writeln!(out, "");

        let (clocked, stopped) = &occupancy[&entry.name];
        let sampled_mode = sync_mode && cache.clock_period_ticks > 0;
        if (sampled_mode && (!clocked.is_empty() || !stopped.is_empty()))
            || (!entry.time_in_state.is_empty() && total_ticks > 0)
        {
            // Look up radix for this signal (find by name since entries are sorted)
            let sig_radix = matched
                .iter()
                .find(|&&i| cache.signals[i].name == entry.name)
                .and_then(|&i| radix_map.get(&i).copied());
            let mut states = entry.time_in_state.clone();
            if sampled_mode {
                for value in clocked.keys().chain(stopped.keys()) {
                    states.entry(value.clone()).or_insert(0);
                }
            }
            let mut sorted_states: Vec<(&String, &u64)> = states.iter().collect();
            sorted_states.sort_by(|a, b| b.1.cmp(a.1).then(a.0.cmp(b.0)));
            let sampled_total: u64 = clocked.values().chain(stopped.values()).sum();
            let mut zero_pct_count: usize = 0;
            for (val, ticks) in &sorted_states {
                let t = **ticks;
                let sampled_count = clocked.get(*val).copied().unwrap_or(0)
                    + stopped.get(*val).copied().unwrap_or(0);
                let pct = if sampled_mode {
                    sampled_count as f64 / sampled_total.max(1) as f64 * 100.0
                } else {
                    (t as f64 / total_ticks as f64) * 100.0
                };
                if pct < 0.5 && (!sampled_mode || sampled_count == 0) {
                    zero_pct_count += 1;
                    continue;
                }
                let dval = match sig_radix {
                    Some(r) => format_value_with_radix(val, entry.width, r),
                    None => (*val).clone(),
                };
                let pct_str = if pct < 1.0 {
                    "<1".to_string()
                } else {
                    format!("{:.0}", pct)
                };
                if sampled_mode {
                    let _ = writeln!(
                        out,
                        "{}: {}% ({} clocked, {} stopped cycles)",
                        dval,
                        pct_str,
                        clocked.get(*val).copied().unwrap_or(0),
                        stopped.get(*val).copied().unwrap_or(0)
                    );
                } else {
                    let duration = crate::format::format_tick_time(t, cache.timescale_exponent);
                    let _ = writeln!(out, "{}: {}% ({})", dval, pct_str, duration);
                }
            }
            if zero_pct_count > 0 {
                let _ = writeln!(out, "rest: <1% ({} values)", zero_pct_count);
            }
        }
        let _ = writeln!(out, "");
    }

    let _ = out.flush();
    let _ = err.flush();
}
