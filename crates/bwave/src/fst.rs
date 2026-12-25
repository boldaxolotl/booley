//! FST-backed implementation of the `ColumnCache` read interface.
//!
//! Loads a plain FST waveform (as written by `bwave build` or dumped natively
//! by a simulator) and presents it through the exact same `ColumnCache`
//! surface the ten `*_from_cache` query functions consume. The disk format is
//! pure FST — no sidecars, no custom attributes — so every trace bwave
//! produces opens directly in GTKWave and Surfer.
//!
//! Metadata that `.bwave` v7 headers carried (clock table, sampling edge,
//! first-rise tick, clock-before-reset flag) is
//! re-derived here at load time from the FST content itself. FST stores full
//! async transitions losslessly, so everything the VCD streaming path
//! computed is recomputable — with one documented exception: VCD *line order
//! within a single timestamp* is not representable in FST, so the
//! clock-before-reset-at-deassert flag is approximated as "the clock has a
//! transition at exactly the deassert tick".
//!
//! Reader library: fst-reader (not wellen — wellen merges bit-blasted vars
//! like `bus[0]`/`bus[1]` into synthetic vectors with no opt-out, which
//! breaks signal-name parity with the VCD view; see the Phase 0 report).

use std::collections::{BTreeMap, VecDeque};
use std::fs::File;
use std::io::{BufReader, Write};
use std::ops::ControlFlow;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

use fst_reader::{
    FstFilter, FstHierarchyEntry, FstReader, FstSignalHandle, FstSignalValue, FstVarType,
};
use memchr::{memchr, memchr2, memmem};
use rustc_hash::{FxHashMap, FxHashSet};

use crate::cache::{CachedSignal, ClockEntry, ColumnCache};
use crate::format::format_value;
use crate::parser::{
    body_comment_continues, find_standalone_end, SkippedValueChanges, TimestampError, VcdHeader,
    VcdParseError,
};
#[cfg(feature = "profile")]
use crate::profile::thread_cpu_seconds;
use crate::signal::signals_in_scope;
use crate::vcd_chunk::{VcdChunk, VcdChunkSource};

/// f64 read from an FST frame slot that was never written: fst-writer fills
/// frames with ASCII 'x' bytes, so a real signal with no change before the
/// first time step reads back as this exact bit pattern. We drop it.
const REAL_FRAME_GARBAGE_BITS: u64 = u64::from_le_bytes([b'x'; 8]);

/// Byte-oriented event boundary retained for scanner attribution benchmarks.
pub trait VcdByteSink {
    fn timestamp(&mut self, tick: u64);
    fn scalar(&mut self, id: &[u8], value: u8);
    fn vector(&mut self, id: &[u8], bits: &[u8]);
    fn real(&mut self, id: &[u8], value: &[u8]);
    fn current_tick(&self) -> u64 {
        0
    }
    fn directive(&mut self, _line: &[u8]) {}
    fn ignored_line(&mut self, _line: &[u8]) {}
}

fn parse_byte_timestamp(line: &[u8]) -> Option<u64> {
    let mut index = 1;
    while index < line.len() && line[index] == b' ' {
        index += 1;
    }
    let mut tick = 0u64;
    let mut valid = false;
    while index < line.len() && line[index].is_ascii_digit() {
        tick = tick
            .wrapping_mul(10)
            .wrapping_add((line[index] - b'0') as u64);
        valid = true;
        index += 1;
    }
    valid.then_some(tick)
}

#[inline(always)]
fn separated_byte_value(line: &[u8]) -> Option<(&[u8], &[u8])> {
    let separator = memchr2(b' ', b'\t', line)?;
    let mut id = separator + 1;
    while id < line.len() && matches!(line[id], b' ' | b'\t') {
        id += 1;
    }
    Some((&line[1..separator], &line[id..]))
}

#[inline(always)]
fn dispatch_byte_line<S: VcdByteSink>(sink: &mut S, line: &[u8], dumpoff: &mut bool) {
    match line[0] {
        b'#' => match parse_byte_timestamp(line) {
            Some(tick) => sink.timestamp(tick),
            None => sink.ignored_line(line),
        },
        b'0' | b'1' | b'x' | b'z' | b'X' | b'Z' if !*dumpoff => {
            sink.scalar(&line[1..], line[0].to_ascii_lowercase())
        }
        b'b' | b'B' if !*dumpoff => match separated_byte_value(line) {
            Some((value, id)) => sink.vector(id, value),
            None => sink.ignored_line(line),
        },
        b'r' | b'R' if !*dumpoff => match separated_byte_value(line) {
            Some((value, id)) => sink.real(id, value),
            None => sink.ignored_line(line),
        },
        b'$' => {
            if line.starts_with(b"$dumpoff") {
                *dumpoff = true;
            } else if line.starts_with(b"$dumpon") {
                *dumpoff = false;
            }
            sink.directive(line);
        }
        _ => sink.ignored_line(line),
    }
}

/// Scan VCD body bytes for attribution benchmarks without constructing IR.
pub fn scan_vcd_bytes<R: std::io::BufRead, S: VcdByteSink>(reader: &mut R, sink: &mut S) -> u64 {
    const BUFFER_SIZE: usize = 4 * 1024 * 1024;
    let mut buffer = vec![0u8; BUFFER_SIZE];
    let mut leftover = 0;
    let mut dumpoff = false;
    let mut total_bytes_read = 0u64;
    loop {
        let bytes_read = match reader.read(&mut buffer[leftover..]) {
            Ok(bytes_read) => bytes_read,
            Err(error) => {
                eprintln!("WARNING: I/O error reading VCD benchmark stream: {error}");
                0
            }
        };
        total_bytes_read += bytes_read as u64;
        if bytes_read == 0 {
            if leftover > 0 {
                let mut line = &buffer[..leftover];
                if line.last() == Some(&b'\r') {
                    line = &line[..line.len() - 1];
                }
                if !line.is_empty() {
                    dispatch_byte_line(sink, line, &mut dumpoff);
                }
            }
            break;
        }
        let total = leftover + bytes_read;
        let mut position = 0;
        while let Some(newline_offset) = memchr(b'\n', &buffer[position..total]) {
            let end = position + newline_offset;
            let mut line = &buffer[position..end];
            if line.last() == Some(&b'\r') {
                line = &line[..line.len() - 1];
            }
            if !line.is_empty() {
                dispatch_byte_line(sink, line, &mut dumpoff);
            }
            position = end + 1;
        }
        if position < total {
            buffer.copy_within(position..total, 0);
            leftover = total - position;
        } else {
            leftover = 0;
        }
    }
    total_bytes_read
}

/// Live FST backing for a `ColumnCache`.
///
/// The reader is behind a `Mutex` because query code reads signals from
/// rayon worker threads (`&ColumnCache` is shared across threads).
///
/// Every `read_signals` call re-scans block metadata and re-decodes the
/// time table, so per-signal file passes are expensive on large traces.
/// Two mitigations keep query latency near the packed-format baseline:
/// - `prefetch` (called by the query entry points with their matched
///   signal set) decodes many signals in ONE pass into `memo`
/// - every single-signal read also lands in `memo`, so repeated reads
///   (clock/reset probes, two-phase queries) never hit the file twice
pub struct FstBacking {
    reader: Mutex<FstReader<BufReader<File>>>,
    /// Per signal index (parallel to `ColumnCache::signals`).
    handles: Vec<usize>, // FstSignalHandle indices (handle is not Clone)
    is_real: Vec<bool>,
    /// Real-ness indexed by FST handle (hot-path lookup for bulk decodes).
    is_real_by_handle: Vec<bool>,
    /// Decoded full streams for the handful of signals the loader probed
    /// (clock/reset candidates), keyed by FST handle index so aliases share
    /// one entry. Deliberately NOT a general cache: memoizing every stream
    /// a query touches would hold multi-GB of decoded strings on
    /// high-activity traces.
    memo: Mutex<FxHashMap<usize, std::sync::Arc<Vec<(u64, String)>>>>,
    /// Prefix streams (all changes in `[0, max_tick]`) bulk-decoded by
    /// `prefetch_to`; serves every windowed read with `tick_max <= max_tick`
    /// without another file pass.
    prefix: Mutex<Option<PrefixMemo>>,
    /// Window reads start at tick 0: see `reads_windows_from_tick_zero`.
    windows_from_tick_zero: bool,
}

struct PrefixMemo {
    max_tick: u64,
    by_handle: FxHashMap<usize, Vec<(u64, String)>>,
}

/// Borrowed FST value straight from `fst-reader`'s callback, before any heap
/// allocation or hex formatting.
#[derive(Clone, Copy, Debug)]
pub enum RawFstValue<'a> {
    Bits(&'a [u8]),
    Real(f64),
}

impl RawFstValue<'_> {
    /// Convert to bwave's canonical stored-string form (same result as `canon_value`).
    pub fn to_canonical(self) -> Option<String> {
        match self {
            RawFstValue::Bits(bytes) => {
                let s = std::str::from_utf8(bytes).ok()?;
                Some(crate::cache::minimal_xz(format_value(s)))
            }
            RawFstValue::Real(r) => Some(format!("{r:?}")),
        }
    }
}

impl FstBacking {
    #[inline]
    fn handle_is_real(&self, handle_idx: usize) -> bool {
        self.is_real_by_handle
            .get(handle_idx)
            .copied()
            .unwrap_or(false)
    }

    /// The FST handle index of stored signal `sig_idx`.
    pub(crate) fn handle_of(&self, sig_idx: usize) -> usize {
        self.handles[sig_idx]
    }

    /// Bulk-decode the `[0, max_tick]` prefix of many signals in ONE file
    /// pass (each fst-reader pass re-decodes the time table and block
    /// metadata, so per-signal passes dominate point-query latency). Called
    /// by windowed query entry points (value/wave/diff) with their matched
    /// signal set; the pass early-terminates past `max_tick`, so memory is
    /// bounded by the window, not the trace.
    pub(crate) fn prefetch_to(&self, sig_indices: &[usize], max_tick: u64) {
        if sig_indices.len() <= 1 {
            return; // a single signal costs the same either way
        }
        {
            let prefix = self.prefix.lock().unwrap();
            if let Some(p) = prefix.as_ref() {
                if p.max_tick >= max_tick
                    && sig_indices
                        .iter()
                        .all(|&i| p.by_handle.contains_key(&self.handles[i]))
                {
                    return;
                }
            }
        }
        let mut need: Vec<usize> = sig_indices.iter().map(|&i| self.handles[i]).collect();
        need.sort_unstable();
        need.dedup();
        let handles: Vec<FstSignalHandle> = need
            .iter()
            .map(|&h| FstSignalHandle::from_index(h))
            .collect();
        let mut by_handle: FxHashMap<usize, Vec<(u64, String)>> = FxHashMap::default();
        {
            let mut reader = self.reader.lock().unwrap();
            let _ = reader.read_signals(
                &FstFilter::new(0, max_tick, handles),
                |time, h, value| -> Result<(), ()> {
                    if time <= max_tick {
                        let hi = h.get_index();
                        if let Some(v) = canon_value(&value, self.handle_is_real(hi)) {
                            by_handle.entry(hi).or_default().push((time, v));
                        }
                    }
                    Ok(())
                },
            );
        }
        for (&h, list) in by_handle.iter_mut() {
            strip_real_frame_garbage(list, self.handle_is_real(h));
        }
        // signals with no changes in the window still need an entry so the
        // hit-check above and read_range know they were covered
        for h in need {
            by_handle.entry(h).or_default();
        }
        *self.prefix.lock().unwrap() = Some(PrefixMemo {
            max_tick,
            by_handle,
        });
    }

    /// All transitions of one signal, in bwave's canonical value-string form.
    /// Loader-probed signals (clock/reset) are served from the memo; other
    /// signals decode directly per call, exactly like the packed backend
    /// decodes transiently from its in-memory image.
    pub(crate) fn read_all(&self, sig_idx: usize) -> Vec<(u64, String)> {
        let h = self.handles[sig_idx];
        if let Some(hit) = self.memo.lock().unwrap().get(&h) {
            return hit.as_ref().clone();
        }
        let is_real = self.is_real[sig_idx];
        let mut out: Vec<(u64, String)> = Vec::new();
        {
            let mut reader = self.reader.lock().unwrap();
            let _ = reader.read_signals(
                &FstFilter::filter_signals(vec![FstSignalHandle::from_index(h)]),
                |time, _h, value| -> Result<(), ()> {
                    if let Some(v) = canon_value(&value, is_real) {
                        out.push((time, v));
                    }
                    Ok(())
                },
            );
        }
        strip_real_frame_garbage(&mut out, is_real);
        out
    }

    /// Transitions of one signal within `[tick_min, tick_max]` plus the last
    /// value before the range. Served from the prefix memo when covered;
    /// otherwise one windowed file pass from time 0 (section-frame semantics
    /// can never hide a value that precedes the window) with early
    /// termination past `tick_max`.
    pub(crate) fn read_range(
        &self,
        sig_idx: usize,
        tick_min: u64,
        tick_max: u64,
    ) -> (Option<String>, Vec<(u64, String)>) {
        let h = self.handles[sig_idx];
        {
            let prefix = self.prefix.lock().unwrap();
            if let Some(p) = prefix.as_ref() {
                if p.max_tick >= tick_max {
                    if let Some(stream) = p.by_handle.get(&h) {
                        return split_window(stream, tick_min, tick_max);
                    }
                }
            }
        }
        if let Some(hit) = self.memo.lock().unwrap().get(&h) {
            return split_window(hit, tick_min, tick_max);
        }
        let is_real = self.is_real[sig_idx];
        let mut all: Vec<(u64, String)> = Vec::new();
        {
            let mut reader = self.reader.lock().unwrap();
            let _ = reader.read_signals(
                &FstFilter::new(0, tick_max, vec![FstSignalHandle::from_index(h)]),
                |time, _h, value| -> Result<(), ()> {
                    if time <= tick_max {
                        if let Some(v) = canon_value(&value, is_real) {
                            all.push((time, v));
                        }
                    }
                    Ok(())
                },
            );
        }
        strip_real_frame_garbage(&mut all, is_real);
        split_window(&all, tick_min, tick_max)
    }

