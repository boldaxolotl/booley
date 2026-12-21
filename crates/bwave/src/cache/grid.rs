use crate::format::TriggerMode;
use crate::ExtractConfig;

use super::config::query_reset_deassert_tick;
use super::diagnostics::QueryError;
use super::streams::resolve_target_streams;
use super::{ColumnCache, SignalStream, VirtualBank};

pub(super) fn sampled_value(
    cfg: &ExtractConfig,
    transitions: &[(u64, String)],
    edge: u64,
) -> String {
    cfg.sample_tick(edge)
        .map_or_else(|| "x".into(), |tick| value_at_tick(transitions, tick))
}

pub(super) fn observation_boundaries(
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    transitions: &[(u64, String)],
    start: u64,
    end: u64,
) -> Vec<u64> {
    let (base, period) = (grid.base, grid.period);
    let mut boundaries = vec![start];
    // Cycle 0 is off the grid, so cycle 1 may differ from it.
    if start == 0 && end >= 1 {
        boundaries.push(1);
    }
    for (tick, _) in transitions {
        let Some(observation) = tick.checked_add(u64::from(cfg.pre_edge)) else {
            continue;
        };
        if observation <= base {
            continue;
        }
        let offset = observation - base;
        let Some(cycle) = (offset / period).checked_add(u64::from(offset % period != 0) + 1) else {
            continue;
        };
        if cycle > start && cycle <= end {
            boundaries.push(cycle);
        }
    }
    boundaries.sort_unstable();
    boundaries.dedup();
    boundaries
}

/// Outcome of an event-tick collection — lets `distance_result` give
/// callers a precise diagnostic instead of the old "match-or-events" blob.
pub(crate) enum EventCollect {
    /// Pattern didn't match any signal in the cache.
    NoPatternMatch,
    /// Pattern matched signals but none satisfied the value/edge predicate.
    /// `multi_bit_edge` is true when an edge keyword was requested but every
    /// matching signal is wider than 1 bit (edges are only defined on 1-bit
    /// signals — multi-bit "rising" silently returned 0 events historically).
    NoEvents { multi_bit_edge: bool },
    /// Sorted list of tick positions where the predicate fired.
    Ticks(Vec<u64>),
    /// Inclusive sampling-cycle runs for synchronous queries.
    Runs(CycleRuns),
}

/// Collect event ticks for a (pattern, value) pair.
/// Returns sorted vec of ticks where the event occurs within the time window.
pub(super) fn collect_event_ticks(
    cache: &ColumnCache,
    pattern: &str,
    value_str: &str,
    effective_start: u64,
    sync_mode: bool,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    bank: &VirtualBank,
) -> Result<EventCollect, QueryError> {
    let streams = resolve_target_streams(cache, bank, pattern)?;
    if streams.is_empty() {
        return Ok(EventCollect::NoPatternMatch);
    }

    let mode = TriggerMode::classify(value_str);
    // Directional keywords require 1-bit signals; Change also accepts buses.
    // Track all-multibit matches for the existing directional diagnostic.
    let edge_on_multibit_only = edge_on_multi_bit_only(&streams, mode);
    let mut ticks = Vec::new();
    let mut runs = Vec::new();

    for stream in &streams {
        let transitions = stream.transitions();
        if sync_mode && cache.clock_period_ticks > 0 {
            runs.extend(sampled_event_runs(
                cache,
                cfg,
                grid,
                &transitions,
                stream.width(),
                value_str,
            ));
            continue;
        }
        let mut prev_val: Option<&str> = None;

        for (tick, val) in transitions.as_ref() {
            if *tick < effective_start {
                prev_val = Some(val.as_str());
                continue;
            }

            if !sync_mode {
                if (*tick as i64) < cfg.time_min {
                    prev_val = Some(val.as_str());
                    continue;
                }
                if let Some(max) = cfg.time_max {
                    if (*tick as i64) > max {
                        break;
                    }
                }
            }

            let matched = mode.matches(prev_val, val, stream.width(), value_str);
            prev_val = Some(val.as_str());

            if matched {
                ticks.push(*tick);
            }
        }
    }
    if sync_mode && cache.clock_period_ticks > 0 {
        let runs = union_cycle_runs(runs);
        return Ok(if runs.is_empty() {
            EventCollect::NoEvents {
                multi_bit_edge: edge_on_multibit_only,
            }
        } else {
            EventCollect::Runs(runs)
        });
    }
    ticks.sort();
    ticks.dedup();
    Ok(if ticks.is_empty() {
        EventCollect::NoEvents {
            multi_bit_edge: edge_on_multibit_only,
        }
    } else {
        EventCollect::Ticks(ticks)
    })
}

