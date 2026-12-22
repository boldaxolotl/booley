//! `bwave markers [@ALIAS] set|list|delete`: the named cycles of a session, as
//! the Booley `bwave` wrapper keeps them in the store `register` writes.
//!
//! A write rereads the store under the registration lock and changes only the
//! one Marker: every other alias, entry field, and Marker keeps its source text.

use std::cmp::Ordering;
use std::path::Path;

use crate::registered_trace::{session_store, Entries, DEFAULT_ALIAS};
use crate::trace_registration::{
    exit_with, field, fields_of, lock_store, object_fields, object_text, set_field,
    write_atomically, Fields,
};
use crate::{META_SUBCOMMANDS, QUERY_SUBCOMMANDS};

/// Python's default `int_max_str_digits`: a longer cycle could not be read back by the wrapper.
const MAX_CYCLE_DIGITS: usize = 4300;
const SOFT_MAX_CYCLE: &str = "10000000000";
const WRAPPER_COMMANDS: [&str; 3] = ["register", "markers", "gui"];

/// A time argument of `wave` and the query commands: an integer and an optional unit.
fn is_time_token(name: &str) -> bool {
    let number = name.strip_prefix(['+', '-']).unwrap_or(name);
    let digits = ["c", "t", "ns", "us", "ms", "ps"]
        .iter()
        .find_map(|unit| number.strip_suffix(unit))
        .unwrap_or(number);
    !digits.is_empty() && digits.bytes().all(|byte| byte.is_ascii_digit())
}

fn all_numeric(name: &str) -> bool {
    !name.is_empty() && name.chars().all(char::is_numeric)
}

fn valid_name(name: &str) -> bool {
    // Python's `isspace` also counts the four separators U+001C..U+001F.
    let space = |c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c);
    !name.is_empty()
        && !all_numeric(name)
        && !is_time_token(name)
        && !name.contains(':')
        && !name.starts_with('-')
        && !name.chars().any(space)
        && ![
            &QUERY_SUBCOMMANDS[..],
            &META_SUBCOMMANDS[..],
            &WRAPPER_COMMANDS[..],
        ]
        .iter()
        .any(|commands| commands.contains(&name))
}

fn name_hint(name: &str) -> String {
    if all_numeric(name) {
        format!(" (try 't{name}', 'cyc_{name}', or any non-digit prefix)")
    } else if is_time_token(name) {
        format!(" ('{name}' is a time token; try 'at_{name}' or a name such as 'irq_start')")
    } else if name.contains(':') {
        format!(
            " (':' separates the ends of a -t range; try '{}')",
            name.replace(':', "_")
        )
    } else {
        String::new()
    }
}

/// `int(text)` over ASCII digits as `(negative, digits without leading zeros)`:
/// surrounding space, a sign, and single `_` between digits are allowed.
fn parse_cycle(text: &str) -> Option<(bool, String)> {
    let text = text.trim();
    let (negative, body) = match text.strip_prefix('-') {
        Some(body) => (true, body),
        None => (false, text.strip_prefix('+').unwrap_or(text)),
    };
    let shaped = body
        .bytes()
        .all(|byte| byte.is_ascii_digit() || byte == b'_')
        && !body.starts_with('_')
        && !body.ends_with('_')
        && !body.contains("__");
    let digits: String = body.chars().filter(|c| *c != '_').collect();
    if !shaped || digits.is_empty() || digits.len() > MAX_CYCLE_DIGITS {
        return None;
    }
    let trimmed = digits.trim_start_matches('0');
    Some((
        negative,
        if trimmed.is_empty() { "0" } else { trimmed }.to_string(),
    ))
}

/// `text` as an integer value, when it is only digits.
fn integer(text: &str) -> Option<&str> {
    text.bytes()
        .all(|byte| byte.is_ascii_digit())
        .then_some(text)
}

