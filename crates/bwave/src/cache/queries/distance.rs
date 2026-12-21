use std::io::{self, Write};

use crate::format::TriggerMode;
use crate::output::{DistanceData, DistancePair, EnvelopeMeta};
use crate::ExtractConfig;

use super::super::config::{query_reset_deassert_tick, resolve_query_config};
use super::super::diagnostics::{limit_warning, no_signal_match, Diagnostics, QueryError, Shown};
use super::super::grid::{collect_event_ticks, multi_bit_edge_note, run_count};
use super::super::render::{print_or_exit, query_meta, write_line_or_panic, QueryResult};
use super::super::{ColumnCache, EventCollect, SyncGrid, VirtualBank};

/// Consecutive A cycles map either to consecutive B cycles or one fixed B.
#[derive(Clone, Copy, Debug)]
pub(in crate::cache) struct PairSegment {
    pub(in crate::cache) a: u64,
    pub(in crate::cache) b: u64,
    pub(in crate::cache) count: u64,
    pub(in crate::cache) consecutive_b: bool,
}

pub(in crate::cache) fn sampled_pair_segments(
    a: &[(u64, u64)],
    b: Option<&[(u64, u64)]>,
) -> Vec<PairSegment> {
    let mut segments = Vec::new();
    if let Some(b) = b {
        let mut index = 0;
        for &(lo, hi) in a {
            let mut cursor = lo;
            while cursor <= hi {
                while index < b.len() && b[index].1 <= cursor {
                    index += 1;
                }
                let Some(&(b_lo, b_hi)) = b.get(index) else {
                    break;
                };
                let consecutive_b = cursor >= b_lo;
                let stop = hi.min(if consecutive_b { b_hi - 1 } else { b_lo - 1 });
                segments.push(PairSegment {
                    a: cursor,
                    b: if consecutive_b { cursor + 1 } else { b_lo },
                    count: stop - cursor + 1,
                    consecutive_b,
                });
                if stop == hi {
                    break;
                }
                cursor = stop + 1;
            }
        }
    } else {
        let mut previous = None;
        for &(lo, hi) in a {
            if let Some(prev) = previous {
                segments.push(PairSegment {
                    a: prev,
                    b: lo,
                    count: 1,
                    consecutive_b: false,
                });
            }
            if hi > lo {
                segments.push(PairSegment {
                    a: lo,
                    b: lo + 1,
                    count: hi - lo,
                    consecutive_b: true,
                });
            }
            previous = Some(hi);
        }
    }
    segments
}

impl PairSegment {
    fn delta_bounds(self) -> (u64, u64) {
        let high = self.b - self.a;
        (
            if self.consecutive_b {
                high
            } else {
                high - (self.count - 1)
            },
            high,
        )
    }
    fn sum(self) -> u128 {
        let (low, high) = self.delta_bounds();
        let n = u128::from(self.count);
        if self.consecutive_b {
            return n
                .checked_mul(u128::from(high))
                .expect("distance sum overflow");
        }
        let endpoints = u128::from(low) + u128::from(high);
        let (left, right) = if n % 2 == 0 {
            (n / 2, endpoints)
        } else {
            (n, endpoints / 2)
        };
        left.checked_mul(right).expect("distance sum overflow")
    }
    fn rank(self, value: u64) -> u64 {
        let (low, high) = self.delta_bounds();
        if value < low {
            0
        } else if self.consecutive_b || value >= high {
            self.count
        } else {
            value - low + 1
        }
    }
}

pub(in crate::cache) fn pair_summary(segments: &[PairSegment]) -> String {
    let count = segments.iter().fold(0u64, |n, s| {
        n.checked_add(s.count).expect("distance count overflow")
    });
    let sum = segments.iter().fold(0u128, |n, s| {
        n.checked_add(s.sum()).expect("distance sum overflow")
    });
    let min = segments.iter().map(|s| s.delta_bounds().0).min().unwrap();
    let max = segments.iter().map(|s| s.delta_bounds().1).max().unwrap();
    let kth = |rank| {
        let (mut lo, mut hi) = (min, max);
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            let below = segments.iter().fold(0u64, |n, s| {
                n.checked_add(s.rank(mid)).expect("distance rank overflow")
            });
            if below >= rank {
                hi = mid;
            } else {
                lo = mid + 1;
            }
        }
        lo
    };
    let median = if count % 2 == 0 {
        (u128::from(kth(count / 2)) + u128::from(kth(count / 2 + 1))) as f64 / 2.0
    } else {
        kth(count / 2 + 1) as f64
    };
    let mean = sum as f64 / count as f64;
    format!("count={count}  min={min}  max={max}  mean={mean:.1}  median={median:.1}")
}

