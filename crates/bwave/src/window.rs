//! The hidden `window` mode (internal Dashboard engine command, not part of
//! the public surface): every change of exact signals inside a tick window,
//! thinned to a number of columns.

use std::ops::ControlFlow;

use serde::Serialize;

use crate::cache::CachedSignal;
use crate::cache::ColumnCache;
use crate::format::{format_value_with_radix, value_bits, Radix, TimeToken};
use crate::fst::RawFstValue;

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
    cache.read_window_raw(&indices, start, end, |row, tick, value| {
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

/// Normalize a raw FST bit-string slice for canonical equality without heap
/// allocation. Matches `minimal_xz(format_value(a)) == minimal_xz(format_value(b))`
/// for all bit-vector inputs.
pub(crate) fn canonical_raw_bits(b: &[u8]) -> &[u8] {
    if b.len() <= 1 {
        return b;
    }
    let first = b[0].to_ascii_lowercase();
    if matches!(first, b'x' | b'z') {
        let c = b[0];
        let mut run = 0;
        while run + 1 < b.len() && b[run + 1] == c {
            run += 1;
        }
        return &b[run..];
    }
    if first == b'0' {
        let mut has_xz = false;
        for &byte in b {
            match byte {
                b'0' | b'1' => {}
                b'x' | b'X' | b'z' | b'Z' => has_xz = true,
                _ => return b,
            }
        }
        let mut start = 0;
        while start + 1 < b.len() && b[start] == b'0' {
            start += 1;
        }
        if has_xz && matches!(b[start].to_ascii_lowercase(), b'x' | b'z') && start > 0 {
            start -= 1;
        }
        return &b[start..];
    }
    b
}

/// Reusable owned storage for a raw FST value, avoiding per-transition
/// allocations and deferred formatting until the thinning pass finishes.
#[derive(Clone)]
pub(crate) enum RawBuf {
    Bits(Vec<u8>),
    Real(f64),
}

impl RawBuf {
    pub(crate) fn unknown() -> Self {
        RawBuf::Bits(vec![b'x'])
    }

    pub(crate) fn equals(&self, other: RawFstValue<'_>) -> bool {
        match (self, other) {
            (RawBuf::Bits(a), RawFstValue::Bits(b)) => {
                a.as_slice() == b || canonical_raw_bits(a) == canonical_raw_bits(b)
            }
            (RawBuf::Real(a), RawFstValue::Real(b)) => {
                (a.is_nan() && b.is_nan()) || a.to_bits() == b.to_bits()
            }
            _ => false,
        }
    }

    pub(crate) fn assign(&mut self, value: RawFstValue<'_>) {
        match (self, value) {
            (RawBuf::Bits(buf), RawFstValue::Bits(bytes)) => {
                buf.clear();
                buf.extend_from_slice(bytes);
            }
            (slot, RawFstValue::Bits(bytes)) => *slot = RawBuf::Bits(bytes.to_vec()),
            (slot, RawFstValue::Real(r)) => *slot = RawBuf::Real(r),
        }
    }

    pub(crate) fn from_raw(value: RawFstValue<'_>) -> Self {
        match value {
            RawFstValue::Bits(bytes) => RawBuf::Bits(bytes.to_vec()),
            RawFstValue::Real(r) => RawBuf::Real(r),
        }
    }

    pub(crate) fn to_canonical(&self) -> String {
        let raw = match self {
            RawBuf::Bits(bytes) => RawFstValue::Bits(bytes),
            RawBuf::Real(r) => RawFstValue::Real(*r),
        };
        raw.to_canonical().unwrap_or_else(|| "x".to_string())
    }
}

/// Zero-allocation change detector over raw borrowed FST values.
pub(crate) struct RawChanges {
    start: u64,
    current: RawBuf,
}

impl RawChanges {
    pub(crate) fn new(start: u64) -> Self {
        RawChanges {
            start,
            current: RawBuf::unknown(),
        }
    }

    /// Take the next raw write; true when it is a change after `start`.
    pub(crate) fn push(&mut self, tick: u64, value: RawFstValue<'_>) -> bool {
        if tick <= self.start {
            self.current.assign(value);
            return false;
        }
        if self.current.equals(value) {
            return false;
        }
        self.current.assign(value);
        true
    }
}

/// Thins one row's writes as they arrive. It yields the value in effect at
/// `start` and, per column of `(start, end]` that holds a change,
/// `(last change tick, changes, value at the column end)`. A write equal to
/// the value before it is not a change.
pub(crate) struct Thinner {
    start: u64,
    end: u64,
    columns: u64,
    initial: RawBuf,
    changes: RawChanges,
    /// `(column, last tick, changes, raw value)`, columns ascending.
    thinned: Vec<(u64, u64, u64, RawBuf)>,
}

impl Thinner {
    pub(crate) fn new(start: u64, end: u64, columns: u64) -> Self {
        Thinner {
            start,
            end,
            columns,
            initial: RawBuf::unknown(),
            changes: RawChanges::new(start),
            thinned: Vec::new(),
        }
    }

    /// Take the next write, in tick order; writes at or before `start` set the
    /// value in effect at `start` (the last wins).
    pub(crate) fn push(&mut self, tick: u64, value: RawFstValue<'_>) {
        if tick <= self.start {
            self.initial.assign(value);
            self.changes.push(tick, value);
            return;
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
                last.3.assign(value);
            }
            _ => self
                .thinned
                .push((column, tick, 1, RawBuf::from_raw(value))),
        }
    }

    pub(crate) fn finish(self) -> (String, Vec<(u64, u64, String)>) {
        let initial = self.initial.to_canonical();
        let changes = self
            .thinned
            .into_iter()
            .map(|(_, tick, count, raw)| (tick, count, raw.to_canonical()))
            .collect();
        (initial, changes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cache::minimal_xz;
    use crate::format::format_value;

    #[test]
    fn canonical_raw_bits_matches_format_and_minimal_xz() {
        let samples: &[&[u8]] = &[
            b"0",
            b"1",
            b"x",
            b"X",
            b"z",
            b"Z",
            b"0000",
            b"0001",
            b"1010",
            b"xxxx",
            b"zzzz",
            b"00xx",
            b"01xz",
            b"0000000000000000000000000000000000000000000000000000000000000000",
            b"1111111111111111111111111111111111111111111111111111111111111111",
            b"0000111100001111000011110000111100001111000011110000111100001111",
            b"000000000000000000000000000000000000000000000000000000000000xxxx",
            b"1010101010101010101010101010101010101010101010101010101010101010101010",
            b"u01-",
            b"h0l1",
        ];
        for &a in samples {
            let ca = minimal_xz(format_value(std::str::from_utf8(a).unwrap()));
            for &b in samples {
                let cb = minimal_xz(format_value(std::str::from_utf8(b).unwrap()));
                assert_eq!(
                    canonical_raw_bits(a) == canonical_raw_bits(b),
                    ca == cb,
                    "mismatch for {:?} vs {:?} ({ca} vs {cb})",
                    std::str::from_utf8(a),
                    std::str::from_utf8(b)
                );
            }
        }
    }
}
