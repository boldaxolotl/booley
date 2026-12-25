//! Persistent Dashboard engine worker (`bwave serve`): keeps open FST
//! stores, signal lookup maps, scope trees, and bounded packed signal streams
//! warm in memory across consecutive Waveform Viewer requests.
//!
//! Framing over stdio:
//! - Request: one JSON line per request (`ServeRequest`).
//! - Response: `OK <byte_len>\n` followed by `<byte_len>` raw bytes, or
//!   `ERR <code> <single-line message>\n` (code 2 = caller input, 1 = store/IO,
//!   3 = store structurally unusable).

use std::collections::VecDeque;
use std::fs;
use std::io::{self, BufRead, BufReader, BufWriter, Write};
use std::ops::ControlFlow;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use rustc_hash::{FxHashMap, FxHashSet};
use serde::{Deserialize, Serialize};

use crate::cache::ColumnCache;
use crate::format::{parse_radix_suffix, Radix};
use crate::fst::RawFstValue;
use crate::seek::{Direction, Seek, SeekChange, Target};
use crate::window::{
    parse_tick, resolve_window, shown, window_rows, RawBuf, Thinner, Window, WindowChange,
    WindowRow,
};

const MAX_SESSIONS: usize = 2;
const DEFAULT_MAX_STREAM_CACHE_BYTES: usize = 48 * 1024 * 1024;
const DEFAULT_MAX_SINGLE_STREAM_BYTES: usize = 16 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum ServeRequest {
    Info {
        store: String,
        rows: Vec<String>,
    },
    Window {
        store: String,
        signals: Vec<String>,
        time: String,
        columns: u64,
    },
    Seek {
        store: String,
        signal: String,
        from: String,
        direction: String,
        #[serde(rename = "match")]
        matching: String,
    },
    Scope {
        store: String,
        scope: Option<String>,
    },
}

#[derive(Serialize)]
struct InfoRow {
    name: String,
    width: Option<u32>,
}

#[derive(Serialize)]
struct InfoResponse {
    time_unit: Option<String>,
    end_tick: u64,
    rows: Vec<InfoRow>,
}

struct ServeError {
    code: i32,
    message: String,
}

impl ServeError {
    fn usage(message: impl Into<String>) -> Self {
        Self {
            code: 2,
            message: message.into(),
        }
    }

    fn io(message: impl Into<String>) -> Self {
        Self {
            code: 1,
            message: message.into(),
        }
    }

    fn unusable(token: &str) -> Self {
        Self {
            code: 3,
            message: token.to_string(),
        }
    }
}

#[derive(Clone, PartialEq, Eq)]
struct StoreKey {
    path: PathBuf,
    len: u64,
    mtime_ns: u128,
    #[cfg(unix)]
    dev: u64,
    #[cfg(unix)]
    ino: u64,
    #[cfg(unix)]
    ctime_sec: i64,
    #[cfg(unix)]
    ctime_nsec: i64,
}

fn store_key(path: &Path) -> Result<StoreKey, ServeError> {
    let meta =
        fs::metadata(path).map_err(|e| ServeError::io(format!("{}: {e}", path.display())))?;
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map_or(0, |d| d.as_nanos());
    #[cfg(unix)]
    let (dev, ino, ctime_sec, ctime_nsec) = {
        use std::os::unix::fs::MetadataExt;
        (meta.dev(), meta.ino(), meta.ctime(), meta.ctime_nsec())
    };
    Ok(StoreKey {
        path: path.to_path_buf(),
        len: meta.len(),
        mtime_ns,
        #[cfg(unix)]
        dev,
        #[cfg(unix)]
        ino,
        #[cfg(unix)]
        ctime_sec,
        #[cfg(unix)]
        ctime_nsec,
    })
}

/// Pack 4-state (`0`, `1`, `x`, `z`) ASCII bit slices at 2 bits per bit (4x smaller).
/// Returns `false` if any byte is outside `0`/`1`/`x`/`z`.
fn pack_4state(bytes: &[u8], out: &mut Vec<u8>) -> bool {
    let start = out.len();
    for chunk in bytes.chunks(4) {
        let mut packed = 0u8;
        for (i, &b) in chunk.iter().enumerate() {
            let code = match b {
                b'0' => 0u8,
                b'1' => 1u8,
                b'x' => 2u8,
                b'z' => 3u8,
                _ => {
                    out.truncate(start);
                    return false;
                }
            };
            packed |= code << (i * 2);
        }
        out.push(packed);
    }
    true
}

fn unpack_4state(packed: &[u8], width: usize, out: &mut Vec<u8>) {
    out.clear();
    out.reserve(width);
    const LUT: [u8; 4] = *b"01xz";
    let mut remaining = width;
    for &byte in packed {
        let take = remaining.min(4);
        for i in 0..take {
            out.push(LUT[((byte >> (i * 2)) & 3) as usize]);
        }
        remaining -= take;
    }
}

enum StreamValues {
    /// Fixed-width 4-state packed bits (2 bits/bit, 4 bits/byte, no offset table).
    PackedBits {
        width: usize,
        stride: usize,
        data: Vec<u8>,
    },
    /// Variable-length or non-`01xz` raw ASCII bits.
    Bits {
        offsets: Vec<u32>,
        data: Vec<u8>,
    },
    Reals(Vec<f64>),
}

