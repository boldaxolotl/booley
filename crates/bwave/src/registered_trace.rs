//! Resolve `@ALIAS` and the default registered trace, as the Booley `bwave`
//! wrapper does, so one native process answers a query.
//!
//! The lookup is read-only: it never creates a directory or a file. The store
//! is the one Python registration writes (`bwave_sessions.json`), found from
//! the working directory the way `session_store_checkout` finds it.

use std::fmt;
use std::fs;
use std::marker::PhantomData;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};

use serde::de::{Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;
use serde_json::Value;

pub(crate) const DEFAULT_ALIAS: &str = "_last";
const STALE_AFTER: Duration = Duration::from_secs(86400);

/// A checkout: a `.git` directory holding `HEAD`, or a `.git` file naming a gitdir.
fn has_git_marker(dir: &Path) -> bool {
    let marker = dir.join(".git");
    if marker.is_dir() {
        return marker.join("HEAD").is_file();
    }
    fs::read(&marker).is_ok_and(|bytes| bytes.starts_with(b"gitdir:"))
}

fn is_linked_worktree_pointer(dir: &Path) -> bool {
    fs::read(dir.join(".git")).is_ok_and(|bytes| {
        String::from_utf8_lossy(&bytes)
            .replace('\\', "/")
            .contains("/worktrees/")
    })
}

fn source_layout(root: &Path) -> bool {
    root.join("src/booley/__init__.py").is_file()
}

/// Whether `root` is a checkout of Booley's own source (`is_booley_source_checkout`).
fn is_source_checkout(root: &Path) -> bool {
    let pyproject = root.join("pyproject.toml");
    if !pyproject.is_file() {
        return false;
    }
    let Some(document) = fs::read_to_string(&pyproject)
        .ok()
        .and_then(|text| text.parse::<toml_edit::DocumentMut>().ok())
    else {
        return source_layout(root);
    };
    let marker = document
        .get("tool")
        .and_then(|tool| tool.get("booley"))
        .and_then(|booley| booley.get("source_checkout"))
        .and_then(|marker| marker.as_bool());
    let legacy = document
        .get("project")
        .and_then(|project| project.get("name"))
        .and_then(|name| name.as_str())
        == Some("booley-rtl");
    marker == Some(true) || (legacy && source_layout(root))
}

/// Whether `checkout` sits inside Booley's own source (`source_checkout_root`).
fn in_source_checkout(checkout: &Path) -> bool {
    for candidate in checkout.ancestors() {
        if is_source_checkout(candidate) {
            return true;
        }
        if candidate.join(".git").exists() {
            return false;
        }
    }
    false
}

/// The checkout whose Booley Directory holds the store (`session_store_checkout`).
fn session_checkout(cwd: &Path) -> Option<PathBuf> {
    let mut checkouts = cwd.ancestors().filter(|path| {
        has_git_marker(path)
            && !(path.file_name().is_some_and(|name| name == ".booley")
                && path.parent().is_some_and(has_git_marker))
    });
    if let Some(checkout) =
        checkouts.find(|path| path.join(".booley").is_dir() || is_linked_worktree_pointer(path))
    {
        return Some(checkout.to_path_buf());
    }
    let home =
        std::env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" }).map(PathBuf::from);
    cwd.ancestors()
        .find(|path| home.as_deref() != Some(*path) && path.join(".booley").is_dir())
        .map(Path::to_path_buf)
}

/// Whether a file can be created in `directory` (`tempfile._candidate_tempdir_list` probes the same).
fn takes_files(directory: &Path) -> bool {
    tempfile::Builder::new().tempfile_in(directory).is_ok()
}

/// The temporary directory current now, chosen as `tempfile.gettempdir()` does:
/// the first of `TMPDIR`, `TEMP`, `TMP`, `/tmp`, `/var/tmp`, `/usr/tmp` and
/// the current directory that takes a new file.
pub(crate) fn temporary_directory() -> PathBuf {
    let current = std::env::current_dir().ok();
    let directory = ["TMPDIR", "TEMP", "TMP"]
        .iter()
        .filter_map(std::env::var_os)
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
        .chain(["/tmp", "/var/tmp", "/usr/tmp"].map(PathBuf::from))
        .chain(current)
        .map(|path| std::path::absolute(&path).unwrap_or(path))
        .find(|path| takes_files(path))
        .unwrap_or_else(std::env::temp_dir);
    std::path::absolute(&directory).unwrap_or(directory)
}

/// The store outside a Project, in the temporary directory current now.
fn temporary_store() -> PathBuf {
    temporary_directory()
        .join("bwave")
        .join("bwave_sessions.json")
}

/// The store file, and its checkout root (`None` for the temporary store).
pub(crate) fn session_store(cwd: &Path) -> (PathBuf, Option<PathBuf>) {
    let Some(checkout) = cwd
        .canonicalize()
        .ok()
        .and_then(|cwd| session_checkout(&cwd))
    else {
        return (temporary_store(), None);
    };
    let booley = checkout.join(".booley");
    // A symlinked or non-directory `.booley` and Booley's own source are refused.
    let real_directory = fs::symlink_metadata(&booley).is_ok_and(|meta| meta.file_type().is_dir());
    if !real_directory || in_source_checkout(&checkout) || is_source_checkout(&booley) {
        return (temporary_store(), None);
    }
    (
        booley.join("build/bwave/bwave_sessions.json"),
        Some(checkout),
    )
}

/// A JSON object's entries in file order, so `Available:` lists them as the wrapper does.
pub(crate) struct Entries<V>(pub(crate) Vec<(String, V)>);

impl<'de, V: Deserialize<'de>> Deserialize<'de> for Entries<V> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Ordered<V>(std::marker::PhantomData<V>);
        impl<'de, V: Deserialize<'de>> Visitor<'de> for Ordered<V> {
            type Value = Entries<V>;
            fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
                formatter.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Entries<V>, A::Error> {
                let mut entries = Vec::new();
                while let Some((name, value)) = map.next_entry::<String, V>()? {
                    // A repeated key keeps its first position and its last value, as in Python.
                    match entries.iter_mut().find(|(seen, _)| *seen == name) {
                        Some(seen) => seen.1 = value,
                        None => entries.push((name, value)),
                    }
                }
                Ok(Entries(entries))
            }
        }
        deserializer.deserialize_map(Ordered(std::marker::PhantomData))
    }
}