    /// Stream every raw change of `handles` in `(start, end]`, plus the values
    /// in effect at `start`, with zero per-event heap allocation.
    pub(crate) fn read_window_raw(
        &self,
        handles: &[usize],
        start: u64,
        end: u64,
        mut sink: impl FnMut(usize, u64, RawFstValue<'_>) -> ControlFlow<()>,
    ) {
        let filter: Vec<FstSignalHandle> = handles
            .iter()
            .map(|&h| FstSignalHandle::from_index(h))
            .collect();
        let from = if self.windows_from_tick_zero {
            0
        } else {
            start
        };
        let mut reader = self.reader.lock().unwrap();
        let _ = reader.read_signals(
            &FstFilter::new(from, end, filter),
            |time, h, value| -> Result<(), ()> {
                if time > end {
                    return Ok(());
                }
                let index = h.get_index();
                let raw = match value {
                    FstSignalValue::String(bytes) => RawFstValue::Bits(bytes),
                    FstSignalValue::Real(r) => {
                        if self.handle_is_real(index) && r.to_bits() == REAL_FRAME_GARBAGE_BITS {
                            return Ok(());
                        }
                        RawFstValue::Real(r)
                    }
                };
                if sink(index, time, raw).is_break() {
                    return Err(());
                }
                Ok(())
            },
        );
    }

    /// Stream every change of `handles` in `(start, end]`, plus the values in
    /// effect at `start`, in one pass that begins at the block holding
    /// `start` (at tick 0 for an unmarked B-Wave store): earlier blocks are
    /// skipped, and the reader supplies that block's frame. Nothing is kept: `sink(handle, tick, value)` sees
    /// each write in file order, frame and earlier changes of the first block
    /// first (they carry ticks `<= start`). A read error ends the stream, as
    /// for the other query-time reads, and so does a sink that returns
    /// `ControlFlow::Break`: the pass reads no later block.
    pub(crate) fn read_window(
        &self,
        handles: &[usize],
        start: u64,
        end: u64,
        mut sink: impl FnMut(usize, u64, String) -> ControlFlow<()>,
    ) {
        self.read_window_raw(handles, start, end, |index, time, raw| {
            match raw.to_canonical() {
                Some(v) => sink(index, time, v),
                None => ControlFlow::Continue(()),
            }
        });
    }

    /// One batched pass over several signals (used for clock/reset
    /// re-derivation at load). Returns raw transition lists per handle index.
    ///
    /// Unlike the query-time reads above, a failure here is reported: it means
    /// the store is corrupt, and `load_fst` must say so instead of loading.
    fn read_many(
        reader: &mut FstReader<BufReader<File>>,
        handle_indices: &[usize],
    ) -> Result<rustc_hash::FxHashMap<usize, Vec<(u64, String)>>, String> {
        let mut by_handle: rustc_hash::FxHashMap<usize, Vec<(u64, String)>> =
            rustc_hash::FxHashMap::default();
        if handle_indices.is_empty() {
            return Ok(by_handle);
        }
        let handles: Vec<FstSignalHandle> = handle_indices
            .iter()
            .map(|&i| FstSignalHandle::from_index(i))
            .collect();
        let read = reader.read_signals(
            &FstFilter::filter_signals(handles),
            |time, h, value| -> Result<(), ()> {
                if let Some(v) = canon_value(&value, false) {
                    by_handle.entry(h.get_index()).or_default().push((time, v));
                }
                Ok(())
            },
        );
        match read {
            Ok(()) => Ok(by_handle),
            // Name the inner reader error: its own text is more specific than the
            // generic "Failed to read FST file.".
            Err(error) => {
                use std::error::Error;
                Err(error
                    .source()
                    .map_or_else(|| error.to_string(), error_chain))
            }
        }
    }
}

/// Convert an FST value to bwave's canonical stored-string form — the same
/// transformation `format_value` applied to raw VCD tokens at build time:
/// 1-char values as-is, multi-bit with x/z kept as bit text, pure-binary
/// converted to leading-zero-stripped uppercase hex.
fn canon_value(value: &FstSignalValue, is_real: bool) -> Option<String> {
    match value {
        FstSignalValue::String(bytes) => {
            // FST stores bit strings at full declared width; VCD (and thus
            // .bwave) uses the minimal form where left-extension padding is
            // implied. The shared minimal_xz normalization (also applied at
            // .bwave decode) makes both backends report identical strings
            // regardless of how much padding the dump carried.
            let s = std::str::from_utf8(bytes).ok()?;
            Some(crate::cache::minimal_xz(format_value(s)))
        }
        FstSignalValue::Real(r) => {
            if is_real && r.to_bits() == REAL_FRAME_GARBAGE_BITS {
                // frame slot for a never-initialized real — no genuine value
                return Some(String::new()); // marker, stripped below
            }
            // Debug formatting keeps a decimal point ("100.0", not "100"),
            // matching the raw VCD real tokens .bwave stores. Never run
            // reals through format_value — a value like 100 would be
            // mistaken for binary and hexified.
            Some(format!("{r:?}"))
        }
    }
}

/// Remove the frame-garbage marker produced by `canon_value` for reals.
fn strip_real_frame_garbage(list: &mut Vec<(u64, String)>, is_real: bool) {
    if is_real {
        list.retain(|(_, v)| !v.is_empty());
    }
}

/// Split a `[0, ..]` change stream into (last value before `tick_min`,
/// changes within `[tick_min, tick_max]`).
pub(crate) fn split_window(
    stream: &[(u64, String)],
    tick_min: u64,
    tick_max: u64,
) -> (Option<String>, Vec<(u64, String)>) {
    let mut before: Option<String> = None;
    let mut in_range = Vec::new();
    for (t, v) in stream {
        if *t < tick_min {
            before = Some(v.clone());
        } else if *t <= tick_max {
            in_range.push((*t, v.clone()));
        } else {
            break;
        }
    }
    (before, in_range)
}

// ---------------------------------------------------------------- loading

fn var_type_str(tpe: FstVarType) -> &'static str {
    match tpe {
        FstVarType::Wire => "wire",
        FstVarType::Reg => "reg",
        FstVarType::Integer => "integer",
        FstVarType::Parameter => "parameter",
        FstVarType::Real | FstVarType::RealParameter | FstVarType::ShortReal => "real",
        FstVarType::RealTime => "realtime",
        FstVarType::Time => "time",
        FstVarType::Logic => "logic",
        FstVarType::Bit => "bit",
        FstVarType::Supply0 => "supply0",
        FstVarType::Supply1 => "supply1",
        FstVarType::Tri => "tri",
        FstVarType::TriAnd => "triand",
        FstVarType::TriOr => "trior",
        FstVarType::TriReg => "trireg",
        FstVarType::Tri0 => "tri0",
        FstVarType::Tri1 => "tri1",
        FstVarType::Wand => "wand",
        FstVarType::Wor => "wor",
        FstVarType::Event => "event",
        FstVarType::Port => "port",
        FstVarType::Int => "int",
        _ => "wire",
    }
}

/// Join the VCD token form "name [7:0]" / "name [3]" into "name[7:0]".
/// GTKWave-family writers (Verilator's embedded fstapi) keep the two-token
/// VCD form in the FST hierarchy; bwave's VCD parser joins the tokens, so
/// FST-loaded directories must match. Only a digits/colon bracket group
/// after a single space is joined — escaped identifiers with other
/// embedded spaces pass through untouched.
fn join_bit_range(name: String) -> String {
    if name.ends_with(']') {
        if let Some(pos) = name.rfind(" [") {
            let inner = &name[pos + 2..name.len() - 1];
            if !inner.is_empty() && inner.bytes().all(|b| b.is_ascii_digit() || b == b':') {
                let mut out = String::with_capacity(name.len() - 1);
                out.push_str(&name[..pos]);
                out.push_str(&name[pos + 1..]);
                return out;
            }
        }
    }
    name
}

/// Render an FST timescale exponent back to a VCD-style timescale string.
/// exponent -9 -> "1ns", -10 -> "100ps", -11 -> "10ps".
fn timescale_str_from_exponent(exp: i8) -> String {
    let units: [(i8, &str); 6] = [
        (0, "s"),
        (-3, "ms"),
        (-6, "us"),
        (-9, "ns"),
        (-12, "ps"),
        (-15, "fs"),
    ];
    for (u, name) in units {
        let delta = exp as i32 - u as i32;
        if (0..=2).contains(&delta) {
            let factor = 10_i32.pow(delta as u32);
            return format!("{factor}{name}");
        }
    }
    // out of the VCD range — fall back to 1ns semantics
    "1ns".to_string()
}

/// Why a waveform store could not be loaded. The payload is the rendered
/// cause (see `error_chain`), ready to print.
#[derive(Debug)]
pub enum StoreLoadError {
    /// The file does not exist (`io::ErrorKind::NotFound` on open).
    Missing(String),
    /// The file exists but cannot be opened, parsed or read as a complete FST
    /// (truncated, corrupt, not an FST, permission denied, ...).
    Unreadable(String),
}

impl std::fmt::Display for StoreLoadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            StoreLoadError::Missing(cause) | StoreLoadError::Unreadable(cause) => {
                f.write_str(cause)
            }
        }
    }
}

impl std::error::Error for StoreLoadError {}

/// Render an error and its `source()` chain as `a: b: c`. Trailing periods
/// are trimmed and a source already quoted in its parent's text is skipped
/// (some libraries repeat the cause in both places).
fn error_chain(error: &dyn std::error::Error) -> String {
    let mut text = error.to_string().trim_end_matches('.').to_string();
    let mut source = error.source();
    while let Some(inner) = source {
        let part = inner.to_string().trim_end_matches('.').to_string();
        if !part.is_empty() && !text.contains(&part) {
            text.push_str(": ");
            text.push_str(&part);
        }
        source = inner.source();
    }
    text
}

/// Fail if any FST block declares more bytes than the file holds.
///
/// An FST is a chain of blocks: a 1-byte type, then a big-endian u64 length
/// that counts its own 8 bytes plus the payload. A truncated store usually
/// still opens and lists its hierarchy (those blocks come first), so the
/// truncation would otherwise surface only as silently empty query results.
/// The walk reads one 9-byte header per block; it never decodes values.
fn check_block_lengths(file: &mut File, size: u64) -> Result<(), String> {
    use std::io::{ErrorKind, Read, Seek, SeekFrom};
    let mut offset: u64 = 0;
    while offset < size {
        let mut header = [0u8; 9];
        file.seek(SeekFrom::Start(offset))
            .and_then(|_| file.read_exact(&mut header))
            .map_err(|error| {
                // Only a short read means truncation; anything else (a
                // directory, a permission error) keeps its own cause.
                if error.kind() == ErrorKind::UnexpectedEof {
                    format!("store is truncated: block header at byte {offset} is cut short")
                } else {
                    error_chain(&error)
                }
            })?;
        // The first block of every FST is the header block (type 0). Anything
        // else (e.g. VCD text saved as .fst) is not an FST, whatever its
        // bytes decode to as a length.
        if offset == 0 && header[0] != 0 {
            return Err(format!(
                "not an FST file (first block type {:#04x}, expected 0x00)",
                header[0]
            ));
        }
        let length = u64::from_be_bytes(header[1..9].try_into().expect("8-byte slice"));
        if length < 8 {
            return Err(format!(
                "store is corrupt: block at byte {offset} declares an invalid length {length}"
            ));
        }
        // `offset + 1 + length` is the end of the block; saturate so a
        // garbage length cannot overflow.
        if offset.saturating_add(1).saturating_add(length) > size {
            return Err(format!(
                "store is truncated: block at byte {offset} declares {length} bytes but the file has {size}"
            ));
        }
        offset += 1 + length;
    }
    Ok(())
}

/// A B-Wave store without `UPSTREAM_SECTIONS_MARKER` lists each later
/// section's start tick first, so `fst-reader` skips that section's frame:
/// only a read from tick 0 gives exact window values.
fn reads_windows_from_tick_zero(version: &str) -> bool {
    version.starts_with("bwave ")
        && !version
            .split(' ')
            .any(|word| word == UPSTREAM_SECTIONS_MARKER)
}

/// Load a plain FST file behind the `ColumnCache` interface.
/// Returns the cause if the file is missing, truncated or not a readable FST.
pub fn load_fst(path: &Path) -> Result<ColumnCache, StoreLoadError> {
    load_fst_with(path, true, true)
}

/// `load_fst`, and with `probe` off no signal is read at load (no clock
/// period, no reset); with `build_scopes` off the `ScopeIndex` is left empty.
pub(crate) fn load_fst_with(
    path: &Path,
    probe: bool,
    build_scopes: bool,
) -> Result<ColumnCache, StoreLoadError> {
    let mut file = File::open(path).map_err(|error| {
        let cause = error_chain(&error);
        if error.kind() == std::io::ErrorKind::NotFound {
            StoreLoadError::Missing(cause)
        } else {
            StoreLoadError::Unreadable(cause)
        }
    })?;
    let size = file
        .metadata()
        .map_err(|error| StoreLoadError::Unreadable(error_chain(&error)))?
        .len();
    check_block_lengths(&mut file, size).map_err(StoreLoadError::Unreadable)?;
    let mut reader = FstReader::open(BufReader::new(file))
        .map_err(|error| StoreLoadError::Unreadable(error_chain(&error)))?;
    let header = reader.get_header();

    // -- signal directory from the raw FST hierarchy -----------------------
    let est_vars = header.var_count as usize;
    let mut signals: Vec<CachedSignal> = Vec::with_capacity(est_vars);
    let mut handles: Vec<usize> = Vec::with_capacity(est_vars);
    let mut is_real_vec: Vec<bool> = Vec::with_capacity(est_vars);
    let mut first_by_handle: Vec<Option<usize>> = Vec::new();
    let mut scope_prefix = String::new();
    let mut scope_lens: Vec<usize> = Vec::new();
    let mut scopes = crate::scope_index::ScopeIndex::new();
    reader
        .read_hierarchy(|entry| match entry {
            FstHierarchyEntry::Scope { name, .. } => {
                if build_scopes {
                    scopes.enter(&name);
                }
                scope_lens.push(scope_prefix.len());
                if !scope_prefix.is_empty() {
                    scope_prefix.push('.');
                }
                scope_prefix.push_str(&name);
            }
            FstHierarchyEntry::UpScope => {
                if build_scopes {
                    scopes.leave();
                }
                if let Some(prev_len) = scope_lens.pop() {
                    scope_prefix.truncate(prev_len);
                }
            }
            FstHierarchyEntry::Var {
                tpe,
                name,
                length,
                handle,
                is_alias,
                ..
            } => {
                let name = join_bit_range(name);
                let full = if scope_prefix.is_empty() {
                    name
                } else {
                    let mut s = String::with_capacity(scope_prefix.len() + 1 + name.len());
                    s.push_str(&scope_prefix);
                    s.push('.');
                    s.push_str(&name);
                    s
                };
                let handle_idx = handle.get_index();
                let is_real = matches!(
                    tpe,
                    FstVarType::Real
                        | FstVarType::RealTime
                        | FstVarType::RealParameter
                        | FstVarType::ShortReal
                );
                // reals report their byte length; VCD declares them as 64-bit
                let mut width = if is_real {
                    64
                } else if length == 0 {
                    1
                } else {
                    length
                };
                let mut var_type = var_type_str(tpe).to_string();
                let mut is_real = is_real;
                // The .bwave builder keys alias groups by VCD id and keeps
                // only the FIRST declaration's metadata for the whole group;
                // replicate that so directory listings match. (An alias with
                // a different declared type, e.g. `reg` in tb and `wire` in
                // dut, shows the first type for both entries.)
                if is_alias {
                    if let Some(&Some(first_idx)) = first_by_handle.get(handle_idx) {
                        let first = &signals[first_idx];
                        var_type = first.var_type.clone();
                        width = first.width;
                        is_real = is_real_vec[first_idx];
                    }
                }
                let sig_idx = signals.len();
                if handle_idx >= first_by_handle.len() {
                    first_by_handle.resize(handle_idx + 1, None);
                }
                if first_by_handle[handle_idx].is_none() {
                    first_by_handle[handle_idx] = Some(sig_idx);
                }
                if build_scopes {
                    scopes.add_signal(sig_idx);
                }
                signals.push(CachedSignal {
                    name: full,
                    width,
                    var_type,
                    // aliases share the FST handle; queries dedup alias groups by
                    // group_id, so expose the handle index there.
                    group_id: handle_idx as u64,
                    slice: None,
                });
                handles.push(handle_idx);
                is_real_vec.push(is_real);
            }
            _ => {}
        })
        .map_err(|error| StoreLoadError::Unreadable(error_chain(&error)))?;

    let mut is_real_by_handle = vec![false; first_by_handle.len()];
    for (&h, &real) in handles.iter().zip(is_real_vec.iter()) {
        if real {
            is_real_by_handle[h] = true;
        }
    }

    let sim_end_tick = header.end_time;
    let ticks_to_ns = 10f64.powi(header.timescale_exponent as i32 + 9);
    let timescale_str = timescale_str_from_exponent(header.timescale_exponent);
    let windows_from_tick_zero = reads_windows_from_tick_zero(&header.version);

    if !probe {
        let backing = FstBacking {
            reader: Mutex::new(reader),
            handles,
            is_real: is_real_vec,
            is_real_by_handle,
            memo: Mutex::new(FxHashMap::default()),
            prefix: Mutex::new(None),
            windows_from_tick_zero,
        };
        return Ok(ColumnCache::new_fst_backed(
            signals,
            sim_end_tick,
            ticks_to_ns,
            Some(header.timescale_exponent),
            0,
            0,
            timescale_str,
            String::new(),
            Vec::new(),
            backing,
            scopes,
        ));
    }

    // -- clock + reset re-derivation ---------------------------------------
    // Mirrors the VCD streaming path's detection (extract.rs detect_clock):
    // candidates are 1-bit signals whose bracket-stripped name contains
    // "clk", sorted by (scope depth, name). The reset comes from the one
    // reset rule in `crate::reset`.
    let mut clock_candidates: Vec<usize> = Vec::new();
    for (i, s) in signals.iter().enumerate() {
        if s.width == 1 && !is_real_vec[i] {
            let stripped = s.name.split('[').next().unwrap_or(&s.name).to_lowercase();
            if stripped.contains("clk") {
                clock_candidates.push(i);
            }
        }
    }
    let by_depth_then_name = |a: &usize, b: &usize| {
        let da = signals[*a].name.matches('.').count();
        let db = signals[*b].name.matches('.').count();
        da.cmp(&db).then(signals[*a].name.cmp(&signals[*b].name))
    };
    clock_candidates.sort_by(by_depth_then_name);
    let reset_index = crate::reset::candidate(&signals, None);

    // one batched read for every candidate signal
    let mut probe_handles: Vec<usize> = Vec::new();
    for &i in clock_candidates.iter().chain(reset_index.iter()) {
        probe_handles.push(handles[i]);
    }
    probe_handles.sort_unstable();
    probe_handles.dedup();
    let probe_data =
        FstBacking::read_many(&mut reader, &probe_handles).map_err(StoreLoadError::Unreadable)?;
    let empty: Vec<(u64, String)> = Vec::new();
    let trans_of = |var_idx: usize| -> &Vec<(u64, String)> {
        probe_data.get(&handles[var_idx]).unwrap_or(&empty)
    };

    // first two rising edges per clock candidate -> (period, first_rise)
    let rises = |transitions: &[(u64, String)]| -> (Option<u64>, Option<u64>) {
        let rises = crate::clock::rising_ticks(transitions);
        (rises.first().copied(), rises.get(1).copied())
    };

    // clock table, deduplicated by (period, phase) like the builder
    let mut clock_table: Vec<ClockEntry> = Vec::new();
    let mut primary_clock: Option<(u64, u64, String)> = None; // period, first_rise, name
    for &ci in &clock_candidates {
        let (first, second) = rises(trans_of(ci));
        if primary_clock.is_none() {
            if let (Some(f), Some(s)) = (first, second) {
                if s > f {
                    primary_clock = Some((s - f, f, signals[ci].name.clone()));
                }
            }
        }
        if let (Some(f), Some(s)) = (first, second) {
            if s > f {
                let period = s - f;
                let phase = f % period;
                let dup = clock_table
                    .iter()
                    .any(|e| e.period == period && e.first_rise % e.period == phase);
                if !dup {
                    clock_table.push(ClockEntry {
                        period,
                        first_rise: f,
                        id: signals[ci].name.clone(),
                    });
                }
            }
        }
    }
    let (clock_period_ticks, first_rise_tick, clock_id) = match primary_clock {
        Some((p, f, name)) => (p, f, name),
        None => (
            0,
            0,
            clock_candidates
                .first()
                .map_or(String::new(), |&i| signals[i].name.clone()),
        ),
    };
    // Seed the decode memo with the clock/reset probe results — sync-mode
    // queries re-read those signals immediately (reset rebasing) and must
    // not pay a second file pass for them.
    let mut memo: FxHashMap<usize, std::sync::Arc<Vec<(u64, String)>>> = FxHashMap::default();
    for (h, list) in probe_data {
        memo.insert(h, std::sync::Arc::new(list));
    }

    let backing = FstBacking {
        reader: Mutex::new(reader),
        handles,
        is_real: is_real_vec,
        is_real_by_handle,
        memo: Mutex::new(memo),
        prefix: Mutex::new(None),
        windows_from_tick_zero,
    };

    let mut cache = ColumnCache::new_fst_backed(
        signals,
        sim_end_tick,
        ticks_to_ns,
        Some(header.timescale_exponent),
        clock_period_ticks,
        first_rise_tick,
        timescale_str,
        clock_id,
        clock_table,
        backing,
        scopes,
    );
    if reset_index.is_some() {
        cache.set_reset(reset_index, false);
    }
    Ok(cache)
}

