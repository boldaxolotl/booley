//! `bwave register PATH --as ALIAS [--build]`: record a trace in the session
//! store `registered_trace::resolve` reads, as the Booley `bwave` wrapper does.
//!
//! The store is rewritten without re-encoding the entries Python wrote: each
//! alias's value is kept as its source text, so escapes, integers of any size,
//! key order and layout survive a native registration byte for byte.

use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::{ErrorKind, Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::process;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::de::IgnoredAny;
use serde_json::value::RawValue;

use bwave::cache::ColumnCache;

use crate::registered_trace::{session_store, Entries, DEFAULT_ALIAS};
use crate::trace_discovery::{convert, discover, Discovered};

const LOCK_TIMEOUT: Duration = Duration::from_secs(5);
const LOCK_POLL: Duration = Duration::from_millis(100);
const FST_HEADER_LENGTH: u64 = 329;
const FST_MIN_SIZE: u64 = 16;
const FST_MAX_BLOCK_SCAN: usize = 4096;
const FST_VALUE_CHANGE_BLOCKS: [u8; 3] = [1, 5, 8];
const DIAGNOSTIC_TAIL_CHARS: usize = 4000;

/// A JSON object as `(key, source text of the value)`, in file order.
pub(crate) type Fields = Vec<(String, String)>;

pub(crate) fn exit_with(code: i32, message: &str) -> ! {
    eprintln!("{message}");
    process::exit(code)
}

/// `shlex.quote`.
pub(crate) fn shell_quote(text: &str) -> String {
    let safe = |c: char| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c);
    if !text.is_empty() && text.chars().all(safe) {
        return text.to_string();
    }
    format!("'{}'", text.replace('\'', "'\"'\"'"))
}

/// How far a store gets as an FST: the structural verdict `bwave inspect` prints.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum StoreStructure {
    Missing,
    NotRegular,
    TooSmall,
    Malformed,
    NoValueChanges,
    Viable,
}

impl StoreStructure {
    /// The spelling the Booley wrapper reads.
    pub(crate) fn token(self) -> &'static str {
        match self {
            Self::Missing => "missing",
            Self::NotRegular => "not_regular",
            Self::TooSmall => "too_small",
            Self::Malformed => "malformed",
            Self::NoValueChanges => "no_value_changes",
            Self::Viable => "viable",
        }
    }
}

/// Classify `path`: a store is viable with a header block and a value-change
/// block soon after it. Metadata follows symlinks, so a broken link is
/// missing and a link loop is not regular.
pub(crate) fn store_structure(path: &Path) -> StoreStructure {
    let metadata = match fs::metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == ErrorKind::NotFound => return StoreStructure::Missing,
        Err(_) => return StoreStructure::NotRegular,
    };
    if !metadata.is_file() {
        return StoreStructure::NotRegular;
    }
    let size = metadata.len();
    if size < FST_MIN_SIZE {
        return StoreStructure::TooSmall;
    }
    scan_blocks(path, size).unwrap_or_else(|error| {
        if error.kind() == ErrorKind::UnexpectedEof {
            StoreStructure::Malformed
        } else {
            StoreStructure::NotRegular
        }
    })
}

fn scan_blocks(path: &Path, size: u64) -> std::io::Result<StoreStructure> {
    let mut file = File::open(path)?;
    let mut block = [0u8; 9];
    file.read_exact(&mut block)?;
    let length = |block: &[u8; 9]| u64::from_be_bytes(block[1..].try_into().unwrap());
    if block[0] != 0 || length(&block) != FST_HEADER_LENGTH {
        return Ok(StoreStructure::Malformed);
    }
    let mut offset = 1 + FST_HEADER_LENGTH;
    for _ in 0..FST_MAX_BLOCK_SCAN {
        if offset >= size {
            return Ok(StoreStructure::NoValueChanges);
        }
        file.seek(SeekFrom::Start(offset))?;
        file.read_exact(&mut block)?;
        if FST_VALUE_CHANGE_BLOCKS.contains(&block[0]) {
            return Ok(StoreStructure::Viable);
        }
        let next = length(&block)
            .checked_add(1 + offset)
            .filter(|next| length(&block) > 0 && *next <= size);
        match next {
            Some(next) => offset = next,
            None => return Ok(StoreStructure::Malformed),
        }
    }
    Ok(StoreStructure::Malformed)
}

