//! Pick the trace in a sim directory, as the Booley `bwave` wrapper does
//! (`find_trace` and `discover_waveform`): a viable `*.fst` store, else the
//! `trace.vcd` (or a `trace.fifo` holding a VCD) converted in this process.

use std::fs::{self, File, OpenOptions};
use std::io::Read;
use std::path::{Component, Path, PathBuf};
use std::process;

use sha2::{Digest, Sha256};

use crate::build_store;
use crate::registered_trace::temporary_directory;
use crate::trace_registration::{
    exit_with, file_name, shell_quote, structurally_usable, trace_diagnostics,
};

const LOOKS_LIKE_VCD_BYTES: u64 = 4096;
const STRAY_VCDS_SHOWN: usize = 5;
const SKIPPED_STORES_SHOWN: usize = 3;
const DETAIL_TAIL_CHARS: usize = 4000;

/// What a sim directory holds to register.
pub(crate) enum Discovered {
    /// A queryable store.
    Store(PathBuf),
    /// A dump whose conversion failed; `diagnostics` is appended to the refusal.
    RawVcd { vcd: PathBuf, diagnostics: String },
}

/// Why a conversion produced no store: the detail text and the build's exit code.
pub(crate) struct ConversionFailure {
    pub(crate) detail: String,
    pub(crate) code: Option<i32>,
}

/// `Path.name`: the last component, `..` included, "" for `.` and a root.
fn path_name(dir: &Path) -> String {
    match dir.components().next_back() {
        Some(Component::Normal(name)) => name.to_string_lossy().into_owned(),
        Some(Component::ParentDir) => "..".to_string(),
        _ => String::new(),
    }
}

/// The cache bucket of `dir` in the temporary directory (`waveform_cache_dir`), created.
fn cache_dir(dir: &Path) -> PathBuf {
    let resolved = fs::canonicalize(dir)
        .or_else(|_| std::path::absolute(dir))
        .unwrap_or_else(|_| dir.to_path_buf());
    let digest = Sha256::digest(resolved.to_string_lossy().as_bytes());
    let hex: String = digest
        .iter()
        .take(6)
        .map(|byte| format!("{byte:02x}"))
        .collect();
    let cache = temporary_directory()
        .join("bwave")
        .join(format!("{}-{hex}", path_name(dir)));
    // A bucket that cannot be made only leaves nothing to select and nowhere to convert.
    let _ = fs::create_dir_all(&cache);
    cache
}

/// The names in `directory` ending in `ext`, sorted: pathlib's `*.ext` glob.
fn names_ending(directory: &Path, ext: &str) -> std::io::Result<Vec<PathBuf>> {
    let mut found = Vec::new();
    for entry in fs::read_dir(directory)? {
        let name = entry?.file_name();
        if name.to_string_lossy().ends_with(ext) {
            found.push(directory.join(name));
        }
    }
    found.sort();
    Ok(found)
}

/// The queryable stores in `directory`; an error text for a listing failure or several stores.
fn stores_in(directory: &Path) -> Result<Vec<PathBuf>, String> {
    if !directory.is_dir() {
        return Ok(Vec::new());
    }
    let listed = names_ending(directory, ".fst").map_err(|error| {
        format!(
            "ERROR: Unable to inspect waveform directory {}: {error}",
            directory.display()
        )
    })?;
    let viable: Vec<PathBuf> = listed
        .into_iter()
        .filter(|path| structurally_usable(path))
        .collect();
    if viable.len() > 1 {
        let names: Vec<String> = viable
            .iter()
            .map(|path| format!("  {}", file_name(path)))
            .collect();
        return Err(format!(
            "ERROR: Multiple *.fst files in {}:\n{}",
            directory.display(),
            names.join("\n")
        ));
    }
    Ok(viable)
}

