//! The hidden `window` mode: every change of exact signals inside a tick
//! window, thinned to a number of columns.

use rayon::prelude::*;
use serde::Serialize;

use crate::cache::ColumnCache;
use crate::format::{
    format_value_with_radix, parse_time_range, reversed_range_message, value_bits, Radix,
};

/// A signal value as stored (`bits`, full width, `None` for a real) and as
/// `wave` and `value` print it (`value`).
#[derive(Serialize, Debug, PartialEq, Eq)]
pub struct WindowValue {
    pub bits: Option<String>,
    pub value: String,
}

/// The last change of one column: its tick, how many changes the column
/// holds, and the value from that tick on.
#[derive(Serialize, Debug, PartialEq, Eq)]
pub struct WindowChange {
    pub tick: u64,
    pub count: u64,
    #[serde(flatten)]
    pub value: WindowValue,
}

#[derive(Serialize, Debug)]
pub struct WindowRow {
    pub name: String,
    pub width: u32,
    pub initial: WindowValue,
    pub changes: Vec<WindowChange>,
}

#[derive(Serialize, Debug)]
pub struct Window {
    pub start: u64,
    pub end: u64,
    pub columns: u64,
    pub rows: Vec<WindowRow>,
}

/// Resolve `-t START:END` to ticks without a clock. An open start is 0 and an
/// open end the trace end (or the start, when that lies past it); a negative
/// side is 0.
pub fn resolve_window(text: &str, cache: &ColumnCache) -> Result<(u64, u64), String> {
    let (lo, hi) = parse_time_range(text, true)?;
    let tick = |t: Option<crate::format::TimeToken>| {
        t.map(|t| t.resolve_to_tick(cache.timescale_exponent))
            .transpose()
    };
    let (lo, hi) = (tick(lo)?, tick(hi)?);
    let start = lo.unwrap_or(0);
    let end = hi.unwrap_or_else(|| {
        i64::try_from(cache.sim_end_tick)
            .unwrap_or(i64::MAX)
            .max(start)
    });
    if start > end {
        return Err(reversed_range_message(text, start, end));
    }
    let (start, end) = (start.max(0) as u64, end.max(0) as u64);
    if start == end {
        return Err(format!(
            "-t '{text}': empty range: start and end are both tick {start}"
        ));
    }
    Ok((start, end))
}

/// The window of each row `(signal index, radix)` over `(start, end]`.
pub fn window_rows(
    cache: &ColumnCache,
    rows: &[(usize, Radix)],
    start: u64,
    end: u64,
    columns: u64,
) -> Window {
    let indices: Vec<usize> = rows.iter().map(|&(i, _)| i).collect();
    cache.prefetch_window(&indices, end);
    let rows = rows
        .par_iter()
        .map(|&(index, radix)| {
            let signal = &cache.signals[index];
            let show = |stored: &str| WindowValue {
                bits: if signal.is_real() {
                    None
                } else {
                    value_bits(stored, signal.width)
                },
                value: format_value_with_radix(stored, signal.width, radix),
            };
            let (before, writes) = cache.read_transitions_range(index, start, end);
            let (initial, changes) = thin(before, &writes, start, end, columns);
            WindowRow {
                name: signal.name.clone(),
                width: signal.width,
                initial: show(&initial),
                changes: changes
                    .into_iter()
                    .map(|(tick, count, stored)| WindowChange {
                        tick,
                        count,
                        value: show(&stored),
                    })
                    .collect(),
            }
        })
        .collect();
    Window {
        start,
        end,
        columns,
        rows,
    }
}

/// The value in effect at `start` and, per column of `(start, end]` that
/// holds a change, `(last change tick, changes, value at the column end)`. A
/// write equal to the value before it is not a change.
fn thin(
    before: Option<String>,
    writes: &[(u64, String)],
    start: u64,
    end: u64,
    columns: u64,
) -> (String, Vec<(u64, u64, String)>) {
    let split = writes.partition_point(|(tick, _)| *tick <= start);
    let (at_start, inside) = writes.split_at(split);
    let initial = at_start
        .last()
        .map(|(_, value)| value.clone())
        .or(before)
        .unwrap_or_else(|| "x".to_string());
    let mut current = initial.clone();
    let mut thinned: Vec<(u64, u64, u64, String)> = Vec::new();
    let span = u128::from(end - start);
    for (tick, value) in inside {
        if *value == current {
            continue;
        }
        current.clone_from(value);
        let column = u64::try_from(u128::from(tick - start - 1) * u128::from(columns) / span)
            .unwrap_or(u64::MAX);
        match thinned.last_mut() {
            Some(last) if last.0 == column => {
                last.1 = *tick;
                last.2 += 1;
                last.3.clone_from(value);
            }
            _ => thinned.push((column, *tick, 1, value.clone())),
        }
    }
    let changes = thinned
        .into_iter()
        .map(|(_, tick, count, value)| (tick, count, value))
        .collect();
    (initial, changes)
}