/// Integer Marker values by size, then everything else in file order.
fn by_value(a: &str, b: &str) -> Ordering {
    match (integer(a), integer(b)) {
        (Some(a), Some(b)) => (a.len(), a).cmp(&(b.len(), b)),
        (Some(_), None) => Ordering::Less,
        (None, Some(_)) => Ordering::Greater,
        (None, None) => Ordering::Equal,
    }
}

fn fail(message: &str) -> ! {
    exit_with(1, &format!("ERROR: {message}"))
}

/// The fields of the JSON object `text`; a key that is not a Rust string refuses.
fn decode(text: &str, alias: &str, writing: bool) -> Fields {
    object_fields(text).unwrap_or_else(|| {
        let what = if writing {
            "rewrite; left it untouched"
        } else {
            "read"
        };
        fail(&format!(
            "session entry for @{alias} has a key this bwave cannot {what}"
        ))
    })
}

fn unregistered(alias: &str, store: &Path) -> ! {
    fail(&format!(
        "No registered alias '@{alias}'.\nRegister a trace first: bwave register SIM_DIR --as {alias}\n\
         Or list known aliases by reading: {}",
        store.display()
    ))
}

/// The aliases of the store; a missing, unreadable, or non-object store is empty.
fn read_sessions(store: &Path) -> Fields {
    std::fs::read(store)
        .ok()
        .and_then(|bytes| {
            serde_json::from_slice::<Entries<Box<serde_json::value::RawValue>>>(&bytes).ok()
        })
        .map_or_else(Vec::new, |entries| fields_of(entries.0))
}

/// The Markers of an alias's entry, or none when it has no `markers` object.
fn markers_of(entry: &Fields, alias: &str, writing: bool) -> Fields {
    field(entry, "markers")
        .filter(|text| text.starts_with('{'))
        .map_or_else(Vec::new, |text| decode(text, alias, writing))
}

/// Replace the alias's `markers` and publish the store.
fn save(store: &Path, mut sessions: Fields, alias: &str, mut entry: Fields, markers: &Fields) {
    set_field(&mut entry, "markers", object_text(markers, 2));
    set_field(&mut sessions, alias, object_text(&entry, 1));
    let document = format!("{}\n", object_text(&sessions, 0));
    if let Err(error) = write_atomically(store, document.as_bytes()) {
        fail(&error);
    }
}

fn set(args: &[String], alias: &str, store: &Path, sessions: Fields, entry: Fields) {
    let [_, name, cycle, ..] = args else {
        fail("markers set requires NAME and CYCLE\n  bwave markers [@alias] set NAME CYCLE");
    };
    if !valid_name(name) {
        fail(&format!(
            "invalid marker name '{name}'. Names must contain a non-digit char, have no \
             whitespace or ':', not start with '-', not be a time token such as '5c' or \
             '10ns', and not collide with a bwave subcommand (e.g. 'wave', 'find', ...).{}",
            name_hint(name)
        ));
    }
    let Some((negative, digits)) = parse_cycle(cycle) else {
        fail(&format!("marker cycle must be an integer, got '{cycle}'"));
    };
    if negative && digits != "0" {
        fail(&format!("marker cycle must be non-negative, got -{digits}"));
    }
    if (digits.len(), digits.as_str()) > (SOFT_MAX_CYCLE.len(), SOFT_MAX_CYCLE) {
        eprintln!(
            "WARNING: marker cycle {digits} is implausibly large (>1e+10); \
             did you confuse cycles with ticks?"
        );
    }
    let mut markers = markers_of(&entry, alias, true);
    set_field(&mut markers, name, digits.clone());
    save(store, sessions, alias, entry, &markers);
    println!("@{alias}: {name} = {digits}");
}

fn delete(args: &[String], alias: &str, store: &Path, sessions: Fields, entry: Fields) {
    let [_, name, ..] = args else {
        fail("markers delete requires NAME");
    };
    let mut markers = markers_of(&entry, alias, true);
    let Some(position) = markers.iter().position(|(key, _)| key == name) else {
        fail(&format!("marker '{name}' not found in @{alias}"));
    };
    markers.remove(position);
    save(store, sessions, alias, entry, &markers);
    println!("@{alias}: deleted marker '{name}'");
}

