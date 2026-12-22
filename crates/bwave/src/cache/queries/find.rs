use std::io::{self, Write};

use crate::format::{values_match, TriggerMode};
use crate::output::{EnvelopeMeta, FindData, FindMatch};
use crate::signal::compile_patterns;
use crate::ExtractConfig;

use super::super::config::resolve_query_config;
use super::super::diagnostics::{limit_warning, no_signal_match, Diagnostics};
use super::super::grid::{
    edge_on_multi_bit_only, multi_bit_edge_note, run_count, sampled_cycle_window,
    sampled_event_runs, window_outside_trace,
};
use super::super::render::{print_or_exit, query_meta, write_line_or_panic, Failed, QueryResult};
use super::super::streams::{resolve_stream_radix_map, resolve_target_streams};
use super::super::{ColumnCache, SignalStream, SyncGrid, VirtualBank};

/// The typed result of a `find` query.
pub(in crate::cache) struct FindResult {
    data: FindData,
    /// The radix-formatted text values, beside the raw ones in `data.matches`.
    shown: Vec<String>,
    /// The `--limit` the text limit warning names.
    limit: usize,
    /// The stderr line saying why nothing matched, `#` prefix included.
    note: Option<String>,
    meta: EnvelopeMeta,
}

impl QueryResult for FindResult {
    const COMMAND: &'static str = "find";
    type Data = FindData;
    // Only the limit warning fails the run; the other lines are dropped.
    const TEXT_STDERR_PANICS: bool = false;

    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        let data = &self.data;
        let row_prefix = if data.unit == "cycle" { "cycle " } else { "" };
        // A failed row does not stop the later ones: stdout may recover.
        let mut written = Ok(());
        for (m, value) in data.matches.iter().zip(&self.shown) {
            written = written.and(writeln!(out, "{row_prefix}{} {} {}", m.time, m.name, value));
        }
        // Written while the last rows are still buffered, so in a combined
        // stream it precedes them.
        if data.truncated {
            write_line_or_panic(err, &limit_warning(self.limit));
        }
        if data.count_only {
            written = written.and(writeln!(out, "{}", data.count));
        }
        written = written.and(out.flush());

        if !data.scope_prefix.is_empty() {
            let _ = writeln!(err, "# scope: {}", data.scope_prefix);
        }
        if !data.count_only && data.count > 0 && !data.first_only && !data.last_only {
            let _ = writeln!(err, "# {} matches found", data.count);
        } else if !data.count_only && data.count == 0 {
            match self.meta.reset.as_ref().map(|r| r.skipped_cycles) {
                Some(n) if n > 0 => {
                    let unit = if n == 1 { "cycle" } else { "cycles" };
                    let _ = writeln!(
                        err,
                        "# No matches found; {n} {unit} skipped before reset deasserts (--with-reset to include)"
                    );
                }
                _ => {
                    let _ = writeln!(err, "# No matches found");
                }
            }
        }
        if let Some(note) = &self.note {
            let _ = writeln!(err, "{note}");
        }
        written
    }

    fn into_json(self) -> (FindData, EnvelopeMeta) {
        (self.data, self.meta)
    }
}

/// The matches the walk has recorded so far.
struct Matches<'c> {
    cfg: &'c ExtractConfig,
    count: usize,
    found: Vec<FindMatch>,
    /// The text values beside `found`.
    shown: Vec<String>,
    /// The walk index of the stream, the match, and its text value that
    /// `--first` (the earliest over every stream) or `--last` (the latest)
    /// selects. A tie across streams keeps the earlier-walked one.
    picked: Option<(usize, FindMatch, String)>,
    truncated: bool,
}

impl Matches<'_> {
    /// Record one match of the stream at walk index `stream`, with its raw
    /// cache value and its text value.
    fn record(&mut self, stream: usize, time: u64, name: &str, raw: &str, shown: String) {
        let cfg = self.cfg;
        let selects = cfg.first_match || cfg.last_match;
        if !cfg.count_only && !selects && self.found.len() >= cfg.max_lines {
            self.truncated = true;
            return;
        }
        self.count += 1;
        let matched = || FindMatch {
            time,
            name: name.to_string(),
            value: raw.to_string(),
        };
        if selects {
            let better = self.picked.as_ref().is_none_or(|(from, held, _)| {
                if cfg.first_match {
                    time < held.time
                } else {
                    // A later write to the same signal at one tick still wins.
                    time > held.time || *from == stream
                }
            });
            if better {
                self.picked = Some((stream, matched(), shown));
            }
        } else if !cfg.count_only {
            self.found.push(matched());
            self.shown.push(shown);
        }
    }
}