/// The note on `*.fst` files the search skipped as unqueryable (`_headeronly_store_note`), or "".
fn unqueryable_store_note(directory: &Path) -> String {
    let Ok(listed) = names_ending(directory, ".fst") else {
        return String::new();
    };
    let skipped: Vec<String> = listed
        .iter()
        .filter(|path| !structurally_usable(path))
        .take(SKIPPED_STORES_SHOWN)
        .map(|path| file_name(path))
        .collect();
    if skipped.is_empty() {
        return String::new();
    }
    format!(
        "\nNOTE: {} exists here but is not a queryable store (FST header missing or no \
         signal data). A header-only trace.fst is what a Verilator sim traced via the \
         auto-generated --main writes \u{2014} re-run the sim with a custom C++ --exe main \
         that drives tracing.",
        skipped.join(", ")
    )
}

/// The note on VCD dumps the search ignores as not named `trace.vcd` (`_stray_vcd_hint`), or "".
fn stray_vcd_hint(directory: &Path) -> String {
    let Ok(listed) = names_ending(directory, ".vcd") else {
        return String::new();
    };
    let stray: Vec<String> = listed
        .iter()
        .filter(|path| path.is_file())
        .map(|path| file_name(path))
        .collect();
    let Some(first) = stray.first() else {
        return String::new();
    };
    let more = stray.len().saturating_sub(STRAY_VCDS_SHOWN);
    let shown = stray[..stray.len() - more].join(", ");
    let names = if more > 0 {
        format!("{shown} and {more} more")
    } else {
        shown
    };
    let example = shell_quote(&directory.join(first).to_string_lossy());
    format!(
        "\nVCD dumps here that are not named trace.vcd: {names}\n\
         Declare the dump in [flows.sim].trace_files and re-run the sim, or pass the file \
         directly (a raw VCD needs --build to register):\n  bwave register {example} --as ALIAS --build"
    )
}

#[cfg(unix)]
fn is_fifo(metadata: &fs::Metadata) -> bool {
    use std::os::unix::fs::FileTypeExt;
    metadata.file_type().is_fifo()
}

#[cfg(not(unix))]
fn is_fifo(_metadata: &fs::Metadata) -> bool {
    false
}

/// A non-empty, non-FIFO file whose first bytes hold VCD header keywords (`_looks_like_vcd`).
fn looks_like_vcd(path: &Path) -> bool {
    let read = || -> std::io::Result<Vec<u8>> {
        let metadata = fs::metadata(path)?;
        if is_fifo(&metadata) || metadata.len() == 0 {
            return Ok(Vec::new());
        }
        let mut head = Vec::new();
        File::open(path)?
            .take(LOOKS_LIKE_VCD_BYTES)
            .read_to_end(&mut head)?;
        Ok(head)
    };
    let Ok(head) = read() else {
        return false;
    };
    let has = |needle: &[u8]| memchr::memmem::find(&head, needle).is_some();
    has(b"$date") && (has(b"$scope") || has(b"$timescale"))
}

/// Give `to` the modification time of `from`, as `shutil.copy2` does; best effort.
fn copy_mtime(from: &Path, to: &Path) {
    let Ok(modified) = fs::metadata(from).and_then(|meta| meta.modified()) else {
        return;
    };
    if let Ok(file) = OpenOptions::new().write(true).open(to) {
        let _ = file.set_modified(modified);
    }
}

/// `trace.fifo`, when it holds a VCD, copied to `trace.vcd` (`_materialize_fifo_vcd`).
/// A failed copy leaves the `trace.fifo` itself.
fn materialize_fifo(fifo: &Path, vcd: &Path) -> Option<PathBuf> {
    if !looks_like_vcd(fifo) {
        return None;
    }
    if fs::copy(fifo, vcd).is_err() {
        return Some(fifo.to_path_buf());
    }
    copy_mtime(fifo, vcd);
    Some(vcd.to_path_buf())
}

fn tail_chars(text: &str, count: usize) -> &str {
    let skip = text.chars().count().saturating_sub(count);
    text.char_indices()
        .nth(skip)
        .map_or("", |(index, _)| &text[index..])
}

