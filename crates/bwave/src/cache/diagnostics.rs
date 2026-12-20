use std::io::{self, BufWriter, Write};

use crate::ExtractConfig;

use super::grid::cycle_base;
use super::render::query_meta;
use super::ColumnCache;

/// The output modes whose stderr shows a diagnostic line.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Shown {
    Text,
    /// Text mode only, and a failed write is ignored, as for `Both`.
    TextUnchecked,
    Both,
}

/// The stderr lines a query reports, in order, each tagged with its modes.
#[derive(Debug, Default)]
pub(super) struct Diagnostics(Vec<(Shown, String)>);

impl Diagnostics {
    pub(super) fn push(&mut self, shown: Shown, line: String) {
        self.0.push((shown, line));
    }

    /// The lines a query in this output mode shows, in order.
    pub(super) fn lines(&self, json_format: bool) -> Vec<&str> {
        self.0
            .iter()
            .filter(|(shown, _)| !json_format || *shown == Shown::Both)
            .map(|(_, line)| line.as_str())
            .collect()
    }

    /// Transitional: write `lines(json_format)` to stderr.
    ///
    /// A failed write panics on a `Text` line and is ignored on a
    /// `TextUnchecked` or `Both` line, so a query with an unwritable stderr
    /// keeps its exit code.
    pub(super) fn print(&self, json_format: bool) {
        if json_format {
            return print_lines(&self.lines(json_format));
        }
        for (shown, line) in &self.0 {
            match shown {
                Shown::Text => eprintln!("{line}"),
                Shown::TextUnchecked | Shown::Both => print_lines(&[line]),
            }
        }
    }
}

fn print_lines<S: AsRef<str>>(lines: &[S]) {
    let mut err = BufWriter::new(io::stderr().lock());
    for line in lines {
        let _ = writeln!(err, "{}", line.as_ref());
    }
    let _ = err.flush();
}

/// A query input error; the CLI exits with code 2 for each.
#[derive(Debug, PartialEq, Eq)]
pub(super) enum QueryError {
    /// A glob pattern that does not compile.
    BadPattern(String),
    /// Every pattern matched nothing: the message and its array hints.
    NoSignalMatch { message: String, hints: Vec<String> },
    /// A requested time the trace cannot answer, with an optional hint.
    TimeOutOfRange {
        message: String,
        hint: Option<String>,
    },
    /// An input the query rejects, with its message.
    InvalidInput(String),
    /// A `--virtual` definition that does not resolve: the definition and why.
    BadVirtual { definition: String, message: String },
}

impl QueryError {
    /// The stderr lines: `ERROR: ...`, then any hints: indented lines for a
    /// total miss, a `HINT:` line for a time error.
    pub(super) fn lines(&self) -> Vec<String> {
        match self {
            Self::BadPattern(error) | Self::InvalidInput(error) => {
                vec![format!("ERROR: {error}")]
            }
            Self::BadVirtual {
                definition,
                message,
            } => vec![format!("ERROR: --virtual '{definition}': {message}")],
            Self::NoSignalMatch { message, hints } => std::iter::once(format!("ERROR: {message}"))
                .chain(hints.iter().map(|hint| format!("  {hint}")))
                .collect(),
            Self::TimeOutOfRange { message, hint } => std::iter::once(format!("ERROR: {message}"))
                .chain(hint.iter().map(|hint| format!("HINT: {hint}")))
                .collect(),
        }
    }
}

/// Transitional: print the error's lines and exit 2.
///
/// A failed write is ignored on a total miss and panics on every other error.
pub(super) fn exit_with(error: &QueryError) -> ! {
    let lines = error.lines();
    match error {
        QueryError::NoSignalMatch { .. } => print_lines(&lines),
        QueryError::BadPattern(_)
        | QueryError::InvalidInput(_)
        | QueryError::TimeOutOfRange { .. }
        | QueryError::BadVirtual { .. } => lines.iter().for_each(|line| eprintln!("{line}")),
    }
    std::process::exit(2);
}

/// Transitional: print `diagnostics` for the mode, then return the value or
/// exit on the error.
pub(super) fn report_or_exit<T>(
    diagnostics: &Diagnostics,
    json_format: bool,
    result: Result<T, QueryError>,
) -> T {
    diagnostics.print(json_format);
    result.unwrap_or_else(|error| exit_with(&error))
}

