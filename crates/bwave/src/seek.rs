//! The hidden `seek` mode (internal Dashboard engine command, not part of the
//! public surface): the next or previous change of one exact signal relative
//! to a tick.

use std::ops::ControlFlow;

use serde::Serialize;

use crate::cache::ColumnCache;
use crate::format::{parse_verilog_literal, values_match, Radix, TriggerMode};
use crate::window::{shown, RawBuf, RawChanges, WindowValue};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Direction {
    Next,
    Previous,
}

impl Direction {
    pub fn name(self) -> &'static str {
        match self {
            Direction::Next => "next",
            Direction::Previous => "previous",
        }
    }

    pub fn parse(text: &str) -> Result<Self, String> {
        match text {
            "next" => Ok(Direction::Next),
            "previous" => Ok(Direction::Previous),
            other => Err(format!(
                "direction must be next or previous, not '{other}'"
            )),
        }
    }
}

/// Which changes count as a match.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Target {
    /// Every change, X and Z included.
    Change,
    /// A change whose new value matches this hex string, as `find` matches.
    Value(String),
}

impl Target {
    pub fn parse(matching: &str) -> Result<Self, String> {
        match TriggerMode::classify(matching) {
            TriggerMode::Change => Ok(Target::Change),
            TriggerMode::Literal => Ok(Target::Value(parse_verilog_literal(matching)?.hex)),
            TriggerMode::Rising | TriggerMode::Falling => Err(format!(
                "--match takes change or a Verilog literal, not '{matching}'"
            )),
        }
    }

    pub fn accepts(&self, stored: &str) -> bool {
        match self {
            Target::Change => true,
            Target::Value(hex) => values_match(stored, hex),
        }
    }
}

/// The change found: its tick and the new value.
#[derive(Serialize, Debug, PartialEq, Eq)]
pub struct SeekChange {
    pub tick: u64,
    #[serde(flatten)]
    pub value: WindowValue,
}

#[derive(Serialize, Debug)]
pub struct Seek {
    pub name: String,
    pub width: u32,
    pub from: u64,
    pub direction: &'static str,
    /// The request's match, as typed.
    #[serde(rename = "match")]
    pub matching: String,
    pub change: Option<SeekChange>,
}

/// The first change after `from` (`Next`) or the last one before it
/// (`Previous`) of signal `index` that `target` accepts. `Next` stops reading
/// at its answer; `Previous` reads from the trace start, because the store
/// has no backwards read. `text` is the match as typed.
pub fn seek(
    cache: &ColumnCache,
    (index, radix): (usize, Radix),
    from: u64,
    direction: Direction,
    target: &Target,
    text: &str,
) -> Seek {
    let signal = &cache.signals[index];
    // The ticks that can hold the answer: `(range.0, range.1]` is what the
    // streaming read covers, and a change must lie inside it.
    let range = match direction {
        Direction::Next => (from, u64::MAX),
        Direction::Previous => (0, from.saturating_sub(1)),
    };
    let reads = match direction {
        Direction::Next => from < u64::MAX,
        Direction::Previous => from > 0,
    };
    let mut changes = RawChanges::new(range.0);
    let mut found: Option<(u64, RawBuf)> = None;
    if reads {
        cache.read_window_raw(&[index], range.0, range.1, |_, tick, value| {
            if !changes.push(tick, value) {
                return ControlFlow::Continue(());
            }
            let matched = match target {
                Target::Change => true,
                Target::Value(_) => value
                    .to_canonical()
                    .is_some_and(|canon| target.accepts(&canon)),
            };
            if matched {
                match found.as_mut() {
                    Some((t, buf)) => {
                        *t = tick;
                        buf.assign(value);
                    }
                    None => found = Some((tick, RawBuf::from_raw(value))),
                }
                if direction == Direction::Next {
                    return ControlFlow::Break(());
                }
            }
            ControlFlow::Continue(())
        });
    }
    Seek {
        name: signal.name.clone(),
        width: signal.width,
        from,
        direction: direction.name(),
        matching: text.to_string(),
        change: found.map(|(tick, raw)| SeekChange {
            tick,
            value: shown(signal, &raw.to_canonical(), radix),
        }),
    }
}
