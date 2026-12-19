use std::collections::HashMap;
use std::io::{self, Write};

use serde::Serialize;

use crate::format::{format_as_verilog_literal, format_value_with_radix};
use crate::output::{EnvelopeMeta, JsonStatsEntry, StatsData};
use crate::ExtractConfig;

use super::super::config::{query_reset_deassert_tick, resolve_query_config};
use super::super::diagnostics::{limit_warnings, no_match_message, no_signal_match, Diagnostics};
use super::super::grid::{observation_boundaries, sampled_cycle_window};
use super::super::render::{print_or_exit, query_meta, Failed, QueryResult};
use super::super::streams::resolve_radix_map;
use super::super::{ColumnCache, SignalStream, SyncGrid, VirtualBank};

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

/// A ranked signal of a `stats` result, with its display radix and its
/// clocked and stopped cycle occupancy.
pub(in crate::cache) struct StatsRow {
    entry: CacheStatsEntry,
    /// The `-s` radix of the stored signal of this name; text shows raw
    /// values without one, JSON hex literals.
    radix: Option<crate::format::Radix>,
    clocked: Occupancy,
    stopped: Occupancy,
}

/// A `stats` query's result.
pub(in crate::cache) struct StatsResult {
    /// The clock verdict line text mode writes first; `None` in async mode.
    verdict: Option<String>,
    /// Sync mode with a clock: occupancy counts sampled cycles.
    sampled_mode: bool,
    simulation_ns: i64,
    total_ticks: u64,
    total_cycles: Option<u64>,
    clock_period_ticks: u64,
    clock_period_ns: Option<i64>,
    timescale_exponent: Option<i8>,
    ticks_to_ns: f64,
    /// Every analyzed signal, before `--limit`.
    analyzed: usize,
    /// The ranked signals `--limit` keeps.
    rows: Vec<StatsRow>,
    /// The text `--limit` line, written after the header.
    limit_line: Option<String>,
    meta: EnvelopeMeta,
}

/// Run `stats` without writing anything: the stderr lines go to
/// `diagnostics`. A total miss still owes JSON consumers the empty result.
pub(in crate::cache) fn stats_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> Result<StatsResult, Failed<StatsResult>> {
    let cfg = &resolve_query_config(cache, original, diagnostics)?;
    let bank = VirtualBank::try_new(cache, cfg)?;
    let matched = cache
        .select_signals(&cfg.patterns, &[], diagnostics)?
        .stored;
    let mut streams: Vec<SignalStream<'_>> = matched
        .iter()
        .map(|&idx| SignalStream::stored(cache, idx))
        .collect();
    streams.extend((0..bank.len()).map(|idx| SignalStream::virtual_signal(cache, &bank, idx)));
    let reset_start = query_reset_deassert_tick(cache, cfg).unwrap_or(0);
    let window = stats_window(cache, cfg, reset_start);
    let total_ticks = window.1.saturating_sub(window.0);
    let mut result = StatsResult {
        verdict: (!cfg.async_mode)
            .then(|| {
                cfg.clock_regularity
                    .as_ref()
                    .map(crate::clock::verdict_text)
            })
            .flatten(),
        sampled_mode: !cfg.async_mode && cache.clock_period_ticks > 0,
        simulation_ns: (total_ticks as f64 * cache.ticks_to_ns) as i64,
        total_ticks,
        total_cycles: stats_total_cycles(cache, cfg, total_ticks),
        clock_period_ticks: cache.clock_period_ticks,
        clock_period_ns: (cache.clock_period_ticks > 0)
            .then_some((cache.clock_period_ticks as f64 * cache.ticks_to_ns) as i64),
        timescale_exponent: cache.timescale_exponent,
        ticks_to_ns: cache.ticks_to_ns,
        analyzed: streams.len(),
        rows: Vec::new(),
        limit_line: None,
        meta: query_meta(cfg, Vec::new()),
    };
    if streams.is_empty() {
        // JSON consumers (coverage_analyst) still get a parseable empty
        // envelope on stdout; the exit code carries the failure.
        let error = no_signal_match(&cfg.patterns, cache);
        result.meta = query_meta(cfg, vec![no_match_message(&cfg.patterns, cache)]);
        return Err(Failed {
            error,
            json: Some(Box::new(result)),
        });
    }
    let mut warnings = cache
        .select_signals(&cfg.patterns, bank.names(), &mut Diagnostics::default())?
        .warnings;
    let (radix_map, radix_warnings) = resolve_radix_map(cache, &matched, cfg, diagnostics);
    warnings.extend(radix_warnings);
    let mut rows = scan_rows(cache, cfg, &streams, window, &radix_map);
    let mut limit = Diagnostics::default();
    warnings.extend(limit_warnings(cfg, rows.len(), &mut limit));
    result.limit_line = limit.lines(false).first().map(|line| line.to_string());
    rows.truncate(cfg.max_lines);
    result.rows = rows;
    result.meta = query_meta(cfg, warnings);
    Ok(result)
}