/// A Markers table in file order: any JSON value other than an object reads as
/// no entries, as in the wrapper.
struct Ordered<V>(Vec<(String, V)>);

impl<'de, V: Deserialize<'de>> Deserialize<'de> for Ordered<V> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Visit<V>(PhantomData<V>);
        impl<'de, V: Deserialize<'de>> Visitor<'de> for Visit<V> {
            type Value = Ordered<V>;
            fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
                formatter.write_str("any JSON value")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Ordered<V>, A::Error> {
                let mut entries: Vec<(String, V)> = Vec::new();
                while let Some((name, value)) = map.next_entry::<String, V>()? {
                    // A repeated key keeps its first position and its last value, as in Python.
                    match entries.iter_mut().find(|(seen, _)| *seen == name) {
                        Some(seen) => seen.1 = value,
                        None => entries.push((name, value)),
                    }
                }
                Ok(Ordered(entries))
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Ordered<V>, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Ordered(Vec::new()))
            }
            fn visit_unit<E>(self) -> Result<Ordered<V>, E> {
                Ok(Ordered(Vec::new()))
            }
            fn visit_bool<E>(self, _: bool) -> Result<Ordered<V>, E> {
                Ok(Ordered(Vec::new()))
            }
            fn visit_i64<E>(self, _: i64) -> Result<Ordered<V>, E> {
                Ok(Ordered(Vec::new()))
            }
            fn visit_u64<E>(self, _: u64) -> Result<Ordered<V>, E> {
                Ok(Ordered(Vec::new()))
            }
            fn visit_f64<E>(self, _: f64) -> Result<Ordered<V>, E> {
                Ok(Ordered(Vec::new()))
            }
            fn visit_str<E>(self, _: &str) -> Result<Ordered<V>, E> {
                Ok(Ordered(Vec::new()))
            }
        }
        deserializer.deserialize_any(Visit(PhantomData))
    }
}

/// One registered session as stored: its trace and Markers; a `null` entry is
/// not registered, and any other non-object is registered without a trace.
#[derive(Default)]
struct Entry {
    is_null: bool,
    trace: Option<String>,
    markers: Vec<(String, i64)>,
}