/// Compact, canonical-deduplicated transition stream for one FST handle.
struct CachedStream {
    ticks: Vec<u64>,
    values: StreamValues,
    bytes: usize,
}

impl CachedStream {
    fn len(&self) -> usize {
        self.ticks.len()
    }

    fn canonical_at(&self, index: usize) -> String {
        match &self.values {
            StreamValues::PackedBits {
                width,
                stride,
                data,
            } => {
                let mut scratch = Vec::with_capacity(*width);
                let start = index * *stride;
                unpack_4state(&data[start..start + *stride], *width, &mut scratch);
                RawFstValue::Bits(&scratch)
                    .to_canonical()
                    .unwrap_or_else(|| "x".to_string())
            }
            StreamValues::Bits { offsets, data } => {
                let start = offsets[index] as usize;
                let end = offsets[index + 1] as usize;
                RawFstValue::Bits(&data[start..end])
                    .to_canonical()
                    .unwrap_or_else(|| "x".to_string())
            }
            StreamValues::Reals(reals) => RawFstValue::Real(reals[index])
                .to_canonical()
                .unwrap_or_else(|| "x".to_string()),
        }
    }
}

struct StreamBuilder {
    is_real: bool,
    width: usize,
    stride: usize,
    packed: bool,
    ticks: Vec<u64>,
    offsets: Vec<u32>,
    data: Vec<u8>,
    reals: Vec<f64>,
    last: RawBuf,
    overflowed: bool,
    too_large: bool,
}

impl StreamBuilder {
    fn new(is_real: bool, width: u32) -> Self {
        let width = width as usize;
        let packed = !is_real && width > 0;
        let stride = width.div_ceil(4);
        Self {
            is_real,
            width,
            stride,
            packed,
            ticks: Vec::new(),
            offsets: if is_real || packed {
                Vec::new()
            } else {
                vec![0]
            },
            data: Vec::new(),
            reals: Vec::new(),
            last: RawBuf::unknown(),
            overflowed: false,
            too_large: false,
        }
    }

    fn approx_bytes(&self) -> usize {
        self.ticks.len() * 8 + self.offsets.len() * 4 + self.data.len() + self.reals.len() * 8
    }

    fn clear_overflow(&mut self, too_large: bool) {
        self.overflowed = true;
        self.too_large |= too_large;
        self.ticks = Vec::new();
        self.offsets = Vec::new();
        self.data = Vec::new();
        self.reals = Vec::new();
    }

    fn unpack_to_var_bits(&mut self) {
        let count = self.ticks.len();
        let mut new_offsets = Vec::with_capacity(count + 1);
        let mut new_data = Vec::with_capacity(count * self.width);
        let mut tmp = Vec::with_capacity(self.width);
        new_offsets.push(0u32);
        for i in 0..count {
            let s = i * self.stride;
            unpack_4state(&self.data[s..s + self.stride], self.width, &mut tmp);
            new_data.extend_from_slice(&tmp);
            new_offsets.push(new_data.len() as u32);
        }
        self.packed = false;
        self.offsets = new_offsets;
        self.data = new_data;
    }

    fn push(&mut self, tick: u64, value: RawFstValue<'_>, max_single_bytes: usize) {
        if self.overflowed {
            return;
        }
        if tick == 0 {
            self.last.assign(value);
            if self.ticks.first() == Some(&0) {
                match value {
                    RawFstValue::Bits(bytes) => {
                        if self.packed {
                            if bytes.len() == self.width {
                                self.data.clear();
                                if pack_4state(bytes, &mut self.data) {
                                    return;
                                }
                            }
                            // Only tick 0 exists in `ticks`; switch directly to var-bits
                            // storage without unpacking the cleared buffer.
                            self.packed = false;
                            self.offsets.clear();
                            self.offsets.push(0);
                            self.data.clear();
                            self.data.extend_from_slice(bytes);
                            self.offsets.push(self.data.len() as u32);
                            return;
                        }
                        self.data.clear();
                        self.data.extend_from_slice(bytes);
                        self.offsets[1] = self.data.len() as u32;
                    }
                    RawFstValue::Real(r) => self.reals[0] = r,
                }
            } else {
                self.append(0, value);
            }
            if self.approx_bytes() > max_single_bytes {
                self.clear_overflow(true);
            }
            return;
        }
        if self.last.equals(value) {
            return;
        }
        self.last.assign(value);
        self.append(tick, value);
        if self.approx_bytes() > max_single_bytes {
            self.clear_overflow(true);
        }
    }

    fn append(&mut self, tick: u64, value: RawFstValue<'_>) {
        match value {
            RawFstValue::Bits(bytes) => {
                if self.packed {
                    if bytes.len() == self.width && pack_4state(bytes, &mut self.data) {
                        self.ticks.push(tick);
                        return;
                    }
                    self.unpack_to_var_bits();
                }
                if self.data.len().saturating_add(bytes.len()) > u32::MAX as usize {
                    self.clear_overflow(true);
                    return;
                }
                self.ticks.push(tick);
                self.data.extend_from_slice(bytes);
                self.offsets.push(self.data.len() as u32);
            }
            RawFstValue::Real(r) => {
                self.ticks.push(tick);
                self.reals.push(r);
            }
        }
    }

