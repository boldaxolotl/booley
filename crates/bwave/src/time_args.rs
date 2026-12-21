//! Rewrite a query's time arguments as the Booley `bwave` wrapper does, so one
//! native process resolves a session's Markers.
//!
//! A Marker stands for its cycle: a typed time argument that names a stored
//! Marker becomes that cycle before clap parses the command line.

use std::collections::HashSet;
use std::ffi::OsString;
use std::process;

/// The Markers stored on one session, looked up by the names a query types.
pub struct StoredMarkers {
    key: String,
    markers: Vec<(String, i64)>,
    warned: HashSet<String>,
}

/// Whether `name` is a time token the native parser reads as a time: an
/// optional sign, ASCII digits, and an optional unit (`TimeToken::parse`
/// without its trimming and range checks).
fn is_time_token(name: &str) -> bool {
    let digits = name.strip_prefix(['+', '-']).unwrap_or(name);
    let end = digits
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(digits.len());
    end > 0 && ["", "c", "t", "ns", "us", "ms", "ps"].contains(&&digits[end..])
}

/// Whether `token` looks like an unresolved Marker name rather than time or
/// option syntax.
fn is_marker_candidate(token: &str) -> bool {
    let token = token.trim();
    !token.is_empty() && !token.starts_with('-') && !token.contains(':') && !is_time_token(token)
}

/// Quote one argument for the host shell, as `booley.core.host_shell.quote_arg`.
fn quote_arg(arg: &str) -> String {
    if cfg!(windows) {
        return format!("'{}'", arg.replace('\'', "''"));
    }
    let plain = |c: char| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c);
    if !arg.is_empty() && arg.chars().all(plain) {
        return arg.to_string();
    }
    format!("'{}'", arg.replace('\'', "'\"'\"'"))
}

impl StoredMarkers {
    pub fn new(key: String, markers: Vec<(String, i64)>) -> Self {
        StoredMarkers {
            key,
            markers,
            warned: HashSet::new(),
        }
    }

    fn unknown_marker_message(&self, token: &str) -> String {
        let key = &self.key;
        let mut available: Vec<&str> = self
            .markers
            .iter()
            .map(|(name, _)| name.as_str())
            .filter(|name| !is_time_token(name))
            .collect();
        available.sort_unstable();
        let header = format!(
            "ERROR: unknown marker '{token}' on @{key} (not a stored marker or valid time token)."
        );
        if available.is_empty() {
            format!("{header}\nNo markers are set on @{key}.")
        } else {
            format!("{header}\nAvailable markers: {}", available.join(", "))
        }
    }

    /// The stored cycle for `token`, or `None` for anything that is not a
    /// Marker name. A stored name that is a time token keeps its time meaning
    /// and warns once; an unknown name exits 2.
    fn cycle(&mut self, token: &str) -> Option<i64> {
        let Some(&(_, cycle)) = self.markers.iter().find(|(name, _)| name == token) else {
            if is_marker_candidate(token) {
                eprintln!("{}", self.unknown_marker_message(token));
                process::exit(2);
            }
            return None;
        };
        if is_time_token(token) {
            if self.warned.insert(token.to_string()) {
                let alias = quote_arg(&format!("@{}", self.key));
                eprintln!(
                    "WARNING: marker '{token}' on @{} does not apply: '{token}' is a time \
                     token and keeps its time meaning. Delete the marker: bwave markers \
                     {alias} delete {}",
                    self.key,
                    quote_arg(token)
                );
            }
            return None;
        }
        Some(cycle)
    }

    /// `token` as a typed cycle (`Nc`) when it names a Marker, else unchanged.
    fn typed_cycle(&mut self, token: &str) -> String {
        self.cycle(token)
            .map_or_else(|| token.to_string(), |cycle| format!("{cycle}c"))
    }

    /// A `START:END` range with each end resolved, split at the first `:`.
    fn range(&mut self, value: &str) -> String {
        match value.split_once(':') {
            None => self.typed_cycle(value),
            Some((start, end)) => format!("{}:{}", self.typed_cycle(start), self.typed_cycle(end)),
        }
    }
}

/// How a time option's value is read.
#[derive(Clone, Copy, PartialEq)]
enum TimeOption {
    Range,
    Point,
    Bound,
}

/// Split a token into a time option, the text that precedes its value
/// (`--at=`, `-t=`, `-t`), and the attached value, if there is one. A bare
/// option takes the next token as its value.
fn time_option(token: &str) -> Option<(TimeOption, String, Option<String>)> {
    if let Some(long) = token.strip_prefix("--") {
        let (name, attached) = match long.split_once('=') {
            Some((name, value)) => (name, Some(value.to_string())),
            None => (long, None),
        };
        let kind = match name {
            "time" => TimeOption::Range,
            "at" => TimeOption::Point,
            "before" | "after" => TimeOption::Bound,
            _ => return None,
        };
        let joiner = if attached.is_some() { "=" } else { "" };
        return Some((kind, format!("--{name}{joiner}"), attached));
    }
    let rest = token.strip_prefix("-t")?;
    Some(match rest.strip_prefix('=') {
        Some(value) => (
            TimeOption::Range,
            "-t=".to_string(),
            Some(value.to_string()),
        ),
        None if rest.is_empty() => (TimeOption::Range, "-t".to_string(), None),
        None => (TimeOption::Range, "-t".to_string(), Some(rest.to_string())),
    })
}