/// Inclusive runs of matching sampling cycles. Their size follows raw
/// transitions, including when a literal holds for billions of cycles.
pub(super) type CycleRuns = Vec<(u64, u64)>;

pub(super) fn sampled_event_runs(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    transitions: &[(u64, String)],
    width: u32,
    value: &str,
) -> CycleRuns {
    let (start, end) = sampled_cycle_window(cache, cfg, grid);
    if start > end {
        return Vec::new();
    }
    let boundaries = observation_boundaries(cfg, grid, transitions, start, end);
    // Cycle 1 is the first sampled baseline: cycle 0 precedes no edge.
    let mut previous = (start > 1).then(|| grid.value(transitions, start - 1));
    let mode = TriggerMode::classify(value);
    let mut runs = Vec::new();
    for (i, &lo) in boundaries.iter().enumerate() {
        let hi = boundaries.get(i + 1).map_or(end, |next| next - 1);
        let current = grid.value(transitions, lo);
        if mode.matches(previous.as_deref(), &current, width, value) {
            runs.push((lo, if mode == TriggerMode::Literal { hi } else { lo }));
        }
        previous = (lo > 0).then_some(current);
    }
    let runs = union_cycle_runs(runs);
    if mode == TriggerMode::Literal
        && !cfg.include_stopped
        && (cfg.find_pattern.is_some() || cfg.sample_at_pattern.is_some())
    {
        crate::clock::exclude_stopped(&runs, &cfg.clock_stopped)
    } else {
        runs
    }
}

pub(super) fn union_cycle_runs(mut runs: CycleRuns) -> CycleRuns {
    runs.sort_unstable();
    let mut union: CycleRuns = Vec::new();
    for (lo, hi) in runs {
        if let Some(last) = union.last_mut() {
            if lo <= last.1.saturating_add(1) {
                last.1 = last.1.max(hi);
                continue;
            }
        }
        union.push((lo, hi));
    }
    union
}

pub(super) fn run_count(runs: &[(u64, u64)]) -> u64 {
    runs.iter().fold(0u64, |count, &(lo, hi)| {
        count
            .checked_add(hi - lo + 1)
            .expect("sampled event count overflow")
    })
}

pub(crate) fn tick_to_cycle(tick: u64, cycle_base_tick: u64, clock_period: u64) -> u64 {
    if clock_period == 0 || tick < cycle_base_tick {
        return 0;
    }
    (tick - cycle_base_tick) / clock_period + 1
}

/// Compute the first clock-grid tick at or after effective_start.
/// Cycle 1 starts there; later cycles advance by the detected clock period.
pub(super) fn checked_cycle_base(
    first_rise: u64,
    period: u64,
    effective_start: u64,
) -> Result<u64, String> {
    if period == 0 {
        return Ok(effective_start);
    }
    if effective_start <= first_rise {
        return Ok(first_rise);
    }
    let elapsed = effective_start - first_rise;
    let aligned = first_rise + (elapsed / period) * period;
    if aligned >= effective_start {
        Ok(aligned)
    } else {
        aligned
            .checked_add(period)
            .ok_or_else(|| "cycle base is beyond simulation tick range".to_string())
    }
}

/// The counted cycles of one sync query. Cycle 1 is the first clock-grid
/// edge at or after the reset-dependent start tick; cycle 0 is no grid edge
/// but a read of the tick just before both the start tick and cycle 1's read.
#[derive(Clone, Copy)]
pub(crate) struct SyncGrid {
    pub(super) start: u64,
    pub(super) base: u64,
    pub(super) period: u64,
    pub(super) pre_edge: bool,
}

impl SyncGrid {
    pub(crate) fn new(cache: &ColumnCache, cfg: &ExtractConfig, start: u64) -> Self {
        Self {
            start,
            base: cycle_base(cache, start),
            period: cache.clock_period_ticks,
            pre_edge: cfg.pre_edge && !cfg.async_mode,
        }
    }