pub(super) fn explicit_glob(pattern: &str) -> bool {
    let scan = match (pattern.rfind('['), pattern.strip_suffix(']')) {
        (Some(open), Some(_)) => {
            let index = &pattern[open + 1..pattern.len() - 1];
            if !index.is_empty()
                && index.bytes().all(|b| b.is_ascii_digit() || b == b':')
                && index.bytes().any(|b| b.is_ascii_digit())
            {
                &pattern[..open]
            } else {
                pattern
            }
        }
        _ => pattern,
    };
    let mut escaped = false;
    for ch in scan.chars() {
        if escaped {
            escaped = false;
        } else if ch == '\\' {
            escaped = true;
        } else if matches!(ch, '*' | '?' | '[' | '{') {
            return true;
        }
    }
    false
}

pub(super) fn emit_query_json<T: serde::Serialize>(
    cfg: &ExtractConfig,
    command: &str,
    data: T,
    warnings: Vec<String>,
) {
    let meta = query_meta(cfg, warnings);
    crate::output::emit_clock_json(
        command,
        data,
        meta.warnings,
        meta.clock_regularity,
        meta.clock_stopped,
        meta.reset,
    );
}

pub(super) fn limit_warning(limit: usize) -> String {
    format!("# WARNING: limit ({limit}) reached, output truncated")
}

pub(super) fn record_limit(cfg: &ExtractConfig, count: usize) -> Vec<String> {
    let mut diagnostics = Diagnostics::default();
    let warnings = limit_warnings(cfg, count, &mut diagnostics);
    diagnostics.print(cfg.json_format);
    warnings
}

/// The JSON warnings for `count` results against the limit; the line a text
/// query shows goes to `diagnostics`.
pub(super) fn limit_warnings(
    cfg: &ExtractConfig,
    count: usize,
    diagnostics: &mut Diagnostics,
) -> Vec<String> {
    if count > cfg.max_lines {
        let warning = limit_warning(cfg.max_lines);
        diagnostics.push(Shown::Text, warning.clone());
        vec![warning]
    } else {
        Vec::new()
    }
}

/// The `value --at` past-the-end diagnostic. Python's `bwave gui` clamps a
/// `--time` end on this marker (BEYOND_RANGE_MARKER in contract.py).
pub(super) fn beyond_range_message(at_time: &str) -> String {
    format!("value time {at_time} is beyond simulation range")
}

/// The sync `value --at` past-the-end hint. A bare integer is the one token
/// whose cycle reading may be a mistaken timestamp, so only it gets an async
/// suggestion, and only when that tick lies inside the trace.
pub(super) fn sync_range_hint(
    cache: &ColumnCache,
    requested: &str,
    effective_start: u64,
) -> String {
    let total_cycles = cache
        .sim_end_tick
        .saturating_sub(cycle_base(cache, effective_start))
        / cache.clock_period_ticks
        + 1;
    let start = crate::format::format_tick_time(effective_start, cache.timescale_exponent);
    let end = crate::format::format_tick_time(cache.sim_end_tick, cache.timescale_exponent);
    let range = format!(
        "In sync mode, --at selects a clock cycle (0..{total_cycles}). \
         Simulation time range: {start}..{end}"
    );
    match requested.parse::<u64>() {
        Ok(tick) if tick <= cache.sim_end_tick => {
            format!("did you mean --at {tick}t --async? {range}")
        }
        _ => range,
    }
}

fn unmatched_pattern_message(pattern: &str) -> String {
    format!("no signals match '{}' — filter dropped", pattern)
}

fn array_element_hint(pattern: &str) -> String {
    format!("(indexed element: simulators do not dump unpacked array/memory elements by default — probe the element into a wire, or check `bwave list -s '*{}*'` for what was dumped)", array_base_name(pattern))
}

pub(super) fn unmatched_pattern_warnings(
    patterns: &[String],
    hit: &[bool],
    all_empty: bool,
) -> Vec<String> {
    if all_empty {
        return Vec::new();
    }
    patterns
        .iter()
        .zip(hit)
        .filter(|(_, hit)| !**hit)
        .map(|(pat, _)| {
            let mut warning = unmatched_pattern_message(pat);
            if looks_like_array_element(pat) {
                warning.push(' ');
                warning.push_str(&array_element_hint(pat));
            }
            warning
        })
        .collect()
}