fn stopped_pair_sum(segments: &[PairSegment], stops: &[crate::clock::StoppedRange]) -> u128 {
    // Sum clamped stopped-prefix counts over a consecutive sequence in O(1).
    let sum_prefix = |first: u64, count: u64, r: &crate::clock::StoppedRange| {
        let len = u128::from(r.to_cycle - r.from_cycle + 1);
        let start = u128::from(first);
        let end = start + u128::from(count);
        let ramp_start = start.max(u128::from(r.from_cycle));
        let ramp_end = end.min(u128::from(r.to_cycle) + 1);
        let ramp = if ramp_start < ramp_end {
            let n = ramp_end - ramp_start;
            n * ((ramp_start - u128::from(r.from_cycle) + 1)
                + (ramp_end - u128::from(r.from_cycle)))
                / 2
        } else {
            0
        };
        ramp + end.saturating_sub(start.max(u128::from(r.to_cycle) + 1)) * len
    };
    segments
        .iter()
        .map(|segment| {
            stops
                .iter()
                .map(|r| {
                    let b = if segment.consecutive_b {
                        sum_prefix(segment.b, segment.count, r)
                    } else {
                        u128::from(crate::clock::stopped_count(
                            std::slice::from_ref(r),
                            0,
                            segment.b,
                        )) * u128::from(segment.count)
                    };
                    b - sum_prefix(segment.a, segment.count, r)
                })
                .sum::<u128>()
        })
        .sum()
}

pub(in crate::cache) fn distance_summary(deltas: &[u64]) -> String {
    let mut sorted = deltas.to_vec();
    sorted.sort_unstable();
    let count = sorted.len();
    let mean = sorted.iter().map(|&v| u128::from(v)).sum::<u128>() as f64 / count as f64;
    let middle = count / 2;
    let median = if count % 2 == 0 {
        (u128::from(sorted[middle - 1]) + u128::from(sorted[middle])) as f64 / 2.0
    } else {
        sorted[middle] as f64
    };
    format!(
        "count={count}  min={}  max={}  mean={mean:.1}  median={median:.1}",
        sorted[0],
        sorted[count - 1]
    )
}

/// A `distance` query's result, the same for sync and async queries.
pub(in crate::cache) struct DistanceResult {
    /// The text header; `None` when an event never occurred, which text mode
    /// reports only through the diagnostics.
    header: Option<String>,
    /// Same-signal mode: the events found, for the no-pairs line.
    same_signal_events: Option<u64>,
    stats_mode: bool,
    /// Whether the pairs are sampled cycles, which orders the text stderr lines.
    sync_mode: bool,
    /// Text mode: the limit warning.
    limit: Option<String>,
    /// JSON mode: the stderr line, after the envelope, for an event A that
    /// never occurred.
    json_trailer: Option<String>,
    data: DistanceData,
    meta: EnvelopeMeta,
}

impl DistanceResult {
    fn write_limit(&self, err: &mut dyn Write) {
        if let Some(limit) = &self.limit {
            write_line_or_panic(err, limit);
        }
    }

    /// The header, then the no-pairs line, the summary, or the listed pairs.
    fn write_rows(&self, out: &mut dyn Write, header: &str) -> io::Result<()> {
        // A failed row does not stop the later ones: stdout may recover.
        let mut written = writeln!(out, "{header}");
        let data = &self.data;
        if data.count == 0 {
            let row = match self.same_signal_events {
                Some(events) => writeln!(
                    out,
                    "# no pairs found (need at least 2 events, found {events})"
                ),
                None => writeln!(out, "# no pairs found"),
            };
            written = written.and(row);
        } else if let Some(summary) = data.summary.as_ref().filter(|_| self.stats_mode) {
            let note = match data.stopped_cycles {
                0 => String::new(),
                stopped => format!("  stopped_cycles={stopped}"),
            };
            written = written.and(writeln!(out, "{summary}{note}"));
        } else {
            for pair in &data.pairs {
                let note = match pair.stopped_cycles {
                    0 => String::new(),
                    stopped => format!(" cycles ({stopped} stopped)"),
                };
                let row = writeln!(
                    out,
                    "@ {} -> @ {}  d={}{note}",
                    pair.from, pair.to, pair.elapsed
                );
                written = written.and(row);
            }
        }
        written
    }
}

impl QueryResult for DistanceResult {
    const COMMAND: &'static str = "distance";
    type Data = DistanceData;
    // Only the async pair-count footer is dropped when stderr fails.
    const TEXT_STDERR_PANICS: bool = false;