    fn finish(self) -> Option<CachedStream> {
        if self.overflowed {
            return None;
        }
        let bytes = self.approx_bytes();
        let values = if self.is_real {
            StreamValues::Reals(self.reals)
        } else if self.packed {
            StreamValues::PackedBits {
                width: self.width,
                stride: self.stride,
                data: self.data,
            }
        } else {
            StreamValues::Bits {
                offsets: self.offsets,
                data: self.data,
            }
        };
        Some(CachedStream {
            ticks: self.ticks,
            values,
            bytes,
        })
    }
}

enum CacheSlot {
    Cached(CachedStream),
    TooLarge,
}

struct StreamCache {
    entries: FxHashMap<usize, CacheSlot>,
    lru: VecDeque<usize>,
    total_bytes: usize,
    max_bytes: usize,
    max_single_bytes: usize,
}

impl StreamCache {
    fn new(max_bytes: usize, max_single_bytes: usize) -> Self {
        Self {
            entries: FxHashMap::default(),
            lru: VecDeque::new(),
            total_bytes: 0,
            max_bytes,
            max_single_bytes,
        }
    }

    fn touch(&mut self, handle: usize) {
        if let Some(pos) = self.lru.iter().position(|&h| h == handle) {
            self.lru.remove(pos);
        }
        self.lru.push_back(handle);
    }

    fn insert(&mut self, handle: usize, slot: CacheSlot, pinned: &FxHashSet<usize>) {
        if let Some(CacheSlot::Cached(old)) = self.entries.remove(&handle) {
            self.total_bytes = self.total_bytes.saturating_sub(old.bytes);
        }
        let incoming = match &slot {
            CacheSlot::Cached(s) => s.bytes,
            CacheSlot::TooLarge => 0,
        };
        if incoming > self.max_bytes {
            self.entries.insert(handle, CacheSlot::TooLarge);
            self.touch(handle);
            return;
        }
        while self.total_bytes + incoming > self.max_bytes {
            let Some(pos) = self.lru.iter().position(|h| !pinned.contains(h)) else {
                // Every cached entry belongs to the active query; leave this handle
                // uncached rather than marking TooLarge so a smaller query can cache it.
                return;
            };
            let victim = self.lru.remove(pos).expect("valid pos");
            if let Some(CacheSlot::Cached(old)) = self.entries.remove(&victim) {
                self.total_bytes = self.total_bytes.saturating_sub(old.bytes);
            }
        }
        self.total_bytes += incoming;
        self.entries.insert(handle, slot);
        self.touch(handle);
    }

    fn get(&self, handle: usize) -> Option<&CachedStream> {
        match self.entries.get(&handle) {
            Some(CacheSlot::Cached(stream)) => Some(stream),
            _ => None,
        }
    }
}

struct TraceSession {
    key: StoreKey,
    cache: ColumnCache,
    scope_prefix: String,
    by_name: FxHashMap<String, usize>,
    streams: StreamCache,
}

impl TraceSession {
    fn load(key: StoreKey, max_bytes: usize, max_single_bytes: usize) -> Result<Self, ServeError> {
        let cache = ColumnCache::load_without_probe(&key.path)
            .map_err(|e| ServeError::io(format!("cannot load {}: {e}", key.path.display())))?;
        let scope_prefix = cache.scope_prefix().to_string();
        let mut by_name: FxHashMap<String, usize> =
            FxHashMap::with_capacity_and_hasher(cache.signals.len(), Default::default());
        for (idx, signal) in cache.signals.iter().enumerate() {
            by_name.entry(signal.name.clone()).or_insert(idx);
        }
        Ok(Self {
            key,
            cache,
            scope_prefix,
            by_name,
            streams: StreamCache::new(max_bytes, max_single_bytes),
        })
    }

    fn resolve_exact(&self, name: &str, option: &str) -> Result<usize, ServeError> {
        if let Some(&idx) = self.by_name.get(name) {
            return Ok(idx);
        }
        if !self.scope_prefix.is_empty() {
            let full = format!("{}{name}", self.scope_prefix);
            if let Some(&idx) = self.by_name.get(&full) {
                return Ok(idx);
            }
        }
        Err(ServeError::usage(
            self.cache.exact_signal(name, option).unwrap_err(),
        ))
    }