/// Whether `path` is a viable store (`store_structure`).
pub(crate) fn structurally_usable(path: &Path) -> bool {
    store_structure(path) == StoreStructure::Viable
}

/// The tail of `trace_status.json` or `trace_incident.txt` in `folder`, or "".
pub(crate) fn trace_diagnostics(folder: &Path) -> String {
    for name in ["trace_status.json", "trace_incident.txt"] {
        let Ok(bytes) = fs::read(folder.join(name)) else {
            continue;
        };
        let text = String::from_utf8_lossy(&bytes);
        let detail = text.trim();
        if !detail.is_empty() {
            let skip = detail.chars().count().saturating_sub(DIAGNOSTIC_TAIL_CHARS);
            let tail: String = detail.chars().skip(skip).collect();
            return format!("\n\n--- {name} ---\n{tail}");
        }
    }
    String::new()
}

/// The store a `.vcd` registers as: the one `--build` writes beside it, or a refusal.
/// `diagnostics` is appended to the refusal, as a sim directory's conversion failure explains it.
fn raw_vcd_store(vcd: &Path, build: bool, diagnostics: &str) -> PathBuf {
    let out = vcd.with_extension("fst");
    let (vcd_arg, out_arg) = (
        shell_quote(&vcd.to_string_lossy()),
        shell_quote(&out.to_string_lossy()),
    );
    if !build {
        exit_with(
            2,
            &format!(
                "ERROR: {name} is a raw VCD; the query engine needs a built .fst store, so \
                 registering it would bind an unqueryable alias.\nBuild one first, then \
                 register it:\n  bwave build {vcd_arg} -o {out_arg}\n  bwave register \
                 {out_arg} --as ALIAS\nOr let register do both: bwave register {vcd_arg} \
                 --as ALIAS --build{diagnostics}",
                name = file_name(vcd)
            ),
        );
    }
    if out.exists() {
        exit_with(
            2,
            &format!(
                "ERROR: refusing to overwrite the existing {} with --build (it may have been \
                 built with a different --scope).\nRegister the store that is already \
                 there:\n  bwave register {out_arg} --as ALIAS\nOr rebuild it deliberately, \
                 then register:\n  bwave build {vcd_arg} -o {out_arg}",
                out.display()
            ),
        );
    }
    eprintln!(
        "[bwave] building {} from {} (--build) ...",
        file_name(&out),
        file_name(vcd)
    );
    if let Err(failure) = convert(vcd, &out) {
        let log = vcd.with_file_name("trace.fst.stderr");
        // The log is a convenience for the message below, which stands without it.
        let _ = fs::write(log, format!("{}\n", failure.detail));
        exit_with(
            1,
            &format!(
                "ERROR: could not build a queryable store from {}.\nRun `bwave build {vcd_arg} \
                 -o {out_arg}` directly to see the failure.{diagnostics}",
                vcd.display()
            ),
        );
    }
    out
}