/// The ranked rows of `streams` in the `start..=end` tick window.
fn scan_rows(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    streams: &[SignalStream<'_>],
    (start, end): (u64, u64),
    radix_map: &HashMap<usize, crate::format::Radix>,
) -> Vec<StatsRow> {
    let reset_deassert_tick = query_reset_deassert_tick(cache, cfg);
    // VCD file-order at the deassert tick determines which events count.
    // The cache stores a flag indicating whether clock came before reset
    // at the deassert tick. Signals sharing clock's data_offset use > T
    // when clock_before_reset is true; all others use >= T.
    let clock_group_id: Option<u64> = if reset_deassert_tick.is_some() {
        cache
            .signals
            .iter()
            .find(|s| s.name == cache.clock_id)
            .map(|s| s.group_id)
    } else {
        None
    };
    let mut entries = Vec::with_capacity(streams.len());
    let mut occupancy: HashMap<String, _> = HashMap::with_capacity(streams.len());
    for stream in streams {
        let transitions = stream.transitions();
        let strict_boundary = stream.is_clock_group(clock_group_id)
            && cache.clock_before_reset_at_deassert
            && reset_deassert_tick == Some(start);
        entries.push(scan_stats(
            &transitions,
            start,
            end,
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
    // A virtual signal named like a stored one takes the stored radix.
    let radixes: HashMap<&str, _> = streams
        .iter()
        .filter_map(|s| Some((s.name(), *radix_map.get(&s.stored_index()?)?)))
        .collect();
    entries.sort_by(|a, b| b.transitions.cmp(&a.transitions).then(a.name.cmp(&b.name)));
    entries
        .into_iter()
        .map(|entry| {
            let (clocked, stopped) = occupancy[&entry.name].clone();
            StatsRow {
                radix: radixes.get(entry.name.as_str()).copied(),
                entry,
                clocked,
                stopped,
            }
        })
        .collect()
}

// Histogram keys are Verilog literals, matching the text-mode rendering, and
// the duration map names its unit (`time_in_state_ticks`, with a companion
// `_ns` map).
fn json_entry(result: &StatsResult, row: &StatsRow) -> JsonStatsEntry {
    let e = &row.entry;
    let radix = row.radix.unwrap_or(crate::format::Radix::Hex);
    let literals = |map: &mut dyn Iterator<Item = (&String, &u64)>| {
        map.map(|(k, v)| (format_as_verilog_literal(k, e.width, radix), *v))
            .collect::<std::collections::BTreeMap<String, u64>>()
    };
    let time_in_state_ticks = literals(&mut e.time_in_state.iter());
    let time_in_state_ns = (result.ticks_to_ns > 0.0).then(|| {
        time_in_state_ticks
            .iter()
            .map(|(k, ticks)| (k.clone(), (*ticks as f64 * result.ticks_to_ns) as i64))
            .collect()
    });
    // Present on the grid of sync mode with a clock, even when empty.
    let sampled = result.sampled_mode;
    JsonStatsEntry {
        name: e.name.clone(),
        width: e.width,
        transitions: e.transitions,
        toggle_pct: e.toggle_pct,
        value_pct: e.value_pct,
        value_hist: literals(&mut e.value_hist.iter()),
        time_in_state_ticks,
        time_in_state_ns,
        time_in_state_clocked_cycles: sampled.then(|| literals(&mut row.clocked.iter())),
        time_in_state_stopped_cycles: sampled.then(|| literals(&mut row.stopped.iter())),
    }
}

fn write_header(result: &StatsResult, out: &mut dyn Write) {
    if let Some(verdict) = &result.verdict {
        let _ = writeln!(out, "{}", verdict);
    }
    let total_time = crate::format::format_tick_time(result.total_ticks, result.timescale_exponent);
    if result.sampled_mode {
        let period =
            crate::format::format_tick_time(result.clock_period_ticks, result.timescale_exponent);
        let _ = writeln!(
            out,
            "# Simulation: {}, {} cycles ({} period)",
            total_time,
            result.total_cycles.unwrap_or(0),
            period
        );
    } else {
        let _ = writeln!(out, "# Simulation: {}", total_time);
    }
    let _ = writeln!(out, "# {} signals analyzed", result.analyzed);
    let _ = writeln!(out, "");
}

/// Write the text rows; return the common scope they were shown under.
fn write_rows(result: &StatsResult, out: &mut dyn Write) -> Option<String> {
    let (sampled_mode, total_ticks) = (result.sampled_mode, result.total_ticks);
    let all_names: Vec<String> = result.rows.iter().map(|r| r.entry.name.clone()).collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);

    for StatsRow {
        entry,
        radix: sig_radix,
        clocked,
        stopped,
    } in &result.rows
    {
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

        if (sampled_mode && (!clocked.is_empty() || !stopped.is_empty()))
            || (!entry.time_in_state.is_empty() && total_ticks > 0)
        {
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
                    Some(r) => format_value_with_radix(val, entry.width, *r),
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
                    let duration = crate::format::format_tick_time(t, result.timescale_exponent);
                    let _ = writeln!(out, "{}: {}% ({})", dval, pct_str, duration);
                }
            }
            if zero_pct_count > 0 {
                let _ = writeln!(out, "rest: <1% ({} values)", zero_pct_count);
            }
        }
        let _ = writeln!(out, "");
    }
    (!prefix.is_empty()).then(|| prefix[..prefix.len() - 1].to_string())
}

impl QueryResult for StatsResult {
    const COMMAND: &'static str = "stats";
    type Data = StatsData<JsonStatsEntry>;
    const TEXT_STDERR_PANICS: bool = false;

    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        write_header(self, out);
        if let Some(line) = &self.limit_line {
            // Panics on failure as `eprintln!` does; unwinding still flushes
            // the header from the caller's buffered stdout.
            if let Err(error) = writeln!(err, "{line}") {
                panic!("failed printing to stderr: {error}");
            }
        }
        let scope = write_rows(self, out);
        // The rows go out before the scope line, which is written even when
        // they could not be.
        let flushed = out.flush();
        let scope = match scope {
            Some(scope) => writeln!(err, "# scope: {scope}"),
            None => Ok(()),
        };
        flushed.and(scope)
    }

    fn into_json(self) -> (Self::Data, EnvelopeMeta) {
        let signals = self.rows.iter().map(|row| json_entry(&self, row)).collect();
        let data = StatsData {
            simulation_ns: self.simulation_ns,
            total_ticks: self.total_ticks,
            total_cycles: self.total_cycles,
            clock_period_ns: self.clock_period_ns,
            signals,
        };
        (data, self.meta)
    }
}

/// Run stats query from cache.
pub fn stats_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let mut diagnostics = Diagnostics::default();
    let result = stats_result(cache, cfg, &mut diagnostics);
    print_or_exit(&diagnostics, cfg.json_format, result);
}