    fn query_window(
        &mut self,
        signals: &[String],
        time: &str,
        columns: u64,
    ) -> Result<Window, ServeError> {
        if self.cache.signals.is_empty() {
            return Err(ServeError::usage(
                crate::cache::no_signals_in_store_message(),
            ));
        }
        let mut rows_spec: Vec<(usize, Radix)> = Vec::with_capacity(signals.len());
        for spec in signals {
            let (name, radix) = parse_radix_suffix(spec).map_err(ServeError::usage)?;
            let idx = self.resolve_exact(&name, "window")?;
            rows_spec.push((idx, radix));
        }
        let (start, end) = resolve_window(time, &self.cache).map_err(ServeError::usage)?;
        if columns == 0 {
            return Err(ServeError::usage("--columns must be at least 1"));
        }

        let mut pinned: FxHashSet<usize> = FxHashSet::default();
        let mut uncached_positions: Vec<usize> = Vec::new();
        let mut uncached_specs: Vec<(usize, Radix)> = Vec::new();
        let mut out_rows: Vec<Option<WindowRow>> = Vec::with_capacity(rows_spec.len());

        for (pos, &(idx, radix)) in rows_spec.iter().enumerate() {
            let handle = self.cache.signals[idx].group_id as usize;
            pinned.insert(handle);
            if self.streams.get(handle).is_some() {
                self.streams.touch(handle);
                let stream = self.streams.get(handle).expect("checked above");
                out_rows.push(Some(thin_cached_row(
                    &self.cache.signals[idx],
                    stream,
                    radix,
                    start,
                    end,
                    columns,
                )));
            } else {
                out_rows.push(None);
                uncached_positions.push(pos);
                uncached_specs.push((idx, radix));
            }
        }

        if !uncached_specs.is_empty() {
            // Only build cached full-trace streams when the requested window already
            // spans `[0, sim_end_tick]` (zero extra FST ticks read, single pass).
            // Narrow windows go straight to `window_rows` on the already-open FST.
            let full_range = start == 0 && end >= self.cache.sim_end_tick;
            if full_range {
                self.fill_and_thin_full_range(
                    &uncached_positions,
                    &uncached_specs,
                    &pinned,
                    end,
                    columns,
                    &mut out_rows,
                );
            } else {
                let fallback = window_rows(&self.cache, &uncached_specs, start, end, columns);
                for (pos, row) in uncached_positions.into_iter().zip(fallback.rows) {
                    out_rows[pos] = Some(row);
                }
            }
        }

        Ok(Window {
            start,
            end,
            columns,
            rows: out_rows.into_iter().map(|r| r.expect("filled")).collect(),
        })
    }

    fn fill_and_thin_full_range(
        &mut self,
        uncached_positions: &[usize],
        uncached_specs: &[(usize, Radix)],
        pinned: &FxHashSet<usize>,
        end: u64,
        columns: u64,
        out_rows: &mut [Option<WindowRow>],
    ) {
        let indices: Vec<usize> = uncached_specs.iter().map(|&(i, _)| i).collect();
        let mut thinners: Vec<Thinner> = (0..uncached_specs.len())
            .map(|_| Thinner::new(0, end, columns))
            .collect();

        // Build at most one StreamBuilder per distinct eligible handle, bounded by
        // `max_bytes` across the whole request so decode memory cannot spike.
        let max_bytes = self.streams.max_bytes;
        let max_single = self.streams.max_single_bytes;
        let mut handle_to_builder: FxHashMap<usize, usize> = FxHashMap::default();
        let mut row_builder: Vec<Option<usize>> = Vec::with_capacity(uncached_specs.len());
        let mut builders: Vec<(usize, StreamBuilder)> = Vec::new();
        for &(sig_idx, _) in uncached_specs {
            let sig = &self.cache.signals[sig_idx];
            let handle = sig.group_id as usize;
            if matches!(self.streams.entries.get(&handle), Some(CacheSlot::TooLarge)) {
                row_builder.push(None);
                continue;
            }
            if let Some(&b_idx) = handle_to_builder.get(&handle) {
                row_builder.push(Some(b_idx));
                continue;
            }
            let b_idx = builders.len();
            handle_to_builder.insert(handle, b_idx);
            builders.push((handle, StreamBuilder::new(sig.is_real(), sig.width)));
            row_builder.push(Some(b_idx));
        }

        let mut batch_bytes: usize = 0;
        self.cache
            .read_window_raw(&indices, 0, end, |row, tick, value| {
                thinners[row].push(tick, value);
                if let Some(b_idx) = row_builder[row] {
                    let (_, ref mut builder) = builders[b_idx];
                    if !builder.overflowed {
                        let before = builder.approx_bytes();
                        builder.push(tick, value, max_single);
                        let after = builder.approx_bytes();
                        batch_bytes = batch_bytes.saturating_sub(before).saturating_add(after);
                        if !builder.overflowed && batch_bytes > max_bytes {
                            batch_bytes = batch_bytes.saturating_sub(after);
                            builder.clear_overflow(false);
                        }
                    }
                }
                ControlFlow::Continue(())
            });

        for ((&pos, &(sig_idx, radix)), thinner) in uncached_positions
            .iter()
            .zip(uncached_specs.iter())
            .zip(thinners)
        {
            let signal = &self.cache.signals[sig_idx];
            let (initial, thinned) = thinner.finish();
            out_rows[pos] = Some(WindowRow {
                name: signal.name.clone(),
                width: signal.width,
                initial: shown(signal, &initial, radix),
                changes: thinned
                    .into_iter()
                    .map(|(tick, count, stored)| WindowChange {
                        tick,
                        count,
                        value: shown(signal, &stored, radix),
                    })
                    .collect(),
            });
        }

        for (handle, builder) in builders {
            let too_large = builder.too_large;
            match builder.finish() {
                Some(stream) => self
                    .streams
                    .insert(handle, CacheSlot::Cached(stream), pinned),
                None if too_large => self.streams.insert(handle, CacheSlot::TooLarge, pinned),
                None => {}
            }
        }
    }