// ---------------------------------------------------------------- writing

const NO_GROUP: u32 = u32::MAX;
/// A declared identifier `--scope` leaves out: its value changes are skipped
/// without being counted.
const OUT_OF_SCOPE_GROUP: u32 = u32::MAX - 1;
const MAX_DENSE_IDS: usize = 1_000_000;

fn decode_canonical_numeric_id(id: &[u8]) -> Option<usize> {
    if id.is_empty() || (id.len() > 1 && id.last() == Some(&b'!')) {
        return None;
    }
    let mut value = 0usize;
    let mut place = 1usize;
    for &byte in id {
        let digit = byte.checked_sub(b'!')? as usize;
        if digit >= 94 {
            return None;
        }
        value = value.checked_add(digit.checked_mul(place)?)?;
        place = place.checked_mul(94)?;
    }
    Some(value)
}

/// Dense ID lookup retained for scanner attribution benchmarks.
pub struct VcdIdLookup {
    single: [u32; 256],
    dense: Vec<u32>,
    fallback: FxHashMap<Vec<u8>, u32>,
}

impl VcdIdLookup {
    pub fn new<'a>(ids: impl Iterator<Item = &'a str>) -> Self {
        let codes: FxHashSet<usize> = ids
            .filter_map(|id| {
                let bytes = id.as_bytes();
                if bytes.len() > 1 {
                    decode_canonical_numeric_id(bytes)
                } else {
                    None
                }
            })
            .collect();
        let dense_len = codes
            .iter()
            .max()
            .and_then(|code| code.checked_add(1))
            .filter(|&len| {
                len <= MAX_DENSE_IDS && len <= 4096usize.max(codes.len().saturating_mul(4))
            })
            .unwrap_or(0);
        Self {
            single: [NO_GROUP; 256],
            dense: vec![NO_GROUP; dense_len],
            fallback: FxHashMap::default(),
        }
    }

    #[inline(always)]
    pub fn resolve(&self, id: &[u8]) -> Option<u32> {
        if id.len() == 1 {
            return (self.single[id[0] as usize] != NO_GROUP)
                .then_some(self.single[id[0] as usize]);
        }
        if let Some(group) = decode_canonical_numeric_id(id)
            .and_then(|code| self.dense.get(code))
            .copied()
            .filter(|&group| group != NO_GROUP)
        {
            return Some(group);
        }
        self.fallback.get(id).copied()
    }

    pub fn insert(&mut self, id: &str, group: u32) {
        let bytes = id.as_bytes();
        if bytes.len() == 1 {
            self.single[bytes[0] as usize] = group;
        } else if let Some(slot) =
            decode_canonical_numeric_id(bytes).and_then(|code| self.dense.get_mut(code))
        {
            *slot = group;
        } else {
            self.fallback.insert(bytes.to_vec(), group);
        }
    }
}

/// Flush the fst-writer signal buffer to disk once it grows past this size.
/// Bounds memory on huge streams (replaces CacheBuilder temp-file spilling);
/// small traces stay single-section, which keeps windowed reads cheap.
const FST_FLUSH_THRESHOLD: usize = 256 << 20;
/// Header version suffix of stores whose later sections list only ticks after
/// their start, which `fst-reader` needs to read their frames.
const UPSTREAM_SECTIONS_MARKER: &str = "upstream-sections";
const SERIAL_VCD_CHUNK_TARGET: usize = 4 << 20;
pub const PARALLEL_VCD_CHUNK_TARGET: usize = 4 << 20;
pub const PARALLEL_FST_SECTION_TARGET: usize = 128 << 20;

fn var_type_of(vt: &str) -> fst_writer::FstVarType {
    use fst_writer::FstVarType as W;
    match vt {
        "reg" => W::Reg,
        "integer" => W::Integer,
        "parameter" => W::Parameter,
        "real" => W::Real,
        "realtime" => W::RealTime,
        "time" => W::Time,
        "logic" => W::Logic,
        "bit" => W::Bit,
        "supply0" => W::Supply0,
        "supply1" => W::Supply1,
        "tri" => W::Tri,
        "triand" => W::TriAnd,
        "trior" => W::TriOr,
        "trireg" => W::TriReg,
        "tri0" => W::Tri0,
        "tri1" => W::Tri1,
        "wand" => W::Wand,
        "wor" => W::Wor,
        "event" => W::Event,
        "port" => W::Port,
        "int" => W::Int,
        _ => W::Wire,
    }
}

/// Canonicalize a VCD bit-vector value to exactly `width` lowercase chars in
/// `out` (fst-writer panics on over-wide values and self-extends short ones,
/// but VCD extension rules for x/z need to be ours). Returns true when the
/// value arrived wider than the declared width (simulator dialect quirk;
/// least-significant bits are kept, matching GTKWave).
fn canon_bits_into(bits: &[u8], width: usize, out: &mut Vec<u8>) -> bool {
    out.clear();
    canon_bits_append(bits, width, out)
}

fn canon_bits_append(bits: &[u8], width: usize, out: &mut Vec<u8>) -> bool {
    let len = bits.len();
    if len < width {
        let fill = match bits.first().copied().unwrap_or(b'0').to_ascii_lowercase() {
            b'x' => b'x',
            b'z' => b'z',
            _ => b'0',
        };
        out.resize(out.len() + width - len, fill);
    }
    let src = if len > width {
        &bits[len - width..]
    } else {
        bits
    };
    out.extend(src.iter().map(|b| b.to_ascii_lowercase()));
    len > width
}

fn try_pack_binary_bits_append(bits: &[u8], width: usize, out: &mut Vec<u8>) -> Option<bool> {
    let len = bits.len();
    let src = if len > width {
        &bits[len - width..]
    } else {
        bits
    };
    let bit_offset = width - src.len();
    let output_start = out.len();
    out.resize(output_start + width.div_ceil(8), 0);
    for (chunk_index, chunk) in src.chunks(8).enumerate() {
        let packed = if let Ok(eight) = <[u8; 8]>::try_from(chunk) {
            let word = u64::from_le_bytes(eight);
            if word & 0xfefefefefefefefe != 0x3030303030303030 {
                out.truncate(output_start);
                return None;
            }
            (((word & 0x0101010101010101).wrapping_mul(0x8040201008040201)) >> 56) as u8
        } else {
            let mut packed = 0u8;
            for value in chunk {
                if !matches!(value, b'0' | b'1') {
                    out.truncate(output_start);
                    return None;
                }
                packed = (packed << 1) | (value - b'0');
            }
            packed << (8 - chunk.len())
        };
        let destination_bit = bit_offset + chunk_index * 8;
        let destination_byte = output_start + destination_bit / 8;
        let shift = destination_bit & 7;
        out[destination_byte] |= packed >> shift;
        if shift != 0 && destination_byte + 1 < out.len() {
            out[destination_byte + 1] |= packed << (8 - shift);
        }
    }
    Some(len > width)
}

fn unpack_binary_bits_into(bytes: &[u8], out: &mut [u8]) {
    for (index, output) in out.iter_mut().enumerate() {
        let bit = (bytes[index / 8] >> (7 - (index & 7))) & 1;
        *output = b'0' + bit;
    }
}

/// Emit scope transitions between two hierarchical paths: pop to the common
/// prefix, then push the new scopes. Preserving VCD declaration order means a
/// re-entered scope becomes a duplicate FST scope entry — exactly what
/// GTKWave's vcd2fst produces, and what keeps the signal directory order
/// identical to the .bwave backend's.
fn transition_scopes<W: std::io::Write + std::io::Seek>(
    hw: &mut fst_writer::FstHeaderWriter<W>,
    current: &mut Vec<String>,
    target: &[&str],
) -> Result<(), String> {
    let common = current
        .iter()
        .zip(target.iter())
        .take_while(|(a, b)| a.as_str() == **b)
        .count();
    while current.len() > common {
        hw.up_scope().map_err(|e| format!("fst up_scope: {e}"))?;
        current.pop();
    }
    for name in &target[common..] {
        hw.scope(*name, "", fst_writer::FstScopeType::Module)
            .map_err(|e| format!("fst scope '{name}': {e}"))?;
        current.push((*name).to_string());
    }
    Ok(())
}

#[derive(Clone, Copy)]
struct GroupMeta {
    fst_id: fst_writer::FstSignalId,
    width: u32,
    is_real: bool,
    frame_offset: usize,
}

#[derive(Clone)]
struct SignalSchema {
    single_char_idx: [u32; 256],
    two_char_idx: Option<Box<[u32]>>,
    three_char_idx: Option<Box<[u32]>>,
    multi_char_idx: FxHashMap<Vec<u8>, u32>,
    groups: Vec<GroupMeta>,
}

const VCD_ID_ALPHABET: usize = 94;

#[inline(always)]
fn dense_vcd_id_index(id: &[u8], expected_len: usize) -> Option<usize> {
    if id.len() != expected_len {
        return None;
    }
    let mut index = 0usize;
    for byte in id {
        if !(b'!'..=b'~').contains(byte) {
            return None;
        }
        index = index * VCD_ID_ALPHABET + (byte - b'!') as usize;
    }
    Some(index)
}

impl SignalSchema {
    #[inline(always)]
    fn lookup_group(&self, id: &[u8]) -> u32 {
        match id.len() {
            1 => self.single_char_idx[id[0] as usize],
            2 => dense_vcd_id_index(id, 2)
                .and_then(|index| self.two_char_idx.as_ref().map(|table| table[index]))
                .unwrap_or_else(|| self.multi_char_idx.get(id).copied().unwrap_or(NO_GROUP)),
            3 => dense_vcd_id_index(id, 3)
                .and_then(|index| self.three_char_idx.as_ref().map(|table| table[index]))
                .unwrap_or_else(|| self.multi_char_idx.get(id).copied().unwrap_or(NO_GROUP)),
            _ => self.multi_char_idx.get(id).copied().unwrap_or(NO_GROUP),
        }
    }

    /// Store `group` for `id` in the slot `lookup_group` reads.
    fn insert_id(&mut self, id: &[u8], group: u32) {
        match id.len() {
            1 => self.single_char_idx[id[0] as usize] = group,
            2 => match (dense_vcd_id_index(id, 2), self.two_char_idx.as_mut()) {
                (Some(index), Some(table)) => table[index] = group,
                _ => {
                    self.multi_char_idx.insert(id.to_vec(), group);
                }
            },
            3 => match (dense_vcd_id_index(id, 3), self.three_char_idx.as_mut()) {
                (Some(index), Some(table)) => table[index] = group,
                _ => {
                    self.multi_char_idx.insert(id.to_vec(), group);
                }
            },
            _ => {
                self.multi_char_idx.insert(id.to_vec(), group);
            }
        }
    }
}

/// Split a `b`/`B`/`r`/`R` line into its value text and identifier: the
/// separator is the first space or tab, and one more space or tab may follow.
#[inline(always)]
fn vector_value_and_id(line: &[u8]) -> Option<(&[u8], &[u8])> {
    let separator = memchr2(b' ', b'\t', line)?;
    let id_start = if separator + 1 < line.len() && matches!(line[separator + 1], b' ' | b'\t') {
        separator + 2
    } else {
        separator + 1
    };
    Some((&line[1..separator], &line[id_start..]))
}

struct ConversionState {
    current_tick: u64,
    last_written_time: u64,
    any_time_written: bool,
    in_dumpoff: bool,
    in_comment: bool,
    skipped: SkippedValueChanges,
    val_buf: Vec<u8>,
    overwide_values: u64,
    write_error: Option<String>,
    frame: Vec<u8>,
}

struct IrTimestamp {
    tick: u64,
}

struct ChunkSignalChain {
    signal: u32,
    prefix_last: u32,
    enabled_last: u32,
}

struct ChunkEvents {
    sequence: u64,
    chunk_count: u64,
    input_bytes: usize,
    fst_stream_bytes: usize,
    changes: Vec<fst_writer::FstSignalRecord>,
    fragments: Vec<fst_writer::FstSignalFragment>,
    recycle_fragments: Vec<fst_writer::FstSignalFragment>,
    recycle_raw_ranges: Vec<(u32, u32)>,
    chains: Vec<ChunkSignalChain>,
    timestamps: Vec<IrTimestamp>,
    values: Vec<u8>,
    prefix_overwide_values: u64,
    enabled_overwide_values: u64,
    max_timestamp: Option<u64>,
    final_dump_enabled: Option<bool>,
    /// Skipped lines read before this chunk knew whether it started inside a
    /// `$comment` block; counted only when it did not.
    prefix_skipped: SkippedValueChanges,
    skipped: SkippedValueChanges,
    final_in_comment: Option<bool>,
    recycle_chain_slots: Vec<u32>,
    #[cfg(feature = "profile")]
    input_event_count: usize,
    #[cfg(feature = "profile")]
    parse_cpu_seconds: f64,
    #[cfg(feature = "profile")]
    parse_wall_seconds: f64,
    #[cfg(feature = "profile")]
    recycled_capacity_bytes: usize,
    #[cfg(feature = "profile")]
    newly_allocated_capacity_bytes: usize,
}