    /// Like `new`, but an unrepresentable cycle 1 edge is an error, not saturation.
    fn checked(cache: &ColumnCache, cfg: &ExtractConfig, start: u64) -> Result<Self, String> {
        let base = checked_cycle_base(cache.first_rise_tick, cache.clock_period_ticks, start)?;
        Ok(Self {
            base,
            ..Self::new(cache, cfg, start)
        })
    }

    /// Edge tick of `cycle`; cycle 0's is the start tick. `None` past u64.
    pub(crate) fn edge(&self, cycle: u64) -> Option<u64> {
        if cycle == 0 {
            return Some(self.start);
        }
        (cycle - 1)
            .checked_mul(self.period)
            .and_then(|offset| self.base.checked_add(offset))
    }

    /// Tick read for `cycle`, or `None` when no tick precedes the read.
    pub(crate) fn read(&self, cycle: u64) -> Option<u64> {
        if cycle == 0 {
            return self.start.min(self.read(1)?).checked_sub(1);
        }
        let edge = self.edge(cycle)?;
        if self.pre_edge {
            edge.checked_sub(1)
        } else {
            Some(edge)
        }
    }

    /// Cycle 0 when a tick precedes the start tick and cycle 1's read, else 1.
    pub(crate) fn first_cycle(&self) -> u64 {
        u64::from(self.read(0).is_none())
    }

    pub(super) fn value(&self, transitions: &[(u64, String)], cycle: u64) -> String {
        self.read(cycle)
            .map_or_else(|| "x".into(), |tick| value_at_tick(transitions, tick))
    }
}

pub(super) fn cycle_base(cache: &ColumnCache, effective_start: u64) -> u64 {
    // An unrepresentable next edge lies beyond every representable query tick.
    // Saturation keeps existing query consumers from wrapping into early time;
    // typed-token resolution reports this condition as an input error instead.
    checked_cycle_base(
        cache.first_rise_tick,
        cache.clock_period_ticks,
        effective_start,
    )
    .unwrap_or(u64::MAX)
}

/// Resolve typed query times using the same counted clock edges as sync queries.
/// Async cycle tokens deliberately use the sync reset policy, while async ticks
/// and physical times remain raw simulation instants.
pub fn resolve_time_token(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    token: &crate::format::TimeToken,
) -> Result<i64, String> {
    use crate::format::TimeToken;
    if let TimeToken::Cycle(n) = *token {
        if !cfg.async_mode {
            return Ok(n);
        }
        if n < 0 {
            return Err("cycle-token must be nonnegative".to_string());
        }
        if cache.clock_period_ticks == 0 {
            return Err("cannot resolve cycle-token to tick: no clock detected".to_string());
        }
    } else if cfg.async_mode {
        return token.resolve_to_tick(cache.timescale_exponent);
    } else if cache.clock_period_ticks == 0 {
        return Err("cannot resolve time-token to cycle: no clock detected".to_string());
    }
    let effective_start = if cfg.with_reset {
        0
    } else {
        cache.reset_deassert_tick().unwrap_or(0)
    };
    if let TimeToken::Cycle(0) = *token {
        return i64::try_from(effective_start)
            .map_err(|_| "cycle time is beyond signed tick range".to_string());
    }
    let grid = SyncGrid::checked(cache, cfg, effective_start)?;
    match *token {
        TimeToken::Cycle(n) => {
            let tick = grid
                .edge(n as u64)
                .ok_or_else(|| "cycle time is beyond simulation tick range".to_string())?;
            i64::try_from(tick).map_err(|_| "cycle time is beyond signed tick range".to_string())
        }
        _ => {
            let tick = token.resolve_to_tick(cache.timescale_exponent)?;
            if tick < 0 {
                return Ok(0);
            }
            i64::try_from(tick_to_cycle(tick as u64, grid.base, grid.period))
                .map_err(|_| "cycle number is beyond signed range".to_string())
        }
    }
}

fn last_counted_cycle(cache: &ColumnCache, base: u64) -> u64 {
    let period = cache.clock_period_ticks;
    if period == 0 || base > cache.sim_end_tick {
        0
    } else {
        ((cache.sim_end_tick - base) / period)
            .checked_add(1)
            .expect("sampled cycle count overflow")
    }
}