    fn query_seek(
        &mut self,
        signal_spec: &str,
        from_str: &str,
        direction_str: &str,
        matching: &str,
    ) -> Result<Seek, ServeError> {
        if self.cache.signals.is_empty() {
            return Err(ServeError::usage(
                crate::cache::no_signals_in_store_message(),
            ));
        }
        let (name, radix) = parse_radix_suffix(signal_spec).map_err(ServeError::usage)?;
        let target = Target::parse(matching).map_err(ServeError::usage)?;
        let index = self.resolve_exact(&name, "seek")?;
        let from = parse_tick(from_str, &self.cache).map_err(ServeError::usage)?;
        let direction = Direction::parse(direction_str).map_err(ServeError::usage)?;

        let handle = self.cache.signals[index].group_id as usize;
        if self.streams.get(handle).is_some() {
            self.streams.touch(handle);
            let stream = self.streams.get(handle).expect("checked above");
            return Ok(seek_cached_row(
                &self.cache.signals[index],
                stream,
                radix,
                from,
                direction,
                &target,
                matching,
            ));
        }
        Ok(crate::seek::seek(
            &self.cache,
            (index, radix),
            from,
            direction,
            &target,
            matching,
        ))
    }

    fn query_info(&self, rows: &[String]) -> InfoResponse {
        let time_unit = self
            .cache
            .timescale_exponent
            .map(|_| self.cache.timescale_str.clone());
        let rows = rows
            .iter()
            .map(|name| InfoRow {
                name: name.clone(),
                width: self
                    .by_name
                    .get(name)
                    .map(|&idx| self.cache.signals[idx].width),
            })
            .collect();
        InfoResponse {
            time_unit,
            end_tick: self.cache.sim_end_tick,
            rows,
        }
    }
}

fn thin_cached_row(
    signal: &crate::cache::CachedSignal,
    stream: &CachedStream,
    radix: Radix,
    start: u64,
    end: u64,
    columns: u64,
) -> WindowRow {
    let ticks = &stream.ticks;
    let pos = ticks.partition_point(|&t| t <= start);
    let initial_stored = if pos > 0 {
        stream.canonical_at(pos - 1)
    } else {
        "x".to_string()
    };
    let end_pos = pos + ticks[pos..].partition_point(|&t| t <= end);
    let span = u128::from(end - start);
    let cols = u128::from(columns);
    let mut changes: Vec<WindowChange> = Vec::new();
    let mut cur = pos;
    while cur < end_pos {
        let t = ticks[cur];
        let col = (u128::from(t - start - 1) * cols / span) as u64;
        // Exact highest tick still mapping to `col`.
        let delta_hi = (u128::from(col + 1) * span - 1) / cols;
        let col_end = u64::try_from(u128::from(start) + 1 + delta_hi)
            .unwrap_or(end)
            .min(end);
        let next = cur + ticks[cur..end_pos].partition_point(|&tk| tk <= col_end);
        let last_idx = next - 1;
        let count = (next - cur) as u64;
        let stored = stream.canonical_at(last_idx);
        changes.push(WindowChange {
            tick: ticks[last_idx],
            count,
            value: shown(signal, &stored, radix),
        });
        cur = next;
    }
    WindowRow {
        name: signal.name.clone(),
        width: signal.width,
        initial: shown(signal, &initial_stored, radix),
        changes,
    }
}

fn seek_cached_row(
    signal: &crate::cache::CachedSignal,
    stream: &CachedStream,
    radix: Radix,
    from: u64,
    direction: Direction,
    target: &Target,
    matching: &str,
) -> Seek {
    let ticks = &stream.ticks;
    let found_idx = match direction {
        Direction::Next if from < u64::MAX => {
            let pos = ticks.partition_point(|&t| t <= from);
            (pos..stream.len()).find(|&i| target.accepts(&stream.canonical_at(i)))
        }
        Direction::Previous if from > 0 => {
            let pos = ticks.partition_point(|&t| t < from);
            (0..pos)
                .rev()
                .find(|&i| ticks[i] != 0 && target.accepts(&stream.canonical_at(i)))
        }
        _ => None,
    };
    Seek {
        name: signal.name.clone(),
        width: signal.width,
        from,
        direction: direction.name(),
        matching: matching.to_string(),
        change: found_idx.map(|idx| {
            let stored = stream.canonical_at(idx);
            SeekChange {
                tick: ticks[idx],
                value: shown(signal, &stored, radix),
            }
        }),
    }
}

/// Stateful warm query server for one persistent worker process.
pub struct ServeEngine {
    sessions: Vec<TraceSession>,
    max_stream_cache_bytes: usize,
    max_single_stream_bytes: usize,
}

impl Default for ServeEngine {
    fn default() -> Self {
        Self::new()
    }
}

impl ServeEngine {
    pub fn new() -> Self {
        Self::with_limits(
            DEFAULT_MAX_STREAM_CACHE_BYTES,
            DEFAULT_MAX_SINGLE_STREAM_BYTES,
        )
    }

    pub fn with_limits(max_stream_cache_bytes: usize, max_single_stream_bytes: usize) -> Self {
        Self {
            sessions: Vec::new(),
            max_stream_cache_bytes,
            max_single_stream_bytes,
        }
    }