struct ChunkBuffers {
    changes: Vec<fst_writer::FstSignalRecord>,
    fragments: Vec<fst_writer::FstSignalFragment>,
    fragment_pool: Vec<fst_writer::FstSignalFragment>,
    chains: Vec<ChunkSignalChain>,
    timestamps: Vec<IrTimestamp>,
    values: Vec<u8>,
    chain_slots: Vec<u32>,
    raw_ranges: Vec<(u32, u32)>,
}

impl ChunkBuffers {
    fn new(input_bytes: usize, fragment_mode: bool) -> Self {
        Self {
            changes: Vec::with_capacity(if fragment_mode { 0 } else { input_bytes / 12 }),
            fragments: Vec::new(),
            fragment_pool: Vec::new(),
            chains: Vec::new(),
            timestamps: Vec::with_capacity(input_bytes / 256),
            values: Vec::with_capacity(input_bytes / 4),
            chain_slots: Vec::new(),
            raw_ranges: Vec::new(),
        }
    }

    fn clear(&mut self) {
        self.changes.clear();
        self.chains.clear();
        self.timestamps.clear();
        self.values.clear();
        self.raw_ranges.clear();
    }

    #[cfg(feature = "profile")]
    fn vector_capacity_bytes(&self) -> usize {
        self.changes.capacity() * std::mem::size_of::<fst_writer::FstSignalRecord>()
            + self.fragments.capacity() * std::mem::size_of::<fst_writer::FstSignalFragment>()
            + self
                .fragments
                .iter()
                .map(fst_writer::FstSignalFragment::tail_capacity_bytes)
                .sum::<usize>()
            + self.fragment_pool.capacity() * std::mem::size_of::<fst_writer::FstSignalFragment>()
            + self
                .fragment_pool
                .iter()
                .map(fst_writer::FstSignalFragment::tail_capacity_bytes)
                .sum::<usize>()
            + self.chains.capacity() * std::mem::size_of::<ChunkSignalChain>()
            + self.timestamps.capacity() * std::mem::size_of::<IrTimestamp>()
            + self.values.capacity()
            + self.chain_slots.capacity() * std::mem::size_of::<u32>()
            + self.raw_ranges.capacity() * std::mem::size_of::<(u32, u32)>()
    }
}

struct EncodeSectionStart {
    sequence: u64,
    incoming_frame: Vec<u8>,
    incoming_tick: u64,
    incoming_time_seen: bool,
    incoming_dumpoff: bool,
    first_file_section: bool,
}

enum EncodeMessage {
    Start(EncodeSectionStart),
    Chunk(ChunkEvents),
    Finish,
}

struct EncodedChunk {
    sequence: u64,
    section: fst_writer::EncodedFstSection,
    #[cfg(feature = "profile")]
    encode_seconds: f64,
    #[cfg(feature = "profile")]
    pack_cpu_seconds: f64,
    #[cfg(feature = "profile")]
    compression_seconds: f64,
    #[cfg(feature = "profile")]
    compression_cpu_seconds: f64,
    #[cfg(feature = "profile")]
    packer_input_bytes: usize,
    #[cfg(feature = "profile")]
    packer_worker_cpu_seconds: Vec<f64>,
    #[cfg(feature = "profile")]
    recycled_capacity_bytes: usize,
    #[cfg(feature = "profile")]
    newly_allocated_capacity_bytes: usize,
    #[cfg(feature = "profile")]
    arena_to_packer_copied_bytes: usize,
}

struct EncodeTimings {
    #[cfg(feature = "profile")]
    encode_seconds: f64,
    #[cfg(feature = "profile")]
    write_seconds: f64,
    #[cfg(feature = "profile")]
    pack_cpu_seconds: f64,
    #[cfg(feature = "profile")]
    compression_seconds: f64,
    #[cfg(feature = "profile")]
    compression_cpu_seconds: f64,
    #[cfg(feature = "profile")]
    assembler_cpu_seconds: f64,
    #[cfg(feature = "profile")]
    packer_input_bytes: usize,
    #[cfg(feature = "profile")]
    packer_worker_cpu_seconds: Vec<f64>,
    #[cfg(feature = "profile")]
    recycled_capacity_bytes: usize,
    #[cfg(feature = "profile")]
    newly_allocated_capacity_bytes: usize,
    #[cfg(feature = "profile")]
    arena_to_packer_copied_bytes: usize,
}

struct ActiveSectionEncoder {
    sequence: u64,
    encoder: fst_writer::FstSignalChainEncoder,
    current_dump_enabled: bool,
    current_tick: u64,
    time_seen: bool,
    encode_seconds: f64,
}

#[cfg(feature = "profile")]
#[derive(Default)]
struct ParallelProfile {
    reader_seconds: f64,
    reader_cpu_seconds: f64,
    dispatcher_cpu_seconds: f64,
    parse_seconds: f64,
    parse_cpu_seconds: f64,
    reconcile_seconds: f64,
    coordinator_cpu_seconds: f64,
    encode_seconds: f64,
    pack_cpu_seconds: f64,
    compression_seconds: f64,
    compression_cpu_seconds: f64,
    write_seconds: f64,
    assembler_cpu_seconds: f64,
    input_bytes: usize,
    representation_bytes: usize,
    peak_batch_representation_bytes: usize,
    event_count: usize,
    retained_event_count: usize,
    value_arena_bytes: usize,
    touched_signal_chains: usize,
    packer_input_bytes: usize,
    packer_worker_cpu_seconds: Vec<f64>,
    encoder_queue_block_seconds: f64,
    encoder_queue_high_water: usize,
    recycled_capacity_bytes: usize,
    newly_allocated_capacity_bytes: usize,
    arena_to_packer_copied_bytes: usize,
}

#[cfg(feature = "profile")]
impl ParallelProfile {
    fn record_queue(&mut self, metrics: (f64, usize)) {
        self.encoder_queue_block_seconds += metrics.0;
        self.encoder_queue_high_water = self.encoder_queue_high_water.max(metrics.1);
    }

    fn record_packer_workers(&mut self, cpu_seconds: &[f64]) {
        self.packer_worker_cpu_seconds.resize(
            self.packer_worker_cpu_seconds.len().max(cpu_seconds.len()),
            0.0,
        );
        for (total, section) in self.packer_worker_cpu_seconds.iter_mut().zip(cpu_seconds) {
            *total += section;
        }
    }
}

#[cfg(feature = "profile")]
fn chunk_representation_bytes(ir: &ChunkEvents) -> usize {
    ir.changes.len() * std::mem::size_of::<fst_writer::FstSignalRecord>()
        + ir.fragments
            .iter()
            .map(fst_writer::FstSignalFragment::representation_bytes)
            .sum::<usize>()
        + ir.chains.len() * std::mem::size_of::<ChunkSignalChain>()
        + ir.timestamps.len() * std::mem::size_of::<IrTimestamp>()
        + ir.values.len()
        + ir.recycle_raw_ranges.len() * std::mem::size_of::<(u32, u32)>()
}

struct ChunkParser<'a> {
    schema: &'a SignalSchema,
    chunk_bytes: &'a [u8],
    ir: ChunkEvents,
    chain_slots: Vec<u32>,
    fragment_pool: Vec<fst_writer::FstSignalFragment>,
    fragment_raw_ranges: Vec<(u32, u32)>,
    fragment_mode: bool,
    local_dump_enabled: Option<bool>,
    /// Whether the line being read is inside a `$comment` block; `None`
    /// until this chunk's lines settle it.
    local_comment: Option<bool>,
    first_comment_end: usize,
    last_timestamp: Option<u64>,
    current_time_ordinal: u32,
}

impl<'a> ChunkParser<'a> {
    fn new(schema: &'a SignalSchema, chunk: &'a VcdChunk, recycled: Option<ChunkBuffers>) -> Self {
        #[cfg(feature = "profile")]
        let was_recycled = recycled.is_some();
        let fragment_mode = chunk.bytes.first() == Some(&b'#')
            && memmem::find(&chunk.bytes, b"$dumpoff").is_none()
            && memmem::find(&chunk.bytes, b"$dumpon").is_none();
        let mut buffers =
            recycled.unwrap_or_else(|| ChunkBuffers::new(chunk.bytes.len(), fragment_mode));
        buffers.clear();
        buffers.fragment_pool.append(&mut buffers.fragments);
        if buffers.chain_slots.len() != schema.groups.len() {
            buffers.chain_slots = vec![u32::MAX; schema.groups.len()];
        }
        #[cfg(feature = "profile")]
        let initial_capacity = buffers.vector_capacity_bytes();
        Self {
            schema,
            chunk_bytes: &chunk.bytes,
            ir: ChunkEvents {
                sequence: chunk.sequence,
                chunk_count: 1,
                input_bytes: chunk.bytes.len(),
                fst_stream_bytes: 0,
                changes: buffers.changes,
                fragments: buffers.fragments,
                recycle_fragments: Vec::new(),
                recycle_raw_ranges: Vec::new(),
                chains: buffers.chains,
                timestamps: buffers.timestamps,
                values: buffers.values,
                prefix_overwide_values: 0,
                enabled_overwide_values: 0,
                max_timestamp: None,
                final_dump_enabled: None,
                prefix_skipped: SkippedValueChanges::default(),
                skipped: SkippedValueChanges::default(),
                final_in_comment: None,
                recycle_chain_slots: Vec::new(),
                #[cfg(feature = "profile")]
                input_event_count: 0,
                #[cfg(feature = "profile")]
                parse_cpu_seconds: 0.0,
                #[cfg(feature = "profile")]
                parse_wall_seconds: 0.0,
                #[cfg(feature = "profile")]
                recycled_capacity_bytes: if was_recycled { initial_capacity } else { 0 },
                #[cfg(feature = "profile")]
                newly_allocated_capacity_bytes: if was_recycled { 0 } else { initial_capacity },
            },
            chain_slots: buffers.chain_slots,
            fragment_pool: buffers.fragment_pool,
            fragment_raw_ranges: buffers.raw_ranges,
            fragment_mode,
            local_dump_enabled: None,
            local_comment: None,
            first_comment_end: find_standalone_end(&chunk.bytes).unwrap_or(usize::MAX),
            last_timestamp: None,
            current_time_ordinal: fst_writer::FST_FRAME_TIME_INDEX,
        }
    }

    fn parse(mut self, chunk: &VcdChunk) -> Result<ChunkEvents, VcdParseError> {
        #[cfg(feature = "profile")]
        let cpu_started = thread_cpu_seconds();
        #[cfg(feature = "profile")]
        let wall_started = Instant::now();
        let mut start = 0;
        while let Some(relative) = memchr(b'\n', &chunk.bytes[start..]) {
            let line_end = start + relative;
            self.parse_line_ending_at(chunk, start, line_end)?;
            start = line_end + 1;
        }
        if start < chunk.bytes.len() {
            self.ir.skipped.unterminated_final_line = Some(chunk.start_offset + start as u64);
            self.parse_line_ending_at(chunk, start, chunk.bytes.len())?;
        }
        self.ir.final_in_comment = self.local_comment;
        #[cfg(feature = "profile")]
        {
            self.ir.parse_cpu_seconds = thread_cpu_seconds() - cpu_started;
            self.ir.parse_wall_seconds = wall_started.elapsed().as_secs_f64();
            let final_capacity = self.ir.changes.capacity()
                * std::mem::size_of::<fst_writer::FstSignalRecord>()
                + self.ir.fragments.capacity()
                    * std::mem::size_of::<fst_writer::FstSignalFragment>()
                + self
                    .ir
                    .fragments
                    .iter()
                    .map(fst_writer::FstSignalFragment::tail_capacity_bytes)
                    .sum::<usize>()
                + self.fragment_pool.capacity()
                    * std::mem::size_of::<fst_writer::FstSignalFragment>()
                + self
                    .fragment_pool
                    .iter()
                    .map(fst_writer::FstSignalFragment::tail_capacity_bytes)
                    .sum::<usize>()
                + self.ir.chains.capacity() * std::mem::size_of::<ChunkSignalChain>()
                + self.ir.timestamps.capacity() * std::mem::size_of::<IrTimestamp>()
                + self.ir.values.capacity()
                + self.chain_slots.capacity() * std::mem::size_of::<u32>()
                + self.fragment_raw_ranges.capacity() * std::mem::size_of::<(u32, u32)>();
            let initial_capacity =
                self.ir.recycled_capacity_bytes + self.ir.newly_allocated_capacity_bytes;
            self.ir.newly_allocated_capacity_bytes +=
                final_capacity.saturating_sub(initial_capacity);
        }
        for chain in &self.ir.chains {
            self.chain_slots[chain.signal as usize] = u32::MAX;
        }
        self.ir.recycle_fragments = self.fragment_pool;
        self.ir.recycle_raw_ranges = self.fragment_raw_ranges;
        self.ir.recycle_chain_slots = self.chain_slots;
        Ok(self.ir)
    }

    fn parse_line_ending_at(
        &mut self,
        chunk: &VcdChunk,
        start: usize,
        mut end: usize,
    ) -> Result<(), VcdParseError> {
        if end > start && chunk.bytes[end - 1] == b'\r' {
            end -= 1;
        }
        if end > start {
            let line = &chunk.bytes[start..end];
            self.parse_line(line, chunk.start_offset + start as u64)?;
            self.local_comment = match self.local_comment {
                Some(inside) => Some(body_comment_continues(line, inside)),
                None if self.first_comment_end < end => Some(false),
                None if line.starts_with(b"$comment") => Some(true),
                None => None,
            };
        }
        Ok(())
    }

    /// Record an unusable value-change line unless it is comment text.
    fn skip_line(&mut self, record: impl FnOnce(&mut SkippedValueChanges)) {
        match self.local_comment {
            Some(false) => record(&mut self.ir.skipped),
            None => record(&mut self.ir.prefix_skipped),
            Some(true) => {}
        }
    }

    fn parse_line(&mut self, line: &[u8], input_offset: u64) -> Result<(), VcdParseError> {
        match line[0] {
            b'#' => {
                let tick = parse_timestamp(line, input_offset)?;
                self.ir.max_timestamp =
                    Some(self.ir.max_timestamp.map_or(tick, |old| old.max(tick)));
                self.push_timestamp(tick)?;
            }
            b'0' | b'1' | b'x' | b'z' | b'X' | b'Z' => {
                let value = [line[0].to_ascii_lowercase()];
                self.push_change(&line[1..], &value, true, input_offset)?;
            }
            b'b' | b'B' | b'r' | b'R' => self.parse_vector(line, input_offset)?,
            b'$' if line.starts_with(b"$dumpoff") => {
                self.local_dump_enabled = Some(false);
                self.ir.final_dump_enabled = Some(false);
            }
            b'$' if line.starts_with(b"$dumpon") => {
                self.local_dump_enabled = Some(true);
                self.ir.final_dump_enabled = Some(true);
            }
            b'$' if line.starts_with(b"$enddefinitions") => {
                return Err(VcdParseError::SecondHeader {
                    offset: input_offset,
                });
            }
            _ => {}
        }
        Ok(())
    }

    fn push_timestamp(&mut self, tick: u64) -> Result<(), VcdParseError> {
        let payload =
            u32::try_from(self.ir.timestamps.len()).map_err(|_| VcdParseError::Worker {
                message: "chunk timestamp table exceeds u32".to_string(),
            })?;
        self.ir.timestamps.push(IrTimestamp { tick });
        self.current_time_ordinal = payload;
        let delta = self
            .last_timestamp
            .map_or(tick, |previous| tick.saturating_sub(previous));
        self.last_timestamp = Some(self.last_timestamp.map_or(tick, |old| old.max(tick)));
        self.ir.fst_stream_bytes += encoded_varint_len(delta);
        Ok(())
    }

    fn parse_vector(&mut self, line: &[u8], line_offset: u64) -> Result<(), VcdParseError> {
        let Some((value, id)) = vector_value_and_id(line) else {
            self.skip_line(|skipped| skipped.skip_malformed(line_offset));
            return Ok(());
        };
        self.push_change(id, value, false, line_offset)
    }