    /// Sync runs write the limit warning before the rows and the pair count
    /// before stdout is flushed; async runs write both after the rows.
    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        let Some(header) = &self.header else {
            return Ok(());
        };
        // `limit` is set only when there are pairs to list.
        if self.sync_mode {
            self.write_limit(err);
        }
        let written = self.write_rows(out, header);
        if self.data.count == 0 || self.stats_mode {
            return written;
        }
        let footer = format!("# {} pairs, unit: {}", self.data.count, self.data.unit);
        if self.sync_mode {
            // When this panics, unwinding flushes the rows.
            write_line_or_panic(err, &footer);
            written.and(out.flush())
        } else {
            // No flush first: when this panics, unwinding flushes the rows.
            self.write_limit(err);
            let flushed = out.flush();
            let _ = writeln!(err, "{footer}");
            written.and(flushed)
        }
    }

    fn json_trailer(&self) -> Option<String> {
        self.json_trailer.clone()
    }

    fn into_json(self) -> (DistanceData, EnvelopeMeta) {
        (self.data, self.meta)
    }
}

/// Pairs of sampled cycles, from compressed runs.
fn cycle_data(cfg: &ExtractConfig, a: &[(u64, u64)], b: Option<&[(u64, u64)]>) -> DistanceData {
    let segments = sampled_pair_segments(a, b);
    let count = segments.iter().map(|s| s.count).sum::<u64>();
    let stopped_cycles = stopped_pair_sum(&segments, &cfg.clock_stopped);
    let summary = (count > 0).then(|| pair_summary(&segments));
    let mut pairs = Vec::new();
    if !cfg.stats_mode {
        for segment in &segments {
            for offset in 0..segment.count.min((cfg.max_lines - pairs.len()) as u64) {
                let from = segment.a + offset;
                let to = segment.b + if segment.consecutive_b { offset } else { 0 };
                pairs.push(DistancePair {
                    from,
                    to,
                    elapsed: to - from,
                    stopped_cycles: crate::clock::stopped_count(&cfg.clock_stopped, from + 1, to),
                });
            }
            if pairs.len() == cfg.max_lines {
                break;
            }
        }
    }
    DistanceData {
        unit: "cycles".into(),
        count,
        pairs,
        summary,
        stopped_cycles,
        truncated: !cfg.stats_mode && count > cfg.max_lines as u64,
    }
}

/// Pairs of event ticks: each A with the first later B, or each A with the
/// next one.
fn tick_data(cfg: &ExtractConfig, a: &[u64], b: Option<&[u64]>) -> DistanceData {
    let pairs: Vec<(u64, u64)> = match b {
        Some(b) => a
            .iter()
            .filter_map(|&a| b.get(b.partition_point(|&t| t <= a)).map(|&b| (a, b)))
            .collect(),
        None => a.windows(2).map(|w| (w[0], w[1])).collect(),
    };
    let deltas: Vec<_> = pairs.iter().map(|(a, b)| b - a).collect();
    let count = pairs.len() as u64;
    let summary = (!deltas.is_empty()).then(|| distance_summary(&deltas));
    let truncated = !cfg.stats_mode && pairs.len() > cfg.max_lines;
    let listed = if cfg.stats_mode { 0 } else { cfg.max_lines };
    let pairs = pairs
        .into_iter()
        .take(listed)
        .map(|(from, to)| DistancePair {
            from,
            to,
            elapsed: to - from,
            stopped_cycles: 0,
        })
        .collect();
    DistanceData {
        unit: "ticks".into(),
        count,
        pairs,
        summary,
        stopped_cycles: 0,
        truncated,
    }
}

pub fn distance_from_cache(cache: &ColumnCache, original: &ExtractConfig) {
    let mut diagnostics = Diagnostics::default();
    let result = distance_result(cache, original, &mut diagnostics);
    print_or_exit(&diagnostics, original.json_format, result);
}

/// The result when `event` never occurred: its line goes to `diagnostics`, and
/// for event A also after the JSON envelope.
fn never_occurred(
    cfg: &ExtractConfig,
    event: &(String, String),
    multi_bit_edge: bool,
    is_a: bool,
    sync_mode: bool,
    diagnostics: &mut Diagnostics,
) -> DistanceResult {
    let (pattern, value) = event;
    let note = multi_bit_edge.then(|| multi_bit_edge_note("distance", pattern, value));
    let line = match &note {
        Some(note) => format!("# {note}"),
        None if sync_mode && !is_a => {
            format!("# distance: no events found for {pattern} {value}")
        }
        None => {
            format!("# distance: pattern '{pattern}' matched but value '{value}' never occurred")
        }
    };
    diagnostics.push(Shown::Text, line.clone());
    DistanceResult {
        header: None,
        same_signal_events: None,
        stats_mode: cfg.stats_mode,
        sync_mode,
        limit: None,
        json_trailer: is_a.then_some(line),
        data: DistanceData {
            unit: if sync_mode { "cycles" } else { "ticks" }.into(),
            count: 0,
            pairs: Vec::new(),
            summary: None,
            stopped_cycles: 0,
            truncated: false,
        },
        meta: query_meta(cfg, note.into_iter().collect()),
    }
}