    fn session_for(
        &mut self,
        store: &str,
        inspect_token: &impl Fn(&Path) -> &'static str,
    ) -> Result<&mut TraceSession, ServeError> {
        let path = Path::new(store);
        let token = inspect_token(path);
        if token != "viable" {
            self.sessions.retain(|s| s.key.path != path);
            return Err(ServeError::unusable(token));
        }
        let key = store_key(path)?;
        if let Some(pos) = self.sessions.iter().position(|s| s.key == key) {
            if pos != 0 {
                let s = self.sessions.remove(pos);
                self.sessions.insert(0, s);
            }
            return Ok(&mut self.sessions[0]);
        }
        // Drop any stale session for the same path before loading the replacement.
        self.sessions.retain(|s| s.key.path != key.path);
        let session = TraceSession::load(
            key,
            self.max_stream_cache_bytes,
            self.max_single_stream_bytes,
        )?;
        if self.sessions.len() >= MAX_SESSIONS {
            self.sessions.pop();
        }
        self.sessions.insert(0, session);
        Ok(&mut self.sessions[0])
    }

    /// Execute one request and return its raw response payload bytes.
    pub fn handle(
        &mut self,
        request: ServeRequest,
        inspect_token: impl Fn(&Path) -> &'static str,
    ) -> Result<Vec<u8>, (i32, String)> {
        let result: Result<Vec<u8>, ServeError> = match request {
            ServeRequest::Info { store, rows } => {
                self.session_for(&store, &inspect_token).and_then(|s| {
                    serde_json::to_vec(&s.query_info(&rows))
                        .map_err(|e| ServeError::io(e.to_string()))
                })
            }
            ServeRequest::Window {
                store,
                signals,
                time,
                columns,
            } => self.session_for(&store, &inspect_token).and_then(|s| {
                let win = s.query_window(&signals, &time, columns)?;
                serde_json::to_vec(&win).map_err(|e| ServeError::io(e.to_string()))
            }),
            ServeRequest::Seek {
                store,
                signal,
                from,
                direction,
                matching,
            } => self.session_for(&store, &inspect_token).and_then(|s| {
                let ans = s.query_seek(&signal, &from, &direction, &matching)?;
                serde_json::to_vec(&ans).map_err(|e| ServeError::io(e.to_string()))
            }),
            ServeRequest::Scope { store, scope } => {
                self.session_for(&store, &inspect_token).and_then(|s| {
                    let listing = s
                        .cache
                        .scopes
                        .list(scope.as_deref(), |i| {
                            let sig = &s.cache.signals[i];
                            (sig.name.as_str(), sig.width)
                        })
                        .map_err(ServeError::usage)?;
                    serde_json::to_vec(&listing).map_err(|e| ServeError::io(e.to_string()))
                })
            }
        };
        result.map_err(|e| (e.code, e.message))
    }
}