const BARE_NAME_HINT: &str =
    "bare names match the end of the full path; use `*name*` to match a substring";
const ROWS_MISSING_HINT: &str = "rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`";
/// Longest path list a scope-depth note spells out.
const SCOPE_NOTE_PATHS: usize = 3;

/// True when some missed pattern is not an array element, whose own hint
/// already explains the missing row.
fn rows_missing_hint(patterns: &[String], hit: &[bool]) -> bool {
    patterns
        .iter()
        .zip(hit)
        .any(|(pat, hit)| !*hit && !looks_like_array_element(pat))
}

/// `s` without a trailing bit range: cut at the last `[`.
fn without_range(s: &str) -> &str {
    match (s.strip_suffix(']'), s.rfind('[')) {
        (Some(_), Some(open)) => s[..open].trim_end_matches(' '),
        _ => s,
    }
}

/// True when `name` is `pattern` or ends with `.pattern`, ignoring a bit
/// range on either side (matching strips both).
pub(super) fn at_scope_boundary(name: &str, pattern: &str) -> bool {
    let boundary = |name: &str, pattern: &str| {
        name == pattern
            || name
                .strip_suffix(pattern)
                .is_some_and(|head| head.ends_with('.'))
    };
    boundary(name, pattern) || boundary(without_range(name), without_range(pattern))
}

/// The scope-depth note body for a bare `pattern` that matched at least two
/// signals at scope boundaries, or None.
pub(super) fn scope_depth_note(pattern: &str, matched: &[&str]) -> Option<String> {
    if explicit_glob(pattern) || matched.len() < 2 {
        return None;
    }
    let shown = matched[..matched.len().min(SCOPE_NOTE_PATHS)].join(", ");
    let more = match matched.len() - SCOPE_NOTE_PATHS.min(matched.len()) {
        0 => String::new(),
        n => format!(" (+{n} more)"),
    };
    Some(format!(
        "'{pattern}' matches {} signals in different scopes: {shown}{more}; pass the full path to pick one",
        matched.len()
    ))
}

/// JSON `warnings` for a selection: dropped patterns, the rows-missing hint,
/// then the scope-depth notes.
pub(super) fn selection_warnings(
    patterns: &[String],
    hit: &[bool],
    all_empty: bool,
    notes: &[String],
) -> Vec<String> {
    let mut warnings = unmatched_pattern_warnings(patterns, hit, all_empty);
    if !all_empty && rows_missing_hint(patterns, hit) {
        warnings.push(ROWS_MISSING_HINT.to_string());
    }
    warnings.extend(notes.iter().cloned());
    warnings
}

/// The stderr lines for a selection, shown in both modes: the miss block,
/// then the notes.
///
/// The miss block is empty when every pattern matched, and when *nothing*
/// matched at all: the total miss is a hard error the callers report through
/// `no_signal_match`, so repeating it here would only duplicate it.
pub(super) fn selection_diagnostics(
    patterns: &[String],
    hit: &[bool],
    all_empty: bool,
    notes: &[String],
    diagnostics: &mut Diagnostics,
) {
    let mut push = |line: String| diagnostics.push(Shown::Both, line);
    let misses: Vec<&String> = patterns
        .iter()
        .zip(hit)
        .filter(|(_, &h)| !h)
        .map(|(p, _)| p)
        .collect();
    if !all_empty && !misses.is_empty() {
        // One hint per *array base*, not per pattern: `-s mem[0] … mem[15]`
        // would otherwise print 16 near-identical hint blocks.
        let mut hinted_bases = std::collections::HashSet::new();
        for pat in &misses {
            push(format!("# WARNING: {}", unmatched_pattern_message(pat)));
            if looks_like_array_element(pat) && hinted_bases.insert(array_base_name(pat)) {
                push(format!("#   {}", array_element_hint(pat)));
            }
        }
        push(format!(
            "# {} of {} -s patterns matched nothing",
            misses.len(),
            patterns.len()
        ));
        if rows_missing_hint(patterns, hit) {
            push(format!("# {ROWS_MISSING_HINT}"));
        }
    }
    for note in notes {
        push(format!("# NOTE: {note}"));
    }
}