/// True when a directional edge keyword met only multi-bit stored signals,
/// which it never matches (`Change` also accepts buses).
pub(super) fn edge_on_multi_bit_only(streams: &[SignalStream<'_>], mode: TriggerMode) -> bool {
    mode.directional() && streams.iter().all(|stream| stream.width() > 1)
}

/// The note a `rising`/`falling` query prints when `edge_on_multi_bit_only`.
pub(super) fn multi_bit_edge_note(command: &str, pattern: &str, keyword: &str) -> String {
    format!(
        "{command}: signal(s) matched '{pattern}' but edge keyword '{keyword}' \
         only fires on 1-bit signals; use a Verilog literal value \
         ('hN / 'dN / 'bN) for multi-bit signals."
    )
}

pub(super) fn sampled_cycle_window(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
) -> (u64, u64) {
    let total = last_counted_cycle(cache, grid.base);
    let start = u64::try_from(cfg.time_min)
        .unwrap_or(0)
        .max(grid.first_cycle());
    let end = cfg
        .time_max
        .map_or(total, |max| u64::try_from(max).unwrap_or(0).min(total));
    (start, end)
}

/// Tick at which `wave` reads a window bound when it has no counted grid: raw
/// ticks for a typed async `-t`, nanoseconds otherwise.
pub(super) fn wave_bound_tick(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    value: i64,
) -> Result<u64, String> {
    let value = value.max(0) as u64;
    if cfg.async_mode && cfg.time_str.is_some() {
        Ok(value)
    } else {
        crate::format::nanoseconds_to_tick(value, cache.timescale_exponent)
    }
}

/// Text naming a query window that holds no part of the trace, or `None`.
pub(super) fn window_outside_trace(cache: &ColumnCache, cfg: &ExtractConfig) -> Option<String> {
    let flag = cfg.window_flag.as_deref()?;
    let trace_end = crate::format::format_tick_time(cache.sim_end_tick, cache.timescale_exponent);
    if cfg.async_mode || cache.clock_period_ticks == 0 {
        let start = if cfg.wave_mode {
            wave_bound_tick(cache, cfg, cfg.time_min).ok()?
        } else {
            u64::try_from(cfg.time_min).unwrap_or(0)
        };
        return (start > cache.sim_end_tick).then(|| {
            format!(
                "{flag} lies outside the trace: the trace ends at tick {} ({trace_end})",
                cache.sim_end_tick
            )
        });
    }
    let reset_tick = query_reset_deassert_tick(cache, cfg);
    let grid = SyncGrid::new(cache, cfg, reset_tick.unwrap_or(0));
    let base = grid.base;
    let (start, end) = sampled_cycle_window(cache, cfg, &grid);
    let counted = if reset_tick.is_some() {
        "counted after reset"
    } else {
        "counted from the first clock edge"
    };
    (start > end).then(|| {
        format!(
            "{flag} lies outside the trace: counted cycles are 1..{} ({counted}), and the trace ends at {trace_end}",
            last_counted_cycle(cache, base)
        )
    })
}

/// Lazily compare observations on the eligible clock grid, within the query
/// window. A late window needs only its immediately preceding grid sample;
/// the first eligible edge after reset has no predecessor.
#[cfg(test)]
pub(super) fn sampled_events<'a>(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: SyncGrid,
    transitions: &'a [(u64, String)],
    width: u32,
    value: &'a str,
) -> impl Iterator<Item = (u64, String, bool)> + 'a {
    let (start, end) = sampled_cycle_window(cache, cfg, &grid);
    let mut previous = if start > 1 && start <= end {
        Some(grid.value(transitions, start - 1))
    } else {
        None
    };
    let mode = TriggerMode::classify(value);
    (start..=end).map(move |cycle| {
        let current = grid.value(transitions, cycle);
        let matched = mode.matches(previous.as_deref(), &current, width, value);
        previous = (cycle > 0).then(|| current.clone());
        (cycle, current, matched)
    })
}

/// Binary search for the value of a signal at a given tick.
/// Returns the most recent value at or before tick.
pub(super) fn value_at_tick(transitions: &[(u64, String)], tick: u64) -> String {
    if transitions.is_empty() {
        return "x".to_string();
    }
    let end = transitions.partition_point(|(t, _)| *t <= tick);
    if end == 0 {
        "x".to_string()
    } else {
        transitions[end - 1].1.clone()
    }
}