/// Run the stdio JSON-lines serve loop until stdin closes.
pub fn run_stdio(inspect_token: impl Fn(&Path) -> &'static str) -> io::Result<()> {
    let mut engine = ServeEngine::new();
    let mut reader = BufReader::new(io::stdin().lock());
    let mut writer = BufWriter::with_capacity(64 * 1024, io::stdout().lock());
    let mut line = String::new();
    loop {
        line.clear();
        if reader.read_line(&mut line)? == 0 {
            return Ok(());
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        match serde_json::from_str::<ServeRequest>(trimmed) {
            Ok(req) => match engine.handle(req, &inspect_token) {
                Ok(payload) => {
                    writeln!(writer, "OK {}", payload.len())?;
                    writer.write_all(&payload)?;
                    writer.write_all(b"\n")?;
                }
                Err((code, msg)) => {
                    let clean = msg.replace(['\r', '\n'], " ");
                    writeln!(writer, "ERR {code} {clean}")?;
                }
            },
            Err(err) => {
                let clean = err.to_string().replace(['\r', '\n'], " ");
                writeln!(writer, "ERR 2 invalid request: {clean}")?;
            }
        }
        writer.flush()?;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn build_test_fst(vcd: &str, dest: &Path) {
        let mut reader = io::BufReader::new(vcd.as_bytes());
        let header = crate::parser::parse_header(&mut reader);
        let mut handler = crate::fst::FstBuildHandler::new(&header, None, dest).unwrap();
        handler.parse_bytes(&mut reader, None).unwrap();
        handler.finalize_and_write().unwrap();
    }

    #[test]
    fn stream_builder_tick0_packed_to_nine_state_does_not_panic() {
        let mut builder = StreamBuilder::new(false, 4);
        builder.push(0, RawFstValue::Bits(b"01xz"), 1024);
        builder.push(0, RawFstValue::Bits(b"u0h-"), 1024);
        builder.push(10, RawFstValue::Bits(b"1111"), 1024);
        let stream = builder.finish().expect("fits in limit");
        assert_eq!(stream.ticks, vec![0, 10]);
        assert_eq!(stream.canonical_at(0), "u0h-");
        assert_eq!(stream.canonical_at(1), "F");
    }

    #[test]
    fn narrow_window_skips_full_cache_and_unusable_store_returns_code_3() {
        let dir = tempfile::tempdir().unwrap();
        let fst = dir.path().join("t.fst");
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 8 ! a $end
$upscope $end
$enddefinitions $end
#0
b00000001 !
#10
b00000010 !
#20
b00000011 !
#30
b00000100 !
";
        build_test_fst(vcd, &fst);
        let store = fst.to_string_lossy().to_string();
        let mut engine = ServeEngine::new();

        // Non-viable store is rejected with code 3.
        let err = engine
            .handle(
                ServeRequest::Window {
                    store: store.clone(),
                    signals: vec!["tb.a%h".to_string()],
                    time: "0t:10t".to_string(),
                    columns: 10,
                },
                |_| "malformed",
            )
            .unwrap_err();
        assert_eq!(err, (3, "malformed".to_string()));

        // Narrow window does not populate the full-trace stream cache.
        let narrow = engine
            .handle(
                ServeRequest::Window {
                    store: store.clone(),
                    signals: vec!["tb.a%h".to_string()],
                    time: "10t:20t".to_string(),
                    columns: 10,
                },
                |_| "viable",
            )
            .unwrap();
        let cold = ColumnCache::load_without_probe(&fst).unwrap();
        let expected =
            serde_json::to_vec(&window_rows(&cold, &[(0, Radix::Hex)], 10, 20, 10)).unwrap();
        assert_eq!(narrow, expected);
        assert!(engine.sessions[0].streams.entries.is_empty());

        // Full-range window warms the cache in one pass.
        let _full = engine
            .handle(
                ServeRequest::Window {
                    store,
                    signals: vec!["tb.a%h".to_string()],
                    time: "0t:30t".to_string(),
                    columns: 10,
                },
                |_| "viable",
            )
            .unwrap();
        assert_eq!(engine.sessions[0].streams.entries.len(), 1);
    }

    #[test]
    fn stream_cache_eviction_too_large_and_uncached_fallback() {
        let dir = tempfile::tempdir().unwrap();
        let fst = dir.path().join("evict.fst");
        let mut vcd = String::from(
            "$timescale 1ns $end\n\
             $scope module tb $end\n\
             $var wire 8 ! a $end\n\
             $var wire 8 \" b $end\n\
             $var wire 8 # c $end\n\
             $upscope $end\n\
             $enddefinitions $end\n",
        );
        for t in 0..40u64 {
            vcd.push_str(&format!("#{t}\nb{:08b} !\n", t & 0xff));
            if t < 8 {
                vcd.push_str(&format!(
                    "b{:08b} \"\nb{:08b} #\n",
                    (t + 1) & 0xff,
                    (t + 2) & 0xff
                ));
            }
        }
        build_test_fst(&vcd, &fst);
        let cold = ColumnCache::load_without_probe(&fst).unwrap();
        let store = fst.to_string_lossy().to_string();

        // max_bytes=120, max_single=100:
        // - `a` alone has 40 * (8+2) = 400 B > 100 -> marked TooLarge.
        // - `b` and `c` each have 8 * (8+2) = 80 B <= 100; queried together they hit batch
        //   overflow (160 > 120), so `c` is left uncached (not TooLarge) and caches when
        //   queried alone, evicting `b`.
        let mut engine = ServeEngine::with_limits(120, 100);
        let first_a = engine
            .handle(
                ServeRequest::Window {
                    store: store.clone(),
                    signals: vec!["tb.a%h".to_string()],
                    time: "0t:39t".to_string(),
                    columns: 20,
                },
                |_| "viable",
            )
            .unwrap();
        let expected_a =
            serde_json::to_vec(&window_rows(&cold, &[(0, Radix::Hex)], 0, 39, 20)).unwrap();
        assert_eq!(first_a, expected_a);
        let ha = cold.signals[0].group_id as usize;
        let hb = cold.signals[1].group_id as usize;
        let hc = cold.signals[2].group_id as usize;
        assert!(matches!(
            engine.sessions[0].streams.entries.get(&ha),
            Some(CacheSlot::TooLarge)
        ));

        // Batch overflow leaves the dropped signal uncached (not TooLarge) while the other caches.
        let both_bc = engine
            .handle(
                ServeRequest::Window {
                    store: store.clone(),
                    signals: vec!["tb.b%h".to_string(), "tb.c%h".to_string()],
                    time: "0t:39t".to_string(),
                    columns: 20,
                },
                |_| "viable",
            )
            .unwrap();
        let expected_bc = serde_json::to_vec(&window_rows(
            &cold,
            &[(1, Radix::Hex), (2, Radix::Hex)],
            0,
            39,
            20,
        ))
        .unwrap();
        assert_eq!(both_bc, expected_bc);
        let b_cached = engine.sessions[0].streams.get(hb).is_some();
        let c_cached = engine.sessions[0].streams.get(hc).is_some();
        assert_ne!(b_cached, c_cached, "exactly one of b/c should fit in 120 B");
        let (kept_h, dropped_h, dropped_name, dropped_idx) = if b_cached {
            (hb, hc, "tb.c%h", 2)
        } else {
            (hc, hb, "tb.b%h", 1)
        };
        assert!(!engine.sessions[0].streams.entries.contains_key(&dropped_h));

        // Querying the dropped signal alone caches it and evicts the kept one.
        let second = engine
            .handle(
                ServeRequest::Window {
                    store: store.clone(),
                    signals: vec![dropped_name.to_string()],
                    time: "0t:39t".to_string(),
                    columns: 20,
                },
                |_| "viable",
            )
            .unwrap();
        let expected_second =
            serde_json::to_vec(&window_rows(&cold, &[(dropped_idx, Radix::Hex)], 0, 39, 20))
                .unwrap();
        assert_eq!(second, expected_second);
        assert!(engine.sessions[0].streams.get(dropped_h).is_some());
        assert!(engine.sessions[0].streams.get(kept_h).is_none());
        assert!(engine.sessions[0].streams.total_bytes <= 120);

        // Subsequent narrow query on TooLarge signal `a` matches cold via fallback.
        let narrow_a = engine
            .handle(
                ServeRequest::Window {
                    store,
                    signals: vec!["tb.a%h".to_string()],
                    time: "5t:25t".to_string(),
                    columns: 10,
                },
                |_| "viable",
            )
            .unwrap();
        let expected_na =
            serde_json::to_vec(&window_rows(&cold, &[(0, Radix::Hex)], 5, 25, 10)).unwrap();
        assert_eq!(narrow_a, expected_na);
    }

    #[test]
    fn serve_matches_cold_window_and_seek_and_reloads_on_replace() {
        let dir = tempfile::tempdir().unwrap();
        let fst = dir.path().join("t.fst");
        let vcd1 = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 8 \" data $end
$var wire 1 ! clk_alias $end
$var real 64 # temp $end
$upscope $end
$enddefinitions $end
#0
0!
b00000000 \"
r1.5 #
#10
1!
b00001010 \"
#20
0!
bxxxx1111 \"
r2.25 #
#30
1!
bzzzz0000 \"
#40
0!
b11110101 \"
";
        build_test_fst(vcd1, &fst);
        let cold = ColumnCache::load_without_probe(&fst).unwrap();
        let mut engine = ServeEngine::new();
        let store = fst.to_string_lossy().to_string();

        // Warm via full-range window, then verify narrow windows match cold.
        for (start, end, cols) in [(0, 40, 20), (0, 40, 4), (5, 35, 10), (10, 11, 1)] {
            let warm_bytes = engine
                .handle(
                    ServeRequest::Window {
                        store: store.clone(),
                        signals: vec![
                            "tb.clk%b".to_string(),
                            "tb.data%h".to_string(),
                            "tb.clk_alias%b".to_string(),
                            "tb.temp%h".to_string(),
                        ],
                        time: format!("{start}t:{end}t"),
                        columns: cols,
                    },
                    |_| "viable",
                )
                .unwrap();
            let specs = vec![
                (cold.exact_signal("tb.clk", "window").unwrap(), Radix::Bin),
                (cold.exact_signal("tb.data", "window").unwrap(), Radix::Hex),
                (
                    cold.exact_signal("tb.clk_alias", "window").unwrap(),
                    Radix::Bin,
                ),
                (cold.exact_signal("tb.temp", "window").unwrap(), Radix::Hex),
            ];
            let cold_win = window_rows(&cold, &specs, start, end, cols);
            let cold_bytes = serde_json::to_vec(&cold_win).unwrap();
            assert_eq!(warm_bytes, cold_bytes, "window {start}:{end}/{cols}");
        }

        for (from, dir_str, dir_enum, matching, target) in [
            (0, "next", Direction::Next, "change", Target::Change),
            (10, "next", Direction::Next, "change", Target::Change),
            (
                0,
                "next",
                Direction::Next,
                "8'hf5",
                Target::Value("f5".to_string()),
            ),
            (
                40,
                "previous",
                Direction::Previous,
                "change",
                Target::Change,
            ),
            (
                35,
                "previous",
                Direction::Previous,
                "8'ha",
                Target::Value("a".to_string()),
            ),
        ] {
            let warm_bytes = engine
                .handle(
                    ServeRequest::Seek {
                        store: store.clone(),
                        signal: "tb.data%h".to_string(),
                        from: format!("{from}t"),
                        direction: dir_str.to_string(),
                        matching: matching.to_string(),
                    },
                    |_| "viable",
                )
                .unwrap();
            let idx = cold.exact_signal("tb.data", "seek").unwrap();
            let cold_seek =
                crate::seek::seek(&cold, (idx, Radix::Hex), from, dir_enum, &target, matching);
            let cold_bytes = serde_json::to_vec(&cold_seek).unwrap();
            assert_eq!(warm_bytes, cold_bytes, "seek {from} {dir_str} {matching}");
        }

        // Replace the file via atomic rename with a new inode; session reloads and drops old one.
        let vcd2 = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$upscope $end
$enddefinitions $end
#0
1!
#50
0!
";
        let staged = dir.path().join("t.new.fst");
        build_test_fst(vcd2, &staged);
        fs::rename(&staged, &fst).unwrap();
        let info_bytes = engine
            .handle(
                ServeRequest::Info {
                    store,
                    rows: vec!["tb.clk".to_string()],
                },
                |_| "viable",
            )
            .unwrap();
        let info: serde_json::Value = serde_json::from_slice(&info_bytes).unwrap();
        assert_eq!(info["end_tick"], 50);
        assert_eq!(engine.sessions.len(), 1);
    }
}