/// How many values the option `token` takes, by the subcommand's own `Arg`.
fn value_count(subcommand: &clap::Command, token: &str) -> usize {
    let arg = match token.strip_prefix("--") {
        Some(long) => subcommand
            .get_arguments()
            .find(|arg| arg.get_long() == Some(long)),
        None if token.chars().count() == 2 => token.chars().nth(1).and_then(|short| {
            subcommand
                .get_arguments()
                .find(|arg| arg.get_short() == Some(short))
        }),
        None => None,
    };
    arg.filter(|arg| arg.get_action().takes_values())
        .map_or(0, |arg| arg.get_num_args().map_or(1, |n| n.min_values()))
}

/// Resolve Marker names in the time arguments of `args[1..]` (the subcommand,
/// then its store at `args[2]`), and give `wave` a label for every stored
/// Marker. Returns whether a `--before`/`--after` value was a Marker, whose
/// cycle an async query still maps to a tick.
fn resolve_markers(
    args: &mut Vec<OsString>,
    command: &clap::Command,
    markers: &mut StoredMarkers,
) -> bool {
    let name = args[1].to_string_lossy().into_owned();
    let Some(subcommand) = command.find_subcommand(&name) else {
        return false;
    };
    let mut marker_bound = false;
    let mut points = 0;
    let mut delimiter = None;
    let mut position = 3;
    while position < args.len() {
        let token = args[position].to_string_lossy().into_owned();
        if token == "--" {
            delimiter.get_or_insert(position);
        } else if delimiter.is_none() && token.starts_with('-') {
            let Some((kind, prefix, attached)) = time_option(&token) else {
                position += value_count(subcommand, &token);
                position += 1;
                continue;
            };
            let value_at = position + usize::from(attached.is_none());
            let Some(value) =
                attached.or_else(|| args.get(value_at).map(|v| v.to_string_lossy().into_owned()))
            else {
                break;
            };
            let resolved = match kind {
                TimeOption::Range => markers.range(&value),
                TimeOption::Point => markers.typed_cycle(&value),
                TimeOption::Bound => match markers.cycle(&value) {
                    Some(cycle) => {
                        marker_bound = true;
                        cycle.to_string()
                    }
                    None => value,
                },
            };
            if value_at == position {
                args[position] = OsString::from(format!("{prefix}{resolved}"));
            } else {
                args[value_at] = OsString::from(resolved);
            }
            position = value_at;
        } else if name == "diff" && points < 2 {
            // `diff` takes its two time points as the positionals after the store.
            points += 1;
            args[position] = OsString::from(markers.typed_cycle(&token));
        }
        position += 1;
    }
    if name == "wave" {
        let labels = markers.markers.iter().flat_map(|(label, cycle)| {
            ["--marker".to_string(), label.clone(), format!("{cycle}c")].map(OsString::from)
        });
        let at = delimiter.unwrap_or(args.len());
        args.splice(at..at, labels);
    }
    marker_bound
}

/// Read `value -t T` as `value --at T`, as the wrapper does for a time point.
fn value_at_shorthand(args: &mut [OsString]) {
    let Some(index) = (2..args.len().saturating_sub(1))
        .find(|&index| args[index] == "-t" && !args[index + 1].to_string_lossy().contains(':'))
    else {
        return;
    };
    args[index] = OsString::from("--at");
}

/// Rewrite the time arguments of a query. `markers` are the session's Markers
/// when the trace came from it; a query with a store path of its own has none.
/// Returns whether a `--before`/`--after` value was a Marker.
pub fn rewrite(
    args: &mut Vec<OsString>,
    command: &clap::Command,
    markers: Option<StoredMarkers>,
) -> bool {
    let is_query = args
        .get(1)
        .is_some_and(|sub| crate::QUERY_SUBCOMMANDS.contains(&sub.to_string_lossy().as_ref()));
    if !is_query {
        return false;
    }
    let marker_bound = match markers {
        Some(mut markers) if args.len() > 2 => resolve_markers(args, command, &mut markers),
        _ => false,
    };
    if args[1] == "value" {
        value_at_shorthand(args);
    }
    marker_bound
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn time_tokens_follow_the_wrapper_grammar() {
        for token in [
            "5", "+5", "-5", "5c", "5t", "5ns", "5us", "5ms", "5ps", "007",
        ] {
            assert!(is_time_token(token), "{token}");
        }
        for token in [
            "", "c", "-", "5s", "5C", "5 c", "5c ", "hs", "5:6", "--5", "٣",
        ] {
            assert!(!is_time_token(token), "{token}");
        }
    }

    #[test]
    fn candidates_exclude_time_and_option_syntax() {
        assert!(is_marker_candidate("hs"));
        assert!(!is_marker_candidate("  "));
        assert!(!is_marker_candidate("-x"));
        assert!(!is_marker_candidate("a:b"));
        assert!(!is_marker_candidate(" 5c "));
    }

    #[test]
    fn quoting_follows_the_host_shell() {
        if cfg!(windows) {
            assert_eq!(quote_arg("my dut"), "'my dut'");
        } else {
            assert_eq!(quote_arg("@dut"), "@dut");
            assert_eq!(quote_arg("my dut"), "'my dut'");
            assert_eq!(quote_arg("it's"), "'it'\"'\"'s'");
            assert_eq!(quote_arg(""), "''");
        }
    }
}