    fn push_change(
        &mut self,
        id: &[u8],
        raw: &[u8],
        ready: bool,
        line_offset: u64,
    ) -> Result<(), VcdParseError> {
        let group = self.schema.lookup_group(id);
        if group >= OUT_OF_SCOPE_GROUP {
            if group == NO_GROUP {
                self.skip_line(|skipped| skipped.skip_unresolved(id, line_offset));
            }
            return Ok(());
        }
        let meta = self.schema.groups[group as usize];
        #[cfg(feature = "profile")]
        {
            self.ir.input_event_count += 1;
        }
        if self.fragment_mode && ready {
            let slot = self.chain_slots[group as usize];
            if slot != u32::MAX
                && self.ir.fragments[slot as usize].last_inline_value() == Some(raw[0])
            {
                return Ok(());
            }
        }
        if self.fragment_mode && !ready {
            let slot = self.chain_slots[group as usize];
            if slot != u32::MAX {
                let (start, len) = self.fragment_raw_ranges[slot as usize];
                if start != u32::MAX
                    && raw == &self.chunk_bytes[start as usize..(start + len) as usize]
                {
                    return Ok(());
                }
            }
        }
        let dump_state = match self.local_dump_enabled {
            None => fst_writer::FstDumpState::Prefix,
            Some(true) => fst_writer::FstDumpState::Enabled,
            Some(false) => fst_writer::FstDumpState::Suppressed,
        };
        if ready && meta.width == 1 && !meta.is_real {
            self.ir.fst_stream_bytes += 1;
            let change = fst_writer::FstSignalRecord::inline(
                group,
                self.current_time_ordinal,
                raw[0],
                dump_state,
            )
            .map_err(|error| worker_error(self.ir.sequence, error))?;
            self.push_record(change, 1)?;
            self.forget_raw_value(group);
            return Ok(());
        }
        let start = u32::try_from(self.ir.values.len()).map_err(|_| VcdParseError::Worker {
            message: "chunk value arena exceeds u32".to_string(),
        })?;
        let (packed_binary, overwide) = if meta.is_real {
            let value = std::str::from_utf8(raw)
                .ok()
                .and_then(|text| text.parse::<f64>().ok())
                .unwrap_or(f64::NAN);
            self.ir.values.extend_from_slice(&value.to_le_bytes());
            (false, false)
        } else if let Some(overwide) =
            try_pack_binary_bits_append(raw, meta.width as usize, &mut self.ir.values)
        {
            (true, overwide)
        } else {
            (
                false,
                canon_bits_append(raw, meta.width as usize, &mut self.ir.values),
            )
        };
        if overwide {
            match self.local_dump_enabled {
                None => self.ir.prefix_overwide_values += 1,
                Some(true) => self.ir.enabled_overwide_values += 1,
                Some(false) => {}
            }
        }
        let value_bytes = self.ir.values.len() - start as usize;
        self.ir.fst_stream_bytes += 1 + value_bytes;
        let change = if packed_binary {
            fst_writer::FstSignalRecord::packed_binary(
                group,
                self.current_time_ordinal,
                start,
                dump_state,
            )
        } else {
            fst_writer::FstSignalRecord::arena(group, self.current_time_ordinal, start, dump_state)
        }
        .map_err(|error| worker_error(self.ir.sequence, error))?;
        self.push_record(change, if meta.is_real { 8 } else { meta.width as usize })?;
        if ready {
            self.forget_raw_value(group);
        }
        if self.fragment_mode && !ready {
            let slot = self.chain_slots[group as usize] as usize;
            let start =
                u32::try_from(raw.as_ptr() as usize - self.chunk_bytes.as_ptr() as usize)
                    .map_err(|_| worker_error(self.ir.sequence, "chunk raw offset exceeds u32"))?;
            let len = u32::try_from(raw.len())
                .map_err(|_| worker_error(self.ir.sequence, "chunk raw value exceeds u32"))?;
            if slot == self.fragment_raw_ranges.len() {
                self.fragment_raw_ranges.push((start, len));
            } else {
                self.fragment_raw_ranges[slot] = (start, len);
            }
        }
        Ok(())
    }

    /// A scalar-form change makes the cached vector-form text stale.
    fn forget_raw_value(&mut self, group: u32) {
        if self.fragment_mode {
            let slot = self.chain_slots[group as usize] as usize;
            self.fragment_raw_ranges[slot] = (u32::MAX, 0);
        }
    }

    #[inline(always)]
    fn push_record(
        &mut self,
        change: fst_writer::FstSignalRecord,
        width: usize,
    ) -> Result<(), VcdParseError> {
        if self.fragment_mode {
            let signal = change.signal();
            let slot = self.chain_slots[signal as usize];
            if slot != u32::MAX {
                self.ir.fragments[slot as usize]
                    .push(change, width, &self.ir.values)
                    .map_err(|error| worker_error(self.ir.sequence, error))?;
                return Ok(());
            }
            self.chain_slots[signal as usize] = u32::try_from(self.ir.fragments.len())
                .map_err(|_| worker_error(self.ir.sequence, "chunk fragment table exceeds u32"))?;
            let mut fragment = self.fragment_pool.pop().unwrap_or_default();
            fragment.reset(change);
            self.ir.fragments.push(fragment);
            self.fragment_raw_ranges.push((u32::MAX, 0));
            return Ok(());
        }
        let record = u32::try_from(self.ir.changes.len()).map_err(|_| VcdParseError::Worker {
            message: "chunk change table exceeds u32".to_string(),
        })?;
        let signal = change.signal();
        self.ir.changes.push(change);
        let slot = self.chain_slots[signal as usize];
        if slot != u32::MAX {
            let chain = &mut self.ir.chains[slot as usize];
            match change.dump_state() {
                fst_writer::FstDumpState::Prefix => chain.prefix_last = record,
                fst_writer::FstDumpState::Enabled => chain.enabled_last = record,
                fst_writer::FstDumpState::Suppressed => {}
            }
        } else {
            self.chain_slots[signal as usize] = u32::try_from(self.ir.chains.len())
                .map_err(|_| worker_error(self.ir.sequence, "chunk chain table exceeds u32"))?;
            self.ir.chains.push(ChunkSignalChain {
                signal,
                prefix_last: if change.dump_state() == fst_writer::FstDumpState::Prefix {
                    record
                } else {
                    fst_writer::FST_NO_CHANGE
                },
                enabled_last: if change.dump_state() == fst_writer::FstDumpState::Enabled {
                    record
                } else {
                    fst_writer::FST_NO_CHANGE
                },
            });
        }
        Ok(())
    }
}

impl ConversionState {
    fn new(frame_bytes: usize) -> Self {
        Self {
            current_tick: 0,
            last_written_time: 0,
            any_time_written: false,
            in_dumpoff: false,
            in_comment: false,
            skipped: SkippedValueChanges::default(),
            val_buf: Vec::with_capacity(256),
            overwide_values: 0,
            write_error: None,
            frame: vec![b'x'; frame_bytes],
        }
    }
}

fn invalid_timestamp(line: &[u8], offset: u64, reason: TimestampError) -> VcdParseError {
    VcdParseError::InvalidTimestamp {
        offset,
        text: String::from_utf8_lossy(line).into_owned(),
        reason,
    }
}

fn parse_timestamp(line: &[u8], offset: u64) -> Result<u64, VcdParseError> {
    let mut pos = 1;
    while pos < line.len() && matches!(line[pos], b' ' | b'\t') {
        pos += 1;
    }

    let digit_start = pos;
    let mut tick = 0u64;
    while pos < line.len() && line[pos].is_ascii_digit() {
        tick = tick
            .checked_mul(10)
            .and_then(|value| value.checked_add((line[pos] - b'0') as u64))
            .ok_or_else(|| invalid_timestamp(line, offset, TimestampError::Overflow))?;
        pos += 1;
    }
    if pos == digit_start {
        return Err(invalid_timestamp(
            line,
            offset,
            TimestampError::MissingDigits,
        ));
    }
    while pos < line.len() && matches!(line[pos], b' ' | b'\t') {
        pos += 1;
    }
    if pos != line.len() {
        return Err(invalid_timestamp(
            line,
            offset,
            TimestampError::TrailingCharacters,
        ));
    }
    Ok(tick)
}

fn encoded_varint_len(value: u64) -> usize {
    ((u64::BITS - value.leading_zeros()).max(1) as usize).div_ceil(7)
}

fn panic_message(payload: Box<dyn std::any::Any + Send>) -> String {
    if let Some(message) = payload.downcast_ref::<&str>() {
        (*message).to_string()
    } else if let Some(message) = payload.downcast_ref::<String>() {
        message.clone()
    } else {
        "worker panicked with a non-string payload".to_string()
    }
}

fn write_parallel_heartbeat(
    heartbeat_path: Option<&Path>,
    bytes: u64,
    tick: u64,
    last_heartbeat: &mut Instant,
) {
    if last_heartbeat.elapsed() < Duration::from_secs(5) {
        return;
    }
    if let Some(path) = heartbeat_path {
        if let Ok(mut file) = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(path)
        {
            let _ = writeln!(file, "bytes={bytes} tick={tick}");
        }
    }
    *last_heartbeat = Instant::now();
}

impl ActiveSectionEncoder {
    fn new(
        factory: &fst_writer::FstSectionEncoder,
        start: EncodeSectionStart,
    ) -> Result<Self, VcdParseError> {
        let started = Instant::now();
        let encoder = if start.first_file_section {
            factory.fresh_signal_chains()
        } else {
            factory.signal_chains_from_frame(&start.incoming_frame, start.incoming_tick)
        }
        .map_err(|error| worker_error(start.sequence, error))?;
        Ok(Self {
            sequence: start.sequence,
            encoder,
            current_dump_enabled: !start.incoming_dumpoff,
            current_tick: start.incoming_tick,
            time_seen: start.incoming_time_seen,
            encode_seconds: started.elapsed().as_secs_f64(),
        })
    }

    fn apply(&mut self, mut ir: ChunkEvents) -> Result<ChunkBuffers, VcdParseError> {
        let started = Instant::now();
        let incoming_time_index = self.encoder.current_time_index();
        let mut time_map = Vec::with_capacity(ir.timestamps.len());
        for timestamp in &ir.timestamps {
            if timestamp.tick > self.current_tick || !self.time_seen {
                let advanced = timestamp.tick > self.current_tick;
                self.current_tick = timestamp.tick;
                self.time_seen = true;
                if advanced {
                    self.encoder
                        .time_change(self.current_tick)
                        .map_err(|error| worker_error(self.sequence, error))?;
                }
            }
            time_map.push(self.encoder.current_time_index());
        }
        let time_map_is_affine = time_map.first() != Some(&fst_writer::FST_FRAME_TIME_INDEX)
            && time_map
                .windows(2)
                .all(|pair| pair[1] == pair[0].saturating_add(1));
        if ir.fragments.is_empty() {
            for change in &mut ir.changes {
                if change.dump_state() == fst_writer::FstDumpState::Prefix {
                    change.set_dump_state(if self.current_dump_enabled {
                        fst_writer::FstDumpState::Enabled
                    } else {
                        fst_writer::FstDumpState::Suppressed
                    });
                }
                let time_index = if change.time_index() == fst_writer::FST_FRAME_TIME_INDEX {
                    incoming_time_index
                } else {
                    *time_map.get(change.time_index() as usize).ok_or_else(|| {
                        worker_error(self.sequence, "change timestamp ordinal is out of bounds")
                    })?
                };
                change.set_time_index(time_index);
            }
            self.encoder
                .apply_signal_records(&ir.changes, &ir.values)
                .map_err(|error| worker_error(self.sequence, error))?;
        } else if self.current_dump_enabled {
            self.encoder
                .apply_signal_fragments(
                    &ir.fragments,
                    &ir.recycle_chain_slots,
                    &ir.values,
                    &time_map,
                    time_map_is_affine,
                )
                .map_err(|error| worker_error(self.sequence, error))?;
        }
        if let Some(enabled) = ir.final_dump_enabled {
            self.current_dump_enabled = enabled;
        }
        self.encode_seconds += started.elapsed().as_secs_f64();
        ir.chains.clear();
        ir.timestamps.clear();
        for fragment in &ir.fragments {
            ir.recycle_chain_slots[fragment.signal() as usize] = u32::MAX;
        }
        Ok(ChunkBuffers {
            changes: ir.changes,
            fragments: ir.fragments,
            fragment_pool: ir.recycle_fragments,
            chains: ir.chains,
            timestamps: ir.timestamps,
            values: ir.values,
            chain_slots: ir.recycle_chain_slots,
            raw_ranges: ir.recycle_raw_ranges,
        })
    }

    fn finish(mut self) -> Result<EncodedChunk, VcdParseError> {
        let started = Instant::now();
        let section = self
            .encoder
            .encode_section()
            .map_err(|error| worker_error(self.sequence, error))?;
        let compression_seconds = started.elapsed().as_secs_f64();
        #[cfg(feature = "profile")]
        let compression_cpu_seconds = section.compression_cpu_seconds();
        #[cfg(feature = "profile")]
        let packer_input_bytes = section.packer_input_bytes();
        #[cfg(feature = "profile")]
        let packer_worker_cpu_seconds = section.worker_cpu_seconds().to_vec();
        #[cfg(feature = "profile")]
        let pack_cpu_seconds = section.pack_cpu_seconds();
        #[cfg(feature = "profile")]
        let recycled_capacity_bytes = section.recycled_capacity_bytes();
        #[cfg(feature = "profile")]
        let newly_allocated_capacity_bytes = section.newly_allocated_capacity_bytes();
        #[cfg(feature = "profile")]
        let arena_to_packer_copied_bytes = section.arena_to_packer_copied_bytes();
        self.encode_seconds += compression_seconds;
        Ok(EncodedChunk {
            sequence: self.sequence,
            section,
            #[cfg(feature = "profile")]
            encode_seconds: self.encode_seconds,
            #[cfg(feature = "profile")]
            pack_cpu_seconds,
            #[cfg(feature = "profile")]
            compression_seconds,
            #[cfg(feature = "profile")]
            compression_cpu_seconds,
            #[cfg(feature = "profile")]
            packer_input_bytes,
            #[cfg(feature = "profile")]
            packer_worker_cpu_seconds,
            #[cfg(feature = "profile")]
            recycled_capacity_bytes,
            #[cfg(feature = "profile")]
            newly_allocated_capacity_bytes,
            #[cfg(feature = "profile")]
            arena_to_packer_copied_bytes,
        })
    }
}

fn encode_worker_loop(
    factory: &fst_writer::FstSectionEncoder,
    receiver: mpsc::Receiver<EncodeMessage>,
    sender: &mpsc::SyncSender<Result<EncodedChunk, VcdParseError>>,
    recycle_sender: &mpsc::Sender<ChunkBuffers>,
) -> Result<(), VcdParseError> {
    let mut active: Option<ActiveSectionEncoder> = None;
    while let Ok(message) = receiver.recv() {
        match message {
            EncodeMessage::Start(start) => {
                if active.is_some() {
                    return Err(worker_error(start.sequence, "section already active"));
                }
                active = Some(ActiveSectionEncoder::new(factory, start)?);
            }
            EncodeMessage::Chunk(ir) => {
                let buffers = active
                    .as_mut()
                    .ok_or_else(|| worker_error(ir.sequence, "section not started"))?
                    .apply(ir)?;
                let _ = recycle_sender.send(buffers);
            }
            EncodeMessage::Finish => {
                let encoder = active
                    .take()
                    .ok_or_else(|| worker_error(0, "section not started"))?;
                if sender.send(encoder.finish()).is_err() {
                    return Ok(());
                }
            }
        }
    }
    if active.is_some() {
        return Err(worker_error(
            0,
            "encoder channel closed with an active section",
        ));
    }
    Ok(())
}

fn worker_error(sequence: u64, error: impl std::fmt::Display) -> VcdParseError {
    VcdParseError::Worker {
        message: format!("chunk {sequence}: {error}"),
    }
}

