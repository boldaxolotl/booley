use std::io::{self, Write};

use crate::output::{EnvelopeMeta, SignalData, SignalRecord};
use crate::ExtractConfig;

use super::super::config::{query_reset_deassert_tick, resolve_query_config};
use super::super::diagnostics::{limit_warnings, no_signal_match, Diagnostics, QueryError, Shown};
use super::super::grid::{observation_boundaries, sampled_cycle_window, sampled_value};
use super::super::render::{print_or_exit, query_meta, QueryResult};
use super::super::streams::{fmt_val, resolve_radix_map};
use super::super::{ColumnCache, SyncGrid};

/// A `signal` query's result.
pub(in crate::cache) struct SignalResult {
    data: SignalData,
    /// The clock period text mode reports; `None` in async mode.
    sync_period: Option<String>,
    meta: EnvelopeMeta,
}

impl QueryResult for SignalResult {
    const COMMAND: &'static str = "signal";
    type Data = SignalData;

    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        if let Some(period) = &self.sync_period {
            // One write, so the line is not split across stderr writes.
            err.write_all(format!("# sync: period={period}\n").as_bytes())?;
        }
        // A failed row does not stop the later ones: stdout may recover.
        let mut written = Ok(());
        for record in &self.data.records {
            let row = match record {
                SignalRecord::Value { time, name, value } => {
                    writeln!(out, "{} {} {}", time, name, value)
                }
                SignalRecord::ClockStopped {
                    from_cycle,
                    to_cycle,
                } => writeln!(out, "# clk stopped {}:{}", from_cycle, to_cycle),
            };
            written = written.and(row);
        }
        written
    }

    fn into_json(self) -> (SignalData, EnvelopeMeta) {
        (self.data, self.meta)
    }
}

pub fn trace_from_cache(cache: &ColumnCache, original: &ExtractConfig) {
    let mut diagnostics = Diagnostics::default();
    let result = signal_result(cache, original, &mut diagnostics);
    print_or_exit(&diagnostics, original.json_format, result);
}

/// Compute a `signal` query without I/O on stdout or stderr: the lines that
/// precede the result go to `diagnostics`.
pub(in crate::cache) fn signal_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> Result<SignalResult, QueryError> {
    let cfg = resolve_query_config(cache, original, diagnostics)?;
    let selection = cache.select_signals(&cfg.patterns, &[], diagnostics)?;
    let matched = selection.stored;
    if matched.is_empty() {
        return Err(no_signal_match(&cfg.patterns, cache));
    }
    let (radixes, radix_warnings) = resolve_radix_map(cache, &matched, &cfg, diagnostics);
    let mut warnings = selection.warnings;
    warnings.extend(radix_warnings);
    let names: Vec<_> = matched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&names);
    if !prefix.is_empty() {
        let scope = &prefix[..prefix.len() - 1];
        diagnostics.push(Shown::Text, format!("# scope: {scope}"));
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
                    records.push(SignalRecord::ClockStopped {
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
                records.push(SignalRecord::Value {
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
            .take(cfg.max_lines.saturating_add(1))
            .map(|(index, &signal)| {
                let value = if sync {
                    grid.value(&data[index], position)
                } else {
                    sampled_value(&cfg, &data[index], position)
                };
                SignalRecord::Value {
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
        let unit = if sync { "cycle" } else { "time" };
        diagnostics.push(
            Shown::Text,
            format!("# no transitions in range — showing held values at {unit} {position}"),
        );
    }
    let truncated = records.len() > cfg.max_lines;
    warnings.extend(limit_warnings(&cfg, records.len(), diagnostics));
    records.truncate(cfg.max_lines);
    let mode = if sync { "sync" } else { "async" }.into();
    let sync_period = sync.then(|| {
        crate::format::format_tick_time(cache.clock_period_ticks, cache.timescale_exponent)
    });
    Ok(SignalResult {
        data: SignalData {
            mode,
            records,
            truncated,
        },
        sync_period,
        meta: query_meta(&cfg, warnings),
    })
}