/// The file to register: a built `.fst`, the `.fst` built from a `.vcd`, or what a sim directory holds.
fn trace_to_register(file: &str, build: bool) -> PathBuf {
    let target = Path::new(file);
    let suffix = target.extension().and_then(|ext| ext.to_str());
    if target.is_dir() {
        return match discover(target) {
            Discovered::Store(store) => store,
            Discovered::RawVcd { vcd, diagnostics } => raw_vcd_store(&vcd, build, &diagnostics),
        };
    }
    if !target.is_file() || !matches!(suffix, Some("fst" | "vcd")) {
        exit_with(1, &format!("ERROR: Not a trace file or directory: {file}"));
    }
    if suffix == Some("vcd") {
        return raw_vcd_store(target, build, "");
    }
    if !structurally_usable(target) {
        let folder = target.parent().unwrap_or(Path::new(""));
        exit_with(
            2,
            &format!(
                "ERROR: {file} is not a queryable waveform store: the FST header is \
                 missing or it contains no signal data.\nA header-only trace.fst is what \
                 a Verilator sim traced via the auto-generated --main writes \u{2014} \
                 re-run the sim with a custom C++ --exe main that drives tracing.{}",
                trace_diagnostics(folder)
            ),
        );
    }
    target.to_path_buf()
}

pub(crate) fn file_name(path: &Path) -> String {
    path.file_name()
        .map_or_else(String::new, |name| name.to_string_lossy().into_owned())
}

/// `YYYY-MM-DDTHH:MM:SSZ`, or `YYYYMMDDTHHMMSSZ` when `compact`, for `seconds` since the epoch.
fn utc_timestamp(seconds: u64, compact: bool) -> String {
    let days = (seconds / 86400) as i64;
    let rest = seconds % 86400;
    // Days since 0000-03-01, then the civil date (Hinnant's days-to-civil).
    let era = (days + 719_468).div_euclid(146_097);
    let day_of_era = (days + 719_468).rem_euclid(146_097);
    let year_of_era =
        (day_of_era - day_of_era / 1460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let month_index = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * month_index + 2) / 5 + 1;
    let month = if month_index < 10 {
        month_index + 3
    } else {
        month_index - 9
    };
    let year = year_of_era + era * 400 + i64::from(month <= 2);
    let (hour, minute, second) = (rest / 3600, rest % 3600 / 60, rest % 60);
    if compact {
        format!("{year:04}{month:02}{day:02}T{hour:02}{minute:02}{second:02}Z")
    } else {
        format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z")
    }
}

fn now_seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |elapsed| elapsed.as_secs())
}

/// A JSON string as Python's `json.dumps` writes it: every non-ASCII character
/// is a lowercase `\uXXXX` UTF-16 escape.
fn json_string(text: &str) -> String {
    let encoded = serde_json::to_string(text).expect("a string is always JSON");
    let mut out = String::with_capacity(encoded.len());
    let mut units = [0u16; 2];
    for c in encoded.chars() {
        if c.is_ascii() {
            out.push(c);
            continue;
        }
        for unit in c.encode_utf16(&mut units) {
            out.push_str(&format!("\\u{unit:04x}"));
        }
    }
    out
}

/// A JSON object in Python's `indent=2` layout at nesting `depth`.
pub(crate) fn object_text(fields: &Fields, depth: usize) -> String {
    if fields.is_empty() {
        return "{}".to_string();
    }
    let inner = "  ".repeat(depth + 1);
    let lines: Vec<String> = fields
        .iter()
        .map(|(key, value)| format!("{inner}{}: {value}", json_string(key)))
        .collect();
    format!("{{\n{}\n{}}}", lines.join(",\n"), "  ".repeat(depth))
}

pub(crate) fn fields_of(entries: Vec<(String, Box<RawValue>)>) -> Fields {
    entries
        .into_iter()
        .map(|(key, value)| (key, value.get().to_string()))
        .collect()
}

/// `text` as a JSON object's fields, or `None` when it is not an object.
pub(crate) fn object_fields(text: &str) -> Option<Fields> {
    serde_json::from_str::<Entries<Box<RawValue>>>(text)
        .ok()
        .map(|entries| fields_of(entries.0))
}

pub(crate) fn set_field(fields: &mut Fields, key: &str, value: String) {
    match fields.iter_mut().find(|(name, _)| name == key) {
        Some(field) => field.1 = value,
        None => fields.push((key.to_string(), value)),
    }
}