/// Streaming VCD -> FST build handler (the replacement for the retired
/// `.bwave` builder). Construct with the parsed VCD header, feed the body
/// through `parse_bytes`, then `finalize_and_write`.
pub struct FstBuildHandler {
    encoder: fst_writer::FstSectionEncoder,
    writer: fst_writer::OrderedFstWriter<std::io::BufWriter<File>>,
    output_path: std::path::PathBuf,
    body_offset: u64,
    schema: SignalSchema,
    state: ConversionState,
    sections_encoded_externally: bool,
}

impl FstBuildHandler {
    /// Parse the header, emit the FST hierarchy, and return a handler ready
    /// to stream the VCD body. `scope` limits the store to a hierarchical
    /// subtree exactly like the .bwave builder.
    pub fn new(
        header: &VcdHeader,
        scope: Option<&str>,
        output_path: &Path,
    ) -> Result<FstBuildHandler, String> {
        let signals = match scope {
            Some(s) => {
                let filtered = signals_in_scope(&header.signals, s);
                if filtered.is_empty() {
                    eprintln!("WARNING: --scope '{}' matched 0 signals", s);
                }
                filtered
            }
            None => header.signals.clone(),
        };

        let info = fst_writer::FstInfo {
            start_time: 0,
            timescale_exponent: header
                .timescale_exponent
                .unwrap_or_else(|| crate::parser::timescale_to_exponent(&header.timescale_str)),
            version: format!(
                "bwave {} {UPSTREAM_SECTIONS_MARKER}",
                env!("CARGO_PKG_VERSION")
            ),
            date: String::new(),
            file_type: fst_writer::FstFileType::Verilog,
        };
        let mut hw = fst_writer::open_fst(output_path, &info)
            .map_err(|e| format!("cannot create '{}': {e}", output_path.display()))?;

        // Emit vars in exact VCD declaration order, streaming scope
        // transitions between consecutive signals. The first declaration of
        // a VCD id becomes the FST signal, later declarations alias it.
        let three_char_idx = signals
            .iter()
            .any(|signal| dense_vcd_id_index(signal.id.as_bytes(), 3).is_some())
            .then(|| {
                vec![NO_GROUP; VCD_ID_ALPHABET * VCD_ID_ALPHABET * VCD_ID_ALPHABET]
                    .into_boxed_slice()
            });
        let mut schema = SignalSchema {
            single_char_idx: [NO_GROUP; 256],
            two_char_idx: Some(
                vec![NO_GROUP; VCD_ID_ALPHABET * VCD_ID_ALPHABET].into_boxed_slice(),
            ),
            three_char_idx,
            multi_char_idx: FxHashMap::<Vec<u8>, u32>::default(),
            groups: Vec::new(),
        };
        let mut current_scope: Vec<String> = Vec::new();
        for sig in &signals {
            let mut parts: Vec<&str> = sig.name.split('.').collect();
            let var_name = parts.pop().unwrap_or(&sig.name);
            transition_scopes(&mut hw, &mut current_scope, &parts)?;

            let is_real = sig.var_type == "real" || sig.var_type == "realtime";
            let signal_tpe = if is_real {
                fst_writer::FstSignalType::real()
            } else {
                fst_writer::FstSignalType::bit_vec(sig.width)
            };
            let id_bytes = sig.id.as_bytes();
            let existing = schema.lookup_group(id_bytes);
            let alias = if existing != NO_GROUP {
                Some(schema.groups[existing as usize].fst_id)
            } else {
                None
            };
            let fst_id = hw
                .var(
                    var_name,
                    signal_tpe,
                    var_type_of(&sig.var_type),
                    fst_writer::FstVarDirection::Implicit,
                    alias,
                )
                .map_err(|e| format!("fst var '{}': {e}", sig.name))?;
            if existing == NO_GROUP {
                let frame_offset = schema
                    .groups
                    .last()
                    .map(|group| {
                        group.frame_offset
                            + if group.is_real {
                                8
                            } else {
                                group.width as usize
                            }
                    })
                    .unwrap_or(0);
                schema.groups.push(GroupMeta {
                    fst_id,
                    width: sig.width,
                    is_real,
                    frame_offset,
                });
                schema.insert_id(id_bytes, (schema.groups.len() - 1) as u32);
            }
        }
        if scope.is_some() {
            for signal in &header.signals {
                let id = signal.id.as_bytes();
                if schema.lookup_group(id) == NO_GROUP {
                    schema.insert_id(id, OUT_OF_SCOPE_GROUP);
                }
            }
        }
        transition_scopes(&mut hw, &mut current_scope, &[])?;

        let (encoder, writer) = hw
            .finish_split()
            .map_err(|e| format!("fst header finish: {e}"))?;
        let frame_bytes = schema
            .groups
            .last()
            .map(|group| {
                group.frame_offset
                    + if group.is_real {
                        8
                    } else {
                        group.width as usize
                    }
            })
            .unwrap_or(0);
        Ok(FstBuildHandler {
            encoder,
            writer,
            output_path: output_path.to_path_buf(),
            body_offset: header.body_offset,
            schema,
            state: {
                let mut state = ConversionState::new(frame_bytes);
                state.skipped.unterminated_final_line = header.unterminated_final_line;
                state
            },
            sections_encoded_externally: false,
        })
    }

    fn record_write_error(&mut self, e: impl std::fmt::Display) {
        if self.state.write_error.is_none() {
            self.state.write_error = Some(e.to_string());
        }
    }

    fn apply_timestamp(&mut self, tick: u64) {
        if tick > self.state.current_tick || !self.state.any_time_written {
            self.state.current_tick = tick;
        }
        if tick <= self.state.last_written_time && self.state.any_time_written {
            return;
        }
        if self.encoder.size() >= FST_FLUSH_THRESHOLD {
            self.flush_section();
        }
        match self.encoder.time_change(tick) {
            Ok(()) => {
                self.state.last_written_time = tick;
                self.state.any_time_written = true;
            }
            Err(error) => self.record_write_error(error),
        }
    }

    fn flush_section(&mut self) {
        match self.encoder.encode_section() {
            Ok(section) => {
                if let Err(error) = self.writer.append_section(section) {
                    self.record_write_error(error);
                }
            }
            Err(error) => self.record_write_error(error),
        }
    }

    fn accept_encoded(
        &mut self,
        result: Result<EncodedChunk, VcdParseError>,
        submitted: &mut VecDeque<u64>,
        completed: &mut BTreeMap<u64, fst_writer::EncodedFstSection>,
    ) -> Result<EncodeTimings, VcdParseError> {
        let chunk = result?;
        #[cfg(feature = "profile")]
        let encode_seconds = chunk.encode_seconds;
        #[cfg(feature = "profile")]
        let pack_cpu_seconds = chunk.pack_cpu_seconds;
        #[cfg(feature = "profile")]
        let compression_seconds = chunk.compression_seconds;
        #[cfg(feature = "profile")]
        let compression_cpu_seconds = chunk.compression_cpu_seconds;
        #[cfg(feature = "profile")]
        let packer_input_bytes = chunk.packer_input_bytes;
        #[cfg(feature = "profile")]
        let packer_worker_cpu_seconds = chunk.packer_worker_cpu_seconds;
        #[cfg(feature = "profile")]
        let recycled_capacity_bytes = chunk.recycled_capacity_bytes;
        #[cfg(feature = "profile")]
        let newly_allocated_capacity_bytes = chunk.newly_allocated_capacity_bytes;
        #[cfg(feature = "profile")]
        let arena_to_packer_copied_bytes = chunk.arena_to_packer_copied_bytes;
        completed.insert(chunk.sequence, chunk.section);
        #[cfg(feature = "profile")]
        let write_started = Instant::now();
        #[cfg(feature = "profile")]
        let cpu_started = thread_cpu_seconds();
        while let Some(sequence) = submitted.front().copied() {
            let Some(section) = completed.remove(&sequence) else {
                break;
            };
            submitted.pop_front();
            if let Err(error) = self.writer.append_section(section) {
                self.record_write_error(error);
            }
            self.sections_encoded_externally = true;
        }
        Ok(EncodeTimings {
            #[cfg(feature = "profile")]
            encode_seconds,
            #[cfg(feature = "profile")]
            write_seconds: write_started.elapsed().as_secs_f64(),
            #[cfg(feature = "profile")]
            pack_cpu_seconds,
            #[cfg(feature = "profile")]
            compression_seconds,
            #[cfg(feature = "profile")]
            compression_cpu_seconds,
            #[cfg(feature = "profile")]
            assembler_cpu_seconds: thread_cpu_seconds() - cpu_started,
            #[cfg(feature = "profile")]
            packer_input_bytes,
            #[cfg(feature = "profile")]
            packer_worker_cpu_seconds,
            #[cfg(feature = "profile")]
            recycled_capacity_bytes,
            #[cfg(feature = "profile")]
            newly_allocated_capacity_bytes,
            #[cfg(feature = "profile")]
            arena_to_packer_copied_bytes,
        })
    }

    fn send_encode_message(
        sender: &mpsc::SyncSender<EncodeMessage>,
        message: EncodeMessage,
    ) -> Result<(f64, usize), VcdParseError> {
        match sender.try_send(message) {
            Ok(()) => Ok((0.0, 1)),
            Err(mpsc::TrySendError::Full(message)) => {
                let started = Instant::now();
                sender.send(message).map_err(|_| VcdParseError::Worker {
                    message: "encoder worker queue disconnected".to_string(),
                })?;
                Ok((started.elapsed().as_secs_f64(), 1))
            }
            Err(mpsc::TrySendError::Disconnected(_)) => Err(VcdParseError::Worker {
                message: "encoder worker queue disconnected".to_string(),
            }),
        }
    }

    #[inline]
    fn emit_change(&mut self, group: u32, bytes_are_ready: bool, raw: &[u8]) {
        let g = self.schema.groups[group as usize];
        let fst_id = g.fst_id;
        if g.is_real {
            let v: f64 = std::str::from_utf8(raw)
                .ok()
                .and_then(|s| s.parse().ok())
                .unwrap_or(f64::NAN);
            let bytes = v.to_le_bytes();
            self.store_frame(g, &bytes);
            if let Err(e) = self.encoder.signal_change_exact(fst_id, &bytes) {
                self.record_write_error(e);
            }
            return;
        }
        if bytes_are_ready {
            self.store_frame(g, raw);
            if let Err(e) = self.encoder.signal_change_exact(fst_id, raw) {
                self.record_write_error(e);
            }
        } else {
            let width = g.width as usize;
            let mut buf = std::mem::take(&mut self.state.val_buf);
            if canon_bits_into(raw, width, &mut buf) {
                self.state.overwide_values += 1;
            }
            self.store_frame(g, &buf);
            if let Err(e) = self.encoder.signal_change_exact(fst_id, &buf) {
                self.record_write_error(e);
            }
            self.state.val_buf = buf;
        }
    }

    fn store_frame(&mut self, group: GroupMeta, value: &[u8]) {
        let end = group.frame_offset + value.len();
        self.state.frame[group.frame_offset..end].copy_from_slice(value);
    }

    #[inline(always)]
    fn process_line(&mut self, line: &[u8], line_offset: u64) -> Result<(), VcdParseError> {
        let end = line.len();
        match line[0] {
            b'#' => {
                let tick = parse_timestamp(line, line_offset)?;
                // tolerate non-monotonic timestamps like the .bwave path:
                // stragglers attribute to the previous max tick
                self.apply_timestamp(tick);
            }
            b'0' | b'1' | b'x' | b'z' | b'X' | b'Z' => {
                if let Some(group) = self.resolve_group(&line[1..], line_offset) {
                    if !self.state.in_dumpoff {
                        let v = [line[0].to_ascii_lowercase()];
                        // 1-bit fast path: value is already canonical
                        let meta = self.schema.groups[group as usize];
                        self.emit_change(group, meta.width == 1 && !meta.is_real, &v);
                    }
                }
            }
            b'b' | b'B' | b'r' | b'R' => match vector_value_and_id(line) {
                Some((bits, id)) => {
                    if let Some(group) = self.resolve_group(id, line_offset) {
                        if !self.state.in_dumpoff {
                            self.emit_change(group, false, bits);
                        }
                    }
                }
                None if !self.state.in_comment => self.state.skipped.skip_malformed(line_offset),
                None => {}
            },
            b'$' => {
                // Blackout sections are skipped without x-filling: the
                // The builder holds the last value through $dumpoff, and
                // the store keeps that behavior.
                if end >= 8 && &line[..8] == b"$dumpoff" {
                    self.state.in_dumpoff = true;
                } else if end >= 7 && &line[..7] == b"$dumpon" {
                    self.state.in_dumpoff = false;
                } else if line.starts_with(b"$enddefinitions") {
                    return Err(VcdParseError::SecondHeader {
                        offset: line_offset,
                    });
                }
            }
            _ => {}
        }
        self.state.in_comment = body_comment_continues(line, self.state.in_comment);
        Ok(())
    }

    /// Look up an identifier: the group to emit into, or `None` for a line
    /// skipped (counted unless it is comment text or `--scope` left it out).
    #[inline(always)]
    fn resolve_group(&mut self, id: &[u8], line_offset: u64) -> Option<u32> {
        let group = self.schema.lookup_group(id);
        if group < OUT_OF_SCOPE_GROUP {
            return Some(group);
        }
        if group == NO_GROUP && !self.state.in_comment {
            self.state.skipped.skip_unresolved(id, line_offset);
        }
        None
    }

    fn encode_section_start(&self, sequence: u64) -> EncodeSectionStart {
        EncodeSectionStart {
            sequence,
            incoming_frame: self.state.frame.clone(),
            incoming_tick: self.state.current_tick,
            incoming_time_seen: self.state.any_time_written,
            incoming_dumpoff: self.state.in_dumpoff,
            first_file_section: sequence == 0,
        }
    }

    fn reconcile_chunk_events(&mut self, ir: &ChunkEvents) {
        if !self.state.in_comment {
            self.state.skipped.merge(&ir.prefix_skipped);
        }
        self.state.skipped.merge(&ir.skipped);
        if let Some(inside) = ir.final_in_comment {
            self.state.in_comment = inside;
        }
        let incoming_dumpoff = self.state.in_dumpoff;
        self.state.overwide_values += ir.enabled_overwide_values;
        if !incoming_dumpoff {
            self.state.overwide_values += ir.prefix_overwide_values;
            self.apply_last_changes(ir, true);
            self.apply_last_fragments(ir);
        }
        self.apply_last_changes(ir, false);
        if let Some(max_timestamp) = ir.max_timestamp {
            if max_timestamp > self.state.current_tick || !self.state.any_time_written {
                self.state.current_tick = max_timestamp;
                self.state.last_written_time = max_timestamp;
                self.state.any_time_written = true;
            }
        }
        if let Some(enabled) = ir.final_dump_enabled {
            self.state.in_dumpoff = !enabled;
        }
    }

    fn apply_last_changes(&mut self, ir: &ChunkEvents, prefix: bool) {
        for chain in &ir.chains {
            let record = if prefix {
                chain.prefix_last
            } else {
                chain.enabled_last
            };
            if record == fst_writer::FST_NO_CHANGE {
                continue;
            }
            let change = ir.changes[record as usize];
            let meta = self.schema.groups[change.signal() as usize];
            if change.is_inline() {
                self.store_frame(meta, &[change.inline_value()]);
                continue;
            }
            let start = change.value_offset() as usize;
            let len = if meta.is_real { 8 } else { meta.width as usize };
            if change.is_packed_binary() {
                let packed_len = len.div_ceil(8);
                let destination = &mut self.state.frame[meta.frame_offset..meta.frame_offset + len];
                unpack_binary_bits_into(&ir.values[start..start + packed_len], destination);
            } else {
                self.store_frame(meta, &ir.values[start..start + len]);
            }
        }
    }

    fn apply_last_fragments(&mut self, ir: &ChunkEvents) {
        for fragment in &ir.fragments {
            let change = fragment.last();
            let meta = self.schema.groups[change.signal() as usize];
            if change.is_inline() {
                self.store_frame(meta, &[change.inline_value()]);
                continue;
            }
            let start = change.value_offset() as usize;
            let len = if meta.is_real { 8 } else { meta.width as usize };
            if change.is_packed_binary() {
                let packed_len = len.div_ceil(8);
                let destination = &mut self.state.frame[meta.frame_offset..meta.frame_offset + len];
                unpack_binary_bits_into(&ir.values[start..start + packed_len], destination);
            } else {
                self.store_frame(meta, &ir.values[start..start + len]);
            }
        }
    }

