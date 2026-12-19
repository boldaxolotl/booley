use std::io::{self, BufWriter, Write};

use crate::format::TriggerMode;
use crate::ExtractConfig;

use super::super::config::query_config;
use super::super::diagnostics::{emit_query_json, record_limit};
use super::super::grid::{collect_event_ticks, multi_bit_edge_note, run_count, CycleRuns};
use super::super::{
    exit_no_signal_match, tick_to_cycle, ColumnCache, EventCollect, SyncGrid, VirtualBank,
};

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

fn emit_empty_distance(cfg: &ExtractConfig, unit: &str, warnings: Vec<String>) {
    if cfg.json_format {
        emit_query_json(
            cfg,
            "distance",
            crate::output::DistanceData {
                unit: unit.into(),
                count: 0,
                pairs: Vec::new(),
                summary: None,
                stopped_cycles: 0,
                truncated: false,
            },
            warnings,
        );
    }
}

fn distance_from_runs(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    a: CycleRuns,
    bank: &VirtualBank,
) {
    let (pat_a, val_a) = cfg.distance_a.as_ref().unwrap();
    let b = if let Some((pattern, value)) = &cfg.distance_b {
        match collect_event_ticks(cache, pattern, value, grid.base, true, cfg, grid, bank) {
            EventCollect::Runs(runs) => Some(runs),
            EventCollect::NoPatternMatch => {
                exit_no_signal_match(std::slice::from_ref(pattern), cache)
            }
            EventCollect::NoEvents { multi_bit_edge } => {
                let note = multi_bit_edge.then(|| multi_bit_edge_note("distance", pattern, value));
                emit_empty_distance(cfg, "cycles", note.clone().into_iter().collect());
                if !cfg.json_format {
                    match note {
                        Some(note) => eprintln!("# {note}"),
                        None => eprintln!("# distance: no events found for {pattern} {value}"),
                    }
                }
                return;
            }
            EventCollect::Ticks(_) => unreachable!("sync distance uses runs"),
        }
    } else {
        None
    };
    let segments = sampled_pair_segments(&a, b.as_deref());
    let count = segments.iter().map(|s| s.count).sum::<u64>();
    let stopped_cycles = stopped_pair_sum(&segments, &cfg.clock_stopped);
    let summary = (count > 0).then(|| pair_summary(&segments));
    let mut pairs = Vec::new();
    if !cfg.stats_mode {
        for segment in &segments {
            for offset in 0..segment.count.min((cfg.max_lines - pairs.len()) as u64) {
                let from = segment.a + offset;
                let to = segment.b + if segment.consecutive_b { offset } else { 0 };
                pairs.push(crate::output::DistancePair {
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
    let truncated = !cfg.stats_mode && count > cfg.max_lines as u64;
    let warnings = if truncated {
        record_limit(cfg, cfg.max_lines + 1)
    } else {
        Vec::new()
    };
    if cfg.json_format {
        emit_query_json(
            cfg,
            "distance",
            crate::output::DistanceData {
                unit: "cycles".into(),
                count,
                pairs,
                summary,
                stopped_cycles,
                truncated,
            },
            warnings,
        );
        return;
    }
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    if let Some((pat, value)) = &cfg.distance_b {
        let _ = writeln!(out, "# A: {} {} -> B: {} {}", pat_a, val_a, pat, value);
    } else {
        let _ = writeln!(out, "# same-signal: {} {}", pat_a, val_a);
    }
    if count == 0 {
        if b.is_some() {
            let _ = writeln!(out, "# no pairs found");
        } else {
            let _ = writeln!(
                out,
                "# no pairs found (need at least 2 events, found {})",
                run_count(&a)
            );
        }
    } else if cfg.stats_mode {
        let note = if stopped_cycles > 0 {
            format!("  stopped_cycles={stopped_cycles}")
        } else {
            String::new()
        };
        let _ = writeln!(out, "{}{}", summary.unwrap(), note);
    } else {
        for pair in pairs {
            let note = if pair.stopped_cycles > 0 {
                format!(" cycles ({} stopped)", pair.stopped_cycles)
            } else {
                String::new()
            };
            let _ = writeln!(
                out,
                "@ {} -> @ {}  d={}{}",
                pair.from, pair.to, pair.elapsed, note
            );
        }
        eprintln!("# {} pairs, unit: cycles", count);
    }
    let _ = out.flush();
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

pub fn distance_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let (ref pat_a, ref val_a) = match cfg.distance_a {
        Some(ref a) => a,
        None => return,
    };

    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;

    let change_query = TriggerMode::classify(val_a) == TriggerMode::Change
        || cfg
            .distance_b
            .as_ref()
            .is_some_and(|(_, value)| TriggerMode::classify(value) == TriggerMode::Change);
    let reset_deassert_tick = if !cfg.with_reset && (sync_mode || (change_query && !cfg.async_mode))
    {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);
    let event_start = |value: &str| {
        if sync_mode || TriggerMode::classify(value) == TriggerMode::Change {
            effective_start
        } else {
            0
        }
    };
    let grid = SyncGrid::new(cache, cfg, effective_start);
    let cb = grid.base;
    let bank = VirtualBank::new(cache, cfg);

    // Resolve event A; report `no signals match` vs `no events found` distinctly
    // so the caller can tell whether their pattern was the problem.
    let ticks_a = match collect_event_ticks(
        cache,
        pat_a,
        val_a,
        event_start(val_a),
        sync_mode,
        cfg,
        &grid,
        &bank,
    ) {
        EventCollect::Runs(runs) => {
            distance_from_runs(cache, cfg, &grid, runs, &bank);
            return;
        }
        EventCollect::Ticks(t) => t,
        EventCollect::NoPatternMatch => {
            exit_no_signal_match(std::slice::from_ref(pat_a), cache);
        }
        EventCollect::NoEvents { multi_bit_edge } => {
            let note = multi_bit_edge.then(|| multi_bit_edge_note("distance", pat_a, val_a));
            emit_empty_distance(
                cfg,
                if sync_mode { "cycles" } else { "ticks" },
                note.clone().into_iter().collect(),
            );
            match note {
                Some(note) => eprintln!("# {note}"),
                None => eprintln!(
                    "# distance: pattern '{}' matched but value '{}' never occurred",
                    pat_a, val_a
                ),
            }
            return;
        }
    };

    if cfg.json_format {
        let mut warnings: Vec<String> = Vec::new();
        let b = cfg.distance_b.as_ref().map(|(pattern, value)| {
            match collect_event_ticks(
                cache,
                pattern,
                value,
                event_start(value),
                false,
                cfg,
                &grid,
                &bank,
            ) {
                EventCollect::Ticks(t) => t,
                EventCollect::NoPatternMatch => {
                    exit_no_signal_match(std::slice::from_ref(pattern), cache)
                }
                EventCollect::NoEvents {
                    multi_bit_edge: true,
                } => {
                    warnings.push(multi_bit_edge_note("distance", pattern, value));
                    Vec::new()
                }
                _ => Vec::new(),
            }
        });
        let pairs: Vec<_> = if let Some(b) = b {
            ticks_a
                .iter()
                .filter_map(|&a| b.get(b.partition_point(|&t| t <= a)).map(|&b| (a, b)))
                .collect()
        } else {
            ticks_a.windows(2).map(|w| (w[0], w[1])).collect()
        };
        let deltas: Vec<_> = pairs.iter().map(|(a, b)| b - a).collect();
        let count = pairs.len() as u64;
        let summary = (!deltas.is_empty()).then(|| distance_summary(&deltas));
        let truncated = !cfg.stats_mode && pairs.len() > cfg.max_lines;
        if truncated {
            warnings.extend(record_limit(cfg, pairs.len()));
        }
        let pairs = if cfg.stats_mode {
            Vec::new()
        } else {
            pairs
                .into_iter()
                .take(cfg.max_lines)
                .map(|(from, to)| crate::output::DistancePair {
                    from,
                    to,
                    elapsed: to - from,
                    stopped_cycles: 0,
                })
                .collect()
        };
        emit_query_json(
            cfg,
            "distance",
            crate::output::DistanceData {
                unit: "ticks".into(),
                count,
                pairs,
                summary,
                stopped_cycles: 0,
                truncated,
            },
            warnings,
        );
        return;
    }
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    let tick_to_display = |tick: u64| -> String {
        if sync_mode && cache.clock_period_ticks > 0 {
            format!("{}", tick_to_cycle(tick, cb, cache.clock_period_ticks))
        } else {
            format!("{}", tick)
        }
    };
    let unit = if sync_mode { "cycles" } else { "ticks" };

    if let Some(ref b) = cfg.distance_b {
        // Two-event mode: A→B latency
        let (ref pat_b, ref val_b) = b;
        let ticks_b = match collect_event_ticks(
            cache,
            pat_b,
            val_b,
            event_start(val_b),
            sync_mode,
            cfg,
            &grid,
            &bank,
        ) {
            EventCollect::Runs(_) => {
                unreachable!("synchronous distance handled by compressed runs")
            }
            EventCollect::Ticks(t) => t,
            EventCollect::NoPatternMatch => {
                exit_no_signal_match(std::slice::from_ref(pat_b), cache);
            }
            EventCollect::NoEvents { multi_bit_edge } => {
                if multi_bit_edge {
                    eprintln!("# {}", multi_bit_edge_note("distance", pat_b, val_b));
                } else {
                    eprintln!(
                        "# distance: pattern '{}' matched but value '{}' never occurred",
                        pat_b, val_b
                    );
                }
                return;
            }
        };

        let _ = writeln!(out, "# A: {} {} -> B: {} {}", pat_a, val_a, pat_b, val_b);

        let mut deltas: Vec<u64> = Vec::new();
        let mut b_idx = 0;
        for &ta in &ticks_a {
            // Binary search for first tb > ta
            while b_idx < ticks_b.len() && ticks_b[b_idx] <= ta {
                b_idx += 1;
            }
            if b_idx >= ticks_b.len() {
                break;
            }
            let tb = ticks_b[b_idx];

            let delta_ticks = tb - ta;
            let delta_display = if sync_mode && cache.clock_period_ticks > 0 {
                delta_ticks / cache.clock_period_ticks
            } else {
                delta_ticks
            };
            deltas.push(delta_display);

            if !cfg.stats_mode && deltas.len() <= cfg.max_lines {
                let _ = writeln!(
                    out,
                    "@ {} -> @ {}  d={}",
                    tick_to_display(ta),
                    tick_to_display(tb),
                    delta_display
                );
            }
        }

        if deltas.is_empty() {
            let _ = writeln!(out, "# no pairs found");
        } else if cfg.stats_mode {
            let _ = writeln!(out, "{}", distance_summary(&deltas));
        } else {
            record_limit(cfg, deltas.len());
            let _ = writeln!(err, "# {} pairs, unit: {}", deltas.len(), unit);
        }
    } else {
        // Same-signal mode: gaps between consecutive events
        let _ = writeln!(out, "# same-signal: {} {}", pat_a, val_a);

        if ticks_a.len() < 2 {
            let _ = writeln!(
                out,
                "# no pairs found (need at least 2 events, found {})",
                ticks_a.len()
            );
        } else {
            let mut deltas: Vec<u64> = Vec::new();
            for w in ticks_a.windows(2) {
                let delta_ticks = w[1] - w[0];
                let delta_display = if sync_mode && cache.clock_period_ticks > 0 {
                    delta_ticks / cache.clock_period_ticks
                } else {
                    delta_ticks
                };
                deltas.push(delta_display);

                if !cfg.stats_mode && deltas.len() <= cfg.max_lines {
                    let _ = writeln!(
                        out,
                        "@ {} -> @ {}  d={}",
                        tick_to_display(w[0]),
                        tick_to_display(w[1]),
                        delta_display
                    );
                }
            }

            if cfg.stats_mode {
                let _ = writeln!(out, "{}", distance_summary(&deltas));
            } else {
                record_limit(cfg, deltas.len());
                let _ = writeln!(err, "# {} pairs, unit: {}", deltas.len(), unit);
            }
        }
    }

    let _ = out.flush();
    let _ = err.flush();
}

// -- Cycle trace (default mode) from cache --------------------------------