pub(crate) fn field<'a>(fields: &'a Fields, key: &str) -> Option<&'a String> {
    fields
        .iter()
        .find(|(name, _)| name == key)
        .map(|(_, value)| value)
}

/// Move an unreadable store aside as `<name>.unreadable-<UTC time>[-N]`.
fn keep_unreadable(store: &Path) -> Result<PathBuf, String> {
    let stem = format!(
        "{}.unreadable-{}",
        file_name(store),
        utc_timestamp(now_seconds(), true)
    );
    let mut kept = store.with_file_name(&stem);
    let mut number = 1;
    while kept.exists() {
        number += 1;
        kept = store.with_file_name(format!("{stem}-{number}"));
    }
    fs::rename(store, &kept)
        .map_err(|error| format!("could not keep {} aside: {error}", store.display()))?;
    if let Some(folder) = store.parent() {
        // Best effort: the rename is done, a failed folder sync only loses durability.
        let _ = File::open(folder).and_then(|folder| folder.sync_all());
    }
    Ok(kept)
}

/// The aliases a registration extends. A missing store is empty; an unreadable
/// one is kept aside with a warning; any other read error writes nothing.
fn entries_for_update(store: &Path) -> Result<Fields, String> {
    let bytes = match fs::read(store) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => {
            return Err(format!(
                "could not read session file {}: {error}",
                store.display()
            ))
        }
    };
    if let Ok(entries) = serde_json::from_slice::<Entries<Box<RawValue>>>(&bytes) {
        return Ok(fields_of(entries.0));
    }
    // An alias name holding a lone surrogate escape is a valid object here but
    // cannot be a Rust string: leave that store alone.
    // Invalid UTF-8 is unreadable, as to Python; `IgnoredAny` skips strings unchecked.
    let is_object =
        bytes.trim_ascii_start().starts_with(b"{") && std::str::from_utf8(&bytes).is_ok();
    if is_object && serde_json::from_slice::<IgnoredAny>(&bytes).is_ok() {
        return Err(format!(
            "session file {} has an alias name this bwave cannot rewrite; left it untouched",
            store.display()
        ));
    }
    let kept = keep_unreadable(store)?;
    eprintln!(
        "[bwave] WARNING: session file {} was unreadable; kept it as {}",
        store.display(),
        kept.display()
    );
    Ok(Vec::new())
}

/// The trace as stored: relative to the checkout with `/` when inside it, else absolute.
fn recorded_trace(trace: &Path, checkout: Option<&Path>) -> Result<String, String> {
    let resolved = fs::canonicalize(trace)
        .map_err(|error| format!("could not resolve {}: {error}", trace.display()))?;
    let text = match checkout.and_then(|root| resolved.strip_prefix(root).ok()) {
        Some(relative) => relative
            .iter()
            .map(|part| part.to_str())
            .collect::<Option<Vec<_>>>()
            .map(|parts| parts.join("/")),
        None => resolved.to_str().map(str::to_string),
    };
    text.ok_or_else(|| format!("trace path {} is not UTF-8", resolved.display()))
}

/// Write `contents` to `<path>.<pid>.tmp`, then rename it over `path`.
pub(crate) fn write_atomically(path: &Path, contents: &[u8]) -> Result<(), String> {
    let pending = path.with_file_name(format!("{}.{}.tmp", file_name(path), process::id()));
    let result = fs::write(&pending, contents).and_then(|()| fs::rename(&pending, path));
    result.map_err(|error| {
        let _ = fs::remove_file(&pending);
        format!("could not write session file {}: {error}", path.display())
    })
}