/// Run find-value query from cache.
pub fn find_value_from_cache(cache: &ColumnCache, original: &ExtractConfig) {
    let mut diagnostics = Diagnostics::default();
    let result = find_result(cache, original, &mut diagnostics);
    print_or_exit(&diagnostics, original.json_format, result);
}

/// Compute a `find` query without I/O on stdout or stderr: the lines that
/// precede the result go to `diagnostics`. A total miss still owes JSON
/// consumers the empty result.
pub(in crate::cache) fn find_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> Result<FindResult, Failed<FindResult>> {
    let cfg = resolve_query_config(cache, original, diagnostics)?;
    let find_pattern = cfg
        .find_pattern
        .as_ref()
        .expect("`find` is dispatched only with a pattern");
    let find_value_str = cfg
        .find_value
        .as_ref()
        .expect("`find` is dispatched only with a value");

    let bank = VirtualBank::try_new(cache, &cfg)?;
    let streams = resolve_target_streams(cache, &bank, find_pattern)?;

    // A missing target historically emits its error envelope before validating
    // watched selectors unless resolve_query_config already validated explicit selectors.
    let mut warnings = if cfg.json_format
        && (!streams.is_empty() || compile_patterns(&cfg.patterns, cache.pattern_scope()).is_ok())
    {
        // The selection lines are reported with the watched selection below.
        cache
            .select_signals(&cfg.patterns, bank.names(), &mut Diagnostics::default())?
            .warnings
    } else {
        Vec::new()
    };
    if streams.is_empty() {
        return Err(total_miss(
            cache,
            &cfg,
            find_pattern,
            find_value_str,
            warnings,
        ));
    }

    // The same scope-depth note every other `-s` pattern gets.
    let target = cache.select_signals(
        std::slice::from_ref(find_pattern),
        bank.names(),
        diagnostics,
    )?;
    warnings.extend(target.warnings);

    let (radix_map, radix_warnings) = resolve_stream_radix_map(cache, &streams, &cfg, diagnostics);
    warnings.extend(radix_warnings);
    let mode = TriggerMode::classify(find_value_str);
    let sync_mode = !cfg.async_mode;

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    // Strip the common scope prefix from matched names for display.
    let watched = cache
        .select_signals(&cfg.patterns, &[], diagnostics)?
        .stored;
    let all_names: Vec<String> = watched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);

    let mut matches = Matches {
        cfg: &cfg,
        count: 0,
        found: Vec::new(),
        shown: Vec::new(),
        picked: None,
        truncated: false,
    };
    let grid = SyncGrid::new(cache, &cfg, effective_start);

    let use_cycle_walk = sync_mode && cache.clock_period_ticks > 0;
    let held_window = (mode == TriggerMode::Literal && window_outside_trace(cache, &cfg).is_none())
        .then(|| find_window_ticks(cache, &cfg, &grid, effective_start, use_cycle_walk));
    let mut held = false;

    'outer: for (walk, stream) in streams.iter().enumerate() {
        let transitions = stream.transitions();
        let dname = stream.display_name(&prefix);

        if use_cycle_walk {
            let runs = sampled_event_runs(
                cache,
                &cfg,
                &grid,
                &transitions,
                stream.width(),
                find_value_str,
            );
            let (omitted, cycles) = find_run_selection(&runs, &cfg, matches.found.len());
            matches.count = matches
                .count
                .checked_add(omitted)
                .expect("find count overflow");
            for cycle in cycles {
                let val = grid.value(&transitions, cycle);
                let dval = stream.format_value(&val, &radix_map);
                matches.record(walk, cycle, dname, &val, dval);
                if matches.truncated {
                    break 'outer;
                }
                if cfg.first_match {
                    break;
                }
            }
        } else {
            // Edge mode or async: walk transitions only
            for (tick, val) in tick_window_matches(
                &cfg,
                &transitions,
                effective_start,
                stream.width(),
                find_value_str,
            ) {
                let dval = stream.format_value(val, &radix_map);
                matches.record(walk, tick, dname, val, dval);
                if matches.truncated {
                    break 'outer;
                }
                if cfg.first_match {
                    break;
                }
            }
        }
        if let (0, Some(window)) = (matches.count, held_window) {
            held |= holds_in_window(&transitions, window, find_value_str);
        }
    }

    let Matches {
        count,
        mut found,
        mut shown,
        picked,
        truncated,
        ..
    } = matches;
    // Each stream counted its own earliest match; `--first` found one.
    let count = if cfg.first_match { count.min(1) } else { count };
    // `--first` and `--last` publish their single match in `matches`, except
    // that `--first --count` prints only the count.
    if let Some((_, matched, value)) = picked {
        if !(cfg.first_match && cfg.count_only) {
            found.push(matched);
            shown.push(value);
        }
    }

    // Why nothing matched, when it can be told: the JSON warning and the
    // stderr line.
    let note = if count > 0 {
        None
    } else if edge_on_multi_bit_only(&streams, mode) {
        let note = multi_bit_edge_note("find", find_pattern, find_value_str);
        let line = format!("# {note}");
        Some((note, line))
    } else {
        find_no_match_note(
            &cfg,
            &streams,
            held_window,
            held,
            use_cycle_walk,
            find_value_str,
        )
        .map(|note| {
            let line = format!("# NOTE: {note}");
            (note, line)
        })
    };
    let note = note.map(|(warning, line)| {
        warnings.push(warning);
        line
    });
    if truncated {
        warnings.push(limit_warning(cfg.max_lines));
    }

    let data = FindData {
        scope_prefix: prefix.strip_suffix('.').unwrap_or(&prefix).to_string(),
        pattern: find_pattern.clone(),
        value: find_value_str.clone(),
        mode: if sync_mode { "sync" } else { "async" }.to_string(),
        unit: if use_cycle_walk { "cycle" } else { "tick" }.to_string(),
        count,
        matches: found,
        truncated,
        first_only: cfg.first_match,
        last_only: cfg.last_match,
        count_only: cfg.count_only,
    };
    Ok(FindResult {
        data,
        shown,
        limit: cfg.max_lines,
        note,
        meta: query_meta(&cfg, warnings),
    })
}