/// The result of two collected events, or of one in same-signal mode.
fn paired(cfg: &ExtractConfig, a: EventCollect, b: Option<EventCollect>) -> DistanceResult {
    let sync_mode = matches!(a, EventCollect::Runs(_));
    let (data, events) = match (a, b) {
        (EventCollect::Runs(a), None) => (cycle_data(cfg, &a, None), run_count(&a)),
        (EventCollect::Runs(a), Some(EventCollect::Runs(b))) => {
            (cycle_data(cfg, &a, Some(&b)), run_count(&a))
        }
        (EventCollect::Ticks(a), None) => (tick_data(cfg, &a, None), a.len() as u64),
        (EventCollect::Ticks(a), Some(EventCollect::Ticks(b))) => {
            (tick_data(cfg, &a, Some(&b)), a.len() as u64)
        }
        _ => unreachable!("both events are collected in the same mode"),
    };
    let (pattern, value) = cfg.distance_a.as_ref().expect("distance needs event A");
    let header = match &cfg.distance_b {
        Some((to, to_value)) => format!("# A: {pattern} {value} -> B: {to} {to_value}"),
        None => format!("# same-signal: {pattern} {value}"),
    };
    let limit = data.truncated.then(|| limit_warning(cfg.max_lines));
    let meta = query_meta(cfg, limit.clone().into_iter().collect());
    DistanceResult {
        header: Some(header),
        same_signal_events: cfg.distance_b.is_none().then_some(events),
        stats_mode: cfg.stats_mode,
        sync_mode,
        limit,
        json_trailer: None,
        data,
        meta,
    }
}

/// The tick sync and change-value events start at: the reset deassertion, or 0.
fn reset_skip_tick(cache: &ColumnCache, cfg: &ExtractConfig, sync_mode: bool) -> u64 {
    let change_query = [cfg.distance_a.as_ref(), cfg.distance_b.as_ref()]
        .into_iter()
        .flatten()
        .any(|(_, value)| TriggerMode::classify(value) == TriggerMode::Change);
    // The query helper leaves out async and `--with-reset` queries.
    query_reset_deassert_tick(cache, cfg)
        .filter(|_| sync_mode || change_query)
        .unwrap_or(0)
}

/// Compute a `distance` query without I/O on stdout or stderr: the lines that
/// precede the result go to `diagnostics`.
pub(in crate::cache) fn distance_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> Result<DistanceResult, QueryError> {
    let cfg = resolve_query_config(cache, original, diagnostics)?;
    let event_a = cfg.distance_a.as_ref().expect("distance needs event A");
    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;
    let effective_start = reset_skip_tick(cache, &cfg, sync_mode);
    let grid = SyncGrid::new(cache, &cfg, effective_start);
    let bank = VirtualBank::try_new(cache, &cfg)?;
    let collect = |(pattern, value): &(String, String)| {
        let start = if sync_mode || TriggerMode::classify(value) == TriggerMode::Change {
            effective_start
        } else {
            0
        };
        match collect_event_ticks(cache, pattern, value, start, sync_mode, &cfg, &grid, &bank)? {
            EventCollect::NoPatternMatch => {
                Err(no_signal_match(std::slice::from_ref(pattern), cache))
            }
            collected => Ok(collected),
        }
    };
    let a = collect(event_a)?;
    if let EventCollect::NoEvents { multi_bit_edge } = a {
        return Ok(never_occurred(
            &cfg,
            event_a,
            multi_bit_edge,
            true,
            sync_mode,
            diagnostics,
        ));
    }
    let b = match &cfg.distance_b {
        Some(event_b) => match collect(event_b)? {
            EventCollect::NoEvents { multi_bit_edge } => {
                return Ok(never_occurred(
                    &cfg,
                    event_b,
                    multi_bit_edge,
                    false,
                    sync_mode,
                    diagnostics,
                ));
            }
            collected => Some(collected),
        },
        None => None,
    };
    Ok(paired(&cfg, a, b))
}