impl<'de> Deserialize<'de> for Entry {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Visit;
        impl<'de> Visitor<'de> for Visit {
            type Value = Entry;
            fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
                formatter.write_str("any JSON value")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Entry, A::Error> {
                let mut entry = Entry::default();
                while let Some(key) = map.next_key::<String>()? {
                    match key.as_str() {
                        "trace" => {
                            entry.trace = map.next_value::<Value>()?.as_str().map(str::to_string);
                        }
                        "markers" => {
                            // A value that is not an integer is skipped, as if not stored.
                            entry.markers = map
                                .next_value::<Ordered<Value>>()?
                                .0
                                .into_iter()
                                .filter_map(|(name, cycle)| Some((name, cycle.as_i64()?)))
                                .collect();
                        }
                        _ => {
                            map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                Ok(entry)
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Entry, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Entry::default())
            }
            fn visit_unit<E>(self) -> Result<Entry, E> {
                Ok(Entry {
                    is_null: true,
                    ..Entry::default()
                })
            }
            fn visit_bool<E>(self, _: bool) -> Result<Entry, E> {
                Ok(Entry::default())
            }
            fn visit_i64<E>(self, _: i64) -> Result<Entry, E> {
                Ok(Entry::default())
            }
            fn visit_u64<E>(self, _: u64) -> Result<Entry, E> {
                Ok(Entry::default())
            }
            fn visit_f64<E>(self, _: f64) -> Result<Entry, E> {
                Ok(Entry::default())
            }
            fn visit_str<E>(self, _: &str) -> Result<Entry, E> {
                Ok(Entry::default())
            }
        }
        deserializer.deserialize_any(Visit)
    }
}

/// A missing or unreadable file, invalid JSON, or a non-object reads as empty.
fn load_entries(store: &Path) -> Vec<(String, Entry)> {
    fs::read(store)
        .ok()
        .and_then(|bytes| serde_json::from_slice::<Entries<Entry>>(&bytes).ok())
        .map_or_else(Vec::new, |entries| entries.0)
}

fn re_register(key: &str) -> String {
    format!("Re-register with: bwave register SIM_DIR --as {key}")
}

fn unregistered(alias: Option<&str>, entries: &[(String, Entry)]) -> String {
    let Some(alias) = alias else {
        return "ERROR: No trace path given and no registered session.\n\
                Either pass a trace path or register one:\n\
                \x20 bwave register SIM_DIR --as ALIAS\n\
                Or rerun the simulation with tracing; it registers each Target's waveform:\n\
                \x20 booley flow sim --target TARGET --trace   (MCP: sim with trace: true)"
            .to_string();
    };
    let available: Vec<String> = entries
        .iter()
        .filter(|(name, _)| name != DEFAULT_ALIAS)
        .map(|(name, _)| format!("@{name}"))
        .collect();
    let available = if available.is_empty() {
        "(none)".to_string()
    } else {
        available.join(", ")
    };
    format!("ERROR: No registered alias '@{alias}'.\nAvailable: {available}")
}

/// A registered session: its trace, the key it is stored under (the alias, or
/// `_last` for the default), and its Markers in file order.
pub struct Session {
    pub trace: PathBuf,
    pub key: String,
    pub markers: Vec<(String, i64)>,
}

/// The registered session for `alias` (`None` is the default session), or the
/// wrapper's error text. A trace older than 24 hours warns on stderr.
pub fn resolve(alias: Option<&str>) -> Result<Session, String> {
    let cwd = std::env::current_dir().unwrap_or_default();
    let (store, checkout) = session_store(&cwd);
    let mut entries = load_entries(&store);
    let key = alias.unwrap_or(DEFAULT_ALIAS);
    let Some(index) = entries
        .iter()
        .position(|(name, entry)| name == key && !entry.is_null)
    else {
        return Err(unregistered(alias, &entries));
    };
    let entry = entries.swap_remove(index).1;
    let recorded = entry
        .trace
        .as_deref()
        .filter(|trace| !trace.is_empty())
        .ok_or_else(|| {
            format!(
                "ERROR: Session for @{key} is malformed (no trace path).\n{}",
                re_register(key)
            )
        })?;
    // A trace inside the checkout is stored relative to it; `join` keeps an absolute one.
    let trace = match &checkout {
        Some(checkout) => checkout.join(recorded),
        None => PathBuf::from(recorded),
    };
    let metadata = fs::metadata(&trace).map_err(|_| {
        format!(
            "ERROR: Trace for @{key} no longer exists: {}\n{}",
            trace.display(),
            re_register(key)
        )
    })?;
    let stale = metadata
        .modified()
        .ok()
        .and_then(|modified| SystemTime::now().duration_since(modified).ok())
        .is_some_and(|age| age > STALE_AFTER);
    if stale {
        eprintln!(
            "WARNING: registered trace data is older than 24h -- re-run the sim \
             (and re-register) before trusting it"
        );
    }
    Ok(Session {
        trace,
        key: key.to_string(),
        markers: entry.markers,
    })
}