/// The target matched nothing: the empty envelope and the error.
fn total_miss(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    pattern: &str,
    value: &str,
    selection_warnings: Vec<String>,
) -> Failed<FindResult> {
    let mut warnings = vec![format!("no signals match pattern '{pattern}'")];
    warnings.extend(selection_warnings);
    let mode = if cfg.async_mode { "async" } else { "sync" };
    let empty = FindResult {
        data: FindData {
            scope_prefix: String::new(),
            pattern: pattern.to_string(),
            value: value.to_string(),
            mode: mode.to_string(),
            unit: "tick".to_string(),
            count: 0,
            matches: Vec::new(),
            truncated: false,
            first_only: cfg.first_match,
            last_only: cfg.last_match,
            count_only: cfg.count_only,
        },
        shown: Vec::new(),
        limit: cfg.max_lines,
        note: None,
        meta: query_meta(cfg, warnings),
    };
    Failed {
        error: no_signal_match(&[pattern.to_string()], cache),
        json: Some(Box::new(empty)),
    }
}

/// Matches of `value` inside the query window for walks off the cycle grid
/// (async, or sync on a store with no usable clock), where the window bounds
/// and the reported times are raw ticks, compared in `i128` because ticks
/// reach `u64::MAX`. Transitions before `start` or the window still seed the
/// previous value that edge and change triggers compare.
fn tick_window_matches<'a>(
    cfg: &'a ExtractConfig,
    transitions: &'a [(u64, String)],
    start: u64,
    width: u32,
    value: &'a str,
) -> impl Iterator<Item = (u64, &'a str)> + 'a {
    let mode = TriggerMode::classify(value);
    let mut previous: Option<&str> = None;
    transitions
        .iter()
        .take_while(|(tick, _)| {
            cfg.time_max
                .is_none_or(|max| i128::from(*tick) <= i128::from(max))
        })
        .filter_map(move |(tick, current)| {
            let matched = mode.matches(previous, current, width, value);
            previous = Some(current.as_str());
            let in_window = *tick >= start && i128::from(*tick) >= i128::from(cfg.time_min);
            (matched && in_window).then_some((*tick, current.as_str()))
        })
}

/// Select only records required by find's signal-ordered renderer, while
/// accounting for suppressed records in count/last modes without expansion.
fn find_run_selection(
    runs: &[(u64, u64)],
    cfg: &ExtractConfig,
    line_count: usize,
) -> (usize, Vec<u64>) {
    if cfg.first_match {
        return (0, runs.first().map(|r| r.0).into_iter().collect());
    }
    if cfg.last_match {
        let count = run_count(runs);
        return (
            usize::try_from(count.saturating_sub(1)).expect("find count exceeds platform size"),
            runs.last().map(|r| r.1).into_iter().collect(),
        );
    }
    if cfg.count_only {
        return (
            usize::try_from(run_count(runs)).expect("find count exceeds platform size"),
            Vec::new(),
        );
    }
    (
        0,
        runs.iter()
            .flat_map(|&(lo, hi)| lo..=hi)
            .take(cfg.max_lines.saturating_sub(line_count).saturating_add(1))
            .collect(),
    )
}

/// The tick span `find` searches for a literal: the ticks of the selected
/// cycles in sync mode with a clock (cycle `n` spans `[edge(n), edge(n + 1))`),
/// the ticks `-t` selects in async mode, and everything from the effective
/// start for sync mode without a clock.
fn find_window_ticks(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    effective_start: u64,
    use_cycle_walk: bool,
) -> (u64, u64) {
    let end_tick = cache.sim_end_tick;
    if use_cycle_walk {
        let edge = |cycle: u64| grid.edge(cycle).unwrap_or(u64::MAX);
        let (start, end) = sampled_cycle_window(cache, cfg, grid);
        let lo = if cfg.time_min <= 0 {
            effective_start
        } else {
            edge(start)
        };
        let hi = if cfg.time_max.is_some() {
            edge(end + 1).saturating_sub(1).min(end_tick)
        } else {
            end_tick
        };
        (lo, hi)
    } else if !cfg.async_mode {
        (effective_start, end_tick)
    } else {
        let lo = u64::try_from(cfg.time_min).unwrap_or(0);
        match cfg.time_max {
            None => (lo, end_tick),
            // A window wholly before tick 0 is empty, not clamped to tick 0.
            Some(max) => u64::try_from(max).map_or((1, 0), |hi| (lo, hi)),
        }
    }
}

/// True when the signal holds a value matching `value` at some tick in
/// `lo..=hi` (false for an empty span), counting the value held before `lo`.
fn holds_in_window(transitions: &[(u64, String)], (lo, hi): (u64, u64), value: &str) -> bool {
    if lo > hi {
        return false;
    }
    // Writes at `lo` itself count individually: they are inside the window.
    let first = transitions.partition_point(|(tick, _)| *tick < lo);
    let at_start = first.checked_sub(1).map(|i| &transitions[i]);
    at_start
        .into_iter()
        .chain(
            transitions[first..]
                .iter()
                .take_while(|(tick, _)| *tick <= hi),
        )
        .any(|(_, v)| values_match(v, value))
}

/// Why a literal `find` matched nothing, when it can be told (unprefixed).
/// `window` is the searched tick span and `held` whether any target held the
/// value in it. Only the width warning that names every target suppresses it.
fn find_no_match_note(
    cfg: &ExtractConfig,
    streams: &[SignalStream<'_>],
    window: Option<(u64, u64)>,
    held: bool,
    use_cycle_walk: bool,
    value: &str,
) -> Option<String> {
    window?;
    let literal = cfg.value_literals.first().map(|(_, literal)| literal);
    let widest = streams.iter().map(SignalStream::width).max().unwrap_or(0);
    if literal
        .and_then(|literal| literal.bits())
        .is_some_and(|bits| bits > widest)
    {
        return None;
    }
    let text = literal.map_or(value, |literal| literal.text.as_str());
    if !held {
        Some(format!("{text} was never held in this window"))
    } else if use_cycle_walk {
        Some(format!(
            "{text} was held in this window but no sampled cycle matched; \
             --async matches raw transitions"
        ))
    } else {
        None
    }
}