/// The empty-store diagnostic, shared by the `list` footer (cache path) and
/// the query gate in main.rs. One canonical string so the docs and both call
/// sites can never drift apart.
pub fn no_signals_in_store_message() -> &'static str {
    "waveform store has no signals (header-only trace? see docs: a Verilator \
     sim traced via auto --main produces a header-only trace.fst)"
}

fn quoted_patterns(patterns: &[String]) -> String {
    patterns
        .iter()
        .map(|p| format!("'{}'", p))
        .collect::<Vec<_>>()
        .join(", ")
}

/// The `list` total-miss warning: the opening of `no_match_message`.
pub(super) fn list_miss_message(patterns: &[String]) -> String {
    format!("no signals match pattern(s) {}", quoted_patterns(patterns))
}

/// The total-miss diagnostic line, shared between the stderr hard error and
/// the JSON-envelope warning so both channels say the same thing. A glob that
/// matches below some scope boundary gets the anchored full-path form before
/// the generic hint.
pub(super) fn no_match_message(patterns: &[String], cache: &ColumnCache) -> String {
    let listed = quoted_patterns(patterns);
    let bare_hint = if patterns.iter().any(|p| !explicit_glob(p)) {
        format!("; {BARE_NAME_HINT}")
    } else {
        String::new()
    };
    format!(
        "no signals match pattern(s) {}{} ({} signals in store; try `bwave list` \
         or a broader -s glob){}",
        listed,
        did_you_mean(&cache.anchored_suggestions(patterns))
            .map(|text| format!("; {text}"))
            .unwrap_or_default(),
        cache.unique_signal_count(),
        bare_hint
    )
}

/// `did you mean 'A', 'B'?` for the given suggestions, or None for none.
pub(super) fn did_you_mean(suggestions: &[String]) -> Option<String> {
    if suggestions.is_empty() {
        return None;
    }
    let quoted: Vec<String> = suggestions.iter().map(|s| format!("'{}'", s)).collect();
    Some(format!("did you mean {}?", quoted.join(", ")))
}

/// The total-miss error: *every* pattern matched nothing.
///
/// An empty result with exit 0 reads as "the signal exists and is idle" — the
/// caller then debugs the design instead of the glob. Exit 2 matches the
/// other input errors (bad radix, bad pattern, missing store).
pub(super) fn no_signal_match(patterns: &[String], cache: &ColumnCache) -> QueryError {
    // Same hint as the partial-miss path: an element-indexed name usually
    // means an undumped unpacked array, not a typo. Dedup by array base so
    // a 16-element pattern list prints one hint, not 16.
    let mut hinted_bases = std::collections::HashSet::new();
    QueryError::NoSignalMatch {
        message: no_match_message(patterns, cache),
        hints: patterns
            .iter()
            .filter(|pat| {
                looks_like_array_element(pat) && hinted_bases.insert(array_base_name(pat))
            })
            .map(|pat| array_element_hint(pat))
            .collect(),
    }
}

/// Hard-fail for the total-miss case. Callers that owe consumers a JSON
/// envelope emit it on stdout *before* calling this.
pub(crate) fn exit_no_signal_match(patterns: &[String], cache: &ColumnCache) -> ! {
    exit_with(&no_signal_match(patterns, cache))
}

/// True for patterns ending in a numeric element index — `words[56]`,
/// `mem[0]` — the shape that means "one element of an unpacked array".
fn looks_like_array_element(pattern: &str) -> bool {
    match (pattern.rfind('['), pattern.strip_suffix(']')) {
        (Some(open), Some(_)) => {
            let inner = &pattern[open + 1..pattern.len() - 1];
            !inner.is_empty() && inner.bytes().all(|b| b.is_ascii_digit())
        }
        _ => false,
    }
}

/// The leaf name of an indexed pattern: `tb.dut.u_ke.words[56]` → `words`.
fn array_base_name(pattern: &str) -> &str {
    let base = match pattern.rfind('[') {
        Some(open) => &pattern[..open],
        None => pattern,
    };
    match base.rfind('.') {
        Some(dot) => &base[dot + 1..],
        None => base,
    }
}
