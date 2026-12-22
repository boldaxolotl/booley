//! The hidden `window` mode (internal Dashboard engine command, not part of
//! the public surface): every change of exact signals inside a tick window,
//! thinned to a number of columns.

use std::ops::ControlFlow;

use serde::Serialize;

use crate::cache::CachedSignal;
use crate::cache::ColumnCache;
use crate::format::{format_value_with_radix, value_bits, Radix, TimeToken};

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

/// Parse one side of `-t START:END`, accepting raw unsigned 64-bit ticks
/// (`<digits>t`, `0..=u64::MAX`) in addition to `TimeToken` forms.
fn parse_window_bound(side: &str, cache: &ColumnCache) -> Result<i128, String> {
    let trimmed = side.trim();
    if let Some(digits) = trimmed.strip_suffix('t') {
        if !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit()) {
            let tick: u64 = digits
                .parse()
                .map_err(|_| format!("invalid integer in time token: '{trimmed}'"))?;
            return Ok(i128::from(tick));
        }
    }
    TimeToken::parse(side, true)?
        .resolve_to_tick(cache.timescale_exponent)
        .map(i128::from)
}

/// Parse the reference tick of `seek`: one window bound, which cannot be
/// negative.
pub fn parse_tick(text: &str, cache: &ColumnCache) -> Result<u64, String> {
    let tick =
        parse_window_bound(text, cache).map_err(|error| format!("--from '{text}': {error}"))?;
    u64::try_from(tick).map_err(|_| format!("--from '{text}': a reference tick cannot be negative"))
}

/// Resolve `-t START:END` to ticks without a clock. An open start is 0 and an
/// open end the trace end (or the start, when that lies past it); a negative
/// side is 0.
pub fn resolve_window(text: &str, cache: &ColumnCache) -> Result<(u64, u64), String> {
    let parts: Vec<&str> = text.splitn(2, ':').collect();
    let (lo, hi) = if parts.len() == 1 {
        let t = parse_window_bound(parts[0], cache)?;
        (Some(t), Some(t))
    } else {
        let lo = (!parts[0].is_empty())
            .then(|| parse_window_bound(parts[0], cache))
            .transpose()?;
        let hi = (!parts[1].is_empty())
            .then(|| parse_window_bound(parts[1], cache))
            .transpose()?;
        (lo, hi)
    };
    let start = lo.unwrap_or(0);
    if let Some(end) = hi.filter(|&end| start > end) {
        return Err(format!(
            "-t '{text}': start ({start}) is after end ({end}) — did you mean `{end}:{start}`?"
        ));
    }
    let start = start.max(0) as u64;
    let end = hi.map_or(cache.sim_end_tick.max(start), |end| end.max(0) as u64);
    if start == end {
        return Err(format!(
            "-t '{text}': empty range: start and end are both tick {start}"
        ));
    }
    Ok((start, end))
}

/// The window of each row `(signal index, radix)` over `(start, end]`, from
/// one streaming pass: each row keeps at most `columns` entries.
pub fn window_rows(
    cache: &ColumnCache,
    rows: &[(usize, Radix)],
    start: u64,
    end: u64,
    columns: u64,
) -> Window {
    let indices: Vec<usize> = rows.iter().map(|&(i, _)| i).collect();
    let mut thinners: Vec<Thinner> = rows
        .iter()
        .map(|_| Thinner::new(start, end, columns))
        .collect();
    cache.read_window(&indices, start, end, |row, tick, value| {
        thinners[row].push(tick, value);
        ControlFlow::Continue(())
    });
    let rows = rows
        .iter()
        .zip(thinners)
        .map(|(&(index, radix), thinner)| {
            let signal = &cache.signals[index];
            let show = |stored: &str| shown(signal, stored, radix);
            let (initial, changes) = thinner.finish();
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

/// A stored value of `signal` as `bits` and as printed in `radix`.
pub(crate) fn shown(signal: &CachedSignal, stored: &str, radix: Radix) -> WindowValue {
    WindowValue {
        bits: if signal.is_real() {
            None
        } else {
            value_bits(stored, signal.width)
        },
        value: format_value_with_radix(stored, signal.width, radix),
    }
}

/// Tells the changes of one row from its writes, in tick order: writes at or
/// before `start` set the value in effect (the last wins; before any write it
/// is `x`), and a later write is a change only when it differs from the value
/// before it.
pub(crate) struct Changes {
    start: u64,
    current: String,
}

impl Changes {
    pub(crate) fn new(start: u64) -> Self {
        Changes {
            start,
            current: "x".to_string(),
        }
    }

    /// Take the next write; true when it is a change.
    pub(crate) fn push(&mut self, tick: u64, value: &str) -> bool {
        let changed = tick > self.start && value != self.current;
        if changed || tick <= self.start {
            self.current.clear();
            self.current.push_str(value);
        }
        changed
    }
}

/// Thins one row's writes as they arrive. It yields the value in effect at
/// `start` and, per column of `(start, end]` that holds a change,
/// `(last change tick, changes, value at the column end)`. A write equal to
/// the value before it is not a change.
struct Thinner {
    start: u64,
    end: u64,
    columns: u64,
    initial: String,
    changes: Changes,
    /// `(column, last tick, changes, value)`, columns ascending.
    thinned: Vec<(u64, u64, u64, String)>,
}

impl Thinner {
    fn new(start: u64, end: u64, columns: u64) -> Self {
        Thinner {
            start,
            end,
            columns,
            initial: "x".to_string(),
            changes: Changes::new(start),
            thinned: Vec::new(),
        }
    }

    /// Take the next write, in tick order; writes at or before `start` set the
    /// value in effect at `start` (the last wins).
    fn push(&mut self, tick: u64, value: &str) {
        if tick <= self.start {
            self.initial = value.to_string();
        }
        if !self.changes.push(tick, value) {
            return;
        }
        let span = u128::from(self.end - self.start);
        // Below `columns`, because `start < tick <= end`.
        let column = (u128::from(tick - self.start - 1) * u128::from(self.columns) / span) as u64;
        match self.thinned.last_mut() {
            Some(last) if last.0 == column => {
                last.1 = tick;
                last.2 += 1;
                last.3 = value.to_string();
            }
            _ => self.thinned.push((column, tick, 1, value.to_string())),
        }
    }

    fn finish(self) -> (String, Vec<(u64, u64, String)>) {
        let changes = self
            .thinned
            .into_iter()
            .map(|(_, tick, count, value)| (tick, count, value))
            .collect();
        (self.initial, changes)
    }
}