/// `_conversion_detail`: the paths, and the build's exit code and error text.
fn conversion_detail(vcd: &Path, store: &Path, code: i32, stderr: &str) -> String {
    let python_bool = |present: bool| if present { "True" } else { "False" };
    let mut lines = vec![
        format!("vcd_path: {}", vcd.display()),
        format!("vcd_exists: {}", python_bool(vcd.exists())),
        "requested_scope: <all>".to_string(),
        format!("bwave_path: {}", store.display()),
        format!("bwave_exists: {}", python_bool(store.exists())),
    ];
    let stderr = tail_chars(stderr.trim(), DETAIL_TAIL_CHARS);
    if !stderr.is_empty() {
        lines.extend([
            String::new(),
            format!("[attempt 1; scope=<all>; rc={code}]"),
            stderr.to_string(),
        ]);
    }
    lines.join("\n")
}

/// Build `store` from the dump `vcd` in this process (`convert_vcd`), printing the
/// conversion's events on stdout as the wrapper does.
pub(crate) fn convert(vcd: &Path, store: &Path) -> Result<(), ConversionFailure> {
    if !vcd.is_file() {
        return Err(ConversionFailure {
            detail: format!("VCD not found: {}", vcd.display()),
            code: None,
        });
    }
    // Only a store that is not viable can be here; the build writes a fresh one.
    let _ = fs::remove_file(store);
    if let Some(folder) = store.parent() {
        let _ = fs::create_dir_all(folder);
    }
    let built = build_store(vcd, store);
    println!("[bwave] post-processing VCD -> .fst");
    let (code, stderr) = match &built {
        Ok(()) if structurally_usable(store) => {
            let size = fs::metadata(store).map_or(0, |meta| meta.len());
            println!(
                "[bwave] wrote {} ({:.1} MB)",
                file_name(store),
                size as f64 / (1024.0 * 1024.0)
            );
            return Ok(());
        }
        Ok(()) => (0, String::new()),
        Err(failure) => (failure.code(), failure.message().to_string()),
    };
    Err(ConversionFailure {
        detail: conversion_detail(vcd, store, code, &stderr),
        code: Some(code),
    })
}

/// Copy the cached `store` to `published` through a temporary file, or say it failed.
fn publish(store: &Path, published: &Path) -> bool {
    if fs::canonicalize(published).ok() == fs::canonicalize(store).ok() {
        return true;
    }
    let pending =
        published.with_file_name(format!("{}.{}.tmp", file_name(published), process::id()));
    let copied = fs::copy(store, &pending).and_then(|_| {
        copy_mtime(store, &pending);
        fs::rename(&pending, published)
    });
    if copied.is_err() {
        let _ = fs::remove_file(&pending);
    }
    copied.is_ok()
}

/// The viable store of `dir`, else its dump converted. Exits 1 on an ambiguous
/// directory or when there is nothing to register.
pub(crate) fn discover(dir: &Path) -> Discovered {
    let cache = cache_dir(dir);
    let (cached, published) = match (stores_in(&cache), stores_in(dir)) {
        (Ok(cached), Ok(published)) => (cached, published),
        (Err(message), _) | (_, Err(message)) => exit_with(1, &message),
    };
    if let Some(store) = published.into_iter().chain(cached).next() {
        return Discovered::Store(store);
    }
    let mut dump = dir.join("trace.vcd");
    if !dump.exists() {
        dump = materialize_fifo(&dir.join("trace.fifo"), &dump).unwrap_or(dump);
    }
    if !dump.exists() {
        exit_with(
            1,
            &format!(
                "ERROR: No trace file found in {}{}{}{}",
                dir.display(),
                stray_vcd_hint(dir),
                unqueryable_store_note(dir),
                trace_diagnostics(dir)
            ),
        );
    }
    let store = cache.join("trace.fst");
    match convert(&dump, &store) {
        Ok(()) => {
            let published = dir.join("trace.fst");
            Discovered::Store(if publish(&store, &published) {
                published
            } else {
                store
            })
        }
        Err(failure) => {
            eprintln!("{}", failure.detail);
            let code = failure
                .code
                .map_or("None".to_string(), |code| code.to_string());
            eprintln!("[bwave] WARNING: VCD conversion failed (rc={code})");
            let diagnostics = unqueryable_store_note(dir) + &trace_diagnostics(dir);
            Discovered::RawVcd {
                vcd: dump,
                diagnostics,
            }
        }
    }
}