/// Hold the sidecar lock Python's registration takes, for up to `LOCK_TIMEOUT`.
pub(crate) fn lock_store(store: &Path) -> Result<File, String> {
    let path = store.with_file_name(format!("{}.lock", file_name(store)));
    let lock = OpenOptions::new()
        .create(true)
        .append(true)
        .read(true)
        .open(&path)
        .map_err(|error| format!("could not open session lock {}: {error}", path.display()))?;
    let start = Instant::now();
    loop {
        match lock.try_lock() {
            Ok(()) => return Ok(lock),
            Err(TryLockError::WouldBlock) if start.elapsed() < LOCK_TIMEOUT => {
                std::thread::sleep(LOCK_POLL);
            }
            Err(TryLockError::WouldBlock) => {
                return Err(format!(
                    "session file lock {} remained busy for {}s",
                    path.display(),
                    LOCK_TIMEOUT.as_secs()
                ))
            }
            Err(TryLockError::Error(error)) => {
                return Err(format!("could not lock {}: {error}", path.display()))
            }
        }
    }
}

/// Add `alias` (and `_last`) for `trace` to the store, keeping markers and every other alias.
fn register(trace: &Path, alias: &str) -> Result<(), String> {
    let cwd = std::env::current_dir().unwrap_or_default();
    let (store, checkout) = session_store(&cwd);
    let folder = store.parent().unwrap_or(Path::new(""));
    fs::create_dir_all(folder)
        .map_err(|error| format!("could not create {}: {error}", folder.display()))?;
    let _lock = lock_store(&store)?;
    let mut sessions = entries_for_update(&store)?;
    let mut entry: Fields = vec![
        (
            "trace".to_string(),
            json_string(&recorded_trace(trace, checkout.as_deref())?),
        ),
        (
            "registered_at".to_string(),
            json_string(&utc_timestamp(now_seconds(), false)),
        ),
    ];
    let markers = field(&sessions, alias)
        .and_then(|old| object_fields(old))
        .and_then(|old| field(&old, "markers").cloned());
    entry.extend(markers.map(|markers| ("markers".to_string(), markers)));
    let entry_text = object_text(&entry, 1);
    set_field(&mut sessions, alias, entry_text.clone());
    if alias != DEFAULT_ALIAS {
        let last = field(&sessions, DEFAULT_ALIAS).and_then(|old| object_fields(old));
        let last_text = match last {
            // Keep `_last`'s own markers and any other field; move only its trace.
            Some(mut last) => {
                set_field(&mut last, "trace", entry[0].1.clone());
                set_field(&mut last, "registered_at", entry[1].1.clone());
                object_text(&last, 1)
            }
            None => entry_text,
        };
        set_field(&mut sessions, DEFAULT_ALIAS, last_text);
    }
    if let Some(build) = checkout.is_some().then(|| folder.parent()).flatten() {
        let ignore = build.join(".gitignore");
        // Git reads no in-tree .gitignore through a link and a pipe would block the read,
        // so only a regular file counts; the replace swaps a link itself.
        let regular = fs::symlink_metadata(&ignore).is_ok_and(|meta| meta.is_file());
        if !(regular && matches!(fs::read(&ignore).as_deref(), Ok(b"*" | b"*\n"))) {
            write_atomically(&ignore, b"*\n")?;
        }
    }
    let document = format!("{}\n", object_text(&sessions, 0));
    write_atomically(&store, document.as_bytes())
}

/// The scope(s) a store holds, as the wrapper's `display_scope`; `None` without signals.
fn display_scope(cache: &ColumnCache) -> Option<String> {
    let names: Vec<String> = cache.signals.iter().map(|s| s.name.clone()).collect();
    if names.is_empty() {
        return None;
    }
    let prefix = bwave::signal::common_scope_prefix(&names);
    if let Some(scope) = prefix.strip_suffix('.') {
        return Some(scope.to_string());
    }
    let roots = bwave::signal::top_scopes(&names);
    Some(if roots.is_empty() {
        "<top-level signals>".to_string()
    } else {
        roots.join(", ")
    })
}