fn list(alias: &str, entry: &Fields) {
    let mut markers = markers_of(entry, alias, false);
    if markers.is_empty() {
        println!("@{alias}: no markers");
        return;
    }
    markers.sort_by(|a, b| by_value(&a.1, &b.1));
    println!("@{alias} markers:");
    for (name, value) in markers {
        println!("  {name:<20} {value}");
    }
}

pub(crate) fn run(extra: &[String]) {
    let (alias, args) = match extra.first().and_then(|first| first.strip_prefix('@')) {
        Some(alias) => (alias, &extra[1..]),
        None => (DEFAULT_ALIAS, extra),
    };
    let action = args.first().map(|action| action.to_lowercase());
    let cwd = std::env::current_dir().unwrap_or_default();
    let (store, _) = session_store(&cwd);
    // A write rereads the sessions under the registration lock, so it cannot
    // overwrite an alias a registration is adding. No store folder: no alias.
    let _lock = if matches!(action.as_deref(), Some("set" | "delete")) {
        if !store.parent().is_some_and(Path::is_dir) {
            unregistered(alias, &store);
        }
        Some(lock_store(&store).unwrap_or_else(|error| fail(&error)))
    } else {
        None
    };
    let sessions = read_sessions(&store);
    let Some(text) = field(&sessions, alias).filter(|text| text.starts_with('{')) else {
        unregistered(alias, &store);
    };
    let entry = decode(text, alias, action.as_deref() != Some("list"));
    match action.as_deref() {
        None => fail(
            "markers requires an action: set, list, or delete\n  \
             bwave markers [@alias] set NAME CYCLE\n  bwave markers [@alias] list\n  \
             bwave markers [@alias] delete NAME",
        ),
        Some("set") => set(args, alias, &store, sessions, entry),
        Some("list") => list(alias, &entry),
        Some("delete") => delete(args, alias, &store, sessions, entry),
        Some(other) => fail(&format!(
            "unknown markers action '{other}'. Use: set, list, delete"
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn time_tokens_match_the_wrapper_grammar() {
        for token in ["5", "+5c", "-7t", "10ns", "3us", "4ms", "5ps"] {
            assert!(is_time_token(token), "{token}");
        }
        for token in ["", "5C", "c", "5nsx", "+", "1_0", "irq"] {
            assert!(!is_time_token(token), "{token}");
        }
    }

    #[test]
    fn names_follow_the_wrapper_rules() {
        for name in ["irq_start", "t12", "5C", "a-b"] {
            assert!(valid_name(name), "{name}");
        }
        for name in [
            "", "123", "5c", "a:b", "-x", "a b", "a\u{1f}b", "wave", "gui", "build",
        ] {
            assert!(!valid_name(name), "{name}");
        }
    }

    #[test]
    fn cycles_read_as_python_integers() {
        let parsed = |text: &str| parse_cycle(text).map(|(neg, digits)| (neg, digits));
        assert_eq!(parsed(" +1_0 "), Some((false, "10".to_string())));
        assert_eq!(parsed("-007"), Some((true, "7".to_string())));
        assert_eq!(parsed("000"), Some((false, "0".to_string())));
        for text in ["", "-", "_1", "1_", "1__0", "1.5", "0x1", "+-3", "1 0"] {
            assert_eq!(parsed(text), None, "{text}");
        }
        assert!(parse_cycle(&"1".repeat(MAX_CYCLE_DIGITS)).is_some());
        assert!(parse_cycle(&"1".repeat(MAX_CYCLE_DIGITS + 1)).is_none());
    }

    #[test]
    fn markers_sort_by_integer_size_then_file_order() {
        let mut values = vec!["18446744073709551617", "9", "x", "10", "1.5"];
        values.sort_by(|a, b| by_value(a, b));
        assert_eq!(values, ["9", "10", "18446744073709551617", "x", "1.5"]);
    }
}