    fn process_chunk(&mut self, chunk: &VcdChunk) -> Result<(), VcdParseError> {
        let mut start = 0;
        while let Some(relative) = memchr(b'\n', &chunk.bytes[start..]) {
            let line_end = start + relative;
            let mut end = line_end;
            if end > start && chunk.bytes[end - 1] == b'\r' {
                end -= 1;
            }
            if end > start {
                self.process_line(&chunk.bytes[start..end], chunk.start_offset + start as u64)?;
            }
            start = line_end + 1;
        }
        if start < chunk.bytes.len() {
            self.state.skipped.unterminated_final_line = Some(chunk.start_offset + start as u64);
            let mut end = chunk.bytes.len();
            if chunk.bytes[end - 1] == b'\r' {
                end -= 1;
            }
            if end > start {
                self.process_line(&chunk.bytes[start..end], chunk.start_offset + start as u64)?;
            }
        }
        Ok(())
    }

    /// Block-based streaming parser: 4MB-chunk + memchr line scanning, with
    /// the heartbeat sidecar the Booley FIFO watchdog monitors.
    pub fn parse_bytes(
        &mut self,
        reader: &mut impl std::io::BufRead,
        heartbeat_path: Option<&Path>,
    ) -> Result<(), VcdParseError> {
        const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(5);
        let mut total_bytes_read: u64 = 0;
        let mut last_heartbeat = Instant::now();
        let mut source = VcdChunkSource::new(reader, self.body_offset, SERIAL_VCD_CHUNK_TARGET)
            .expect("fixed VCD chunk target is positive");
        while let Some(chunk) = source.next_chunk()? {
            total_bytes_read += chunk.bytes.len() as u64;
            if let Some(hb_path) = heartbeat_path {
                if last_heartbeat.elapsed() >= HEARTBEAT_INTERVAL {
                    if let Ok(mut f) = std::fs::OpenOptions::new()
                        .create(true)
                        .append(true)
                        .open(hb_path)
                    {
                        let _ = writeln!(
                            f,
                            "bytes={} tick={}",
                            total_bytes_read, self.state.current_tick
                        );
                    }
                    last_heartbeat = Instant::now();
                }
            }
            self.process_chunk(&chunk)?;
            source.recycle(chunk);
        }
        Ok(())
    }

    /// Parse and encode timestamp-aligned chunks on a bounded worker pool,
    /// reconciling state and appending completed sections in input order.
    pub fn parse_bytes_parallel(
        &mut self,
        reader: &mut (impl std::io::BufRead + Send),
        heartbeat_path: Option<&Path>,
        parse_worker_count: usize,
        encode_worker_count: usize,
        pack_worker_count: usize,
        chunk_target: usize,
        section_target: usize,
        nonblocking_descriptor: Option<i32>,
    ) -> Result<(), VcdParseError> {
        if parse_worker_count == 0
            || encode_worker_count == 0
            || pack_worker_count == 0
            || chunk_target == 0
            || section_target == 0
        {
            return Err(VcdParseError::Worker {
                message: "parse/encode worker counts and chunk/section targets must be positive"
                    .to_string(),
            });
        }
        self.encoder
            .set_compression_workers(pack_worker_count)
            .map_err(|error| VcdParseError::Worker {
                message: error.to_string(),
            })?;
        let encode_schema = Arc::new(self.schema.clone());
        let encoder_factories = (0..encode_worker_count)
            .map(|_| {
                self.encoder.fresh().map_err(|error| VcdParseError::Worker {
                    message: error.to_string(),
                })
            })
            .collect::<Result<Vec<_>, _>>()?;
        let batch_capacity = parse_worker_count.saturating_add(2);
        let mut total_bytes = 0u64;
        let mut next_sequence = 0u64;
        let mut last_heartbeat = Instant::now();
        #[cfg(feature = "profile")]
        let mut profile = ParallelProfile::default();
        #[cfg(feature = "profile")]
        let pipeline_started = Instant::now();
        let cancellation = Arc::new(AtomicBool::new(false));
        let reader_cancellation = Arc::clone(&cancellation);
        #[cfg(feature = "profile")]
        let reader_profile = Arc::new(Mutex::new((0.0, 0.0)));
        #[cfg(feature = "profile")]
        let dispatcher_cpu = Arc::new(Mutex::new(0.0));
        let body_offset = self.body_offset;
        let pipeline_result = std::thread::scope(|thread_scope| {
            let (sender, receiver) = mpsc::sync_channel(batch_capacity);
            let (recycle_sender, recycle_receiver) = mpsc::channel();
            #[cfg(feature = "profile")]
            let reader_profile_worker = Arc::clone(&reader_profile);
            thread_scope.spawn(move || {
                #[cfg(feature = "profile")]
                let cpu_started = thread_cpu_seconds();
                #[cfg(feature = "profile")]
                let wall_started = Instant::now();
                let mut source = VcdChunkSource::new(reader, body_offset, chunk_target)
                    .expect("validated VCD chunk target is positive")
                    .with_cancellation(reader_cancellation)
                    .with_nonblocking_descriptor(nonblocking_descriptor);
                loop {
                    while let Ok(chunk) = recycle_receiver.try_recv() {
                        source.recycle(chunk);
                    }
                    match source.next_chunk() {
                        Ok(Some(chunk)) => {
                            if sender.send(Ok(chunk)).is_err() {
                                break;
                            }
                        }
                        Ok(None) => break,
                        Err(error) => {
                            let _ = sender.send(Err(error));
                            break;
                        }
                    }
                }
                #[cfg(feature = "profile")]
                {
                    *reader_profile_worker.lock().expect("reader profile lock") = (
                        wall_started.elapsed().as_secs_f64(),
                        thread_cpu_seconds() - cpu_started,
                    );
                }
            });
            let (encoded_sender, encoded_receiver) = mpsc::sync_channel(encode_worker_count + 2);
            let (event_recycle_sender, event_recycle_receiver) = mpsc::channel();
            let mut encode_senders = Vec::with_capacity(encode_worker_count);
            for factory in encoder_factories {
                let (encode_sender, encode_receiver) = mpsc::sync_channel(1);
                encode_senders.push(encode_sender);
                let encoded_sender = encoded_sender.clone();
                let event_recycle_sender = event_recycle_sender.clone();
                thread_scope.spawn(move || {
                    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        encode_worker_loop(
                            &factory,
                            encode_receiver,
                            &encoded_sender,
                            &event_recycle_sender,
                        )
                    }))
                    .unwrap_or_else(|payload| {
                        Err(VcdParseError::Worker {
                            message: panic_message(payload),
                        })
                    });
                    if let Err(error) = result {
                        let _ = encoded_sender.send(Err(error));
                    }
                });
            }
            drop(encoded_sender);
            let (parsed_sender, parsed_receiver) = mpsc::sync_channel(batch_capacity);
            let (ready_sender, ready_receiver) = mpsc::channel();
            let mut parse_senders = Vec::with_capacity(parse_worker_count);
            for worker in 0..parse_worker_count {
                let (parse_sender, parse_receiver) =
                    mpsc::sync_channel::<(VcdChunk, Option<ChunkBuffers>)>(0);
                parse_senders.push(parse_sender);
                let parsed_sender = parsed_sender.clone();
                let recycle_sender = recycle_sender.clone();
                let schema = Arc::clone(&encode_schema);
                let ready_sender = ready_sender.clone();
                thread_scope.spawn(move || {
                    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| loop {
                        if ready_sender.send(worker).is_err() {
                            break;
                        }
                        let Ok((chunk, recycled)) = parse_receiver.recv() else {
                            break;
                        };
                        let sequence = chunk.sequence;
                        let result = ChunkParser::new(&schema, &chunk, recycled)
                            .parse(&chunk)
                            .map_err(|source| VcdParseError::Chunk {
                                sequence,
                                source: Box::new(source),
                            });
                        let _ = recycle_sender.send(chunk);
                        if parsed_sender.send(result).is_err() {
                            break;
                        }
                    }));
                    if let Err(payload) = result {
                        let _ = parsed_sender.send(Err(VcdParseError::Worker {
                            message: panic_message(payload),
                        }));
                    }
                });
            }
            drop(ready_sender);
            let dispatcher_sender = parsed_sender.clone();
            #[cfg(feature = "profile")]
            let dispatcher_cpu_worker = Arc::clone(&dispatcher_cpu);
            thread_scope.spawn(move || {
                #[cfg(feature = "profile")]
                let cpu_started = thread_cpu_seconds();
                while let Ok(message) = receiver.recv() {
                    match message {
                        Ok(chunk) => {
                            let Ok(worker) = ready_receiver.recv() else {
                                break;
                            };
                            let recycled = event_recycle_receiver.try_recv().ok();
                            if parse_senders[worker].send((chunk, recycled)).is_err() {
                                break;
                            }
                        }
                        Err(error) => {
                            let _ = dispatcher_sender.send(Err(error));
                            break;
                        }
                    }
                }
                #[cfg(feature = "profile")]
                {
                    *dispatcher_cpu_worker
                        .lock()
                        .expect("dispatcher profile lock") = thread_cpu_seconds() - cpu_started;
                }
            });
            drop(parsed_sender);
            let mut submitted = VecDeque::new();
            let mut completed = BTreeMap::new();
            let mut active_sequence: Option<u64> = None;
            let mut active_fst_stream_bytes = 0usize;
            let mut active_worker = 0usize;
            let result = (|| {
                let mut parsed_pending = BTreeMap::new();
                #[cfg(feature = "profile")]
                let mut pending_representation_bytes = 0usize;
                while let Ok(parsed) = parsed_receiver.recv() {
                    let ir = parsed?;
                    #[cfg(feature = "profile")]
                    {
                        let representation_bytes = chunk_representation_bytes(&ir);
                        pending_representation_bytes += representation_bytes;
                        profile.representation_bytes += representation_bytes;
                        profile.peak_batch_representation_bytes = profile
                            .peak_batch_representation_bytes
                            .max(pending_representation_bytes);
                        profile.parse_seconds += ir.parse_wall_seconds;
                        profile.input_bytes += ir.input_bytes;
                        profile.event_count += ir.input_event_count;
                        profile.retained_event_count += ir.changes.len()
                            + ir.fragments
                                .iter()
                                .map(fst_writer::FstSignalFragment::change_count)
                                .sum::<usize>();
                        profile.value_arena_bytes += ir.values.len();
                        profile.touched_signal_chains += ir.chains.len() + ir.fragments.len();
                        profile.recycled_capacity_bytes += ir.recycled_capacity_bytes;
                        profile.newly_allocated_capacity_bytes += ir.newly_allocated_capacity_bytes;
                        profile.parse_cpu_seconds += ir.parse_cpu_seconds;
                    }
                    let sequence = ir.sequence;
                    if parsed_pending.insert(sequence, ir).is_some() {
                        return Err(worker_error(sequence, "duplicate parsed chunk sequence"));
                    }
                    while let Some(ir) = parsed_pending.remove(&next_sequence) {
                        #[cfg(feature = "profile")]
                        {
                            pending_representation_bytes = pending_representation_bytes
                                .saturating_sub(chunk_representation_bytes(&ir));
                        }
                        #[cfg(feature = "profile")]
                        let stage_started = Instant::now();
                        #[cfg(feature = "profile")]
                        let cpu_started = thread_cpu_seconds();
                        next_sequence += ir.chunk_count;
                        total_bytes += ir.input_bytes as u64;
                        // A section may start only at a timestamp that advances the current tick,
                        // so its time table starts after its start time and one tick never
                        // spans two sections.
                        if active_fst_stream_bytes >= section_target
                            && ir
                                .timestamps
                                .first()
                                .is_some_and(|first| first.tick > self.state.current_tick)
                        {
                            let sequence = active_sequence.take().expect("active section exists");
                            let queue_metrics = Self::send_encode_message(
                                &encode_senders[active_worker],
                                EncodeMessage::Finish,
                            )?;
                            #[cfg(feature = "profile")]
                            profile.record_queue(queue_metrics);
                            #[cfg(not(feature = "profile"))]
                            let _ = queue_metrics;
                            submitted.push_back(sequence);
                            active_fst_stream_bytes = 0;
                            active_worker = (active_worker + 1) % encode_senders.len();
                        }
                        if active_sequence.is_none() {
                            let start = self.encode_section_start(ir.sequence);
                            let queue_metrics = Self::send_encode_message(
                                &encode_senders[active_worker],
                                EncodeMessage::Start(start),
                            )?;
                            #[cfg(feature = "profile")]
                            profile.record_queue(queue_metrics);
                            #[cfg(not(feature = "profile"))]
                            let _ = queue_metrics;
                            active_sequence = Some(ir.sequence);
                        }
                        active_fst_stream_bytes += ir.fst_stream_bytes;
                        self.reconcile_chunk_events(&ir);
                        let queue_metrics = Self::send_encode_message(
                            &encode_senders[active_worker],
                            EncodeMessage::Chunk(ir),
                        )?;
                        #[cfg(feature = "profile")]
                        profile.record_queue(queue_metrics);
                        #[cfg(not(feature = "profile"))]
                        let _ = queue_metrics;
                        #[cfg(feature = "profile")]
                        {
                            profile.reconcile_seconds += stage_started.elapsed().as_secs_f64();
                            profile.coordinator_cpu_seconds += thread_cpu_seconds() - cpu_started;
                        }
                        while let Ok(encoded) = encoded_receiver.try_recv() {
                            let timings =
                                self.accept_encoded(encoded, &mut submitted, &mut completed)?;
                            #[cfg(feature = "profile")]
                            {
                                profile.encode_seconds += timings.encode_seconds;
                                profile.write_seconds += timings.write_seconds;
                                profile.pack_cpu_seconds += timings.pack_cpu_seconds;
                                profile.compression_seconds += timings.compression_seconds;
                                profile.compression_cpu_seconds += timings.compression_cpu_seconds;
                                profile.assembler_cpu_seconds += timings.assembler_cpu_seconds;
                                profile.packer_input_bytes += timings.packer_input_bytes;
                                profile.recycled_capacity_bytes += timings.recycled_capacity_bytes;
                                profile.newly_allocated_capacity_bytes +=
                                    timings.newly_allocated_capacity_bytes;
                                profile.arena_to_packer_copied_bytes +=
                                    timings.arena_to_packer_copied_bytes;
                                profile.record_packer_workers(&timings.packer_worker_cpu_seconds);
                            }
                            #[cfg(not(feature = "profile"))]
                            let _ = timings;
                        }
                        write_parallel_heartbeat(
                            heartbeat_path,
                            total_bytes,
                            self.state.current_tick,
                            &mut last_heartbeat,
                        );
                    }
                }
                if !parsed_pending.is_empty() {
                    return Err(VcdParseError::Worker {
                        message: "parser workers stopped before all chunks were ordered"
                            .to_string(),
                    });
                }
                if let Some(sequence) = active_sequence.take() {
                    let queue_metrics = Self::send_encode_message(
                        &encode_senders[active_worker],
                        EncodeMessage::Finish,
                    )?;
                    #[cfg(feature = "profile")]
                    profile.record_queue(queue_metrics);
                    #[cfg(not(feature = "profile"))]
                    let _ = queue_metrics;
                    submitted.push_back(sequence);
                }
                drop(encode_senders);
                while let Ok(encoded) = encoded_receiver.recv() {
                    let timings = self.accept_encoded(encoded, &mut submitted, &mut completed)?;
                    #[cfg(feature = "profile")]
                    {
                        profile.encode_seconds += timings.encode_seconds;
                        profile.write_seconds += timings.write_seconds;
                        profile.pack_cpu_seconds += timings.pack_cpu_seconds;
                        profile.compression_seconds += timings.compression_seconds;
                        profile.compression_cpu_seconds += timings.compression_cpu_seconds;
                        profile.assembler_cpu_seconds += timings.assembler_cpu_seconds;
                        profile.packer_input_bytes += timings.packer_input_bytes;
                        profile.recycled_capacity_bytes += timings.recycled_capacity_bytes;
                        profile.newly_allocated_capacity_bytes +=
                            timings.newly_allocated_capacity_bytes;
                        profile.arena_to_packer_copied_bytes +=
                            timings.arena_to_packer_copied_bytes;
                        profile.record_packer_workers(&timings.packer_worker_cpu_seconds);
                    }
                    #[cfg(not(feature = "profile"))]
                    let _ = timings;
                }
                if !submitted.is_empty() || !completed.is_empty() {
                    return Err(VcdParseError::Worker {
                        message: "encoder workers stopped before all sections were committed"
                            .to_string(),
                    });
                }
                Ok(())
            })();
            cancellation.store(true, Ordering::Relaxed);
            drop(parsed_receiver);
            result
        });
        pipeline_result?;
        #[cfg(feature = "profile")]
        {
            (profile.reader_seconds, profile.reader_cpu_seconds) =
                *reader_profile.lock().expect("reader profile lock");
            profile.dispatcher_cpu_seconds =
                *dispatcher_cpu.lock().expect("dispatcher profile lock");
            let pipeline_seconds = pipeline_started.elapsed().as_secs_f64();
            let measured_cpu_seconds = profile.reader_cpu_seconds
                + profile.dispatcher_cpu_seconds
                + profile.parse_cpu_seconds
                + profile.coordinator_cpu_seconds
                + profile.pack_cpu_seconds
                + profile.compression_cpu_seconds
                + profile.assembler_cpu_seconds;
            let packer_worker_cpu_seconds = profile
                .packer_worker_cpu_seconds
                .iter()
                .map(|seconds| format!("{seconds:.6}"))
                .collect::<Vec<_>>()
                .join(",");
            eprintln!(
                "# bwave_parallel_profile pipeline_s={:.6} reader_s={:.6} reader_cpu_s={:.6} \
                 dispatcher_cpu_s={:.6} parse_s={:.6} parse_cpu_s={:.6} \
                 reconcile_s={:.6} coordinator_cpu_s={:.6} encode_s={:.6} pack_cpu_s={:.6} \
                 compression_s={:.6} compression_cpu_s={:.6} write_s={:.6} \
                 assembler_cpu_s={:.6} measured_cpu_s={:.6} measured_active_workers={:.3} \
                 encoder_queue_block_s={:.6} encoder_queue_high_water={} input_bytes={} \
                 representation_bytes={} representation_per_input={:.4} \
                 peak_batch_representation_bytes={} event_count={} retained_event_count={} \
                 value_arena_bytes={} \
                 input_to_arena_copied_bytes={} arena_to_packer_copied_bytes={} \
                 packer_to_compressor_bytes={} touched_signal_chains={} \
                 recycled_capacity_bytes={} newly_allocated_capacity_bytes={} \
                 packer_worker_cpu_s={}",
                pipeline_seconds,
                profile.reader_seconds,
                profile.reader_cpu_seconds,
                profile.dispatcher_cpu_seconds,
                profile.parse_seconds,
                profile.parse_cpu_seconds,
                profile.reconcile_seconds,
                profile.coordinator_cpu_seconds,
                profile.encode_seconds,
                profile.pack_cpu_seconds,
                profile.compression_seconds,
                profile.compression_cpu_seconds,
                profile.write_seconds,
                profile.assembler_cpu_seconds,
                measured_cpu_seconds,
                measured_cpu_seconds / pipeline_seconds.max(f64::EPSILON),
                profile.encoder_queue_block_seconds,
                profile.encoder_queue_high_water,
                profile.input_bytes,
                profile.representation_bytes,
                profile.representation_bytes as f64 / profile.input_bytes.max(1) as f64,
                profile.peak_batch_representation_bytes,
                profile.event_count,
                profile.retained_event_count,
                profile.value_arena_bytes,
                profile.value_arena_bytes,
                profile.arena_to_packer_copied_bytes,
                profile.packer_input_bytes,
                profile.touched_signal_chains,
                profile.recycled_capacity_bytes,
                profile.newly_allocated_capacity_bytes,
                packer_worker_cpu_seconds,
            );
        }
        Ok(())
    }

    /// Finish the FST and patch the header after every body write succeeded.
    pub fn finalize_and_write(mut self) -> Result<(), String> {
        self.state.skipped.warn();
        if self.state.overwide_values > 0 {
            eprintln!(
                "WARNING: {} value(s) wider than their declared width were truncated",
                self.state.overwide_values
            );
        }
        if let Some(e) = &self.state.write_error {
            return Err(format!(
                "failed to write {}: {}",
                self.output_path.display(),
                e
            ));
        }
        if !self.sections_encoded_externally {
            let section = self
                .encoder
                .encode_section()
                .map_err(|e| format!("failed to encode {}: {e}", self.output_path.display()))?;
            self.writer
                .append_section(section)
                .map_err(|e| format!("failed to write {}: {e}", self.output_path.display()))?;
        }
        self.writer
            .finish()
            .map_err(|e| format!("failed to write {}: {e}", self.output_path.display()))?;
        // Not a "cache": this is the primary build artifact. The old wording
        // cost an investigator a wrong-turn hunting a cache layer that never existed.
        eprintln!("# wrote {}", self.output_path.display());
        Ok(())
    }
}