/// Read the store in this process; a load error or a reader panic is a warning.
fn trace_identity(trace: &Path) -> Option<String> {
    let hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(|_| {}));
    let loaded = std::panic::catch_unwind(|| ColumnCache::load_without_probe(trace));
    std::panic::set_hook(hook);
    match loaded {
        Ok(Ok(cache)) => display_scope(&cache),
        Ok(Err(error)) => {
            eprintln!(
                "[bwave] WARNING: cannot load waveform store '{}': {error}",
                trace.display()
            );
            None
        }
        Err(_) => {
            eprintln!(
                "[bwave] WARNING: cannot read waveform store '{}': the reader failed",
                trace.display()
            );
            None
        }
    }
}

/// `format_age`: `just now` under 5 s, else the largest whole unit.
fn format_age(seconds: u64) -> String {
    if seconds < 5 {
        return "just now".to_string();
    }
    let (divisor, unit) = [(86400, "d"), (3600, "h"), (60, "m"), (1, "s")]
        .into_iter()
        .find(|(divisor, _)| seconds >= *divisor)
        .expect("a count of seconds of at least 5 fits `s`");
    format!("{}{unit} ago", seconds / divisor)
}

pub(crate) fn run(file: &str, alias: &str, build: bool) {
    let trace = trace_to_register(file, build);
    let alias = if alias.is_empty() {
        DEFAULT_ALIAS
    } else {
        alias
    };
    if let Err(error) = register(&trace, alias) {
        eprintln!("[bwave] WARNING: {error}");
    }
    println!("@{alias} -> {}", trace.display());
    let identity = trace_identity(&trace);
    let age = fs::metadata(&trace)
        .and_then(|meta| meta.modified())
        .map(|modified| {
            let elapsed = SystemTime::now()
                .duration_since(modified)
                .unwrap_or_default();
            format!("(written {})", format_age(elapsed.as_secs()))
        })
        .ok();
    let label = |identity: &String| {
        let kind = if identity.contains(", ") {
            "top scopes"
        } else {
            "top scope"
        };
        format!("{kind}: {identity}")
    };
    let detail: Vec<String> = identity.iter().map(label).chain(age).collect();
    if !detail.is_empty() {
        eprintln!("[bwave] {}", detail.join(" "));
        eprintln!("[bwave] confirm this is the design under test before trusting queries.");
    }
    if identity.is_none() {
        eprintln!(
            "[bwave] WARNING: could not read a top scope from this store \u{2014} it may have \
             no signals (header-only trace?). Run `bwave list` on it before trusting queries."
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timestamps_cover_the_epoch_and_a_leap_day() {
        assert_eq!(utc_timestamp(0, false), "1970-01-01T00:00:00Z");
        assert_eq!(utc_timestamp(951_782_400, false), "2000-02-29T00:00:00Z");
        assert_eq!(utc_timestamp(951_782_400 + 3661, true), "20000229T010101Z");
    }

    #[test]
    fn json_strings_escape_like_python() {
        assert_eq!(json_string("\u{e9}"), "\"\\u00e9\"");
        assert_eq!(json_string("\u{1f600}"), "\"\\ud83d\\ude00\"");
        assert_eq!(json_string("a\"b\n"), "\"a\\\"b\\n\"");
    }

    #[test]
    fn objects_use_the_indent_two_layout() {
        let fields = vec![("a".to_string(), "1".to_string())];
        assert_eq!(object_text(&fields, 1), "{\n    \"a\": 1\n  }");
        assert_eq!(object_text(&Vec::new(), 0), "{}");
    }

    #[test]
    fn ages_pick_the_largest_unit() {
        assert_eq!(format_age(4), "just now");
        assert_eq!(format_age(59), "59s ago");
        assert_eq!(format_age(7200), "2h ago");
        assert_eq!(format_age(86400 * 3), "3d ago");
    }

    #[test]
    fn shell_quote_matches_shlex() {
        assert_eq!(shell_quote("a/b.vcd"), "a/b.vcd");
        assert_eq!(shell_quote("it's"), "'it'\"'\"'s'");
        assert_eq!(shell_quote(""), "''");
        assert_eq!(shell_quote("caf\u{e9}.vcd"), "'caf\u{e9}.vcd'");
    }
}