#[cfg(test)]
mod build_tests {
    use super::*;
    use crate::parser::{parse_header, TimestampError, VcdParseError};
    use std::io::{self, BufRead, Cursor, Read};
    use std::sync::atomic::{AtomicUsize, Ordering};

    static TEST_COUNTER: AtomicUsize = AtomicUsize::new(0);

    struct ErrorReader;

    impl Read for ErrorReader {
        fn read(&mut self, _buf: &mut [u8]) -> io::Result<usize> {
            Err(io::Error::other("injected read error"))
        }
    }

    impl BufRead for ErrorReader {
        fn fill_buf(&mut self) -> io::Result<&[u8]> {
            Err(io::Error::other("injected read error"))
        }

        fn consume(&mut self, _amount: usize) {}
    }

    fn assert_timestamp_error(line: &[u8], expected: TimestampError) {
        let error = parse_timestamp(line, 123).unwrap_err();
        assert!(matches!(
            error,
            VcdParseError::InvalidTimestamp {
                offset: 123,
                reason,
                ..
            } if reason == expected
        ));
    }

    #[test]
    fn timestamps_use_checked_strict_arithmetic() {
        assert_eq!(
            parse_timestamp(b"#18446744073709551615", 0).unwrap(),
            u64::MAX
        );
        assert_eq!(parse_timestamp(b"#\t42  ", 0).unwrap(), 42);
        assert_timestamp_error(b"#", TimestampError::MissingDigits);
        assert_timestamp_error(b"#18446744073709551616", TimestampError::Overflow);
        assert_timestamp_error(b"#12junk", TimestampError::TrailingCharacters);
    }

    #[test]
    fn second_header_in_body_is_rejected() {
        let text = b"$scope module tb $end\n\
$var wire 1 ! sig $end\n\
$upscope $end\n\
$enddefinitions $end\n\
#0\n1!\n#5\n0!\n\
$scope module tb $end\n\
$var wire 1 ! sig $end\n\
$upscope $end\n\
$enddefinitions $end\n\
#0\n1!\n";
        let mut header_reader = Cursor::new(&text[..]);
        let header = parse_header(&mut header_reader);
        let message = "input holds a second VCD header; was the dump reopened?";
        for parallel in [false, true] {
            let test_number = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
            let output = std::env::temp_dir().join(format!(
                "bwave_second_header_{}_{}.fst",
                std::process::id(),
                test_number
            ));
            let mut handler = FstBuildHandler::new(&header, None, &output).unwrap();
            let mut body = Cursor::new(&text[header.body_offset as usize..]);
            let result = if parallel {
                handler.parse_bytes_parallel(&mut body, None, 2, 2, 2, 16, 1 << 20, None)
            } else {
                handler.parse_bytes(&mut body, None)
            };
            let error = result.unwrap_err().to_string();
            assert!(error.contains(message), "parallel={parallel}: {error}");
            drop(handler);
            let _ = std::fs::remove_file(output);
        }
    }

    #[test]
    fn body_read_error_is_not_eof() {
        let header_text = b"$scope module tb $end\n\
$var wire 1 ! sig $end\n\
$upscope $end\n\
$enddefinitions $end\n";
        let mut header_reader = Cursor::new(header_text);
        let header = parse_header(&mut header_reader);
        let test_number = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
        let output = std::env::temp_dir().join(format!(
            "bwave_read_error_{}_{}.fst",
            std::process::id(),
            test_number
        ));
        let mut handler = FstBuildHandler::new(&header, None, &output).unwrap();
        let error = handler.parse_bytes(&mut ErrorReader, None).unwrap_err();
        assert!(matches!(
            error,
            VcdParseError::Read {
                section: "body",
                offset,
                ..
            } if offset == header.body_offset
        ));
        drop(handler);
        let _ = std::fs::remove_file(output);
    }

    #[test]
    fn encoded_section_is_independent_of_ordered_file_writer() {
        let test_number = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
        let output = std::env::temp_dir().join(format!(
            "bwave_independent_section_{}_{}.fst",
            std::process::id(),
            test_number
        ));
        let info = fst_writer::FstInfo {
            start_time: 0,
            timescale_exponent: -9,
            version: "bwave test".to_string(),
            date: String::new(),
            file_type: fst_writer::FstFileType::Verilog,
        };
        let mut header_writer = fst_writer::open_fst(&output, &info).unwrap();
        header_writer
            .scope("tb", "", fst_writer::FstScopeType::Module)
            .unwrap();
        let signal = header_writer
            .var(
                "sig",
                fst_writer::FstSignalType::bit_vec(1),
                fst_writer::FstVarType::Wire,
                fst_writer::FstVarDirection::Implicit,
                None,
            )
            .unwrap();
        header_writer.up_scope().unwrap();

        let (mut encoder, mut writer) = header_writer.finish_split().unwrap();
        encoder.time_change(0).unwrap();
        encoder.signal_change(signal, b"0").unwrap();
        encoder.time_change(10).unwrap();
        encoder.signal_change(signal, b"1").unwrap();
        let section = encoder.encode_section().unwrap();
        assert!(!section.is_empty());
        assert_eq!(section.end_time(), 10);
        writer.append_section(section).unwrap();
        let mut second_encoder = encoder.from_frame(b"1", 10).unwrap();
        second_encoder.time_change(20).unwrap();
        second_encoder.signal_change(signal, b"0").unwrap();
        writer
            .append_section(second_encoder.encode_section().unwrap())
            .unwrap();
        writer.finish().unwrap();

        let cache = crate::cache::ColumnCache::load_from_file(&output).unwrap();
        assert_eq!(
            cache.read_transitions(0),
            vec![(0, "0".into()), (10, "1".into()), (20, "0".into())]
        );
        let _ = std::fs::remove_file(output);
    }
    #[test]
    fn time_token_exact_fst_preserves_authoritative_exponent() {
        for exponent in [i8::MIN, -16, -12, -9, 3, i8::MAX] {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join("exact.fst");
            let mut reader=std::io::BufReader::new(b"$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! data $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#10\n1!\n".as_slice());
            let mut header = crate::parser::parse_header(&mut reader);
            header.timescale_exponent = Some(exponent);
            let mut handler = FstBuildHandler::new(&header, None, &path).unwrap();
            handler.parse_bytes(&mut reader, None).unwrap();
            handler.finalize_and_write().unwrap();
            let cache = load_fst(&path).unwrap();
            assert_eq!(cache.timescale_exponent, Some(exponent));
            if exponent < -15 || exponent > 2 {
                assert_eq!(cache.timescale_str, "1ns");
            }
        }
    }

    /// Build a small store in `dir`; `signal` names its one 1-bit variable.
    fn build_tiny_store(dir: &Path, signal: &str) -> std::path::PathBuf {
        let path = dir.join("tiny.fst");
        let vcd = format!("$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! {signal} $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#10\n1!\n#20\n0!\n#30\n1!\n");
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = crate::parser::parse_header(&mut reader);
        let mut handler = FstBuildHandler::new(&header, None, &path).unwrap();
        handler.parse_bytes(&mut reader, None).unwrap();
        handler.finalize_and_write().unwrap();
        path
    }

    fn unreadable_cause(path: &Path) -> String {
        match load_fst(path) {
            Err(StoreLoadError::Unreadable(cause)) => cause,
            other => panic!("expected Unreadable, got {:?}", other.map(|_| ())),
        }
    }

    #[test]
    fn only_unmarked_bwave_stores_read_windows_from_tick_zero() {
        for (version, old) in [
            ("bwave 0.6.0 upstream-sections", false),
            ("bwave 0.6.0", true),
            ("bwave test", true),
            ("Verilator 5.024 2024-04-05", false),
        ] {
            assert_eq!(reads_windows_from_tick_zero(version), old, "{version}");
        }
    }

    #[test]
    fn truncated_store_without_clock_or_reset_fails_to_load() {
        let dir = tempfile::tempdir().unwrap();
        // No clk/rst candidate, so the clock probe reads nothing: only the
        // structural block-length check can notice the truncation.
        let path = build_tiny_store(dir.path(), "data");
        let bytes = std::fs::read(&path).unwrap();
        assert!(load_fst(&path).is_ok());
        for keep in [bytes.len() / 2, bytes.len() - 1] {
            std::fs::write(&path, &bytes[..keep]).unwrap();
            assert!(unreadable_cause(&path).contains("store is truncated"));
        }
    }

    #[test]
    fn block_length_check_rejects_cut_headers_and_bad_lengths() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("blocks.fst");
        // A block header cut short (type byte plus 3 length bytes).
        std::fs::write(&path, [0u8, 0, 0, 0]).unwrap();
        assert!(unreadable_cause(&path).contains("block header at byte 0 is cut short"));
        // A length below its own 8 bytes can never be valid.
        let mut invalid = vec![0u8];
        invalid.extend_from_slice(&3u64.to_be_bytes());
        std::fs::write(&path, invalid).unwrap();
        assert!(unreadable_cause(&path).contains("invalid length 3"));
        // Text saved as .fst is not an FST, whatever its bytes decode to.
        std::fs::write(&path, b"$date today $end\n").unwrap();
        assert!(unreadable_cause(&path).contains("not an FST file"));
        // A directory keeps its own read error instead of "truncated".
        let directory = dir.path().join("dir.fst");
        std::fs::create_dir(&directory).unwrap();
        assert!(!unreadable_cause(&directory).contains("truncated"));
        // An empty file has no blocks; FST open itself rejects it.
        std::fs::write(&path, []).unwrap();
        assert!(!unreadable_cause(&path).is_empty());
    }

    #[test]
    fn missing_store_is_reported_as_missing_with_os_cause() {
        let dir = tempfile::tempdir().unwrap();
        match load_fst(&dir.path().join("nope.fst")) {
            Err(StoreLoadError::Missing(cause)) => assert!(!cause.is_empty()),
            other => panic!("expected Missing, got {:?}", other.map(|_| ())),
        }
    }

    #[test]
    fn error_chain_joins_sources_and_skips_repeats() {
        #[derive(Debug)]
        struct Layer(&'static str, Option<Box<Layer>>);
        impl std::fmt::Display for Layer {
            fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str(self.0)
            }
        }
        impl std::error::Error for Layer {
            fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
                self.1.as_deref().map(|inner| inner as _)
            }
        }
        let inner = Layer("disk gone.", None);
        let outer = Layer("read failed.", Some(Box::new(inner)));
        assert_eq!(error_chain(&outer), "read failed: disk gone");
        let repeated = Layer(
            "read failed: disk gone",
            Some(Box::new(Layer("disk gone", None))),
        );
        assert_eq!(error_chain(&repeated), "read failed: disk gone");
    }

    #[test]
    fn time_token_exact_synthetic_header_string_fallback() {
        for (text, exponent) in [("1ps", -12), ("2ns", -9), ("10bad", -8), ("", -9)] {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join("fallback.fst");
            let mut reader = std::io::BufReader::new(b"$scope module tb $end\n$var wire 1 ! data $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#10\n1!\n".as_slice());
            let mut header = crate::parser::parse_header(&mut reader);
            header.timescale_exponent = None;
            header.timescale_str = text.into();
            let mut handler = FstBuildHandler::new(&header, None, &path).unwrap();
            handler.parse_bytes(&mut reader, None).unwrap();
            handler.finalize_and_write().unwrap();
            assert_eq!(
                load_fst(&path).unwrap().timescale_exponent,
                Some(exponent),
                "{text}"
            );
        }
    }
}
