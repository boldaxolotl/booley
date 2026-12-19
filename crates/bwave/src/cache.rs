//! Query layer over the FST waveform store.
//!
//! `ColumnCache` presents header metadata (sim range, timescale, clock
//! table) plus transition-read primitives, and the ten `*_from_cache`
//! query functions implement the CLI's query surface on top of them. The
//! on-disk format is plain FST (see `crate::fst`); this module holds no
//! format knowledge of its own — it replaced the retired `.bwave` columnar
//! format, whose writer/reader lived here through v0.2.

use std::collections::HashMap;
use std::io::{self, BufWriter, Write};
use std::path::Path;

use serde::Serialize;

use crate::format::{format_value_with_radix, values_match, Radix, TriggerMode};
use crate::reset::{Deassertion, Reset, ResetReport};
use crate::signal::{anchored_form, compile_patterns, match_signal};
use crate::slice::SliceOf;
use crate::ExtractConfig;

use rayon::prelude::*;

/// Clock entry for the multi-clock table (re-derived at FST load).
#[derive(Debug, Clone)]
pub struct ClockEntry {
    pub period: u64,
    pub first_rise: u64,
    pub id: String,
}

// -- ColumnCache (read path) ----------------------------------------------

/// Reduce a stored text value to its minimal VCD form. Simulators disagree
/// on how much left-extension padding they dump; normalizing at decode keeps
/// query output independent of dump dialect and identical between the
/// .bwave and FST backends. Two rules, both semantics-preserving under the
/// IEEE 1364 left-extension:
/// - a leading run of the same x/z char collapses to one
///   ("xxxx01" == "x01")
/// - leading 0-fill padding on a bit-text value drops ("0001z" == "01z" ==
///   "1z"), keeping one '0' when the first significant char is x/z —
///   "0z1" and "z1" extend differently, so that zero is load-bearing.
pub(crate) fn minimal_xz(mut s: String) -> String {
    let b = s.as_bytes();
    if b.len() <= 1 {
        return s;
    }
    let first = b[0].to_ascii_lowercase();
    if matches!(first, b'x' | b'z') {
        let c = b[0];
        let mut run = 0;
        while run + 1 < b.len() && b[run + 1] == c {
            run += 1;
        }
        if run > 0 {
            s.drain(..run);
        }
        return s;
    }
    if first == b'0' {
        // Only pure bit-text values (the text path also stores reals and
        // other tokens, where a leading zero is not padding).
        let is_bit_text = b
            .iter()
            .all(|&c| matches!(c.to_ascii_lowercase(), b'0' | b'1' | b'x' | b'z'))
            && b.iter()
                .any(|&c| matches!(c.to_ascii_lowercase(), b'x' | b'z'));
        if is_bit_text {
            let mut start = 0;
            while start + 1 < b.len() && b[start] == b'0' {
                start += 1;
            }
            if matches!(b[start].to_ascii_lowercase(), b'x' | b'z') && start > 0 {
                start -= 1; // keep one zero: the fill char is significant
            }
            if start > 0 {
                s.drain(..start);
            }
        }
    }
    s
}

/// Directory entry for one signal in the store.
#[derive(Debug, Clone)]
pub struct CachedSignal {
    pub name: String,
    pub width: u32,
    pub var_type: String,
    /// Alias-group key (the FST handle index): aliases of the same
    /// underlying signal share it, and queries dedup alias groups by it.
    pub group_id: u64,
    /// Set for a bit-slice row (`add_slices`): what it reads.
    pub slice: Option<crate::slice::SliceOf>,
}

impl CachedSignal {
    /// Whether the signal holds real numbers rather than bit vectors.
    pub fn is_real(&self) -> bool {
        self.var_type == "real" || self.var_type == "realtime"
    }

    /// Whether any of `patterns` selects this signal: a stored signal by its
    /// name, a slice row by its exact name (see `SignalPattern::selects`).
    pub fn matches(&self, patterns: &[crate::signal::SignalPattern]) -> bool {
        patterns
            .iter()
            .any(|p| p.selects(&self.name, Some(self.width), self.slice.is_some()))
    }
}

/// Query-facing view of an FST waveform store: header metadata plus read
/// primitives, all backed by `crate::fst::FstBacking`.
pub struct ColumnCache {
    pub sim_end_tick: u64,
    pub ticks_to_ns: f64,
    /// Authoritative decimal seconds exponent for exact input conversion.
    pub timescale_exponent: Option<i8>,
    pub clock_period_ticks: u64,
    pub first_rise_tick: u64,
    pub timescale_str: String,
    pub clock_id: String,
    pub clock_before_reset_at_deassert: bool,
    /// True once `--clock` replaced the auto-detected clock.
    clock_by_option: bool,
    /// The reset all queries use: auto-detected at load, or chosen by `--reset`.
    pub reset: Option<crate::reset::Reset>,
    pub clock_table: Vec<ClockEntry>,
    /// Stored signals first, then the slice rows `add_slices` appends.
    pub signals: Vec<CachedSignal>,
    /// The declared scope hierarchy, recorded while the store loaded.
    pub scopes: crate::scope_index::ScopeIndex,
    stored: usize,
    fst: crate::fst::FstBacking,
    clock_analysis: std::sync::OnceLock<crate::clock::ClockAnalysis>,
    /// Store-wide common scope (`TOP.tb.`), computed once for `-s` matching.
    scope_prefix: std::sync::OnceLock<String>,
}

struct SignalSelection {
    stored: Vec<usize>,
    extra: Vec<usize>,
    warnings: Vec<String>,
}

impl ColumnCache {
    /// Load a waveform store. Delegates to the FST loader; returns the cause
    /// if the file is missing, truncated or not a readable FST.
    pub fn load_from_file(store_path: &Path) -> Result<ColumnCache, crate::fst::StoreLoadError> {
        crate::fst::load_fst(store_path)
    }

    /// Like `load_from_file`, but reads no signal at load: the store has no
    /// clock period and no reset.
    pub fn load_without_probe(
        store_path: &Path,
    ) -> Result<ColumnCache, crate::fst::StoreLoadError> {
        crate::fst::load_fst_with(store_path, false)
    }

    /// The first stored signal named exactly `name`, as stored or without the
    /// store-wide scope (the form `list` prints). Unlike `-s` patterns, a
    /// bare name does not match the end of a longer one. A miss names why: a
    /// bit slice and a glob are refused, anything else is unknown.
    pub fn exact_signal(&self, name: &str, option: &str) -> Result<usize, String> {
        let prefix = self.scope_prefix();
        let found = self.signals[..self.stored].iter().position(|s| {
            s.name == name || s.name.strip_prefix(prefix).is_some_and(|rest| rest == name)
        });
        if let Some(index) = found {
            return Ok(index);
        }
        self.refuse_slice(name, option)?;
        // Only `*` and `?` mark a glob: a `[` in a scope is part of the name.
        if name.contains(['*', '?']) {
            return Err(format!(
                "{option} '{name}' is a glob; {option} takes exact signal names"
            ));
        }
        Err(format!(
            "{option}: no signal is named '{name}'; {option} takes exact names as `bwave list` prints them"
        ))
    }

    /// Distinct signals in the store, deduplicated by `group_id` the same
    /// way `match_signals` dedups results. `signals.len()` counts every
    /// alias entry, so quoting it in a "(N signals in store)" diagnostic
    /// can name a number larger than anything `list` will ever show.
    pub fn unique_signal_count(&self) -> usize {
        let mut groups = std::collections::HashSet::new();
        self.signals[..self.stored]
            .iter()
            .filter(|s| groups.insert(s.group_id))
            .count()
    }

    /// Append one row per slice the patterns ask for (`-s "qa.data[5:4]"`).
    /// Aliases share one slice group per (source group, msb, lsb).
    pub fn add_slices(&mut self, patterns: &[String]) -> Result<(), String> {
        let mut groups: HashMap<(u64, u32, u32), u64> = HashMap::new();
        let mut next_group = self
            .signals
            .iter()
            .map(|s| s.group_id + 1)
            .max()
            .unwrap_or(0);
        for pattern in patterns {
            for (name, of) in self.plan_slices(pattern)?.1 {
                if self.signals.iter().any(|s| s.name == name) {
                    continue;
                }
                let source = &self.signals[of.source];
                let key = (source.group_id, of.msb, of.lsb);
                let group_id = *groups.entry(key).or_insert_with(|| {
                    next_group += 1;
                    next_group - 1
                });
                let row = CachedSignal {
                    name,
                    width: of.msb - of.lsb + 1,
                    var_type: source.var_type.clone(),
                    group_id,
                    slice: Some(of),
                };
                self.signals.push(row);
            }
        }
        Ok(())
    }

    /// The pattern's select as written and the slice rows it asks for.
    fn plan_slices(&self, pattern: &str) -> Result<(String, Vec<(String, SliceOf)>), String> {
        let matchers = compile_patterns(&[pattern.to_string()], self.scope_prefix())?;
        let select = matchers[0].select().map(|s| s.text()).unwrap_or_default();
        let rows = crate::slice::plan(&self.signals[..self.stored], &matchers[0], pattern)?;
        Ok((select, rows))
    }

    /// `--clock` / `--reset` / `gui` take a whole signal: a pattern that
    /// selects bits of a vector is caller input to refuse.
    pub fn refuse_slice(&self, pattern: &str, option: &str) -> Result<(), String> {
        let (select, rows) = self.plan_slices(pattern)?;
        match rows.first() {
            Some((_, of)) => Err(format!(
                "{option} '{pattern}' selects bits {select} of '{}'; {option} takes a whole signal",
                self.signals[of.source].name
            )),
            None => Ok(()),
        }
    }

    /// Construct a cache over an open FST backing (see `crate::fst::load_fst`).
    /// FST stores full async transitions; cycle-domain queries sample at
    /// query time.
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn new_fst_backed(
        signals: Vec<CachedSignal>,
        sim_end_tick: u64,
        ticks_to_ns: f64,
        timescale_exponent: Option<i8>,
        clock_period_ticks: u64,
        first_rise_tick: u64,
        timescale_str: String,
        clock_id: String,
        clock_table: Vec<ClockEntry>,
        backing: crate::fst::FstBacking,
        scopes: crate::scope_index::ScopeIndex,
    ) -> ColumnCache {
        ColumnCache {
            sim_end_tick,
            ticks_to_ns,
            timescale_exponent,
            clock_period_ticks,
            first_rise_tick,
            timescale_str,
            clock_id,
            clock_before_reset_at_deassert: false,
            clock_by_option: false,
            reset: None,
            clock_table,
            stored: signals.len(),
            signals,
            scopes,
            fst: backing,
            clock_analysis: std::sync::OnceLock::new(),
            scope_prefix: std::sync::OnceLock::new(),
        }
    }

    /// The deepest scope shared by every signal (trailing `.`, or empty).
    /// `-s` globs also match relative to it: these are the names `list` prints.
    pub fn scope_prefix(&self) -> &str {
        self.scope_prefix.get_or_init(|| {
            let names: Vec<String> = self.signals.iter().map(|s| s.name.clone()).collect();
            crate::signal::common_scope_prefix(&names)
        })
    }

    /// Anchored full-path forms for globs that matched nothing, one per
    /// pattern that has one, deduplicated, in pattern order.
    fn anchored_suggestions(&self, patterns: &[String]) -> Vec<String> {
        let mut suggestions: Vec<String> = Vec::new();
        for pattern in patterns {
            let names = self.signals.iter().map(|s| s.name.as_str());
            if let Some(form) = anchored_form(pattern, names) {
                if !suggestions.contains(&form) {
                    suggestions.push(form);
                }
            }
        }
        suggestions
    }

    /// Make the signal at `index` the store's reset (none when `None`) and
    /// record whether the selected clock toggles at its deassert tick.
    pub(crate) fn set_reset(&mut self, index: Option<usize>, chosen_by_option: bool) {
        self.reset = index.map(|i| {
            let name = self.signals[i].name.clone();
            let active_low = crate::reset::active_low(&name);
            let deassertion = crate::reset::deassertion(&self.read_transitions(i), active_low);
            Reset {
                name,
                active_low,
                chosen_by_option,
                deassertion,
            }
        });
        let clock = self.signals.iter().position(|s| s.name == self.clock_id);
        self.clock_before_reset_at_deassert = match (self.reset_deassert_tick(), clock) {
            (Some(dt), Some(c)) => self.read_transitions(c).iter().any(|(t, _)| *t == dt),
            _ => false,
        };
    }

    /// Replace the reset with the 1-bit signal `--reset PATTERN` names.
    pub fn select_reset(&mut self, pattern: &str) -> Result<(), String> {
        let matchers = compile_patterns(&[pattern.to_string()], self.scope_prefix())
            .map_err(|e| format!("--reset '{pattern}': {e}"))?;
        self.refuse_slice(pattern, "--reset")?;
        let index = crate::reset::candidate(&self.signals, Some(&matchers))
            .ok_or_else(|| format!("--reset '{pattern}' matches no 1-bit signal"))?;
        self.set_reset(Some(index), true);
        Ok(())
    }

    /// Tick where the reset's first assertion ends; `None` without a reset,
    /// or when it never asserts or never deasserts.
    pub fn reset_deassert_tick(&self) -> Option<u64> {
        match self.reset.as_ref()?.deassertion {
            Deassertion::At(tick) => Some(tick),
            Deassertion::NeverAsserts | Deassertion::NeverDeasserts => None,
        }
    }

    /// Override the display clock with a different signal's timing.
    pub fn override_clock(&mut self, period: u64, first_rise: u64, clock_name: &str) {
        self.clock_analysis = std::sync::OnceLock::new();
        self.clock_period_ticks = period;
        self.first_rise_tick = first_rise;
        self.clock_id = clock_name.to_string();
        self.clock_by_option = true;
        // VCD event ordering between clock and reset is unknown for the new clock;
        // false (>=) is the conservative default — includes the boundary edge.
        self.clock_before_reset_at_deassert = false;
    }

    /// Detect clock period from a cached signal's transitions.
    /// Finds the signal matching `pattern`, reads its rising edges, and returns (period, first_rise, name).
    pub fn detect_clock_from_pattern(&self, pattern: &str) -> Result<(u64, u64, String), String> {
        let matchers = compile_patterns(&[pattern.to_string()], self.scope_prefix())
            .map_err(|e| format!("invalid clock pattern: {}", e))?;
        self.refuse_slice(pattern, "--clock")?;

        let mut candidates: Vec<(usize, &str)> = self
            .signals
            .iter()
            .enumerate()
            .filter(|(_, s)| s.width == 1 && s.matches(&matchers))
            .map(|(i, s)| (i, s.name.as_str()))
            .collect();

        if candidates.is_empty() {
            return Err(format!(
                "no 1-bit signal matches clock pattern '{}'",
                pattern
            ));
        }

        // Sort by scope depth then alphabetically (same as extract.rs detect_clock)
        candidates.sort_by(|a, b| {
            let da = a.1.matches('.').count();
            let db = b.1.matches('.').count();
            da.cmp(&db).then(a.1.cmp(b.1))
        });

        let (sig_idx, clock_name) = candidates[0];
        let transitions = self.read_transitions(sig_idx);

        let rising_ticks = crate::clock::rising_ticks(&transitions);
        if rising_ticks.len() < 2 {
            return Ok((
                0,
                rising_ticks.first().copied().unwrap_or(0),
                clock_name.to_string(),
            ));
        }

        let first_rise = rising_ticks[0];
        let period = rising_ticks[1] - rising_ticks[0];

        if period == 0 {
            return Err(format!(
                "clock '{}' has zero-width period (edges at same tick)",
                clock_name
            ));
        }

        Ok((period, first_rise, clock_name.to_string()))
    }

    pub fn clock_analysis(&self) -> &crate::clock::ClockAnalysis {
        self.clock_analysis.get_or_init(|| {
            let transitions = self.signals.iter().position(|s| s.name == self.clock_id)
                .map_or(Vec::new(), |i| self.read_transitions(i));
            let mut analysis = crate::clock::analyze(&self.clock_id, self.clock_period_ticks,
                self.first_rise_tick, &transitions);
            analysis.verdict.chosen_by_option = self.clock_by_option;
            if self.clock_table.iter().any(|c| c.period != self.clock_period_ticks) {
                analysis.verdict.findings.push(crate::clock::ClockFinding {
                    reason: "multiple_clock_periods".into(), tick: None,
                    detail: "several clock candidates have different periods; select --clock or use --async".into()
                });
            }
            analysis
        })
    }

    /// Bulk-read hint from windowed query entry points: decode the
    /// `[0, tick_max]` prefix of all `sig_indices` in ONE FST pass before
    /// the per-signal range reads start. Collapses the pass-per-signal cost
    /// that dominates FST point-query latency, while keeping memory bounded
    /// by the window.
    pub fn prefetch_window(&self, sig_indices: &[usize], tick_max: u64) {
        let mut sources: Vec<usize> = sig_indices
            .iter()
            .map(|&i| self.signals[i].slice.map_or(i, |of| of.source))
            .collect();
        sources.sort_unstable();
        sources.dedup();
        self.fst.prefetch_to(&sources, tick_max);
    }

    /// Stream the writes of window rows to `sink(row, tick, value)`, where
    /// `row` indexes `indices` (stored signals only): one pass from the block
    /// holding `start`, with nothing kept. A window past the trace end is read
    /// from its last block, so the final value still reaches `sink`.
    pub fn read_window(
        &self,
        indices: &[usize],
        start: u64,
        end: u64,
        mut sink: impl FnMut(usize, u64, &str),
    ) {
        let mut rows_of: rustc_hash::FxHashMap<usize, Vec<usize>> =
            rustc_hash::FxHashMap::default();
        for (row, &index) in indices.iter().enumerate() {
            rows_of
                .entry(self.fst.handle_of(index))
                .or_default()
                .push(row);
        }
        let handles: Vec<usize> = rows_of.keys().copied().collect();
        let seek = start.min(self.sim_end_tick);
        self.fst
            .read_window(&handles, seek, end, |handle, tick, value| {
                for &row in &rows_of[&handle] {
                    sink(row, tick, &value);
                }
            });
    }

    /// Read all transitions for a signal by index.
    pub fn read_transitions(&self, sig_idx: usize) -> Vec<(u64, String)> {
        match self.signals[sig_idx].slice {
            Some(of) => {
                let width = self.signals[of.source].width;
                crate::slice::slice_transitions(self.fst.read_all(of.source), width, &of, None)
            }
            None => self.fst.read_all(sig_idx),
        }
    }

    /// Read transitions in a tick range.
    /// Returns (before_value, transitions_in_range).
    /// `before_value` is the last value at or before `tick_min` (None if no transition before range).
    pub fn read_transitions_range(
        &self,
        sig_idx: usize,
        tick_min: u64,
        tick_max: u64,
    ) -> (Option<String>, Vec<(u64, String)>) {
        let Some(of) = self.signals[sig_idx].slice else {
            return self.fst.read_range(sig_idx, tick_min, tick_max);
        };
        let width = self.signals[of.source].width;
        let (before, source) = self.fst.read_range(of.source, tick_min, tick_max);
        let before = before.map(|v| crate::format::slice_value(&v, width, of.msb, of.lsb));
        let rows = crate::slice::slice_transitions(source, width, &of, before.clone());
        (before, rows)
    }

    /// Get the value of a signal at a specific tick.
    pub fn value_at_tick_direct(&self, sig_idx: usize, tick: u64) -> String {
        let (before, transitions) = self.read_transitions_range(sig_idx, tick, tick);
        transitions
            .last()
            .map(|(_, v)| v.clone())
            .or(before)
            .unwrap_or_else(|| "x".to_string())
    }

    /// Find cached signal indices matching glob patterns.
    /// Preserves every exact alias selection. Globs keep the last matching
    /// alias per group unless an exact selection already retains that group.
    ///
    /// Exits with code 2 on glob-syntax errors. Used to silently return an
    /// empty match list, which made `list -s "[oops"` look like "no signals
    /// matched" instead of "bad pattern" — and erased the exit-code signal
    /// for scripts and CI.
    pub fn match_signals(&self, patterns: &[String]) -> Vec<usize> {
        self.select_signals_with_names(patterns, &[], true).stored
    }

    fn select_signals_with_names(
        &self,
        patterns: &[String],
        extra_names: &[String],
        report: bool,
    ) -> SignalSelection {
        let matchers = match compile_patterns(patterns, self.scope_prefix()) {
            Ok(m) => m,
            Err(e) => {
                eprintln!("ERROR: {}", e);
                std::process::exit(2);
            }
        };
        let mut pattern_hit = vec![false; matchers.len()];
        let mut boundary_matches: Vec<Vec<&str>> = vec![Vec::new(); matchers.len()];
        let mut exact = std::collections::HashSet::new();
        let mut globs: HashMap<u64, usize> = HashMap::new();
        for (i, signal) in self.signals.iter().enumerate() {
            for (pi, matcher) in matchers.iter().enumerate() {
                if signal.matches(std::slice::from_ref(matcher)) {
                    pattern_hit[pi] = true;
                    if explicit_glob(&patterns[pi]) {
                        globs.insert(signal.group_id, i);
                    } else {
                        exact.insert(i);
                        if at_scope_boundary(&signal.name, &patterns[pi]) {
                            boundary_matches[pi].push(&signal.name);
                        }
                    }
                }
            }
        }
        let exact_groups: std::collections::HashSet<u64> =
            exact.iter().map(|&i| self.signals[i].group_id).collect();
        exact.extend(
            globs
                .into_iter()
                .filter(|(group, _)| !exact_groups.contains(group))
                .map(|(_, i)| i),
        );
        let mut results: Vec<usize> = exact.into_iter().collect();
        results.sort_unstable();
        let mut extra_results = Vec::new();
        for (i, name) in extra_names.iter().enumerate() {
            let mut hit = false;
            for (pi, matcher) in matchers.iter().enumerate() {
                if match_signal(name, std::slice::from_ref(matcher)) {
                    pattern_hit[pi] = true;
                    hit = true;
                }
            }
            if hit {
                extra_results.push(i);
            }
        }
        let all_empty = results.is_empty() && extra_results.is_empty();
        let notes: Vec<String> = patterns
            .iter()
            .zip(&boundary_matches)
            .filter_map(|(pattern, matched)| scope_depth_note(pattern, matched))
            .collect();
        if report {
            report_selection(patterns, &pattern_hit, all_empty, &notes);
        }
        SignalSelection {
            warnings: selection_warnings(patterns, &pattern_hit, all_empty, &notes),
            stored: results,
            extra: extra_results,
        }
    }
}

fn explicit_glob(pattern: &str) -> bool {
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

#[derive(Default)]
struct AliasBudget {
    noted: usize,
    withheld: usize,
    event_withheld: bool,
    seen: std::collections::HashSet<String>,
}

fn alias_warnings(
    cache: &ColumnCache,
    patterns: &[String],
    event: bool,
    budget: &mut AliasBudget,
) -> Vec<String> {
    let mut warnings = Vec::new();
    let rows = cache.select_signals_with_names(patterns, &[], false).stored;
    for pattern in patterns.iter().filter(|p| explicit_glob(p)) {
        let matchers = compile_patterns(std::slice::from_ref(pattern), cache.scope_prefix())
            .unwrap_or_else(|error| {
                eprintln!("ERROR: {error}");
                std::process::exit(2);
            });
        let mut representative = HashMap::new();
        if event {
            for (i, signal) in cache
                .signals
                .iter()
                .enumerate()
                .filter(|(_, s)| s.matches(&matchers))
            {
                representative.entry(signal.group_id).or_insert(i);
            }
        } else {
            for &i in &rows {
                representative.entry(cache.signals[i].group_id).or_insert(i);
            }
        }
        for (i, signal) in cache
            .signals
            .iter()
            .enumerate()
            .filter(|(_, s)| s.matches(&matchers))
        {
            if (!event && rows.binary_search(&i).is_ok())
                || representative.get(&signal.group_id) == Some(&i)
            {
                continue;
            }
            if let Some(&shown) = representative.get(&signal.group_id) {
                if budget.seen.insert(signal.name.clone()) {
                    if budget.noted < 32 {
                        budget.noted += 1;
                        warnings.push(if event {
                            format!(
                                "# {} is an alias of {} (event selected once)",
                                signal.name, cache.signals[shown].name
                            )
                        } else {
                            format!(
                                "# {} is an alias of {} (shown once)",
                                signal.name, cache.signals[shown].name
                            )
                        });
                    } else {
                        budget.withheld += 1;
                        budget.event_withheld |= event;
                    }
                }
            }
        }
    }
    warnings
}

/// Shared advisory metadata: analysis never changes a query's chosen mode.
pub fn clock_query_config(cache: &ColumnCache, original: &ExtractConfig) -> ExtractConfig {
    let mut cfg = original.clone();
    let cycle_tokens = cfg
        .time_str
        .iter()
        .chain(cfg.at_str.iter())
        .chain(cfg.diff_strs.iter().flat_map(|(a, b)| [a, b]))
        .any(|s| s.split(':').any(|t| t.ends_with('c')))
        || cfg
            .marker_tokens
            .iter()
            .any(|(_, t)| matches!(t, crate::format::TimeToken::Cycle(_)));
    if cfg.async_mode && !cycle_tokens {
        return cfg;
    }
    let reset = if cfg.with_reset {
        0
    } else {
        cache.reset_deassert_tick().unwrap_or(0)
    };
    let grid = SyncGrid::new(cache, &cfg, reset);
    let base = grid.base;
    let analysis = cache.clock_analysis();
    let all_stops = analysis.ranges(base, cache.clock_period_ticks);
    let mut verdict = analysis.verdict.clone();
    verdict.first_off_grid_cycle = verdict
        .first_off_grid_tick
        .map(|t| tick_to_cycle(t, base, cache.clock_period_ticks));
    verdict.stopped = crate::clock::summary(&all_stops);
    for finding in &verdict.findings {
        if matches!(
            finding.reason.as_str(),
            "multiple_clock_periods" | "insufficient_edges"
        ) {
            continue;
        }
        let warning = format!(
            "# WARNING: clock '{}' {}{}: {}",
            verdict.clock,
            finding.reason,
            finding
                .tick
                .map_or(String::new(), |t| format!(" at tick {t}")),
            finding.detail
        );
        if !cfg.json_format {
            eprintln!("{warning}");
        }
        cfg.warnings.push(warning);
    }
    if !cfg.async_mode {
        let (mut lo, mut hi) = sampled_cycle_window(cache, &cfg, &grid);
        if let Some(at) = cfg.at_time {
            lo = at.max(0) as u64;
            hi = lo;
        }
        if let Some((a, b)) = cfg.diff_points {
            lo = a.max(0) as u64;
            hi = b.max(0) as u64;
        }
        cfg.clock_stopped = all_stops
            .into_iter()
            .filter(|r| lo <= hi && r.from_cycle <= hi && r.to_cycle >= lo)
            .collect();
        if !cfg.json_format && cfg.diff_points.is_some() {
            for r in &cfg.clock_stopped {
                eprintln!("# clk stopped {}:{}", r.from_cycle, r.to_cycle);
            }
        }
        if !cfg.json_format && (cfg.find_pattern.is_some() || cfg.sample_at_pattern.is_some()) {
            for r in &cfg.clock_stopped {
                eprintln!(
                    "# clk stopped {}:{}{}",
                    r.from_cycle,
                    r.to_cycle,
                    if cfg.include_stopped {
                        " (included in level matching)"
                    } else {
                        " (excluded from level matching)"
                    }
                );
            }
        }
    }
    cfg.clock_regularity = Some(verdict);
    cfg
}

/// The reset facts a sync query or `overview` reports: how many clock cycles
/// the reset phase takes off the front unless `with_reset` keeps them.
pub fn reset_report(cache: &ColumnCache, with_reset: bool) -> ResetReport {
    let tick = cache.reset_deassert_tick();
    let skipped_cycles = match tick {
        Some(dt) if !with_reset && cache.clock_period_ticks > 0 => {
            cycle_base(cache, dt).saturating_sub(cycle_base(cache, 0)) / cache.clock_period_ticks
        }
        _ => 0,
    };
    // `timescale_str` is a decade factor plus a unit: `10ns`, `1ps`.
    let unit_at = cache
        .timescale_str
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(0);
    let (factor, unit) = cache.timescale_str.split_at(unit_at);
    let factor: u128 = factor.parse().unwrap_or(1);
    let reset = cache.reset.as_ref();
    ResetReport {
        signal: reset.map(|r| r.name.clone()),
        polarity: reset.map(|r| {
            if r.active_low {
                "active_low"
            } else {
                "active_high"
            }
        }),
        chosen_by: if reset.is_some_and(|r| r.chosen_by_option) {
            "--reset"
        } else {
            "auto"
        },
        deassert_tick: tick,
        deassert_time: tick.map(|t| format!("{}{unit}", u128::from(t) * factor)),
        skipped_cycles,
        with_reset,
        never_asserts: reset.is_some_and(|r| r.deassertion == Deassertion::NeverAsserts),
    }
}

fn sampled_value(cfg: &ExtractConfig, transitions: &[(u64, String)], edge: u64) -> String {
    cfg.sample_tick(edge)
        .map_or_else(|| "x".into(), |tick| value_at_tick(transitions, tick))
}

fn observation_boundaries(
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    transitions: &[(u64, String)],
    start: u64,
    end: u64,
) -> Vec<u64> {
    let (base, period) = (grid.base, grid.period);
    let mut boundaries = vec![start];
    // Cycle 0 is off the grid, so cycle 1 may differ from it.
    if start == 0 && end >= 1 {
        boundaries.push(1);
    }
    for (tick, _) in transitions {
        let Some(observation) = tick.checked_add(u64::from(cfg.pre_edge)) else {
            continue;
        };
        if observation <= base {
            continue;
        }
        let offset = observation - base;
        let Some(cycle) = (offset / period).checked_add(u64::from(offset % period != 0) + 1) else {
            continue;
        };
        if cycle > start && cycle <= end {
            boundaries.push(cycle);
        }
    }
    boundaries.sort_unstable();
    boundaries.dedup();
    boundaries
}

fn query_config(cache: &ColumnCache, original: &ExtractConfig) -> ExtractConfig {
    let mut cfg = clock_query_config(cache, original);
    if let Some(text) = window_outside_trace(cache, &cfg) {
        if !cfg.json_format {
            eprintln!("# WARNING: {text}");
        }
        cfg.warnings = crate::output::merge_warnings(cfg.warnings, &[text]);
    }
    if !cfg.async_mode && cache.clock_period_ticks == 0 {
        // The finding's detail names the next step; `clock_query_config`
        // skips it so this is the only warning for it.
        let detail = cfg
            .clock_regularity
            .iter()
            .flat_map(|v| &v.findings)
            .find(|f| f.reason == "insufficient_edges");
        if let Some(detail) = detail {
            let text = format!("no usable clock: {}", detail.detail);
            if !cfg.json_format {
                eprintln!("# WARNING: {text}");
            }
            cfg.warnings = crate::output::merge_warnings(cfg.warnings, &[text]);
        }
    }
    if !cfg.async_mode {
        let report = reset_report(cache, cfg.with_reset);
        if !cfg.json_format {
            eprintln!("{}", report.text());
        }
        cfg.reset_report = Some(report);
    }
    let mut budget = AliasBudget::default();
    let mut warnings = if cfg.explicit_selectors {
        alias_warnings(cache, &cfg.patterns, false, &mut budget)
    } else {
        Vec::new()
    };
    let event_patterns: Vec<String> = cfg
        .find_pattern
        .iter()
        .chain(cfg.sample_at_pattern.iter())
        .cloned()
        .chain(cfg.distance_a.iter().map(|(p, _)| p.clone()))
        .chain(cfg.distance_b.iter().map(|(p, _)| p.clone()))
        .collect();
    warnings.extend(alias_warnings(cache, &event_patterns, true, &mut budget));
    if budget.withheld > 0 {
        warnings.push(if budget.event_withheld {
            format!(
                "additional {} alias names selected once; narrow selectors for details",
                budget.withheld
            )
        } else {
            format!(
                "additional {} alias names shown once; narrow selectors for details",
                budget.withheld
            )
        });
    }
    if !cfg.json_format {
        for warning in &warnings {
            eprintln!("{warning}");
        }
    }
    cfg.warnings = crate::output::merge_warnings(cfg.warnings, &warnings);
    let fit = literal_fit_warnings(cache, &cfg);
    if !cfg.json_format {
        for warning in &fit {
            eprintln!("# WARNING: {warning}");
        }
    }
    cfg.warnings = crate::output::merge_warnings(cfg.warnings, &fit);
    cfg
}

/// Warnings for value literals that overflow their width prefix or cannot
/// fit the signals they are compared with, then the `--virtual` comparison
/// warnings. Virtual Signals targeted by a pattern count as 1-bit.
fn literal_fit_warnings(cache: &ColumnCache, cfg: &ExtractConfig) -> Vec<String> {
    let stored = &cache.signals[..cache.stored];
    let signal_names: Vec<String> = stored.iter().map(|s| s.name.clone()).collect();
    let signal_widths: Vec<u32> = stored.iter().map(|s| s.width).collect();
    // A bad definition is reported, with exit code 2, by `resolve_virtuals`.
    let resolved = resolve_virtual_definitions(&cfg.virtual_defs, &signal_names, &signal_widths)
        .unwrap_or_default();
    let virtual_names: Vec<String> = resolved.iter().map(|v| v.name.clone()).collect();
    let mut warnings = Vec::new();
    for (patterns, literal) in &cfg.value_literals {
        let Some(bits) = literal.bits() else {
            continue;
        };
        let selection = cache.select_signals_with_names(patterns, &virtual_names, false);
        let mut groups = std::collections::HashSet::new();
        let mut narrow: Vec<(&str, u32)> = Vec::new();
        for &i in &selection.stored {
            let signal = &cache.signals[i];
            if signal.width < bits && groups.insert(signal.group_id) {
                narrow.push((&signal.name, signal.width));
            }
        }
        narrow.extend(
            selection
                .extra
                .iter()
                .filter(|_| 1 < bits)
                .map(|&i| (virtual_names[i].as_str(), 1)),
        );
        narrow.sort();
        warnings.extend(literal.fit_warning(&narrow));
    }
    for virtual_signal in resolved {
        warnings.extend(virtual_signal.warnings);
    }
    warnings
}

fn emit_query_json<T: serde::Serialize>(
    cfg: &ExtractConfig,
    command: &str,
    data: T,
    warnings: Vec<String>,
) {
    crate::output::emit_clock_json(
        command,
        data,
        crate::output::merge_warnings(warnings, &cfg.warnings),
        cfg.clock_regularity.clone(),
        cfg.clock_stopped.clone(),
        cfg.reset_report.clone(),
    );
}

fn limit_warning(limit: usize) -> String {
    format!("# WARNING: limit ({limit}) reached, output truncated")
}

fn record_limit(cfg: &ExtractConfig, count: usize) -> Vec<String> {
    if count > cfg.max_lines {
        let warning = limit_warning(cfg.max_lines);
        if !cfg.json_format {
            eprintln!("{warning}");
        }
        vec![warning]
    } else {
        Vec::new()
    }
}

/// The `value --at` past-the-end diagnostic. Python's `bwave gui` clamps a
/// `--time` end on this marker (BEYOND_RANGE_MARKER in contract.py).
fn beyond_range_message(at_time: &str) -> String {
    format!("value time {at_time} is beyond simulation range")
}

/// The sync `value --at` past-the-end hint. A bare integer is the one token
/// whose cycle reading may be a mistaken timestamp, so only it gets an async
/// suggestion, and only when that tick lies inside the trace.
fn sync_range_hint(cache: &ColumnCache, requested: &str, effective_start: u64) -> String {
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

fn unmatched_pattern_warnings(patterns: &[String], hit: &[bool], all_empty: bool) -> Vec<String> {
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
fn at_scope_boundary(name: &str, pattern: &str) -> bool {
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
fn scope_depth_note(pattern: &str, matched: &[&str]) -> Option<String> {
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
fn selection_warnings(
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

/// Print the stderr diagnostics for a selection: the miss block, then notes.
fn report_selection(patterns: &[String], hit: &[bool], all_empty: bool, notes: &[String]) {
    report_unmatched_patterns(patterns, hit, all_empty);
    if notes.is_empty() {
        return;
    }
    let mut err = BufWriter::new(io::stderr().lock());
    for note in notes {
        let _ = writeln!(err, "# NOTE: {note}");
    }
    let _ = err.flush();
}

/// Warn (once per query) about `-s` patterns that matched no signal.
///
/// Silent when every pattern matched, and silent when *nothing* matched at
/// all — the total-miss case is a hard error handled by the callers via
/// `exit_no_signal_match`, so reporting it here would only duplicate it.
fn report_unmatched_patterns(patterns: &[String], hit: &[bool], all_empty: bool) {
    if all_empty {
        return;
    }
    let misses: Vec<&String> = patterns
        .iter()
        .zip(hit.iter())
        .filter(|(_, &h)| !h)
        .map(|(p, _)| p)
        .collect();
    if misses.is_empty() {
        return;
    }
    let mut err = BufWriter::new(io::stderr().lock());
    // One hint per *array base*, not per pattern: `-s mem[0] … mem[15]`
    // would otherwise print 16 near-identical hint blocks.
    let mut hinted_bases = std::collections::HashSet::new();
    for pat in &misses {
        let _ = writeln!(err, "# WARNING: {}", unmatched_pattern_message(pat));
        if looks_like_array_element(pat) && hinted_bases.insert(array_base_name(pat)) {
            let _ = writeln!(err, "#   {}", array_element_hint(pat));
        }
    }
    let _ = writeln!(
        err,
        "# {} of {} -s patterns matched nothing",
        misses.len(),
        patterns.len()
    );
    if rows_missing_hint(patterns, hit) {
        let _ = writeln!(err, "# {ROWS_MISSING_HINT}");
    }
    let _ = err.flush();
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
fn list_miss_message(patterns: &[String]) -> String {
    format!("no signals match pattern(s) {}", quoted_patterns(patterns))
}

/// The total-miss diagnostic line, shared between the stderr hard error and
/// the JSON-envelope warning so both channels say the same thing. A glob that
/// matches below some scope boundary gets the anchored full-path form before
/// the generic hint.
fn no_match_message(patterns: &[String], cache: &ColumnCache) -> String {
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
fn did_you_mean(suggestions: &[String]) -> Option<String> {
    if suggestions.is_empty() {
        return None;
    }
    let quoted: Vec<String> = suggestions.iter().map(|s| format!("'{}'", s)).collect();
    Some(format!("did you mean {}?", quoted.join(", ")))
}

/// Hard-fail for the total-miss case: *every* pattern matched nothing.
///
/// An empty result with exit 0 reads as "the signal exists and is idle" — the
/// caller then debugs the design instead of the glob. Exit 2 matches the
/// other input errors (bad radix, bad pattern, missing store). Callers that
/// owe consumers a JSON envelope emit it on stdout *before* calling this.
pub(crate) fn exit_no_signal_match(patterns: &[String], cache: &ColumnCache) -> ! {
    let mut err = BufWriter::new(io::stderr().lock());
    let _ = writeln!(err, "ERROR: {}", no_match_message(patterns, cache));
    // Same hint as the partial-miss path: an element-indexed name usually
    // means an undumped unpacked array, not a typo. Dedup by array base so
    // a 16-element pattern list prints one hint, not 16.
    let mut hinted_bases = std::collections::HashSet::new();
    for pat in patterns {
        if looks_like_array_element(pat) && hinted_bases.insert(array_base_name(pat)) {
            let _ = writeln!(
                err,
                "  (indexed element: simulators do not dump unpacked \
                 array/memory elements by default — probe the element into a \
                 wire, or check `bwave list -s '*{}*'` for what was dumped)",
                array_base_name(pat)
            );
        }
    }
    let _ = err.flush();
    std::process::exit(2);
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

// -- Cached query implementations -----------------------------------------

// -- Virtual signal integration ------------------------------------------------

use std::borrow::Cow;
use std::sync::OnceLock;

use crate::virtual_signal::{
    build_virtual_transitions, evaluate_virtual_values, resolve_virtual_definitions,
    ResolvedVirtual, VirtualValue,
};

/// A virtual signal entry, with pre-built transitions.
pub struct VirtualEntry {
    pub name: String,
    pub transitions: Vec<(u64, String)>,
}

fn resolve_virtuals(cache: &ColumnCache, cfg: &ExtractConfig) -> Vec<ResolvedVirtual> {
    let stored = &cache.signals[..cache.stored];
    let signal_names: Vec<String> = stored.iter().map(|s| s.name.clone()).collect();
    let signal_widths: Vec<u32> = stored.iter().map(|s| s.width).collect();
    resolve_virtual_definitions(&cfg.virtual_defs, &signal_names, &signal_widths).unwrap_or_else(
        |error| {
            eprintln!("ERROR: --virtual '{}': {}", error.definition, error.message);
            std::process::exit(2);
        },
    )
}

fn build_virtual_entries(cache: &ColumnCache, resolved: &[ResolvedVirtual]) -> Vec<VirtualEntry> {
    let mut prior_transitions: Vec<Vec<(u64, String)>> = Vec::new();
    let mut entries: Vec<VirtualEntry> = Vec::new();

    // Lazily load only signal columns referenced by virtual expressions. The
    // old eager path decoded every signal in large traces for a two-signal
    // predicate, making simple virtual finds tens of seconds slower.
    let mut real_transitions: Vec<Vec<(u64, String)>> = vec![Vec::new(); cache.signals.len()];
    let mut loaded_real_signals = std::collections::HashSet::new();

    for resolved_entry in resolved {
        for idx in resolved_entry.referenced_signal_indices() {
            if loaded_real_signals.insert(idx) {
                real_transitions[idx] = cache.read_transitions(idx);
            }
        }

        let transitions = build_virtual_transitions(
            resolved_entry,
            &prior_transitions,
            &real_transitions,
            0,
            cache.sim_end_tick,
        );

        prior_transitions.push(transitions.clone());
        entries.push(VirtualEntry {
            name: resolved_entry.name.clone(),
            transitions,
        });
    }

    entries
}

/// Query-scoped store for resolved virtual signals.
///
/// Validates `--virtual` definitions eagerly (so invalid expressions exit 2
/// before any query output) while deferring full transition materialization
/// until a stream-based traversal actually requests transitions.
pub(crate) struct VirtualBank {
    resolved: Vec<ResolvedVirtual>,
    names: Vec<String>,
    entries: OnceLock<Vec<VirtualEntry>>,
}

impl VirtualBank {
    pub(crate) fn new(cache: &ColumnCache, cfg: &ExtractConfig) -> Self {
        if cfg.virtual_defs.is_empty() {
            return Self {
                resolved: Vec::new(),
                names: Vec::new(),
                entries: OnceLock::new(),
            };
        }
        let resolved = resolve_virtuals(cache, cfg);
        let names = resolved.iter().map(|v| v.name.clone()).collect();
        Self {
            resolved,
            names,
            entries: OnceLock::new(),
        }
    }

    pub(crate) fn names(&self) -> &[String] {
        &self.names
    }

    pub(crate) fn len(&self) -> usize {
        self.resolved.len()
    }

    pub(crate) fn ensure_materialized(&self, cache: &ColumnCache) -> &[VirtualEntry] {
        self.entries
            .get_or_init(|| build_virtual_entries(cache, &self.resolved))
    }

    pub(crate) fn referenced_signal_indices(&self) -> Vec<usize> {
        let mut referenced = std::collections::BTreeSet::new();
        for entry in &self.resolved {
            referenced.extend(entry.referenced_signal_indices());
        }
        referenced.into_iter().collect()
    }

    pub(crate) fn evaluate_at_tick_from_reads(
        &self,
        cache: &ColumnCache,
        tick: u64,
    ) -> Vec<VirtualValue> {
        let referenced = self.referenced_signal_indices();
        let real_values: HashMap<usize, String> = referenced
            .into_iter()
            .map(|idx| (idx, cache.value_at_tick_direct(idx, tick)))
            .collect();
        evaluate_virtual_values(&self.resolved, &|idx| real_values[&idx].clone())
    }
}

#[derive(Clone, Copy)]
enum StreamSource<'a> {
    Stored(usize),
    Virtual { bank: &'a VirtualBank, index: usize },
}

/// Unified read interface over stored cache signals and virtual signals.
#[derive(Clone, Copy)]
pub(crate) struct SignalStream<'a> {
    cache: &'a ColumnCache,
    source: StreamSource<'a>,
}

impl<'a> SignalStream<'a> {
    pub(crate) fn stored(cache: &'a ColumnCache, sig_idx: usize) -> Self {
        Self {
            cache,
            source: StreamSource::Stored(sig_idx),
        }
    }

    pub(crate) fn virtual_signal(
        cache: &'a ColumnCache,
        bank: &'a VirtualBank,
        index: usize,
    ) -> Self {
        Self {
            cache,
            source: StreamSource::Virtual { bank, index },
        }
    }

    pub(crate) fn name(&self) -> &'a str {
        match self.source {
            StreamSource::Stored(idx) => &self.cache.signals[idx].name,
            StreamSource::Virtual { bank, index } => &bank.names[index],
        }
    }

    pub(crate) fn display_name(&self, prefix: &str) -> &'a str {
        match self.source {
            StreamSource::Stored(idx) => {
                let name = self.cache.signals[idx].name.as_str();
                if !prefix.is_empty() {
                    name.strip_prefix(prefix).unwrap_or(name)
                } else {
                    name
                }
            }
            StreamSource::Virtual { bank, index } => &bank.names[index],
        }
    }

    pub(crate) fn width(&self) -> u32 {
        match self.source {
            StreamSource::Stored(idx) => self.cache.signals[idx].width,
            StreamSource::Virtual { .. } => 1,
        }
    }

    pub(crate) fn initial_value(&self) -> &'static str {
        match self.source {
            StreamSource::Stored(_) => "x",
            StreamSource::Virtual { .. } => "0",
        }
    }

    pub(crate) fn stored_index(&self) -> Option<usize> {
        match self.source {
            StreamSource::Stored(idx) => Some(idx),
            StreamSource::Virtual { .. } => None,
        }
    }

    pub(crate) fn is_virtual(&self) -> bool {
        matches!(self.source, StreamSource::Virtual { .. })
    }

    pub(crate) fn is_clock_group(&self, clock_group_id: Option<u64>) -> bool {
        match self.source {
            StreamSource::Stored(idx) => clock_group_id == Some(self.cache.signals[idx].group_id),
            StreamSource::Virtual { .. } => false,
        }
    }

    pub(crate) fn format_value(&self, val: &str, radix_map: &HashMap<usize, Radix>) -> String {
        match self.source {
            StreamSource::Stored(idx) => {
                fmt_val(val, idx, self.cache.signals[idx].width, radix_map)
            }
            StreamSource::Virtual { .. } => val.to_string(),
        }
    }

    pub(crate) fn transitions(&self) -> Cow<'a, [(u64, String)]> {
        match self.source {
            StreamSource::Stored(idx) => Cow::Owned(self.cache.read_transitions(idx)),
            StreamSource::Virtual { bank, index } => {
                Cow::Borrowed(&bank.ensure_materialized(self.cache)[index].transitions)
            }
        }
    }

    pub(crate) fn read_range(
        &self,
        tick_min: u64,
        tick_max: u64,
    ) -> (Option<String>, Vec<(u64, String)>) {
        match self.source {
            StreamSource::Stored(idx) => self.cache.read_transitions_range(idx, tick_min, tick_max),
            StreamSource::Virtual { bank, index } => crate::fst::split_window(
                &bank.ensure_materialized(self.cache)[index].transitions,
                tick_min,
                tick_max,
            ),
        }
    }
}

pub(crate) struct StreamSelection<'a> {
    pub(crate) streams: Vec<SignalStream<'a>>,
    pub(crate) warnings: Vec<String>,
}

pub(crate) fn select_streams<'a>(
    cache: &'a ColumnCache,
    bank: &'a VirtualBank,
    patterns: &[String],
    report: bool,
) -> StreamSelection<'a> {
    let selection = cache.select_signals_with_names(patterns, bank.names(), report);
    let mut streams = Vec::with_capacity(selection.stored.len() + selection.extra.len());
    streams.extend(
        selection
            .stored
            .into_iter()
            .map(|idx| SignalStream::stored(cache, idx)),
    );
    streams.extend(
        selection
            .extra
            .into_iter()
            .map(|idx| SignalStream::virtual_signal(cache, bank, idx)),
    );
    StreamSelection {
        streams,
        warnings: selection.warnings,
    }
}

pub(crate) fn select_target_streams<'a>(
    cache: &'a ColumnCache,
    bank: &'a VirtualBank,
    pattern: &str,
) -> Vec<SignalStream<'a>> {
    let matchers = match compile_patterns(&[pattern.to_string()], cache.scope_prefix()) {
        Ok(m) => m,
        Err(error) => {
            eprintln!("ERROR: {error}");
            std::process::exit(2);
        }
    };
    let mut seen = std::collections::HashSet::new();
    let mut streams: Vec<SignalStream<'a>> = cache
        .signals
        .iter()
        .enumerate()
        .filter(|(_, s)| s.matches(&matchers))
        .filter(|(_, s)| seen.insert(s.group_id))
        .map(|(idx, _)| SignalStream::stored(cache, idx))
        .collect();
    streams.extend(
        bank.names()
            .iter()
            .enumerate()
            .filter(|(_, name)| match_signal(name, &matchers))
            .map(|(idx, _)| SignalStream::virtual_signal(cache, bank, idx)),
    );
    streams
}

fn stored_scope_prefix(streams: &[SignalStream<'_>]) -> String {
    let all_names: Vec<String> = streams
        .iter()
        .filter(|stream| !stream.is_virtual())
        .map(|stream| stream.name().to_string())
        .collect();
    crate::signal::common_scope_prefix(&all_names)
}

fn build_radix_map_for_streams(
    cache: &ColumnCache,
    streams: &[SignalStream<'_>],
    cfg: &ExtractConfig,
) -> (HashMap<usize, Radix>, Vec<String>) {
    let stored: Vec<usize> = streams
        .iter()
        .filter_map(SignalStream::stored_index)
        .collect();
    build_radix_map(cache, &stored, cfg)
}

fn prefetch_streams(cache: &ColumnCache, streams: &[SignalStream<'_>], tick_max: u64) {
    let stored: Vec<usize> = streams
        .iter()
        .filter_map(SignalStream::stored_index)
        .collect();
    cache.prefetch_window(&stored, tick_max);
}

pub(crate) fn evaluate_streams_at_tick(
    cache: &ColumnCache,
    streams: &[SignalStream<'_>],
    target_tick: u64,
    sample_tick: Option<u64>,
) -> Vec<String> {
    let Some(tick) = sample_tick else {
        return vec!["x".to_string(); streams.len()];
    };
    let mut virtual_bank: Option<&VirtualBank> = None;
    let mut prefetch_indices: Vec<usize> = Vec::new();
    for stream in streams {
        assert!(
            std::ptr::eq(stream.cache, cache),
            "evaluate_streams_at_tick received a SignalStream from a different ColumnCache"
        );
        match stream.source {
            StreamSource::Stored(idx) => prefetch_indices.push(idx),
            StreamSource::Virtual { bank, .. } => {
                if let Some(existing) = virtual_bank {
                    assert!(
                        std::ptr::eq(existing, bank),
                        "evaluate_streams_at_tick received virtual streams from different VirtualBanks"
                    );
                } else {
                    virtual_bank = Some(bank);
                }
            }
        }
    }
    if let Some(bank) = virtual_bank {
        prefetch_indices.extend(bank.referenced_signal_indices());
        prefetch_indices.sort_unstable();
        prefetch_indices.dedup();
    }
    cache.prefetch_window(&prefetch_indices, target_tick.max(tick));
    let virtual_values = virtual_bank
        .map(|bank| bank.evaluate_at_tick_from_reads(cache, tick))
        .unwrap_or_default();
    streams
        .par_iter()
        .map(|stream| match stream.source {
            StreamSource::Stored(idx) => cache.value_at_tick_direct(idx, tick),
            StreamSource::Virtual { index, .. } => virtual_values[index].value.clone(),
        })
        .collect()
}

pub(crate) fn value_in_window<'a>(
    before: Option<&'a str>,
    transitions: &'a [(u64, String)],
    tick: u64,
    default_initial: &'a str,
) -> &'a str {
    let end = transitions.partition_point(|(t, _)| *t <= tick);
    if end == 0 {
        before.unwrap_or(default_initial)
    } else {
        &transitions[end - 1].1
    }
}

/// Build a radix map: signal_index → Radix, from cfg.signal_radixes.
/// Each (pattern, radix) in signal_radixes is matched against signal names.
///
/// When the same signal index is matched by multiple `-s` patterns that
/// request *different* radixes (e.g. `-s "foo%h" -s "foo%d"`), only the last
/// radix is recorded — we can't emit the same signal twice in one snapshot
/// row. The collision is reported on stderr so users notice; otherwise the
/// extra `-s` flags would silently disappear and look like the radix syntax
/// was broken.
fn build_radix_map(
    cache: &ColumnCache,
    matched: &[usize],
    cfg: &ExtractConfig,
) -> (HashMap<usize, Radix>, Vec<String>) {
    let mut map = HashMap::new();
    let mut warnings = Vec::new();
    if cfg.signal_radixes.is_empty() {
        return (map, warnings);
    }
    // Track explicit radix requests so collisions include an explicit Hex.
    let mut requested: HashMap<usize, Vec<Radix>> = HashMap::new();
    let exact_matchers: Vec<_> = cfg
        .patterns
        .iter()
        .filter(|p| !explicit_glob(p))
        .flat_map(|p| {
            compile_patterns(std::slice::from_ref(p), cache.scope_prefix()).unwrap_or_default()
        })
        .collect();
    let retained_exact: std::collections::HashSet<usize> = matched
        .iter()
        .copied()
        .filter(|&idx| cache.signals[idx].matches(&exact_matchers))
        .collect();
    for (pat, radix) in &cfg.signal_radixes {
        if let Ok(matchers) = compile_patterns(&[pat.clone()], cache.scope_prefix()) {
            let selected_groups: std::collections::HashSet<u64> = cache
                .signals
                .iter()
                .filter(|s| s.matches(&matchers))
                .map(|s| s.group_id)
                .collect();
            for &idx in matched {
                let signal = &cache.signals[idx];
                let matches = signal.matches(&matchers);
                if (matches && !explicit_glob(pat))
                    || (explicit_glob(pat)
                        && !retained_exact.contains(&idx)
                        && selected_groups.contains(&signal.group_id))
                {
                    requested.entry(idx).or_default().push(*radix);
                    map.insert(idx, *radix);
                }
            }
        }
    }
    // Warn on collisions — multiple distinct radixes for the same signal.
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());
    for (&idx, rads) in &requested {
        // Radix doesn't implement Hash, but the variant set is tiny — just
        // dedup by equality.
        let mut distinct: Vec<Radix> = Vec::new();
        for r in rads {
            if !distinct.contains(r) {
                distinct.push(*r);
            }
        }
        if distinct.len() > 1 {
            let warning = format!(
                "signal '{}' matched by multiple -s patterns with different radixes ({:?}); using last: {:?}",
                cache.signals[idx].name, distinct,
                map.get(&idx).copied().unwrap_or(Radix::Hex),
            );
            let _ = writeln!(err, "# WARNING: {}", warning);
            warnings.push(warning);
        }
    }
    let _ = err.flush();
    (map, warnings)
}

/// Format a value for display, applying per-signal radix if set.
fn fmt_val(val: &str, sig_idx: usize, width: u32, radix_map: &HashMap<usize, Radix>) -> String {
    match radix_map.get(&sig_idx) {
        Some(&radix) => format_value_with_radix(val, width, radix),
        None => val.to_string(),
    }
}

/// Compute value coverage: unique values observed / 2^width.
fn compute_value_pct(n_unique: usize, width: u32) -> f64 {
    if width == 0 || width > 20 {
        return 0.0;
    }
    let possible = 1u64 << width;
    (n_unique as f64 / possible as f64) * 100.0
}

/// Compute toggle coverage: percentage of bits that were observed as both 0 and 1.
fn compute_toggle_pct(value_hist: &HashMap<String, u64>, width: u32) -> f64 {
    if width == 0 {
        return 0.0;
    }
    let n_nibbles = ((width + 3) / 4) as usize;
    let padded: Vec<Vec<Option<u8>>> = value_hist
        .keys()
        .map(|v| {
            let nibs: Vec<Option<u8>> = v
                .chars()
                .map(|c| c.to_digit(16).map(|digit| digit as u8))
                .collect();
            let padding = if nibs.first() == Some(&None) {
                None
            } else {
                Some(0u8)
            };
            let mut p = vec![padding; n_nibbles.saturating_sub(nibs.len())];
            p.extend(nibs);
            p
        })
        .collect();
    let mut toggled = 0u32;
    for bit_pos in 0..width {
        let nib_idx = n_nibbles - 1 - (bit_pos / 4) as usize;
        let bit_in_nib = bit_pos % 4;
        let (mut s0, mut s1) = (false, false);
        for val in &padded {
            if let Some(Some(nibble)) = val.get(nib_idx) {
                if nibble & (1 << bit_in_nib) != 0 {
                    s1 = true;
                } else {
                    s0 = true;
                }
            }
            if s0 && s1 {
                break;
            }
        }
        if s0 && s1 {
            toggled += 1;
        }
    }
    (toggled as f64 / width as f64) * 100.0
}

/// Stats entry from cache analysis.
#[derive(Serialize)]
pub struct CacheStatsEntry {
    pub name: String,
    pub width: u32,
    pub transitions: u64,
    pub toggle_pct: f64,
    pub value_pct: f64,
    pub value_hist: HashMap<String, u64>,
    pub time_in_state: HashMap<String, u64>,
}

fn query_reset_deassert_tick(cache: &ColumnCache, cfg: &ExtractConfig) -> Option<u64> {
    if !cfg.with_reset && !cfg.async_mode {
        cache.reset_deassert_tick()
    } else {
        None
    }
}

/// Scan actual changes separately from positive-duration occupied runs.
fn scan_stats(
    transitions: &[(u64, String)],
    start: u64,
    end: u64,
    strict_boundary: bool,
    initial: &str,
    name: String,
    width: u32,
) -> CacheStatsEntry {
    let mut stats = CacheStatsEntry {
        name,
        width,
        transitions: 0,
        toggle_pct: 0.0,
        value_pct: 0.0,
        value_hist: HashMap::new(),
        time_in_state: HashMap::new(),
    };
    let mut last_tick = start;
    let mut last_value = initial.to_string();
    for (tick, value) in transitions {
        // Initialization at zero establishes a state, not a transition.
        if *tick < start || (*tick == start && (start == 0 || strict_boundary)) {
            last_value = value.clone();
            continue;
        }
        if *tick > end {
            break;
        }
        if *value == last_value {
            continue;
        }
        record_occupied_run(&mut stats, &last_value, tick.saturating_sub(last_tick));
        stats.transitions += 1;
        last_value = value.clone();
        last_tick = *tick;
    }
    record_occupied_run(&mut stats, &last_value, end.saturating_sub(last_tick));
    stats.toggle_pct = compute_toggle_pct(&stats.value_hist, width);
    let known_values = stats
        .value_hist
        .keys()
        .filter(|value| value.chars().all(|digit| digit.is_ascii_hexdigit()))
        .count();
    stats.value_pct = compute_value_pct(known_values, width);
    stats
}

fn record_occupied_run(stats: &mut CacheStatsEntry, value: &str, elapsed: u64) {
    if elapsed > 0 {
        *stats.time_in_state.entry(value.to_string()).or_insert(0) += elapsed;
        *stats.value_hist.entry(value.to_string()).or_insert(0) += 1;
    }
}

fn stats_window(cache: &ColumnCache, cfg: &ExtractConfig, reset_start: u64) -> (u64, u64) {
    let grid = SyncGrid::new(cache, cfg, reset_start);
    let resolve = |time: i64| {
        let time = time.max(0) as u64;
        if !cfg.async_mode && cache.clock_period_ticks > 0 {
            grid.edge(time).unwrap_or(u64::MAX)
        } else {
            time.max(reset_start)
        }
    };
    let start = resolve(cfg.time_min)
        .max(reset_start)
        .min(cache.sim_end_tick);
    let end = cfg
        .time_max
        .map(resolve)
        .unwrap_or(cache.sim_end_tick)
        .min(cache.sim_end_tick)
        .max(start);
    (start, end)
}

/// Cycle count of a stats window: sync counts the cycles `wave` shows; async
/// counts whole elapsed periods of the tick window.
fn stats_total_cycles(cache: &ColumnCache, cfg: &ExtractConfig, total_ticks: u64) -> Option<u64> {
    if cache.clock_period_ticks == 0 {
        return None;
    }
    if cfg.async_mode {
        return Some(total_ticks / cache.clock_period_ticks);
    }
    let grid = SyncGrid::new(
        cache,
        cfg,
        query_reset_deassert_tick(cache, cfg).unwrap_or(0),
    );
    let (start, end) = sampled_cycle_window(cache, cfg, &grid);
    Some(if start <= end { end - start + 1 } else { 0 })
}

type Occupancy = std::collections::BTreeMap<String, u64>;
fn sampled_occupancy(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    transitions: &[(u64, String)],
) -> (Occupancy, Occupancy) {
    if cfg.async_mode || cache.clock_period_ticks == 0 {
        return (Occupancy::new(), Occupancy::new());
    }
    let reset_start = query_reset_deassert_tick(cache, cfg).unwrap_or(0);
    let grid = SyncGrid::new(cache, cfg, reset_start);
    let (first, end) = sampled_cycle_window(cache, cfg, &grid);
    let (mut clocked, mut stopped) = (Occupancy::new(), Occupancy::new());
    if first == 0 {
        *clocked.entry(grid.value(transitions, 0)).or_insert(0) += 1;
    }
    let start = first.max(1);
    if start > end {
        return (clocked, stopped);
    }
    let boundaries = observation_boundaries(cfg, &grid, transitions, start, end);
    for (index, &lo) in boundaries.iter().enumerate() {
        let hi = boundaries.get(index + 1).map_or(end, |next| next - 1);
        let value = grid.value(transitions, lo);
        let stopped_count = crate::clock::stopped_count(&cfg.clock_stopped, lo, hi);
        *clocked.entry(value.clone()).or_insert(0) += hi - lo + 1 - stopped_count;
        *stopped.entry(value).or_insert(0) += stopped_count;
    }
    clocked.retain(|_, n| *n > 0);
    stopped.retain(|_, n| *n > 0);
    (clocked, stopped)
}

/// Run stats query from cache.
pub fn stats_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let bank = VirtualBank::new(cache, cfg);
    let matched = cache.match_signals(&cfg.patterns);
    let mut streams: Vec<SignalStream<'_>> = matched
        .iter()
        .map(|&idx| SignalStream::stored(cache, idx))
        .collect();
    streams.extend((0..bank.len()).map(|idx| SignalStream::virtual_signal(cache, &bank, idx)));

    let mut json_warnings = if cfg.json_format {
        cache
            .select_signals_with_names(&cfg.patterns, bank.names(), false)
            .warnings
    } else {
        Vec::new()
    };

    let sync_mode = !cfg.async_mode;
    let reset_deassert_tick = query_reset_deassert_tick(cache, cfg);
    let reset_start = reset_deassert_tick.unwrap_or(0);
    let (effective_start, window_end) = stats_window(cache, cfg, reset_start);
    let total_ticks = window_end.saturating_sub(effective_start);
    let total_ns = (total_ticks as f64 * cache.ticks_to_ns) as i64;

    if streams.is_empty() {
        if cfg.json_format {
            // JSON consumers (coverage_analyst) still get a parseable empty
            // envelope on stdout; the exit code carries the failure.
            let total_cycles = stats_total_cycles(cache, cfg, total_ticks);
            let clock_period_ns = if cache.clock_period_ticks > 0 {
                Some((cache.clock_period_ticks as f64 * cache.ticks_to_ns) as i64)
            } else {
                None
            };
            emit_query_json(
                cfg,
                "stats",
                crate::output::StatsData::<crate::output::JsonStatsEntry> {
                    simulation_ns: total_ns,
                    total_ticks,
                    total_cycles,
                    clock_period_ns,
                    signals: Vec::new(),
                },
                vec![no_match_message(&cfg.patterns, cache)],
            );
        }
        exit_no_signal_match(&cfg.patterns, cache);
    }
    let (radix_map, radix_warnings) = build_radix_map_for_streams(cache, &streams, cfg);
    json_warnings.extend(radix_warnings);
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    if !cfg.json_format && !cfg.async_mode {
        if let Some(verdict) = &cfg.clock_regularity {
            let _ = writeln!(out, "{}", crate::clock::verdict_text(verdict));
        }
    }
    // Header (skip in JSON mode — JSON output is self-describing)
    if !cfg.json_format {
        let total_time = crate::format::format_tick_time(total_ticks, cache.timescale_exponent);
        if sync_mode && cache.clock_period_ticks > 0 {
            let total_cycles = stats_total_cycles(cache, cfg, total_ticks).unwrap_or(0);
            let period =
                crate::format::format_tick_time(cache.clock_period_ticks, cache.timescale_exponent);
            let _ = writeln!(
                out,
                "# Simulation: {}, {} cycles ({} period)",
                total_time, total_cycles, period
            );
        } else {
            let _ = writeln!(out, "# Simulation: {}", total_time);
        }
        let _ = writeln!(out, "# {} signals analyzed", streams.len());
        let _ = writeln!(out, "");
    }

    // VCD file-order at the deassert tick determines which events count.
    // The cache stores a flag indicating whether clock came before reset
    // at the deassert tick. Signals sharing clock's data_offset use > T
    // when clock_before_reset is true; all others use >= T.
    let mut entries: Vec<CacheStatsEntry> = Vec::with_capacity(streams.len());
    let mut occupancy: HashMap<String, _> = HashMap::with_capacity(streams.len());

    // Find clock signal data_offset for boundary disambiguation
    let clock_group_id: Option<u64> = if reset_deassert_tick.is_some() {
        cache
            .signals
            .iter()
            .find(|s| s.name == cache.clock_id)
            .map(|s| s.group_id)
    } else {
        None
    };

    for stream in &streams {
        let transitions = stream.transitions();
        let strict_boundary = stream.is_clock_group(clock_group_id)
            && cache.clock_before_reset_at_deassert
            && reset_deassert_tick == Some(effective_start);
        entries.push(scan_stats(
            &transitions,
            effective_start,
            window_end,
            strict_boundary,
            stream.initial_value(),
            stream.name().to_string(),
            stream.width(),
        ));
        occupancy.insert(
            stream.name().to_string(),
            sampled_occupancy(cache, cfg, &transitions),
        );
    }

    // Sort by transitions descending
    entries.sort_by(|a, b| b.transitions.cmp(&a.transitions).then(a.name.cmp(&b.name)));

    json_warnings.extend(record_limit(cfg, entries.len()));
    entries.truncate(cfg.max_lines);

    // JSON output mode — wrap in envelope and return early.
    // v0.2 bugfix: keys are now Verilog literals (matching the text-mode
    // rendering), and `time_in_state` is renamed to `time_in_state_ticks`
    // with a companion `_ns` map. Previously keys were raw cache values
    // ("3", "ff") and the unit on the duration map was ticks but not in
    // the name, which let callers confuse it with nanoseconds.
    if cfg.json_format {
        use crate::format::format_as_verilog_literal;
        let total_cycles = stats_total_cycles(cache, cfg, total_ticks);
        let clock_period_ns = if cache.clock_period_ticks > 0 {
            Some((cache.clock_period_ticks as f64 * cache.ticks_to_ns) as i64)
        } else {
            None
        };

        // Build name→sig_idx lookup so we can resolve the per-signal radix
        // for histogram key formatting. Virtuals default to Hex.
        let name_to_idx: HashMap<&str, usize> = streams
            .iter()
            .filter_map(|stream| stream.stored_index().map(|i| (stream.name(), i)))
            .collect();

        let json_entries: Vec<crate::output::JsonStatsEntry> = entries
            .iter()
            .map(|e| {
                let radix = name_to_idx
                    .get(e.name.as_str())
                    .and_then(|i| radix_map.get(i).copied())
                    .unwrap_or(crate::format::Radix::Hex);
                let value_hist: std::collections::BTreeMap<String, u64> = e
                    .value_hist
                    .iter()
                    .map(|(k, v)| (format_as_verilog_literal(k, e.width, radix), *v))
                    .collect();
                let time_in_state_ticks: std::collections::BTreeMap<String, u64> = e
                    .time_in_state
                    .iter()
                    .map(|(k, v)| (format_as_verilog_literal(k, e.width, radix), *v))
                    .collect();
                let time_in_state_ns = if cache.ticks_to_ns > 0.0 {
                    Some(
                        time_in_state_ticks
                            .iter()
                            .map(|(k, ticks)| {
                                (k.clone(), (*ticks as f64 * cache.ticks_to_ns) as i64)
                            })
                            .collect(),
                    )
                } else {
                    None
                };
                crate::output::JsonStatsEntry {
                    name: e.name.clone(),
                    width: e.width,
                    transitions: e.transitions,
                    toggle_pct: e.toggle_pct,
                    value_pct: e.value_pct,
                    value_hist,
                    time_in_state_ticks,
                    time_in_state_ns,
                    time_in_state_clocked_cycles: (!cfg.async_mode && cache.clock_period_ticks > 0)
                        .then(|| {
                            occupancy[&e.name]
                                .0
                                .iter()
                                .map(|(v, n)| (format_as_verilog_literal(v, e.width, radix), *n))
                                .collect()
                        }),
                    time_in_state_stopped_cycles: (!cfg.async_mode && cache.clock_period_ticks > 0)
                        .then(|| {
                            occupancy[&e.name]
                                .1
                                .iter()
                                .map(|(v, n)| (format_as_verilog_literal(v, e.width, radix), *n))
                                .collect()
                        }),
                }
            })
            .collect();

        emit_query_json(
            cfg,
            "stats",
            crate::output::StatsData {
                simulation_ns: total_ns,
                total_ticks,
                total_cycles,
                clock_period_ns,
                signals: json_entries,
            },
            json_warnings,
        );
        return;
    }

    // Common scope prefix
    let all_names: Vec<String> = entries.iter().map(|e| e.name.clone()).collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);
    if !prefix.is_empty() {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }

    for entry in &entries {
        let dname = if !prefix.is_empty() && entry.name.starts_with(&prefix) {
            &entry.name[prefix.len()..]
        } else {
            &entry.name
        };
        let width_str = if entry.width == 1 {
            "1-bit".to_string()
        } else {
            format!("{}-bit", entry.width)
        };
        let n_unique = entry.value_hist.len();
        let _ = writeln!(
            out,
            "{}  {};  {} transitions;  {} unique values;",
            dname, width_str, entry.transitions, n_unique
        );
        let _ = writeln!(out, "");

        // Coverage lines
        let _ = writeln!(out, "Toggle coverage: {:.0}%", entry.toggle_pct);
        if entry.value_pct > 0.0 {
            let _ = writeln!(out, "Value coverage: {:.0}%", entry.value_pct);
        }
        let _ = writeln!(out, "");

        let (clocked, stopped) = &occupancy[&entry.name];
        let sampled_mode = sync_mode && cache.clock_period_ticks > 0;
        if (sampled_mode && (!clocked.is_empty() || !stopped.is_empty()))
            || (!entry.time_in_state.is_empty() && total_ticks > 0)
        {
            // Look up radix for this signal (find by name since entries are sorted)
            let sig_radix = matched
                .iter()
                .find(|&&i| cache.signals[i].name == entry.name)
                .and_then(|&i| radix_map.get(&i).copied());
            let mut states = entry.time_in_state.clone();
            if sampled_mode {
                for value in clocked.keys().chain(stopped.keys()) {
                    states.entry(value.clone()).or_insert(0);
                }
            }
            let mut sorted_states: Vec<(&String, &u64)> = states.iter().collect();
            sorted_states.sort_by(|a, b| b.1.cmp(a.1).then(a.0.cmp(b.0)));
            let sampled_total: u64 = clocked.values().chain(stopped.values()).sum();
            let mut zero_pct_count: usize = 0;
            for (val, ticks) in &sorted_states {
                let t = **ticks;
                let sampled_count = clocked.get(*val).copied().unwrap_or(0)
                    + stopped.get(*val).copied().unwrap_or(0);
                let pct = if sampled_mode {
                    sampled_count as f64 / sampled_total.max(1) as f64 * 100.0
                } else {
                    (t as f64 / total_ticks as f64) * 100.0
                };
                if pct < 0.5 && (!sampled_mode || sampled_count == 0) {
                    zero_pct_count += 1;
                    continue;
                }
                let dval = match sig_radix {
                    Some(r) => format_value_with_radix(val, entry.width, r),
                    None => (*val).clone(),
                };
                let pct_str = if pct < 1.0 {
                    "<1".to_string()
                } else {
                    format!("{:.0}", pct)
                };
                if sampled_mode {
                    let _ = writeln!(
                        out,
                        "{}: {}% ({} clocked, {} stopped cycles)",
                        dval,
                        pct_str,
                        clocked.get(*val).copied().unwrap_or(0),
                        stopped.get(*val).copied().unwrap_or(0)
                    );
                } else {
                    let duration = crate::format::format_tick_time(t, cache.timescale_exponent);
                    let _ = writeln!(out, "{}: {}% ({})", dval, pct_str, duration);
                }
            }
            if zero_pct_count > 0 {
                let _ = writeln!(out, "rest: <1% ({} values)", zero_pct_count);
            }
        }
        let _ = writeln!(out, "");
    }

    let _ = out.flush();
    let _ = err.flush();
}

/// Run find-stuck query from cache (signals with 0 transitions).
pub fn find_stuck_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let matched = cache.match_signals(&cfg.patterns);
    if matched.is_empty() {
        // A stuck-scan over zero signals would report "nothing stuck" — a
        // false all-clear. Total miss is the same hard error as elsewhere.
        exit_no_signal_match(&cfg.patterns, cache);
    }
    let sync_mode = !cfg.async_mode;

    let reset_deassert_tick = query_reset_deassert_tick(cache, cfg);
    let effective_start = reset_deassert_tick.unwrap_or(0);
    let total_ticks = cache.sim_end_tick.saturating_sub(effective_start);

    let (radix_map, _) = build_radix_map(cache, &matched, cfg);
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());

    let mut stuck: Vec<(String, String, String, usize)> = Vec::new(); // +sig_idx
    for &sig_idx in &matched {
        let transitions = cache.read_transitions(sig_idx);
        let sig = &cache.signals[sig_idx];

        let mut trans_count = 0u64;
        let mut last_value = "x".to_string();
        for (tick, val) in &transitions {
            if *tick < effective_start || (*tick == 0 && effective_start == 0) {
                last_value = val.clone();
                continue;
            }
            if *tick > cache.sim_end_tick {
                break;
            }
            if *val != last_value {
                trans_count += 1;
            }
            last_value = val.clone();
        }
        let stuck_value = last_value;

        if trans_count > 0 {
            continue;
        }

        let all_names: Vec<String> = matched
            .iter()
            .map(|&i| cache.signals[i].name.clone())
            .collect();
        let prefix = crate::signal::common_scope_prefix(&all_names);
        let dname = if !prefix.is_empty() && sig.name.starts_with(&prefix) {
            sig.name[prefix.len()..].to_string()
        } else {
            sig.name.clone()
        };
        let width_str = if sig.width == 1 {
            "1-bit".to_string()
        } else {
            format!("{}-bit", sig.width)
        };
        stuck.push((dname, width_str, stuck_value, sig_idx));
    }

    // Apply value filter
    if let Some(ref filter) = cfg.find_stuck {
        if !filter.is_empty() {
            let vf = filter.to_lowercase();
            stuck.retain(|(_, _, v, _)| {
                if vf == "z" {
                    v.to_lowercase().contains('z')
                } else if vf == "x" {
                    v.to_lowercase().contains('x')
                } else {
                    values_match(v, filter)
                }
            });
        }
    }

    let duration_str = if sync_mode && cache.clock_period_ticks > 0 {
        format!("{} cycles", total_ticks / cache.clock_period_ticks)
    } else {
        crate::format::format_tick_time(total_ticks, cache.timescale_exponent)
    };

    let filter_str = match &cfg.find_stuck {
        Some(f) if !f.is_empty() => format!(" (filter: {})", f),
        _ => String::new(),
    };
    let _ = writeln!(
        out,
        "# Stuck signals: {} of {} analyzed{}",
        stuck.len(),
        matched.len(),
        filter_str
    );
    if stuck.is_empty() {
        let _ = out.flush();
        return;
    }
    stuck.sort_by(|a, b| a.0.cmp(&b.0));
    record_limit(cfg, stuck.len());
    for (name, width_str, stuck_val, sig_idx) in stuck.iter().take(cfg.max_lines) {
        let dval = fmt_val(
            stuck_val,
            *sig_idx,
            cache.signals[*sig_idx].width,
            &radix_map,
        );
        let _ = writeln!(
            out,
            "  {}  {}  stuck at {}  (100%, {})",
            name, width_str, dval, duration_str
        );
    }
    let _ = out.flush();
}

/// Run find-value query from cache.
pub fn find_value_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let find_pattern = match cfg.find_pattern.as_ref() {
        Some(p) => p,
        None => return,
    };
    let find_value_str = match cfg.find_value.as_ref() {
        Some(v) => v,
        None => return,
    };

    let bank = VirtualBank::new(cache, cfg);
    let streams = select_target_streams(cache, &bank, find_pattern);

    // A missing target historically emits its error envelope before validating
    // watched selectors unless query_config already validated explicit selectors.
    let target_empty = streams.is_empty();
    let mut json_warnings = if cfg.json_format
        && (!target_empty || compile_patterns(&cfg.patterns, cache.scope_prefix()).is_ok())
    {
        cache
            .select_signals_with_names(&cfg.patterns, bank.names(), false)
            .warnings
    } else {
        Vec::new()
    };

    if streams.is_empty() {
        if cfg.json_format {
            // Emit an empty envelope so consumers get valid JSON to parse.
            let mode = if cfg.async_mode { "async" } else { "sync" };
            emit_query_json(
                cfg,
                "find",
                crate::output::FindData {
                    scope_prefix: String::new(),
                    pattern: find_pattern.clone(),
                    value: find_value_str.clone(),
                    mode: mode.to_string(),
                    unit: "tick".to_string(),
                    count: 0,
                    matches: Vec::new(),
                    truncated: false,
                    first_only: cfg.first_match,
                    last_only: cfg.last_match,
                    count_only: cfg.count_only,
                },
                {
                    let mut warnings = vec![format!("no signals match pattern '{}'", find_pattern)];
                    warnings.extend(json_warnings);
                    warnings
                },
            );
        }
        // Total miss is a hard error either way; JSON consumers got their
        // envelope above, the exit code says the pattern was wrong.
        exit_no_signal_match(std::slice::from_ref(find_pattern), cache);
    }

    let (radix_map, radix_warnings) = build_radix_map_for_streams(cache, &streams, cfg);
    json_warnings.extend(radix_warnings);
    let mode = TriggerMode::classify(find_value_str);
    let sync_mode = !cfg.async_mode;

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    // Strip the common scope prefix from matched names for display.
    let watched = cache.match_signals(&cfg.patterns);
    let all_names: Vec<String> = watched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    let json_format = cfg.json_format;
    if !prefix.is_empty() && !json_format {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }

    let mut find_count: usize = 0;
    let mut line_count: usize = 0;
    let mut last_result: Option<String> = None;
    let mut json_matches: Vec<crate::output::FindMatch> = Vec::new();
    let mut last_json: Option<crate::output::FindMatch> = None;
    let mut truncated = false;
    let grid = SyncGrid::new(cache, cfg, effective_start);

    let use_cycle_walk = sync_mode && cache.clock_period_ticks > 0;
    let held_window = (mode == TriggerMode::Literal && window_outside_trace(cache, cfg).is_none())
        .then(|| find_window_ticks(cache, cfg, &grid, effective_start, use_cycle_walk));
    let mut held = false;

    // Closure that records one match. In JSON mode it pushes to `json_matches`
    // (or `last_json` for --last); in text mode it streams writeln. `raw_val`
    // is the unformatted cache value (used for JSON); `dval` is the
    // radix-formatted display string (used for text).
    //
    // Returns true if the caller should break the outer signal loop because
    // the line limit was reached. (`first_match` short-circuit is handled by
    // the caller — it has additional flush/return logic.)
    macro_rules! record_match {
        ($time:expr, $dname:expr, $raw_val:expr, $dval:expr) => {{
            if !cfg.count_only && !cfg.last_match && line_count >= cfg.max_lines {
                truncated = true;
                if !json_format {
                    eprintln!("{}", limit_warning(cfg.max_lines));
                }
            } else {
                find_count += 1;
                let time_u64: u64 = $time;
                let name_str: String = $dname.to_string();
                let raw_str: String = $raw_val;
                if cfg.last_match {
                    if json_format {
                        last_json = Some(crate::output::FindMatch {
                            time: time_u64,
                            name: name_str.clone(),
                            value: raw_str.clone(),
                        });
                    }
                    let line = if sync_mode && cache.clock_period_ticks > 0 {
                        format!("cycle {} {} {}", time_u64, &name_str, $dval)
                    } else {
                        format!("{} {} {}", time_u64, &name_str, $dval)
                    };
                    last_result = Some(line);
                } else if !cfg.count_only {
                    if json_format {
                        json_matches.push(crate::output::FindMatch {
                            time: time_u64,
                            name: name_str.clone(),
                            value: raw_str.clone(),
                        });
                    } else if sync_mode && cache.clock_period_ticks > 0 {
                        let _ = writeln!(out, "cycle {} {} {}", time_u64, &name_str, $dval);
                    } else {
                        let _ = writeln!(out, "{} {} {}", time_u64, &name_str, $dval);
                    }
                    line_count += 1;
                }
            }
        }};
    }

    'outer: for stream in &streams {
        let transitions = stream.transitions();
        let dname = stream.display_name(&prefix);

        if use_cycle_walk {
            let runs = sampled_event_runs(
                cache,
                cfg,
                &grid,
                &transitions,
                stream.width(),
                find_value_str,
            );
            let (omitted, cycles) = find_run_selection(&runs, cfg, line_count);
            find_count = find_count
                .checked_add(omitted)
                .expect("find count overflow");
            for cycle in cycles {
                let val = grid.value(&transitions, cycle);
                let dval = stream.format_value(&val, &radix_map);
                record_match!(cycle, dname, val.clone(), dval);
                if truncated || cfg.first_match {
                    break 'outer;
                }
            }
        } else {
            // Edge mode or async: walk transitions only
            for (tick, val) in tick_window_matches(
                cfg,
                &transitions,
                effective_start,
                stream.width(),
                find_value_str,
            ) {
                let dval = stream.format_value(val, &radix_map);
                record_match!(tick, dname, val.to_string(), dval);
                if truncated || cfg.first_match {
                    break 'outer;
                }
            }
        }
        if let (0, Some(window)) = (find_count, held_window) {
            held |= holds_in_window(&transitions, window, find_value_str);
        }
    }

    // Why nothing matched, when it can be told.
    let no_match_note = if find_count > 0 {
        None
    } else if edge_on_multi_bit_only(&streams, mode) {
        Some((
            multi_bit_edge_note("find", find_pattern, find_value_str),
            false,
        ))
    } else {
        find_no_match_note(
            cfg,
            &streams,
            held_window,
            held,
            use_cycle_walk,
            find_value_str,
        )
        .map(|note| (note, true))
    };
    if let (Some((note, _)), true) = (&no_match_note, json_format) {
        json_warnings.push(note.clone());
    }

    // Emit results.
    if json_format {
        let scope_prefix = if prefix.is_empty() {
            String::new()
        } else {
            prefix[..prefix.len() - 1].to_string()
        };
        let mode = if sync_mode { "sync" } else { "async" };
        let unit = if sync_mode && cache.clock_period_ticks > 0 {
            "cycle"
        } else {
            "tick"
        };

        // For --last we still publish the single best match (if any) in
        // `matches`; downstream consumers don't need to special-case last_only.
        let mut final_matches = json_matches;
        if cfg.last_match {
            if let Some(m) = last_json.take() {
                final_matches.push(m);
            }
        }

        emit_query_json(
            cfg,
            "find",
            crate::output::FindData {
                scope_prefix,
                pattern: find_pattern.clone(),
                value: find_value_str.clone(),
                mode: mode.to_string(),
                unit: unit.to_string(),
                count: find_count,
                matches: final_matches,
                truncated,
                first_only: cfg.first_match,
                last_only: cfg.last_match,
                count_only: cfg.count_only,
            },
            {
                if truncated {
                    json_warnings.push(limit_warning(cfg.max_lines));
                }
                json_warnings
            },
        );
        return;
    }

    if cfg.last_match {
        if let Some(line) = last_result {
            let _ = writeln!(out, "{}", line);
        }
    }

    if cfg.count_only {
        let _ = writeln!(out, "{}", find_count);
    } else if find_count > 0 && !cfg.first_match && !cfg.last_match {
        let _ = writeln!(err, "# {} matches found", find_count);
    } else if find_count == 0 {
        match cfg.reset_report.as_ref().map(|r| r.skipped_cycles) {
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
    match no_match_note {
        Some((note, true)) => {
            let _ = writeln!(err, "# NOTE: {note}");
        }
        Some((note, false)) => {
            let _ = writeln!(err, "# {note}");
        }
        None => {}
    }
    let _ = out.flush();
    let _ = err.flush();
}

/// Run sample-at query from cache.
pub fn sample_at_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let sa_pattern = match cfg.sample_at_pattern.as_ref() {
        Some(p) => p,
        None => return,
    };
    let sa_value = cfg.sample_at_value.as_deref().unwrap_or("");

    let bank = VirtualBank::new(cache, cfg);
    let mut triggers = select_streams(cache, &bank, std::slice::from_ref(sa_pattern), true).streams;
    let mut trigger_groups = std::collections::HashSet::new();
    triggers.retain(|stream| match stream.stored_index() {
        Some(idx) => trigger_groups.insert(cache.signals[idx].group_id),
        None => true,
    });
    let watched = select_streams(cache, &bank, &cfg.patterns, true).streams;

    if triggers.is_empty() {
        // Same class of failure as the other total-miss exits — unified to 2
        // (was 1) so every "your pattern matched nothing" ends the same way.
        eprintln!(
            "ERROR: --sample: no signals match trigger pattern '{}'",
            sa_pattern
        );
        std::process::exit(2);
    }

    if !cfg.count_only && watched.is_empty() {
        exit_no_signal_match(&cfg.patterns, cache);
    }

    let mode = TriggerMode::classify(sa_value);
    let level_mode = mode == TriggerMode::Literal;

    let sync_mode = !cfg.async_mode;
    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    let grid = SyncGrid::new(cache, cfg, effective_start);
    let sampled = sync_mode && cache.clock_period_ticks > 0;
    let trigger_transitions: Vec<Cow<'_, [(u64, String)]>> =
        triggers.iter().map(SignalStream::transitions).collect();
    let watched_transitions: Vec<Cow<'_, [(u64, String)]>> =
        if !cfg.count_only || (level_mode && !sync_mode) {
            watched.iter().map(SignalStream::transitions).collect()
        } else {
            Vec::new()
        };

    // Read trigger signal transitions and identify trigger ticks.
    // Synchronous predicates compare observations on the eligible clock grid.
    let mut trigger_ticks: Vec<u64> = Vec::new();
    let mut compressed_sample_count = None;
    // The output limit counts watched rows, not trigger events. Retain the
    // first event containing a row beyond the limit to prove truncation.
    let rows_per_event = watched.len();
    let discovery_limit = cfg.max_lines / rows_per_event.max(1);

    if sampled {
        let runs = union_cycle_runs(
            triggers
                .iter()
                .zip(&trigger_transitions)
                .flat_map(|(stream, transitions)| {
                    sampled_event_runs(cache, cfg, &grid, transitions, stream.width(), sa_value)
                })
                .collect(),
        );
        if cfg.count_only {
            let count = run_count(&runs);
            compressed_sample_count = Some(if cfg.first_match || cfg.last_match {
                count.min(1)
            } else {
                count
            });
        } else {
            let selected: Vec<u64> = if cfg.first_match {
                runs.first().map(|r| r.0).into_iter().collect()
            } else if cfg.last_match {
                runs.last().map(|r| r.1).into_iter().collect()
            } else {
                runs.iter()
                    .flat_map(|&(lo, hi)| lo..=hi)
                    .take(discovery_limit.saturating_add(1))
                    .collect()
            };
            trigger_ticks.extend(selected);
        }
    } else if level_mode && !sync_mode {
        // Async level mode: trigger at every watched-signal-change timestamp
        // where the settled trigger value matches.
        let mut change_ticks: std::collections::BTreeSet<u64> = std::collections::BTreeSet::new();
        for transitions in &watched_transitions {
            for (tick, _) in transitions.as_ref() {
                if *tick >= effective_start {
                    change_ticks.insert(*tick);
                }
            }
        }
        for tick in &change_ticks {
            for trig_trans in &trigger_transitions {
                if values_match(&value_at_tick(trig_trans, *tick), sa_value) {
                    trigger_ticks.push(*tick);
                    break;
                }
            }
        }
    } else {
        for (stream, transitions) in triggers.iter().zip(&trigger_transitions) {
            let mut previous = None;
            for (tick, val) in transitions.as_ref() {
                let triggered = mode.matches(previous, val, stream.width(), sa_value);
                previous = Some(val.as_str());
                if *tick >= effective_start && triggered {
                    trigger_ticks.push(*tick);
                }
            }
        }
    }

    // Every discovery path feeds the same ordered event stream. Apply the
    // query window before directional selection so --first means the first
    // trigger in the requested range, not the first trigger in the store.
    trigger_ticks.sort_unstable();
    trigger_ticks.dedup();
    let read = |transitions: &[(u64, String)], trigger: u64| {
        if sampled {
            grid.value(transitions, trigger)
        } else {
            sampled_value(cfg, transitions, trigger)
        }
    };
    trigger_ticks.retain(|&tick| {
        let time = tick as i64;
        time >= cfg.time_min && cfg.time_max.is_none_or(|max| time <= max)
    });
    if cfg.first_match {
        trigger_ticks.truncate(1);
    } else if cfg.last_match {
        if let Some(last) = trigger_ticks.last().copied() {
            trigger_ticks.clear();
            trigger_ticks.push(last);
        }
    }

    // For each trigger tick, sample all watched signals
    let (radix_map, _) = build_radix_map_for_streams(cache, &watched, cfg);
    let prefix = stored_scope_prefix(&watched);

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    if !prefix.is_empty() {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }
    let _ = writeln!(err, "# sample: {} trigger signal(s)", triggers.len());

    let mut sample_count = compressed_sample_count.unwrap_or(0u64);
    let mut line_count: usize = 0;

    'samples: for &trigger_tick in &trigger_ticks {
        sample_count += 1;
        if cfg.count_only {
            continue;
        }

        let time_label = trigger_tick.to_string();

        for (stream, transitions) in watched.iter().zip(&watched_transitions) {
            if line_count >= cfg.max_lines {
                let _ = writeln!(
                    err,
                    "# WARNING: limit ({}) reached, output truncated",
                    cfg.max_lines
                );
                break 'samples;
            }
            let val = read(transitions, trigger_tick);
            let dval = stream.format_value(&val, &radix_map);
            let _ = writeln!(
                out,
                "{} {} {}",
                time_label,
                stream.display_name(&prefix),
                dval
            );
            line_count += 1;
        }
    }

    if cfg.count_only {
        let _ = writeln!(out, "{}", sample_count);
    } else {
        let _ = writeln!(err, "# {} trigger events", sample_count);
    }
    if edge_on_multi_bit_only(&triggers, mode) {
        let _ = writeln!(
            err,
            "# {}",
            multi_bit_edge_note("sample", sa_pattern, sa_value)
        );
    }
    let _ = out.flush();
    let _ = err.flush();
}

// -- Snapshot query (--at-cycle / --at-time) from cache ------------------

pub fn snapshot_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let at_time = match cfg.at_time {
        Some(t) => t,
        None => return,
    };
    // Errors show the token as typed ("500ns"), not the resolved number.
    let requested = cfg
        .at_str
        .as_deref()
        .map_or_else(|| at_time.to_string(), |s| s.trim().to_string());

    let bank = VirtualBank::new(cache, cfg);
    let selection = select_streams(cache, &bank, &cfg.patterns, true);
    let streams = selection.streams;
    if streams.is_empty() {
        if cfg.json_format {
            let mode = if cfg.async_mode { "async" } else { "sync" };
            emit_query_json(
                cfg,
                "value",
                crate::output::ValueData {
                    scope_prefix: String::new(),
                    mode: mode.to_string(),
                    at: at_time,
                    at_unit: "cycle".to_string(),
                    target_tick: 0,
                    sample_tick: None,
                    time_label: String::new(),
                    signals: Vec::new(),
                },
                vec!["no signals match pattern".to_string()],
            );
        }
        // Total miss is a hard error either way; JSON consumers got their
        // envelope above, the exit code says the pattern was wrong.
        exit_no_signal_match(&cfg.patterns, cache);
    }

    // Sync mode requires both --at-cycle flag AND a detected clock
    let sync_mode = cfg.at_time_is_cycle && cache.clock_period_ticks > 0;

    let prefix = stored_scope_prefix(&streams);

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    // JSON mode collects diagnostics into the envelope's `warnings` instead
    // of streaming `# ...` lines to stderr.
    let mut json_warnings = selection.warnings;

    if !prefix.is_empty() {
        if cfg.json_format {
            // scope_prefix is published in data; no need to mirror to warnings.
        } else {
            let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
        }
    }

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    let _ = err.flush();
    let unsigned_time = u64::try_from(at_time).unwrap_or_else(|_| {
        eprintln!("ERROR: value time {requested} is outside simulation range");
        std::process::exit(2);
    });
    let grid = SyncGrid::new(cache, cfg, effective_start);
    let target_tick = if sync_mode {
        grid.edge(unsigned_time).unwrap_or_else(|| {
            eprintln!("ERROR: {}", beyond_range_message(&requested));
            std::process::exit(2);
        })
    } else if cfg.async_mode || cfg.at_time_is_cycle {
        unsigned_time
    } else {
        crate::format::nanoseconds_to_tick(unsigned_time, cache.timescale_exponent).unwrap_or_else(
            |error| {
                eprintln!("ERROR: {error}");
                std::process::exit(2);
            },
        )
    };
    if target_tick > cache.sim_end_tick {
        eprintln!("ERROR: {}", beyond_range_message(&requested));
        if sync_mode {
            eprintln!(
                "HINT: {}",
                sync_range_hint(cache, &requested, effective_start)
            );
        }
        std::process::exit(2);
    }

    if !cfg.json_format {
        for r in &cfg.clock_stopped {
            eprintln!(
                "# cycle {} is stopped (clk stopped {}:{})",
                at_time, r.from_cycle, r.to_cycle
            );
        }
    }
    let sample_tick = if sync_mode {
        grid.read(unsigned_time)
    } else {
        cfg.sample_tick(target_tick)
    };
    let time_label = if sync_mode {
        if at_time == 0 && sample_tick.is_none() {
            "cycle 0 (omitted: no tick before the start)".to_string()
        } else if at_time == 0 {
            "cycle 0 (before reset deasserts)".to_string()
        } else {
            format!("cycle {}", at_time)
        }
    } else {
        format!("{}", at_time)
    };

    let (radix_map, radix_warnings) = build_radix_map_for_streams(cache, &streams, cfg);
    json_warnings.extend(radix_warnings);
    let values = evaluate_streams_at_tick(cache, &streams, target_tick, sample_tick);

    json_warnings.extend(record_limit(cfg, streams.len()));
    if cfg.json_format {
        let scope_prefix = if prefix.is_empty() {
            String::new()
        } else {
            prefix[..prefix.len() - 1].to_string()
        };
        let mode = if sync_mode { "sync" } else { "async" };
        let at_unit = if sync_mode {
            "cycle"
        } else if cfg.async_mode || cfg.at_time_is_cycle {
            "tick"
        } else {
            "ns"
        };
        let signals: Vec<crate::output::SignalValue> = streams
            .iter()
            .zip(&values)
            .take(cfg.max_lines)
            .map(|(stream, value)| crate::output::SignalValue {
                name: stream.display_name(&prefix).to_string(),
                value: value.clone(),
            })
            .collect();
        emit_query_json(
            cfg,
            "value",
            crate::output::ValueData {
                scope_prefix,
                mode: mode.to_string(),
                at: at_time,
                at_unit: at_unit.to_string(),
                target_tick,
                sample_tick,
                time_label,
                signals,
            },
            json_warnings,
        );
        return;
    }

    let _ = writeln!(out, "# Snapshot at {}", time_label);

    for (stream, value) in streams.iter().zip(&values).take(cfg.max_lines) {
        let dval = stream.format_value(value, &radix_map);
        let _ = writeln!(out, "{:<40} = {}", stream.display_name(&prefix), dval);
    }
    let _ = out.flush();
    let _ = err.flush();
}

// -- Resolve user time to simulation tick ----------------------------------

/// Convert a user-facing time value to a simulation tick.
/// In sync mode (is_cycle=true, clock present): time is a cycle number.
/// In async mode or no-clock fallback, native resolved points are raw ticks;
/// direct library points without string-token provenance retain nanoseconds.
/// Returns None if the time is out of simulation range, else the target
/// tick and the tick read there (`None` when nothing precedes the read).
fn resolve_time_to_tick(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    time: i64,
    effective_start: u64,
) -> Option<(u64, Option<u64>)> {
    let time = u64::try_from(time).ok()?;
    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;
    let (tick, read) = if sync_mode {
        let grid = SyncGrid::new(cache, cfg, effective_start);
        (grid.edge(time)?, grid.read(time))
    } else {
        let tick = if cfg.diff_strs.is_some() {
            time
        } else {
            crate::format::nanoseconds_to_tick(time, cache.timescale_exponent).ok()?
        };
        (tick, cfg.sample_tick(tick))
    };
    (tick <= cache.sim_end_tick).then_some((tick, read))
}

// -- Diff snapshot from cache ------------------------------------------------

pub fn diff_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let (t1, t2) = match cfg.diff_points {
        Some(p) => p,
        None => return,
    };

    let matched = cache.match_signals(&cfg.patterns);
    if matched.is_empty() {
        exit_no_signal_match(&cfg.patterns, cache);
    }

    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    let tick1 = match resolve_time_to_tick(cache, cfg, t1, effective_start) {
        Some(t) => t,
        None => {
            eprintln!("ERROR: --diff: time {} is beyond simulation range", t1);
            std::process::exit(2);
        }
    };
    let tick2 = match resolve_time_to_tick(cache, cfg, t2, effective_start) {
        Some(t) => t,
        None => {
            eprintln!("ERROR: --diff: time {} is beyond simulation range", t2);
            std::process::exit(2);
        }
    };

    let all_names: Vec<String> = matched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    if !prefix.is_empty() {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }

    let label = if sync_mode { "cycle" } else { "time" };
    let _ = writeln!(out, "# diff {} {} vs {}", label, t1, t2);

    let (radix_map, _) = build_radix_map(cache, &matched, cfg);
    cache.prefetch_window(&matched, tick1.0.max(tick2.0));
    let values: Vec<(String, String)> = matched
        .par_iter()
        .map(|&sig_idx| {
            let v1 = tick1
                .1
                .map_or_else(|| "x".into(), |t| cache.value_at_tick_direct(sig_idx, t));
            let v2 = tick2
                .1
                .map_or_else(|| "x".into(), |t| cache.value_at_tick_direct(sig_idx, t));
            (v1, v2)
        })
        .collect();

    let mut diff_count = 0usize;
    for (idx, &sig_idx) in matched.iter().enumerate() {
        let (ref v1, ref v2) = values[idx];
        if v1 != v2 {
            if diff_count >= cfg.max_lines {
                eprintln!("{}", limit_warning(cfg.max_lines));
                break;
            }
            let sig = &cache.signals[sig_idx];
            let dname = if !prefix.is_empty() && sig.name.starts_with(&prefix) {
                &sig.name[prefix.len()..]
            } else {
                &sig.name
            };
            let dv1 = fmt_val(v1, sig_idx, sig.width, &radix_map);
            let dv2 = fmt_val(v2, sig_idx, sig.width, &radix_map);
            let _ = writeln!(out, "{:<40} @{}={:<12} @{}={}", dname, t1, dv1, t2, dv2);
            diff_count += 1;
        }
    }

    if diff_count == 0 {
        let _ = writeln!(out, "# no differences found");
    } else {
        let _ = writeln!(err, "# {} signal(s) differ", diff_count);
    }
    let _ = out.flush();
    let _ = err.flush();
}

// -- Distance measurement from cache ------------------------------------------

/// Collect event ticks for a (pattern, value) pair.
/// Returns sorted vec of ticks where the event occurs within the time window.
/// Outcome of an event-tick collection — lets `distance_from_cache` give
/// callers a precise diagnostic instead of the old "match-or-events" blob.
pub(crate) enum EventCollect {
    /// Pattern didn't match any signal in the cache.
    NoPatternMatch,
    /// Pattern matched signals but none satisfied the value/edge predicate.
    /// `multi_bit_edge` is true when an edge keyword was requested but every
    /// matching signal is wider than 1 bit (edges are only defined on 1-bit
    /// signals — multi-bit "rising" silently returned 0 events historically).
    NoEvents { multi_bit_edge: bool },
    /// Sorted list of tick positions where the predicate fired.
    Ticks(Vec<u64>),
    /// Inclusive sampling-cycle runs for synchronous queries.
    Runs(CycleRuns),
}

fn collect_event_ticks(
    cache: &ColumnCache,
    pattern: &str,
    value_str: &str,
    effective_start: u64,
    sync_mode: bool,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    bank: &VirtualBank,
) -> EventCollect {
    let streams = select_target_streams(cache, bank, pattern);
    if streams.is_empty() {
        return EventCollect::NoPatternMatch;
    }

    let mode = TriggerMode::classify(value_str);
    // Directional keywords require 1-bit signals; Change also accepts buses.
    // Track all-multibit matches for the existing directional diagnostic.
    let edge_on_multibit_only = edge_on_multi_bit_only(&streams, mode);
    let mut ticks = Vec::new();
    let mut runs = Vec::new();

    for stream in &streams {
        let transitions = stream.transitions();
        if sync_mode && cache.clock_period_ticks > 0 {
            runs.extend(sampled_event_runs(
                cache,
                cfg,
                grid,
                &transitions,
                stream.width(),
                value_str,
            ));
            continue;
        }
        let mut prev_val: Option<&str> = None;

        for (tick, val) in transitions.as_ref() {
            if *tick < effective_start {
                prev_val = Some(val.as_str());
                continue;
            }

            if !sync_mode {
                if (*tick as i64) < cfg.time_min {
                    prev_val = Some(val.as_str());
                    continue;
                }
                if let Some(max) = cfg.time_max {
                    if (*tick as i64) > max {
                        break;
                    }
                }
            }

            let matched = mode.matches(prev_val, val, stream.width(), value_str);
            prev_val = Some(val.as_str());

            if matched {
                ticks.push(*tick);
            }
        }
    }
    if sync_mode && cache.clock_period_ticks > 0 {
        let runs = union_cycle_runs(runs);
        return if runs.is_empty() {
            EventCollect::NoEvents {
                multi_bit_edge: edge_on_multibit_only,
            }
        } else {
            EventCollect::Runs(runs)
        };
    }
    ticks.sort();
    ticks.dedup();
    if ticks.is_empty() {
        EventCollect::NoEvents {
            multi_bit_edge: edge_on_multibit_only,
        }
    } else {
        EventCollect::Ticks(ticks)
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

/// Inclusive runs of matching sampling cycles. Their size follows raw
/// transitions, including when a literal holds for billions of cycles.
type CycleRuns = Vec<(u64, u64)>;

fn sampled_event_runs(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    transitions: &[(u64, String)],
    width: u32,
    value: &str,
) -> CycleRuns {
    let (start, end) = sampled_cycle_window(cache, cfg, grid);
    if start > end {
        return Vec::new();
    }
    let boundaries = observation_boundaries(cfg, grid, transitions, start, end);
    // Cycle 1 is the first sampled baseline: cycle 0 precedes no edge.
    let mut previous = (start > 1).then(|| grid.value(transitions, start - 1));
    let mode = TriggerMode::classify(value);
    let mut runs = Vec::new();
    for (i, &lo) in boundaries.iter().enumerate() {
        let hi = boundaries.get(i + 1).map_or(end, |next| next - 1);
        let current = grid.value(transitions, lo);
        if mode.matches(previous.as_deref(), &current, width, value) {
            runs.push((lo, if mode == TriggerMode::Literal { hi } else { lo }));
        }
        previous = (lo > 0).then_some(current);
    }
    let runs = union_cycle_runs(runs);
    if mode == TriggerMode::Literal
        && !cfg.include_stopped
        && (cfg.find_pattern.is_some() || cfg.sample_at_pattern.is_some())
    {
        crate::clock::exclude_stopped(&runs, &cfg.clock_stopped)
    } else {
        runs
    }
}

fn union_cycle_runs(mut runs: CycleRuns) -> CycleRuns {
    runs.sort_unstable();
    let mut union: CycleRuns = Vec::new();
    for (lo, hi) in runs {
        if let Some(last) = union.last_mut() {
            if lo <= last.1.saturating_add(1) {
                last.1 = last.1.max(hi);
                continue;
            }
        }
        union.push((lo, hi));
    }
    union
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

fn run_count(runs: &[(u64, u64)]) -> u64 {
    runs.iter().fold(0u64, |count, &(lo, hi)| {
        count
            .checked_add(hi - lo + 1)
            .expect("sampled event count overflow")
    })
}

/// Consecutive A cycles map either to consecutive B cycles or one fixed B.
#[derive(Clone, Copy, Debug)]
struct PairSegment {
    a: u64,
    b: u64,
    count: u64,
    consecutive_b: bool,
}

fn sampled_pair_segments(a: &[(u64, u64)], b: Option<&[(u64, u64)]>) -> Vec<PairSegment> {
    let mut segments = Vec::new();
    if let Some(b) = b {
        let mut index = 0;
        for &(lo, hi) in a {
            let mut cursor = lo;
            while cursor <= hi {
                while index < b.len() && b[index].1 <= cursor {
                    index += 1;
                }
                let Some(&(b_lo, b_hi)) = b.get(index) else {
                    break;
                };
                let consecutive_b = cursor >= b_lo;
                let stop = hi.min(if consecutive_b { b_hi - 1 } else { b_lo - 1 });
                segments.push(PairSegment {
                    a: cursor,
                    b: if consecutive_b { cursor + 1 } else { b_lo },
                    count: stop - cursor + 1,
                    consecutive_b,
                });
                if stop == hi {
                    break;
                }
                cursor = stop + 1;
            }
        }
    } else {
        let mut previous = None;
        for &(lo, hi) in a {
            if let Some(prev) = previous {
                segments.push(PairSegment {
                    a: prev,
                    b: lo,
                    count: 1,
                    consecutive_b: false,
                });
            }
            if hi > lo {
                segments.push(PairSegment {
                    a: lo,
                    b: lo + 1,
                    count: hi - lo,
                    consecutive_b: true,
                });
            }
            previous = Some(hi);
        }
    }
    segments
}

impl PairSegment {
    fn delta_bounds(self) -> (u64, u64) {
        let high = self.b - self.a;
        (
            if self.consecutive_b {
                high
            } else {
                high - (self.count - 1)
            },
            high,
        )
    }
    fn sum(self) -> u128 {
        let (low, high) = self.delta_bounds();
        let n = u128::from(self.count);
        if self.consecutive_b {
            return n
                .checked_mul(u128::from(high))
                .expect("distance sum overflow");
        }
        let endpoints = u128::from(low) + u128::from(high);
        let (left, right) = if n % 2 == 0 {
            (n / 2, endpoints)
        } else {
            (n, endpoints / 2)
        };
        left.checked_mul(right).expect("distance sum overflow")
    }
    fn rank(self, value: u64) -> u64 {
        let (low, high) = self.delta_bounds();
        if value < low {
            0
        } else if self.consecutive_b || value >= high {
            self.count
        } else {
            value - low + 1
        }
    }
}

fn pair_summary(segments: &[PairSegment]) -> String {
    let count = segments.iter().fold(0u64, |n, s| {
        n.checked_add(s.count).expect("distance count overflow")
    });
    let sum = segments.iter().fold(0u128, |n, s| {
        n.checked_add(s.sum()).expect("distance sum overflow")
    });
    let min = segments.iter().map(|s| s.delta_bounds().0).min().unwrap();
    let max = segments.iter().map(|s| s.delta_bounds().1).max().unwrap();
    let kth = |rank| {
        let (mut lo, mut hi) = (min, max);
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            let below = segments.iter().fold(0u64, |n, s| {
                n.checked_add(s.rank(mid)).expect("distance rank overflow")
            });
            if below >= rank {
                hi = mid;
            } else {
                lo = mid + 1;
            }
        }
        lo
    };
    let median = if count % 2 == 0 {
        (u128::from(kth(count / 2)) + u128::from(kth(count / 2 + 1))) as f64 / 2.0
    } else {
        kth(count / 2 + 1) as f64
    };
    let mean = sum as f64 / count as f64;
    format!("count={count}  min={min}  max={max}  mean={mean:.1}  median={median:.1}")
}

fn stopped_pair_sum(segments: &[PairSegment], stops: &[crate::clock::StoppedRange]) -> u128 {
    // Sum clamped stopped-prefix counts over a consecutive sequence in O(1).
    let sum_prefix = |first: u64, count: u64, r: &crate::clock::StoppedRange| {
        let len = u128::from(r.to_cycle - r.from_cycle + 1);
        let start = u128::from(first);
        let end = start + u128::from(count);
        let ramp_start = start.max(u128::from(r.from_cycle));
        let ramp_end = end.min(u128::from(r.to_cycle) + 1);
        let ramp = if ramp_start < ramp_end {
            let n = ramp_end - ramp_start;
            n * ((ramp_start - u128::from(r.from_cycle) + 1)
                + (ramp_end - u128::from(r.from_cycle)))
                / 2
        } else {
            0
        };
        ramp + end.saturating_sub(start.max(u128::from(r.to_cycle) + 1)) * len
    };
    segments
        .iter()
        .map(|segment| {
            stops
                .iter()
                .map(|r| {
                    let b = if segment.consecutive_b {
                        sum_prefix(segment.b, segment.count, r)
                    } else {
                        u128::from(crate::clock::stopped_count(
                            std::slice::from_ref(r),
                            0,
                            segment.b,
                        )) * u128::from(segment.count)
                    };
                    b - sum_prefix(segment.a, segment.count, r)
                })
                .sum::<u128>()
        })
        .sum()
}

fn emit_empty_distance(cfg: &ExtractConfig, unit: &str, warnings: Vec<String>) {
    if cfg.json_format {
        emit_query_json(
            cfg,
            "distance",
            crate::output::DistanceData {
                unit: unit.into(),
                count: 0,
                pairs: Vec::new(),
                summary: None,
                stopped_cycles: 0,
                truncated: false,
            },
            warnings,
        );
    }
}

fn distance_from_runs(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: &SyncGrid,
    a: CycleRuns,
    bank: &VirtualBank,
) {
    let (pat_a, val_a) = cfg.distance_a.as_ref().unwrap();
    let b = if let Some((pattern, value)) = &cfg.distance_b {
        match collect_event_ticks(cache, pattern, value, grid.base, true, cfg, grid, bank) {
            EventCollect::Runs(runs) => Some(runs),
            EventCollect::NoPatternMatch => {
                exit_no_signal_match(std::slice::from_ref(pattern), cache)
            }
            EventCollect::NoEvents { multi_bit_edge } => {
                let note = multi_bit_edge.then(|| multi_bit_edge_note("distance", pattern, value));
                emit_empty_distance(cfg, "cycles", note.clone().into_iter().collect());
                if !cfg.json_format {
                    match note {
                        Some(note) => eprintln!("# {note}"),
                        None => eprintln!("# distance: no events found for {pattern} {value}"),
                    }
                }
                return;
            }
            EventCollect::Ticks(_) => unreachable!("sync distance uses runs"),
        }
    } else {
        None
    };
    let segments = sampled_pair_segments(&a, b.as_deref());
    let count = segments.iter().map(|s| s.count).sum::<u64>();
    let stopped_cycles = stopped_pair_sum(&segments, &cfg.clock_stopped);
    let summary = (count > 0).then(|| pair_summary(&segments));
    let mut pairs = Vec::new();
    if !cfg.stats_mode {
        for segment in &segments {
            for offset in 0..segment.count.min((cfg.max_lines - pairs.len()) as u64) {
                let from = segment.a + offset;
                let to = segment.b + if segment.consecutive_b { offset } else { 0 };
                pairs.push(crate::output::DistancePair {
                    from,
                    to,
                    elapsed: to - from,
                    stopped_cycles: crate::clock::stopped_count(&cfg.clock_stopped, from + 1, to),
                });
            }
            if pairs.len() == cfg.max_lines {
                break;
            }
        }
    }
    let truncated = !cfg.stats_mode && count > cfg.max_lines as u64;
    let warnings = if truncated {
        record_limit(cfg, cfg.max_lines + 1)
    } else {
        Vec::new()
    };
    if cfg.json_format {
        emit_query_json(
            cfg,
            "distance",
            crate::output::DistanceData {
                unit: "cycles".into(),
                count,
                pairs,
                summary,
                stopped_cycles,
                truncated,
            },
            warnings,
        );
        return;
    }
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    if let Some((pat, value)) = &cfg.distance_b {
        let _ = writeln!(out, "# A: {} {} -> B: {} {}", pat_a, val_a, pat, value);
    } else {
        let _ = writeln!(out, "# same-signal: {} {}", pat_a, val_a);
    }
    if count == 0 {
        if b.is_some() {
            let _ = writeln!(out, "# no pairs found");
        } else {
            let _ = writeln!(
                out,
                "# no pairs found (need at least 2 events, found {})",
                run_count(&a)
            );
        }
    } else if cfg.stats_mode {
        let note = if stopped_cycles > 0 {
            format!("  stopped_cycles={stopped_cycles}")
        } else {
            String::new()
        };
        let _ = writeln!(out, "{}{}", summary.unwrap(), note);
    } else {
        for pair in pairs {
            let note = if pair.stopped_cycles > 0 {
                format!(" cycles ({} stopped)", pair.stopped_cycles)
            } else {
                String::new()
            };
            let _ = writeln!(
                out,
                "@ {} -> @ {}  d={}{}",
                pair.from, pair.to, pair.elapsed, note
            );
        }
        eprintln!("# {} pairs, unit: cycles", count);
    }
    let _ = out.flush();
}

fn distance_summary(deltas: &[u64]) -> String {
    let mut sorted = deltas.to_vec();
    sorted.sort_unstable();
    let count = sorted.len();
    let mean = sorted.iter().map(|&v| u128::from(v)).sum::<u128>() as f64 / count as f64;
    let middle = count / 2;
    let median = if count % 2 == 0 {
        (u128::from(sorted[middle - 1]) + u128::from(sorted[middle])) as f64 / 2.0
    } else {
        sorted[middle] as f64
    };
    format!(
        "count={count}  min={}  max={}  mean={mean:.1}  median={median:.1}",
        sorted[0],
        sorted[count - 1]
    )
}

pub fn distance_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    let (ref pat_a, ref val_a) = match cfg.distance_a {
        Some(ref a) => a,
        None => return,
    };

    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;

    let change_query = TriggerMode::classify(val_a) == TriggerMode::Change
        || cfg
            .distance_b
            .as_ref()
            .is_some_and(|(_, value)| TriggerMode::classify(value) == TriggerMode::Change);
    let reset_deassert_tick = if !cfg.with_reset && (sync_mode || (change_query && !cfg.async_mode))
    {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);
    let event_start = |value: &str| {
        if sync_mode || TriggerMode::classify(value) == TriggerMode::Change {
            effective_start
        } else {
            0
        }
    };
    let grid = SyncGrid::new(cache, cfg, effective_start);
    let cb = grid.base;
    let bank = VirtualBank::new(cache, cfg);

    // Resolve event A; report `no signals match` vs `no events found` distinctly
    // so the caller can tell whether their pattern was the problem.
    let ticks_a = match collect_event_ticks(
        cache,
        pat_a,
        val_a,
        event_start(val_a),
        sync_mode,
        cfg,
        &grid,
        &bank,
    ) {
        EventCollect::Runs(runs) => {
            distance_from_runs(cache, cfg, &grid, runs, &bank);
            return;
        }
        EventCollect::Ticks(t) => t,
        EventCollect::NoPatternMatch => {
            exit_no_signal_match(std::slice::from_ref(pat_a), cache);
        }
        EventCollect::NoEvents { multi_bit_edge } => {
            let note = multi_bit_edge.then(|| multi_bit_edge_note("distance", pat_a, val_a));
            emit_empty_distance(
                cfg,
                if sync_mode { "cycles" } else { "ticks" },
                note.clone().into_iter().collect(),
            );
            match note {
                Some(note) => eprintln!("# {note}"),
                None => eprintln!(
                    "# distance: pattern '{}' matched but value '{}' never occurred",
                    pat_a, val_a
                ),
            }
            return;
        }
    };

    if cfg.json_format {
        let mut warnings: Vec<String> = Vec::new();
        let b = cfg.distance_b.as_ref().map(|(pattern, value)| {
            match collect_event_ticks(
                cache,
                pattern,
                value,
                event_start(value),
                false,
                cfg,
                &grid,
                &bank,
            ) {
                EventCollect::Ticks(t) => t,
                EventCollect::NoPatternMatch => {
                    exit_no_signal_match(std::slice::from_ref(pattern), cache)
                }
                EventCollect::NoEvents {
                    multi_bit_edge: true,
                } => {
                    warnings.push(multi_bit_edge_note("distance", pattern, value));
                    Vec::new()
                }
                _ => Vec::new(),
            }
        });
        let pairs: Vec<_> = if let Some(b) = b {
            ticks_a
                .iter()
                .filter_map(|&a| b.get(b.partition_point(|&t| t <= a)).map(|&b| (a, b)))
                .collect()
        } else {
            ticks_a.windows(2).map(|w| (w[0], w[1])).collect()
        };
        let deltas: Vec<_> = pairs.iter().map(|(a, b)| b - a).collect();
        let count = pairs.len() as u64;
        let summary = (!deltas.is_empty()).then(|| distance_summary(&deltas));
        let truncated = !cfg.stats_mode && pairs.len() > cfg.max_lines;
        if truncated {
            warnings.extend(record_limit(cfg, pairs.len()));
        }
        let pairs = if cfg.stats_mode {
            Vec::new()
        } else {
            pairs
                .into_iter()
                .take(cfg.max_lines)
                .map(|(from, to)| crate::output::DistancePair {
                    from,
                    to,
                    elapsed: to - from,
                    stopped_cycles: 0,
                })
                .collect()
        };
        emit_query_json(
            cfg,
            "distance",
            crate::output::DistanceData {
                unit: "ticks".into(),
                count,
                pairs,
                summary,
                stopped_cycles: 0,
                truncated,
            },
            warnings,
        );
        return;
    }
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    let tick_to_display = |tick: u64| -> String {
        if sync_mode && cache.clock_period_ticks > 0 {
            format!("{}", tick_to_cycle(tick, cb, cache.clock_period_ticks))
        } else {
            format!("{}", tick)
        }
    };
    let unit = if sync_mode { "cycles" } else { "ticks" };

    if let Some(ref b) = cfg.distance_b {
        // Two-event mode: A→B latency
        let (ref pat_b, ref val_b) = b;
        let ticks_b = match collect_event_ticks(
            cache,
            pat_b,
            val_b,
            event_start(val_b),
            sync_mode,
            cfg,
            &grid,
            &bank,
        ) {
            EventCollect::Runs(_) => {
                unreachable!("synchronous distance handled by compressed runs")
            }
            EventCollect::Ticks(t) => t,
            EventCollect::NoPatternMatch => {
                exit_no_signal_match(std::slice::from_ref(pat_b), cache);
            }
            EventCollect::NoEvents { multi_bit_edge } => {
                if multi_bit_edge {
                    eprintln!("# {}", multi_bit_edge_note("distance", pat_b, val_b));
                } else {
                    eprintln!(
                        "# distance: pattern '{}' matched but value '{}' never occurred",
                        pat_b, val_b
                    );
                }
                return;
            }
        };

        let _ = writeln!(out, "# A: {} {} -> B: {} {}", pat_a, val_a, pat_b, val_b);

        let mut deltas: Vec<u64> = Vec::new();
        let mut b_idx = 0;
        for &ta in &ticks_a {
            // Binary search for first tb > ta
            while b_idx < ticks_b.len() && ticks_b[b_idx] <= ta {
                b_idx += 1;
            }
            if b_idx >= ticks_b.len() {
                break;
            }
            let tb = ticks_b[b_idx];

            let delta_ticks = tb - ta;
            let delta_display = if sync_mode && cache.clock_period_ticks > 0 {
                delta_ticks / cache.clock_period_ticks
            } else {
                delta_ticks
            };
            deltas.push(delta_display);

            if !cfg.stats_mode && deltas.len() <= cfg.max_lines {
                let _ = writeln!(
                    out,
                    "@ {} -> @ {}  d={}",
                    tick_to_display(ta),
                    tick_to_display(tb),
                    delta_display
                );
            }
        }

        if deltas.is_empty() {
            let _ = writeln!(out, "# no pairs found");
        } else if cfg.stats_mode {
            let _ = writeln!(out, "{}", distance_summary(&deltas));
        } else {
            record_limit(cfg, deltas.len());
            let _ = writeln!(err, "# {} pairs, unit: {}", deltas.len(), unit);
        }
    } else {
        // Same-signal mode: gaps between consecutive events
        let _ = writeln!(out, "# same-signal: {} {}", pat_a, val_a);

        if ticks_a.len() < 2 {
            let _ = writeln!(
                out,
                "# no pairs found (need at least 2 events, found {})",
                ticks_a.len()
            );
        } else {
            let mut deltas: Vec<u64> = Vec::new();
            for w in ticks_a.windows(2) {
                let delta_ticks = w[1] - w[0];
                let delta_display = if sync_mode && cache.clock_period_ticks > 0 {
                    delta_ticks / cache.clock_period_ticks
                } else {
                    delta_ticks
                };
                deltas.push(delta_display);

                if !cfg.stats_mode && deltas.len() <= cfg.max_lines {
                    let _ = writeln!(
                        out,
                        "@ {} -> @ {}  d={}",
                        tick_to_display(w[0]),
                        tick_to_display(w[1]),
                        delta_display
                    );
                }
            }

            if cfg.stats_mode {
                let _ = writeln!(out, "{}", distance_summary(&deltas));
            } else {
                record_limit(cfg, deltas.len());
                let _ = writeln!(err, "# {} pairs, unit: {}", deltas.len(), unit);
            }
        }
    }

    let _ = out.flush();
    let _ = err.flush();
}

// -- Cycle trace (default mode) from cache --------------------------------

pub fn trace_from_cache(cache: &ColumnCache, original: &ExtractConfig) {
    let cfg = query_config(cache, original);
    let selection = cache.select_signals_with_names(&cfg.patterns, &[], true);
    let matched = selection.stored;
    if matched.is_empty() {
        exit_no_signal_match(&cfg.patterns, cache);
    }
    let (radixes, radix_warnings) = build_radix_map(cache, &matched, &cfg);
    let mut warnings = if cfg.json_format {
        selection.warnings
    } else {
        Vec::new()
    };
    warnings.extend(radix_warnings);
    let names: Vec<_> = matched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&names);
    if !cfg.json_format && !prefix.is_empty() {
        eprintln!("# scope: {}", &prefix[..prefix.len() - 1]);
    }
    let sync = !cfg.async_mode && cache.clock_period_ticks > 0;
    let reset = query_reset_deassert_tick(cache, &cfg).unwrap_or(0);
    let grid = SyncGrid::new(cache, &cfg, reset);
    let (start, end) = sampled_cycle_window(cache, &cfg, &grid);
    let bound = if sync {
        grid.edge(end.max(1)).unwrap_or(u64::MAX)
    } else {
        cfg.time_max.map_or(cache.sim_end_tick, |t| t.max(0) as u64)
    };
    cache.prefetch_window(&matched, bound);
    let data: Vec<_> = matched
        .iter()
        .map(|&i| cache.read_transitions_range(i, 0, bound).1)
        .collect();
    let mut positions = std::collections::BTreeSet::new();
    if sync && start <= end {
        for transitions in &data {
            positions.extend(observation_boundaries(&cfg, &grid, transitions, start, end));
        }
        for stop in &cfg.clock_stopped {
            positions.insert(start.max(stop.from_cycle));
        }
    } else if !sync {
        for transitions in &data {
            positions.extend(transitions.iter().map(|(t, _)| *t).filter(|&t| {
                (t as i128) >= i128::from(cfg.time_min)
                    && cfg
                        .time_max
                        .is_none_or(|end| (t as i128) <= i128::from(end))
            }));
        }
    }
    let mut previous: Vec<_> = if sync && start > 1 {
        data.iter()
            .map(|t| Some(grid.value(t, start - 1)))
            .collect()
    } else {
        vec![None; matched.len()]
    };
    let mut records = Vec::new();
    let mut value_rows = 0;
    for position in positions {
        if sync {
            for r in &cfg.clock_stopped {
                if position == start.max(r.from_cycle) {
                    records.push(crate::output::SignalRecord::ClockStopped {
                        from_cycle: r.from_cycle,
                        to_cycle: r.to_cycle,
                    });
                }
            }
        }
        for (index, &signal) in matched.iter().enumerate() {
            let value = if sync {
                grid.value(&data[index], position)
            } else {
                sampled_value(&cfg, &data[index], position)
            };
            if !sync || previous[index].as_ref() != Some(&value) {
                records.push(crate::output::SignalRecord::Value {
                    time: position,
                    name: cache.signals[signal]
                        .name
                        .strip_prefix(&prefix)
                        .unwrap_or(&cache.signals[signal].name)
                        .into(),
                    value: fmt_val(&value, signal, cache.signals[signal].width, &radixes),
                });
                value_rows += 1;
            }
            previous[index] = Some(value);
        }
        if records.len() > cfg.max_lines {
            break;
        }
    }
    if value_rows == 0 && (!sync || start <= end) {
        let position = if sync {
            start
        } else {
            cfg.time_min.max(0) as u64
        };
        let mut held: Vec<_> = matched
            .iter()
            .enumerate()
            .take(cfg.max_lines + 1)
            .map(|(index, &signal)| {
                let value = if sync {
                    grid.value(&data[index], position)
                } else {
                    sampled_value(&cfg, &data[index], position)
                };
                crate::output::SignalRecord::Value {
                    time: position,
                    name: cache.signals[signal]
                        .name
                        .strip_prefix(&prefix)
                        .unwrap_or(&cache.signals[signal].name)
                        .into(),
                    value: fmt_val(&value, signal, cache.signals[signal].width, &radixes),
                }
            })
            .collect();
        held.append(&mut records);
        records = held;
        if !cfg.json_format {
            eprintln!(
                "# no transitions in range — showing held values at {} {}",
                if sync { "cycle" } else { "time" },
                position
            );
        }
    }
    let truncated = records.len() > cfg.max_lines;
    warnings.extend(record_limit(&cfg, records.len()));
    records.truncate(cfg.max_lines);
    if cfg.json_format {
        emit_query_json(
            &cfg,
            "signal",
            crate::output::SignalData {
                mode: if sync { "sync" } else { "async" }.into(),
                records,
                truncated,
            },
            warnings,
        );
    } else {
        let stdout = io::stdout();
        let mut out = BufWriter::new(stdout.lock());
        if sync {
            eprintln!(
                "# sync: period={}",
                crate::format::format_tick_time(cache.clock_period_ticks, cache.timescale_exponent)
            );
        }
        for record in records {
            match record {
                crate::output::SignalRecord::Value { time, name, value } => {
                    let _ = writeln!(out, "{} {} {}", time, name, value);
                }
                crate::output::SignalRecord::ClockStopped {
                    from_cycle,
                    to_cycle,
                } => {
                    let _ = writeln!(out, "# clk stopped {}:{}", from_cycle, to_cycle);
                }
            }
        }
        let _ = out.flush();
    }
}

// -- List signals from cache ----------------------------------------------

pub fn list_signals_from_cache(
    cache: &ColumnCache,
    patterns: &[String],
    tree_only: bool,
    json_format: bool,
    limit: usize,
    inherited_warnings: &[String],
) {
    let clock_cfg = clock_query_config(
        cache,
        &ExtractConfig {
            json_format,
            with_reset: true,
            ..Default::default()
        },
    );
    let matchers = match crate::signal::compile_patterns(patterns, cache.scope_prefix()) {
        Ok(m) => m,
        Err(e) => {
            eprintln!("ERROR: {}", e);
            std::process::exit(2);
        }
    };

    let matched: Vec<(String, u32, String)> = cache
        .signals
        .iter()
        .filter(|s| s.matches(&matchers))
        .map(|s| (s.name.clone(), s.width, s.var_type.clone()))
        .collect();

    // A total miss on a non-empty store: `list` stays exit 0, but names the
    // anchored form so the next query can paste it.
    let total_miss = matched.is_empty() && !cache.signals.is_empty();
    let total_miss_suggestion = if total_miss {
        did_you_mean(&cache.anchored_suggestions(patterns))
    } else {
        None
    };

    let prefix = crate::signal::common_scope_prefix(
        &matched
            .iter()
            .map(|(n, _, _)| n.clone())
            .collect::<Vec<_>>(),
    );
    let root_scopes = crate::signal::top_scopes(
        &matched
            .iter()
            .map(|(n, _, _)| n.clone())
            .collect::<Vec<_>>(),
    );

    let stripped: Vec<(String, u32, String)> = if !prefix.is_empty() {
        matched
            .iter()
            .map(|(n, w, vt)| (n[prefix.len()..].to_string(), *w, vt.clone()))
            .collect()
    } else {
        matched.clone()
    };

    if json_format {
        // Scope prefix is published in `data` with the trailing '.' trimmed,
        // matching the text-mode "# scope: ..." label.
        let scope_prefix = if prefix.is_empty() {
            String::new()
        } else {
            prefix[..prefix.len() - 1].to_string()
        };
        let signal_count = stripped.len();
        let signals: Vec<crate::output::SignalEntry> = stripped
            .iter()
            .take(limit)
            .map(|(n, w, vt)| crate::output::SignalEntry {
                name: n.clone(),
                width: *w,
                var_type: vt.clone(),
            })
            .collect();
        let clock = if cache.clock_id.is_empty() {
            None
        } else {
            Some(cache.clock_id.clone())
        };
        let total_ticks = cache.sim_end_tick;
        let time_unit = cache
            .timescale_exponent
            .map(|_| cache.timescale_str.clone());
        // An empty *store* (not an empty match) rides along as a warning so
        // JSON consumers can tell "bad pattern" from "bad trace". It ALSO
        // goes to stderr like the text path does — stderr is free in JSON
        // mode, and a consumer that only scans stderr for ERROR: must not
        // see an empty store as a clean run.
        let mut warnings = if cache.signals.is_empty() {
            eprintln!("ERROR: {}", no_signals_in_store_message());
            vec![no_signals_in_store_message().to_string()]
        } else {
            Vec::new()
        };
        let hits: Vec<bool> = matchers
            .iter()
            .map(|matcher| {
                cache
                    .signals
                    .iter()
                    .any(|signal| signal.matches(std::slice::from_ref(matcher)))
            })
            .collect();
        warnings.extend(unmatched_pattern_warnings(
            patterns,
            &hits,
            matched.is_empty(),
        ));
        if total_miss {
            warnings.push(list_miss_message(patterns));
        }
        warnings.extend(total_miss_suggestion);
        if stripped.len() > limit {
            warnings.push(limit_warning(limit));
        }
        let warnings = crate::output::merge_warnings(warnings, inherited_warnings);
        crate::output::emit_clock_json(
            "list",
            crate::output::ListData {
                scope_prefix,
                root_scopes,
                signal_count,
                clock,
                total_ticks,
                time_unit,
                signals,
            },
            crate::output::merge_warnings(warnings, &clock_cfg.warnings),
            clock_cfg.clock_regularity,
            Vec::new(),
            None,
        );
        return;
    }

    let mut stderr = BufWriter::new(io::stderr().lock());
    if !prefix.is_empty() {
        let _ = writeln!(stderr, "# scope: {}", &prefix[..prefix.len() - 1]);
    }

    // Honor --limit (it used to be accepted and ignored here). An unbounded
    // list of a big scope overruns the caller's output window, which then
    // keeps the *tail* — dropping the top of the tree along with the scope
    // header. Truncating here keeps the head and says so.
    let shown = if tree_only {
        stripped.as_slice()
    } else {
        &stripped[..stripped.len().min(limit)]
    };

    let mut stdout = BufWriter::new(io::stdout().lock());
    if tree_only {
        let _ = crate::format::print_scope_tree(shown, &mut stdout);
    } else {
        let _ = crate::format::print_signal_tree(shown, &mut stdout);
    }
    let _ = stdout.flush();

    if cache.signals.is_empty() {
        // Not a narrow pattern — the store itself is empty. Loud (ERROR:) but
        // still exit 0: `list` is the discovery tool one runs to see what is
        // wrong, so it must be allowed to answer.
        let _ = writeln!(stderr, "ERROR: {}", no_signals_in_store_message());
    } else if shown.len() < stripped.len() {
        let _ = writeln!(
            stderr,
            "# WARNING: limit ({}) reached — showing {} of {} signals; \
             narrow with -s PATTERN, use --tree, or raise --limit",
            limit,
            shown.len(),
            matched.len()
        );
    } else {
        if total_miss {
            let _ = writeln!(stderr, "# WARNING: {}", list_miss_message(patterns));
        }
        if let Some(suggestion) = &total_miss_suggestion {
            let _ = writeln!(stderr, "# {suggestion}");
        }
        if !total_miss {
            let _ = writeln!(
                stderr,
                "# {} signals — narrow with -s PATTERN or use --tree",
                matched.len()
            );
        }
    }
    let _ = stderr.flush();
}

// -- Helper functions -----------------------------------------------------

pub(crate) fn tick_to_cycle(tick: u64, cycle_base_tick: u64, clock_period: u64) -> u64 {
    if clock_period == 0 || tick < cycle_base_tick {
        return 0;
    }
    (tick - cycle_base_tick) / clock_period + 1
}

/// Compute the first clock-grid tick at or after effective_start.
/// Cycle 1 starts there; later cycles advance by the detected clock period.
fn checked_cycle_base(first_rise: u64, period: u64, effective_start: u64) -> Result<u64, String> {
    if period == 0 {
        return Ok(effective_start);
    }
    if effective_start <= first_rise {
        return Ok(first_rise);
    }
    let elapsed = effective_start - first_rise;
    let aligned = first_rise + (elapsed / period) * period;
    if aligned >= effective_start {
        Ok(aligned)
    } else {
        aligned
            .checked_add(period)
            .ok_or_else(|| "cycle base is beyond simulation tick range".to_string())
    }
}

/// The counted cycles of one sync query. Cycle 1 is the first clock-grid
/// edge at or after the reset-dependent start tick; cycle 0 is no grid edge
/// but a read of the tick just before both the start tick and cycle 1's read.
#[derive(Clone, Copy)]
pub(crate) struct SyncGrid {
    start: u64,
    base: u64,
    period: u64,
    pre_edge: bool,
}

impl SyncGrid {
    pub(crate) fn new(cache: &ColumnCache, cfg: &ExtractConfig, start: u64) -> Self {
        Self {
            start,
            base: cycle_base(cache, start),
            period: cache.clock_period_ticks,
            pre_edge: cfg.pre_edge && !cfg.async_mode,
        }
    }

    /// Like `new`, but an unrepresentable cycle 1 edge is an error, not saturation.
    fn checked(cache: &ColumnCache, cfg: &ExtractConfig, start: u64) -> Result<Self, String> {
        let base = checked_cycle_base(cache.first_rise_tick, cache.clock_period_ticks, start)?;
        Ok(Self {
            base,
            ..Self::new(cache, cfg, start)
        })
    }

    /// Edge tick of `cycle`; cycle 0's is the start tick. `None` past u64.
    pub(crate) fn edge(&self, cycle: u64) -> Option<u64> {
        if cycle == 0 {
            return Some(self.start);
        }
        (cycle - 1)
            .checked_mul(self.period)
            .and_then(|offset| self.base.checked_add(offset))
    }

    /// Tick read for `cycle`, or `None` when no tick precedes the read.
    pub(crate) fn read(&self, cycle: u64) -> Option<u64> {
        if cycle == 0 {
            return self.start.min(self.read(1)?).checked_sub(1);
        }
        let edge = self.edge(cycle)?;
        if self.pre_edge {
            edge.checked_sub(1)
        } else {
            Some(edge)
        }
    }

    /// Cycle 0 when a tick precedes the start tick and cycle 1's read, else 1.
    pub(crate) fn first_cycle(&self) -> u64 {
        u64::from(self.read(0).is_none())
    }

    fn value(&self, transitions: &[(u64, String)], cycle: u64) -> String {
        self.read(cycle)
            .map_or_else(|| "x".into(), |tick| value_at_tick(transitions, tick))
    }
}

fn cycle_base(cache: &ColumnCache, effective_start: u64) -> u64 {
    // An unrepresentable next edge lies beyond every representable query tick.
    // Saturation keeps existing query consumers from wrapping into early time;
    // typed-token resolution reports this condition as an input error instead.
    checked_cycle_base(
        cache.first_rise_tick,
        cache.clock_period_ticks,
        effective_start,
    )
    .unwrap_or(u64::MAX)
}

/// Resolve typed query times using the same counted clock edges as sync queries.
/// Async cycle tokens deliberately use the sync reset policy, while async ticks
/// and physical times remain raw simulation instants.
pub fn resolve_time_token(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    token: &crate::format::TimeToken,
) -> Result<i64, String> {
    use crate::format::TimeToken;
    if let TimeToken::Cycle(n) = *token {
        if !cfg.async_mode {
            return Ok(n);
        }
        if n < 0 {
            return Err("cycle-token must be nonnegative".to_string());
        }
        if cache.clock_period_ticks == 0 {
            return Err("cannot resolve cycle-token to tick: no clock detected".to_string());
        }
    } else if cfg.async_mode {
        return token.resolve_to_tick(cache.timescale_exponent);
    } else if cache.clock_period_ticks == 0 {
        return Err("cannot resolve time-token to cycle: no clock detected".to_string());
    }
    let effective_start = if cfg.with_reset {
        0
    } else {
        cache.reset_deassert_tick().unwrap_or(0)
    };
    if let TimeToken::Cycle(0) = *token {
        return i64::try_from(effective_start)
            .map_err(|_| "cycle time is beyond signed tick range".to_string());
    }
    let grid = SyncGrid::checked(cache, cfg, effective_start)?;
    match *token {
        TimeToken::Cycle(n) => {
            let tick = grid
                .edge(n as u64)
                .ok_or_else(|| "cycle time is beyond simulation tick range".to_string())?;
            i64::try_from(tick).map_err(|_| "cycle time is beyond signed tick range".to_string())
        }
        _ => {
            let tick = token.resolve_to_tick(cache.timescale_exponent)?;
            if tick < 0 {
                return Ok(0);
            }
            i64::try_from(tick_to_cycle(tick as u64, grid.base, grid.period))
                .map_err(|_| "cycle number is beyond signed range".to_string())
        }
    }
}

fn last_counted_cycle(cache: &ColumnCache, base: u64) -> u64 {
    let period = cache.clock_period_ticks;
    if period == 0 || base > cache.sim_end_tick {
        0
    } else {
        ((cache.sim_end_tick - base) / period)
            .checked_add(1)
            .expect("sampled cycle count overflow")
    }
}

/// True when a directional edge keyword met only multi-bit stored signals,
/// which it never matches (`Change` also accepts buses).
fn edge_on_multi_bit_only(streams: &[SignalStream<'_>], mode: TriggerMode) -> bool {
    mode.directional() && streams.iter().all(|stream| stream.width() > 1)
}

/// The note a `rising`/`falling` query prints when `edge_on_multi_bit_only`.
fn multi_bit_edge_note(command: &str, pattern: &str, keyword: &str) -> String {
    format!(
        "{command}: signal(s) matched '{pattern}' but edge keyword '{keyword}' \
         only fires on 1-bit signals; use a Verilog literal value \
         ('hN / 'dN / 'bN) for multi-bit signals."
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

fn sampled_cycle_window(cache: &ColumnCache, cfg: &ExtractConfig, grid: &SyncGrid) -> (u64, u64) {
    let total = last_counted_cycle(cache, grid.base);
    let start = u64::try_from(cfg.time_min)
        .unwrap_or(0)
        .max(grid.first_cycle());
    let end = cfg
        .time_max
        .map_or(total, |max| u64::try_from(max).unwrap_or(0).min(total));
    (start, end)
}

/// Tick at which `wave` reads a window bound when it has no counted grid: raw
/// ticks for a typed async `-t`, nanoseconds otherwise.
fn wave_bound_tick(cache: &ColumnCache, cfg: &ExtractConfig, value: i64) -> Result<u64, String> {
    let value = value.max(0) as u64;
    if cfg.async_mode && cfg.time_str.is_some() {
        Ok(value)
    } else {
        crate::format::nanoseconds_to_tick(value, cache.timescale_exponent)
    }
}

/// Text naming a query window that holds no part of the trace, or `None`.
fn window_outside_trace(cache: &ColumnCache, cfg: &ExtractConfig) -> Option<String> {
    let flag = cfg.window_flag.as_deref()?;
    let trace_end = crate::format::format_tick_time(cache.sim_end_tick, cache.timescale_exponent);
    if cfg.async_mode || cache.clock_period_ticks == 0 {
        let start = if cfg.wave_mode {
            wave_bound_tick(cache, cfg, cfg.time_min).ok()?
        } else {
            u64::try_from(cfg.time_min).unwrap_or(0)
        };
        return (start > cache.sim_end_tick).then(|| {
            format!(
                "{flag} lies outside the trace: the trace ends at tick {} ({trace_end})",
                cache.sim_end_tick
            )
        });
    }
    let reset_tick = query_reset_deassert_tick(cache, cfg);
    let grid = SyncGrid::new(cache, cfg, reset_tick.unwrap_or(0));
    let base = grid.base;
    let (start, end) = sampled_cycle_window(cache, cfg, &grid);
    let counted = if reset_tick.is_some() {
        "counted after reset"
    } else {
        "counted from the first clock edge"
    };
    (start > end).then(|| {
        format!(
            "{flag} lies outside the trace: counted cycles are 1..{} ({counted}), and the trace ends at {trace_end}",
            last_counted_cycle(cache, base)
        )
    })
}

/// Lazily compare observations on the eligible clock grid, within the query
/// window. A late window needs only its immediately preceding grid sample;
/// the first eligible edge after reset has no predecessor.
#[cfg(test)]
fn sampled_events<'a>(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
    grid: SyncGrid,
    transitions: &'a [(u64, String)],
    width: u32,
    value: &'a str,
) -> impl Iterator<Item = (u64, String, bool)> + 'a {
    let (start, end) = sampled_cycle_window(cache, cfg, &grid);
    let mut previous = if start > 1 && start <= end {
        Some(grid.value(transitions, start - 1))
    } else {
        None
    };
    let mode = TriggerMode::classify(value);
    (start..=end).map(move |cycle| {
        let current = grid.value(transitions, cycle);
        let matched = mode.matches(previous.as_deref(), &current, width, value);
        previous = (cycle > 0).then(|| current.clone());
        (cycle, current, matched)
    })
}

/// Binary search for the value of a signal at a given tick.
/// Returns the most recent value at or before tick.
fn value_at_tick(transitions: &[(u64, String)], tick: u64) -> String {
    if transitions.is_empty() {
        return "x".to_string();
    }
    let end = transitions.partition_point(|(t, _)| *t <= tick);
    if end == 0 {
        "x".to_string()
    } else {
        transitions[end - 1].1.clone()
    }
}

// -- Wave rendering helper ----------------------------------------------------

/// Widest value cell `wave` renders before eliding. 24 chars keeps every
/// signal up to 96 bits intact; beyond that one 1920-bit bus (480 hex chars)
/// sets the column width for the whole table and the output degenerates into
/// a wall of padding that blows the caller's output budget.
const WAVE_CELL_MAX: usize = 24;
/// Chars kept from each end of an elided cell (`WAVE_CELL_MAX` minus the
/// two-char ".." marker, split evenly).
const WAVE_CELL_KEEP: usize = (WAVE_CELL_MAX - 2) / 2;

/// Elide over-wide value cells in place: `0011..99AA`. The RLE `×N` suffix,
/// when present, is preserved — it carries the run length, not the value.
/// ASCII ".." (not "…") so byte length still equals column width.
fn elide_wide_cells(
    display_names: &[String],
    grid: &mut [Vec<String>],
    err: &mut BufWriter<io::StderrLock>,
) {
    let mut elided: Vec<&str> = Vec::new();
    for (ri, row) in grid.iter_mut().enumerate() {
        let mut row_elided = false;
        for cell in row.iter_mut() {
            let (value, suffix) = match cell.find('×') {
                Some(p) => (cell[..p].to_string(), cell[p..].to_string()),
                None => (cell.clone(), String::new()),
            };
            if value.chars().count() <= WAVE_CELL_MAX {
                continue;
            }
            let chars: Vec<char> = value.chars().collect();
            let head: String = chars[..WAVE_CELL_KEEP].iter().collect();
            let tail: String = chars[chars.len() - WAVE_CELL_KEEP..].iter().collect();
            *cell = format!("{}..{}{}", head, tail, suffix);
            row_elided = true;
        }
        if row_elided {
            if let Some(name) = display_names.get(ri) {
                elided.push(name);
            }
        }
    }
    if !elided.is_empty() {
        let _ = writeln!(
            err,
            "# NOTE: values elided to {} chars ({}) — use `value --at CYCLE` \
             or `signal` for full width",
            WAVE_CELL_MAX,
            elided.join(", ")
        );
    }
}

fn wave_column_position(sync_mode: bool, header: &str, tick: u64) -> Option<i64> {
    if sync_mode {
        header.parse::<i64>().ok()
    } else {
        i64::try_from(tick).ok()
    }
}

fn render_wave_grid(
    display_names: &[String],
    col_headers: &[String],
    col_ticks: &[u64],
    grid: &[Vec<String>],
    sync_mode: bool,
    markers: &[(String, i64)],
    rle: bool,
    err: &mut BufWriter<io::StderrLock>,
) {
    let label = if sync_mode { "cycle" } else { "time" };
    let name_width = display_names
        .iter()
        .map(|n| n.len())
        .max()
        .unwrap_or(0)
        .max(label.len());

    // Run-length encoding: collapse contiguous columns where every signal in
    // the grid holds the same value as the previous column. The header for a
    // collapsed run shows the first cycle; the value cell shows `val×N`. A
    // run of length 1 is rendered as the plain value (no `×1` noise). Marker
    // columns are never collapsed away — they always start a new run so the
    // label remains aligned with the cycle it points to.
    let (col_headers, grid, col_ticks) = if rle && !col_headers.is_empty() {
        let n_cols = col_headers.len();
        let mut keep: Vec<bool> = vec![true; n_cols];
        let marker_positions: std::collections::HashSet<i64> =
            markers.iter().map(|(_, c)| *c).collect();
        for j in 1..n_cols {
            let same = grid.iter().all(|row| row[j] == row[j - 1]);
            let is_marker_col = wave_column_position(sync_mode, &col_headers[j], col_ticks[j])
                .map(|position| marker_positions.contains(&position))
                .unwrap_or(false);
            if same
                && !is_marker_col
                && !col_headers[j].starts_with("clk stopped ")
                && !col_headers[j - 1].starts_with("clk stopped ")
            {
                keep[j] = false;
            }
        }
        // Build runs: each kept column anchors a run that extends until the
        // next kept column.
        let kept_indices: Vec<usize> = (0..n_cols).filter(|j| keep[*j]).collect();
        let mut new_headers: Vec<String> = Vec::with_capacity(kept_indices.len());
        let mut new_ticks: Vec<u64> = Vec::with_capacity(kept_indices.len());
        let mut runs: Vec<usize> = Vec::with_capacity(kept_indices.len());
        for (i, &start) in kept_indices.iter().enumerate() {
            let end = kept_indices.get(i + 1).copied().unwrap_or(n_cols);
            new_headers.push(col_headers[start].clone());
            new_ticks.push(col_ticks[start]);
            runs.push(end - start);
        }
        let new_grid: Vec<Vec<String>> = grid
            .iter()
            .map(|row| {
                kept_indices
                    .iter()
                    .enumerate()
                    .map(|(i, &j)| {
                        if runs[i] > 1 {
                            format!("{}×{}", row[j], runs[i])
                        } else {
                            row[j].clone()
                        }
                    })
                    .collect()
            })
            .collect();
        (new_headers, new_grid, new_ticks)
    } else {
        (col_headers.to_vec(), grid.to_vec(), col_ticks.to_vec())
    };
    let mut grid = grid;
    elide_wide_cells(display_names, &mut grid, err);
    let col_headers = col_headers.as_slice();
    let grid = grid.as_slice();
    let col_ticks = col_ticks.as_slice();

    let mut col_widths: Vec<usize> = col_headers.iter().map(|h| h.len()).collect();
    for row in grid {
        for (j, val) in row.iter().enumerate() {
            col_widths[j] = col_widths[j].max(val.len());
        }
    }

    // Build marker labels per column
    let marker_labels: Vec<String> = if !markers.is_empty() {
        col_headers
            .iter()
            .zip(col_ticks.iter())
            .map(|(header, tick)| {
                let Some(position) = wave_column_position(sync_mode, header, *tick) else {
                    return String::new();
                };
                markers
                    .iter()
                    .filter(|(_, marker_position)| *marker_position == position)
                    .map(|(name, _)| name.as_str())
                    .collect::<Vec<_>>()
                    .join(",")
            })
            .collect()
    } else {
        Vec::new()
    };

    // Update col_widths to account for marker labels
    let has_markers = marker_labels.iter().any(|l| !l.is_empty());
    if has_markers {
        for (j, lbl) in marker_labels.iter().enumerate() {
            col_widths[j] = col_widths[j].max(lbl.len());
        }
    }

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());

    // Marker row (above cycle header)
    if has_markers {
        let _ = write!(out, "{:>width$}", "", width = name_width);
        for (j, lbl) in marker_labels.iter().enumerate() {
            let _ = write!(out, "  {:>width$}", lbl, width = col_widths[j]);
        }
        let _ = writeln!(out);
    }

    let _ = write!(out, "{:>width$}", label, width = name_width);
    for (j, hdr) in col_headers.iter().enumerate() {
        let _ = write!(out, "  {:>width$}", hdr, width = col_widths[j]);
    }
    let _ = writeln!(out);

    for (i, name) in display_names.iter().enumerate() {
        let _ = write!(out, "{:>width$}", name, width = name_width);
        for (j, val) in grid[i].iter().enumerate() {
            let _ = write!(out, "  {:>width$}", val, width = col_widths[j]);
        }
        let _ = writeln!(out);
    }

    let _ = writeln!(
        err,
        "# {} signals, {} columns",
        display_names.len(),
        col_ticks.len()
    );
    let _ = out.flush();
    let _ = err.flush();
}

// -- Wave (horizontal waveform) from cache -----------------------------------

/// Report an empty wave window: the stderr note, plus an empty envelope in JSON
/// mode so `warnings[]` still reaches the caller.
fn no_wave_data(cfg: &ExtractConfig, mode: &str, err: &mut impl Write) {
    let _ = writeln!(err, "# No data in range");
    let _ = err.flush();
    if cfg.json_format {
        emit_query_json(
            cfg,
            "wave",
            crate::output::WaveData {
                mode: mode.into(),
                columns: &[],
                ticks: &[],
                names: &[],
                values: &[],
            },
            Vec::new(),
        );
    }
}

pub fn wave_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let resolved_cfg = query_config(cache, cfg);
    let cfg = &resolved_cfg;
    if !cfg.wave_mode {
        return;
    }
    let range_start = cfg.time_min;
    let range_end_opt = cfg.time_max;

    // Resolve every virtual so later definitions can depend on unselected
    // helpers, then apply the same row-selection rule as value and sample.
    let bank = VirtualBank::new(cache, cfg);
    let selection = select_streams(cache, &bank, &cfg.patterns, true);
    let streams = selection.streams;
    if streams.is_empty() {
        exit_no_signal_match(&cfg.patterns, cache);
    }
    let selection_warnings = selection.warnings;
    let (radix_map, _) = build_radix_map_for_streams(cache, &streams, cfg);

    let sync_mode = !cfg.async_mode && cache.clock_period_ticks > 0;

    let prefix = stored_scope_prefix(&streams);

    let stderr = io::stderr();
    let mut err = BufWriter::new(stderr.lock());

    if !prefix.is_empty() {
        let _ = writeln!(err, "# scope: {}", &prefix[..prefix.len() - 1]);
    }

    let reset_deassert_tick = if !cfg.with_reset && sync_mode {
        cache.reset_deassert_tick()
    } else {
        None
    };
    let effective_start = reset_deassert_tick.unwrap_or(0);

    // Build column headers and target ticks (BEFORE reading transitions for range decode)
    if sync_mode {
        // Sync: compute tick range, then range-decode only what's needed
        let grid = SyncGrid::new(cache, cfg, effective_start);
        let cb = grid.base;
        let total_cycles = if cache.clock_period_ticks > 0 {
            (cache.sim_end_tick.saturating_sub(cb)) / cache.clock_period_ticks + 1
        } else {
            1
        };

        let cycle_start = (range_start.max(0) as u64).max(grid.first_cycle());
        let cycle_end = match range_end_opt {
            Some(e) => (e as u64).min(total_cycles),
            None => total_cycles,
        };

        if cycle_start >= cycle_end && range_start != range_end_opt.unwrap_or(-1) as i64 {
            // Range but no valid cycles
        }

        let mut col_headers = Vec::new();
        let mut col_ticks = Vec::new();
        let mut col_reads = Vec::new();
        let mut c = cycle_start;
        while c <= cycle_end && col_headers.len() < cfg.max_lines {
            if let Some(stop) = cfg
                .clock_stopped
                .iter()
                .find(|r| r.from_cycle <= c && c <= r.to_cycle)
            {
                let marker_names: Vec<_> = cfg
                    .markers
                    .iter()
                    .filter(|(_, m)| *m >= stop.from_cycle as i64 && *m <= stop.to_cycle as i64)
                    .map(|(n, _)| n.as_str())
                    .collect();
                col_headers.push(format!(
                    "clk stopped {}:{}{}",
                    stop.from_cycle,
                    stop.to_cycle,
                    if marker_names.is_empty() {
                        String::new()
                    } else {
                        format!(" [{}]", marker_names.join(","))
                    }
                ));
                col_ticks.push(cb + (c - 1) * cache.clock_period_ticks);
                col_reads.push(grid.read(c));
                c = stop.to_cycle.saturating_add(1);
            } else {
                col_headers.push(c.to_string());
                col_ticks.push(grid.edge(c).unwrap_or(u64::MAX));
                col_reads.push(grid.read(c));
                c += 1;
            }
        }
        record_limit(cfg, col_headers.len() + usize::from(c <= cycle_end));

        if col_ticks.is_empty() {
            no_wave_data(cfg, "sync", &mut err);
            return;
        }

        let tick_min = col_reads[0].unwrap_or(0);
        let tick_max = col_reads.last().unwrap().unwrap_or(0);

        // Range-bounded read: only decode transitions in [tick_min, tick_max]
        prefetch_streams(cache, &streams, tick_max);
        if streams.iter().any(|s| s.is_virtual()) {
            bank.ensure_materialized(cache);
        }
        let range_results: Vec<(Option<String>, Vec<(u64, String)>)> = streams
            .par_iter()
            .map(|stream| stream.read_range(tick_min, tick_max))
            .collect();

        // Build grid using range results
        let display_names: Vec<String> = streams
            .iter()
            .map(|stream| stream.display_name(&prefix).to_string())
            .collect();

        let mut grid: Vec<Vec<String>> = streams
            .iter()
            .zip(&range_results)
            .map(|(stream, (before_val, transitions))| {
                col_reads
                    .iter()
                    .map(|&t| {
                        let Some(t) = t else {
                            return "x".into();
                        };
                        let v = value_in_window(
                            before_val.as_deref(),
                            transitions,
                            t,
                            stream.initial_value(),
                        );
                        stream.format_value(v, &radix_map)
                    })
                    .collect()
            })
            .collect();

        for (column, header) in col_headers.iter().enumerate() {
            if header.starts_with("clk stopped ") {
                for row in &mut grid {
                    row[column] = "—".into();
                }
            }
        }
        if cfg.json_format {
            emit_query_json(
                cfg,
                "wave",
                crate::output::WaveData {
                    mode: "sync".into(),
                    columns: &col_headers,
                    ticks: &col_ticks,
                    names: &display_names,
                    values: &grid,
                },
                selection_warnings,
            );
            return;
        }
        // Hint when the wave is long and the user didn't ask for compression
        // — agents and humans both get blasted by 1000-column rows otherwise.
        if !cfg.wave_rle && col_headers.len() > 200 {
            let _ = writeln!(
                err,
                "# hint: {} columns — pass --rle to collapse identical runs",
                col_headers.len()
            );
        }
        render_wave_grid(
            &display_names,
            &col_headers,
            &col_ticks,
            &grid,
            sync_mode,
            &cfg.markers,
            cfg.wave_rle,
            &mut err,
        );
    } else {
        // Async: need range-bounded decode, then collect tick set from results
        if range_end_opt.is_some_and(|end| end < 0) {
            no_wave_data(cfg, "async", &mut err);
            return;
        }
        let bound_tick = |value: i64| wave_bound_tick(cache, cfg, value);
        let range_start_tick = bound_tick(range_start).unwrap_or_else(|error| {
            eprintln!("ERROR: cannot convert wave start: {error}");
            std::process::exit(2);
        });
        let range_end_tick = range_end_opt
            .map(bound_tick)
            .transpose()
            .unwrap_or_else(|error| {
                eprintln!("ERROR: cannot convert wave end: {error}");
                std::process::exit(2);
            })
            .unwrap_or(cache.sim_end_tick);

        prefetch_streams(cache, &streams, range_end_tick);
        if streams.iter().any(|s| s.is_virtual()) {
            bank.ensure_materialized(cache);
        }
        let range_results: Vec<(Option<String>, Vec<(u64, String)>)> = streams
            .par_iter()
            .map(|stream| stream.read_range(range_start_tick, range_end_tick))
            .collect();

        // Build tick set from range results (stored + selected virtuals).
        // Unselected helpers remain available to composition without changing
        // the rendered grid.
        let mut tick_set = std::collections::BTreeSet::new();
        for (_, transitions) in &range_results {
            for (tick, _) in transitions {
                tick_set.insert(*tick);
            }
        }
        // A marker is itself a requested observation point. Keep an in-window
        // column even when no selected signal transitions at that exact tick.
        for (_, marker_tick) in &cfg.markers {
            if let Ok(tick) = u64::try_from(*marker_tick) {
                if tick >= range_start_tick && tick <= range_end_tick {
                    tick_set.insert(tick);
                }
            }
        }

        let mut col_headers = Vec::new();
        let mut col_ticks = Vec::new();
        for (i, &t) in tick_set.iter().enumerate() {
            if i >= cfg.max_lines {
                let _ = writeln!(
                    err,
                    "# WARNING: limit ({}) reached, output truncated",
                    cfg.max_lines
                );
                break;
            }
            col_headers.push(t.to_string());
            col_ticks.push(t);
        }

        if col_ticks.is_empty() {
            no_wave_data(cfg, "async", &mut err);
            return;
        }

        let display_names: Vec<String> = streams
            .iter()
            .map(|stream| stream.display_name(&prefix).to_string())
            .collect();

        let grid: Vec<Vec<String>> = streams
            .iter()
            .zip(&range_results)
            .map(|(stream, (before_val, transitions))| {
                col_ticks
                    .iter()
                    .map(|&t| {
                        let v = value_in_window(
                            before_val.as_deref(),
                            transitions,
                            t,
                            stream.initial_value(),
                        );
                        stream.format_value(v, &radix_map)
                    })
                    .collect()
            })
            .collect();

        // Hint when the wave is long and the user didn't ask for compression
        // — agents and humans both get blasted by 1000-column rows otherwise.
        if !cfg.wave_rle && col_headers.len() > 200 {
            let _ = writeln!(
                err,
                "# hint: {} columns — pass --rle to collapse identical runs",
                col_headers.len()
            );
        }
        if cfg.json_format {
            emit_query_json(
                cfg,
                "wave",
                crate::output::WaveData {
                    mode: "async".into(),
                    columns: &col_headers,
                    ticks: &col_ticks,
                    names: &display_names,
                    values: &grid,
                },
                selection_warnings,
            );
            return;
        }
        render_wave_grid(
            &display_names,
            &col_headers,
            &col_ticks,
            &grid,
            sync_mode,
            &cfg.markers,
            cfg.wave_rle,
            &mut err,
        );
    }
}

// -- Tests ----------------------------------------------------------------

#[cfg(test)]
mod tests {
    #[test]
    fn time_token_phase_checked_grid_overflow() {
        assert!(super::checked_cycle_base(6, 10, u64::MAX).is_err());
        assert_eq!(super::checked_cycle_base(5, 10, 18), Ok(25));
        assert_eq!(super::checked_cycle_base(5, 10, 15), Ok(15));
    }

    #[test]
    fn issue_1098_virtual_and_real_statistics_share_occupied_run_semantics() {
        let events = vec![
            (0, "1".to_string()),
            (5, "1".to_string()),
            (10, "0".to_string()),
            (20, "1".to_string()),
            (30, "0".to_string()),
        ];
        for initial in ["x", "0"] {
            let stats = super::scan_stats(&events, 0, 30, false, initial, "held".into(), 1);
            assert_eq!(stats.transitions, 3);
            assert_eq!(stats.value_hist.get("1"), Some(&2));
            assert_eq!(stats.value_hist.get("0"), Some(&1));
            assert_eq!(stats.time_in_state.get("1"), Some(&20));
            assert_eq!(stats.time_in_state.get("0"), Some(&10));
            assert!(!stats.time_in_state.contains_key("x"));
        }
    }

    #[test]
    fn issue_1098_unknown_occupancy_does_not_inflate_binary_coverage() {
        for unknown in ["x", "z"] {
            let events = vec![(10, "0".into()), (20, "1".into())];
            let stats = super::scan_stats(&events, 0, 30, false, unknown, "late".into(), 1);
            assert_eq!(stats.time_in_state.get(unknown), Some(&10));
            assert_eq!(stats.value_hist.get(unknown), Some(&1));
            assert_eq!(stats.value_pct, 100.0);
            let only_one =
                super::scan_stats(&[(10, "1".into())], 0, 20, false, unknown, "late".into(), 1);
            assert_eq!(only_one.value_pct, 50.0);
            assert_eq!(only_one.toggle_pct, 0.0);
            let wide = super::scan_stats(
                &[(10, "80".into())],
                0,
                20,
                false,
                unknown,
                "wide".into(),
                8,
            );
            assert_eq!(wide.toggle_pct, 0.0);
        }
        let mixed = super::scan_stats(
            &[(0, "x0".into()), (10, "z1".into())],
            0,
            20,
            false,
            "x",
            "mixed".into(),
            8,
        );
        assert_eq!(mixed.value_pct, 0.0);
        assert_eq!(mixed.toggle_pct, 12.5);
    }

    use super::*;
    use std::io::BufReader;
    use std::sync::atomic::{AtomicUsize, Ordering};

    static TEST_COUNTER: AtomicUsize = AtomicUsize::new(0);

    #[test]
    fn issue_1421_sampling_uses_last_same_tick_write() {
        let transitions = vec![
            (0, "0".to_string()),
            (10, "1".to_string()),
            (10, "0".to_string()),
            (10, "1".to_string()),
            (10, "0".to_string()),
            (20, "1".to_string()),
        ];
        assert_eq!(value_at_tick(&transitions, 10), "0");
        assert_eq!(value_at_tick(&transitions, 15), "0");
        for before in 0..16 {
            for duplicates in 1..64 {
                for after in 0..16 {
                    let mut records: Vec<_> = (0..before).map(|t| (t, t.to_string())).collect();
                    records.extend((0..duplicates).map(|i| (20, i.to_string())));
                    records.extend((0..after).map(|i| (30 + i, i.to_string())));
                    assert_eq!(value_at_tick(&records, 20), (duplicates - 1).to_string());
                    assert_eq!(value_at_tick(&records, 25), (duplicates - 1).to_string());
                }
            }
        }
    }

    #[test]
    fn issue_1421_compressed_pairs_match_small_exhaustive_oracle() {
        for mask_a in 0u64..64 {
            let a: Vec<_> = (1..=6).filter(|c| mask_a & (1 << (c - 1)) != 0).collect();
            let runs_a = union_cycle_runs(a.iter().map(|&c| (c, c)).collect());
            for mask_b in 0u64..64 {
                let b: Vec<_> = (1..=6).filter(|c| mask_b & (1 << (c - 1)) != 0).collect();
                let runs_b = union_cycle_runs(b.iter().map(|&c| (c, c)).collect());
                for two_event in [false, true] {
                    let expected: Vec<_> = if two_event {
                        a.iter()
                            .filter_map(|&a| b.iter().find(|&&b| b > a).map(|&b| (a, b)))
                            .collect()
                    } else {
                        a.windows(2).map(|p| (p[0], p[1])).collect()
                    };
                    let segments =
                        sampled_pair_segments(&runs_a, two_event.then_some(runs_b.as_slice()));
                    let actual: Vec<_> = segments
                        .iter()
                        .flat_map(|s| {
                            (0..s.count)
                                .map(move |i| (s.a + i, s.b + if s.consecutive_b { i } else { 0 }))
                        })
                        .collect();
                    assert_eq!(actual, expected, "A={a:?} B={b:?} two={two_event}");
                    if !expected.is_empty() {
                        let deltas: Vec<_> = expected.iter().map(|&(a, b)| b - a).collect();
                        assert_eq!(pair_summary(&segments), distance_summary(&deltas));
                    }
                }
            }
        }
        let huge = sampled_pair_segments(
            &[(1, 100_000_000_000)],
            Some(&[(100_000_000_001, 100_000_000_001)]),
        );
        assert_eq!(huge.len(), 1);
        assert_eq!(
            pair_summary(&huge),
            "count=100000000000  min=1  max=100000000000  mean=50000000000.5  median=50000000000.5"
        );
    }

    #[test]
    fn issue_1421_compressed_samples_match_grid_oracle() {
        let mut cache = build_cache("$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! sig $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#100\n1!\n");
        cache.override_clock(10, 0, "test_clock");
        let transitions = vec![
            (0, "0"),
            (7, "1"),
            (9, "0"),
            (20, "1"),
            (31, "x"),
            (39, "z"),
            (60, "0"),
            (91, "1"),
        ]
        .into_iter()
        .map(|(t, v)| (t, v.to_string()))
        .collect::<Vec<_>>();
        for (start_tick, base) in [(0, 0), (5, 5), (4, 5), (25, 25), (105, 105)] {
            let grid = SyncGrid {
                start: start_tick,
                base,
                period: 10,
                pre_edge: false,
            };
            for start in 0..=12 {
                for end in start..=12 {
                    let cfg = ExtractConfig {
                        time_min: start,
                        time_max: Some(end),
                        ..Default::default()
                    };
                    for width in [1, 4] {
                        for value in ["0", "1", "x", "z", "rising", "falling", "change"] {
                            let expected: Vec<_> =
                                sampled_events(&cache, &cfg, grid, &transitions, width, value)
                                    .filter_map(|(cycle, _, matched)| matched.then_some(cycle))
                                    .collect();
                            let runs =
                                sampled_event_runs(&cache, &cfg, &grid, &transitions, width, value);
                            let actual: Vec<_> =
                                runs.iter().flat_map(|&(lo, hi)| lo..=hi).collect();
                            assert_eq!(
                                actual, expected,
                                "base={base} window={start}:{end} width={width} value={value}"
                            );
                        }
                    }
                }
            }
        }
    }

    /// Build an FST store from VCD text via the streaming build handler and
    /// load it back through the query-facing `ColumnCache` interface.
    fn build_cache(vcd_text: &str) -> ColumnCache {
        build_cache_with(vcd_text, ColumnCache::load_from_file)
    }

    fn build_cache_with(
        vcd_text: &str,
        load: fn(&Path) -> Result<ColumnCache, crate::fst::StoreLoadError>,
    ) -> ColumnCache {
        let n = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
        let path =
            std::env::temp_dir().join(format!("bwave_cache_test_{}_{}.fst", std::process::id(), n));
        let mut reader = BufReader::new(vcd_text.as_bytes());
        let header = crate::parser::parse_header(&mut reader);
        let mut h =
            crate::fst::FstBuildHandler::new(&header, None, &path).expect("open fst for writing");
        h.parse_bytes(&mut reader, None).unwrap();
        h.finalize_and_write().unwrap();
        let cache = load(&path).expect("load fst");
        let _ = std::fs::remove_file(&path);
        cache
    }

    const BASIC_VCD: &str = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 1 \" rstn $end
$var wire 8 # data [7:0] $end
$upscope $end
$enddefinitions $end
#0
0!
0\"
b00000000 #
#5
1!
#10
0!
#15
1!
1\"
#20
0!
#25
1!
b00001010 #
#30
0!
";

    #[test]
    fn test_load_directory_and_clock() {
        let cache = build_cache(BASIC_VCD);
        assert_eq!(cache.signals.len(), 3);
        assert_eq!(cache.signals[0].name, "tb.clk");
        assert_eq!(cache.signals[1].name, "tb.rstn");
        assert_eq!(cache.signals[2].name, "tb.data[7:0]");
        assert_eq!(cache.signals[2].width, 8);
        // clock re-derived from content: rises at 5 and 15 -> period 10
        assert_eq!(cache.clock_period_ticks, 10);
        assert_eq!(cache.first_rise_tick, 5);
        assert_eq!(cache.sim_end_tick, 30);
        assert_eq!(cache.timescale_str, "1ns");
    }

    #[test]
    fn load_without_probe_reads_no_clock_or_reset() {
        let probed = build_cache(BASIC_VCD);
        assert_eq!(probed.clock_period_ticks, 10);
        assert!(probed.reset.is_some());
        let bare = build_cache_with(BASIC_VCD, ColumnCache::load_without_probe);
        assert_eq!(bare.clock_period_ticks, 0);
        assert!(bare.reset.is_none());
        assert_eq!(bare.read_transitions(0).len(), 7);
    }

    #[test]
    fn test_read_transitions_canonical_values() {
        let cache = build_cache(BASIC_VCD);
        let data = cache.read_transitions(2);
        // pure-binary multi-bit values report as stripped uppercase hex
        assert_eq!(data, vec![(0, "0".to_string()), (25, "A".to_string())]);
        let clk = cache.read_transitions(0);
        assert_eq!(clk.len(), 7);
        assert_eq!(clk[0], (0, "0".to_string()));
        assert_eq!(clk[1], (5, "1".to_string()));
    }

    #[test]
    fn test_read_transitions_range_window() {
        let cache = build_cache(BASIC_VCD);
        let (before, in_range) = cache.read_transitions_range(0, 10, 20);
        assert_eq!(before.as_deref(), Some("1")); // value entering the window
        assert_eq!(
            in_range,
            vec![
                (10, "0".to_string()),
                (15, "1".to_string()),
                (20, "0".to_string())
            ]
        );
    }

    #[test]
    fn test_value_at_tick_direct() {
        let cache = build_cache(BASIC_VCD);
        assert_eq!(cache.value_at_tick_direct(2, 0), "0");
        assert_eq!(cache.value_at_tick_direct(2, 24), "0");
        assert_eq!(cache.value_at_tick_direct(2, 25), "A");
        assert_eq!(cache.value_at_tick_direct(2, 30), "A");
    }

    #[test]
    fn test_no_transitions_signal() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 4 ! quiet [3:0] $end
$upscope $end
$enddefinitions $end
#0
#10
";
        let cache = build_cache(vcd);
        assert_eq!(cache.signals.len(), 1);
        // never dumped: the FST frame materializes x at t=0
        let t = cache.read_transitions(0);
        assert!(t.is_empty() || t == vec![(0, "x".to_string())]);
    }

    #[test]
    fn test_alias_dedup_in_match_signals() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! sig_a $end
$var wire 1 ! sig_b $end
$var wire 1 \" other $end
$upscope $end
$enddefinitions $end
#0
0!
0\"
#5
1!
";
        let cache = build_cache(vcd);
        assert_eq!(cache.signals.len(), 3);
        // aliases share a group id; distinct signals do not
        assert_eq!(cache.signals[0].group_id, cache.signals[1].group_id);
        assert_ne!(cache.signals[0].group_id, cache.signals[2].group_id);
        // '*' keeps the LAST alias of each group plus the distinct signal
        let matched = cache.match_signals(&["*".to_string()]);
        assert_eq!(matched.len(), 2);
        assert_eq!(cache.signals[matched[0]].name, "tb.sig_b");
        assert_eq!(cache.signals[matched[1]].name, "tb.other");
        // both aliases read the same stream
        assert_eq!(cache.read_transitions(0), cache.read_transitions(1));
    }

    #[test]
    fn test_detect_clock_from_pattern() {
        let cache = build_cache(BASIC_VCD);
        let (period, first_rise, name) = cache.detect_clock_from_pattern("*clk*").expect("detect");
        assert_eq!(period, 10);
        assert_eq!(first_rise, 5);
        assert_eq!(name, "tb.clk");
        assert!(cache.detect_clock_from_pattern("*nope*").is_err());
        // multi-bit signals are not clock candidates
        assert!(cache.detect_clock_from_pattern("*data*").is_err());
        // a stuck signal has < 2 rising edges
        assert_eq!(cache.detect_clock_from_pattern("*rstn*").unwrap().0, 0);
    }

    #[test]
    fn test_override_clock_workflow() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 1 \" clk2 $end
$upscope $end
$enddefinitions $end
#0
0!
0\"
#5
1!
#10
0!
1\"
#15
1!
#20
0!
0\"
#25
1!
#30
0!
1\"
";
        let mut cache = build_cache(vcd);
        // primary clock: clk (period 10); clk2 has period 20
        assert_eq!(cache.clock_period_ticks, 10);
        let (p2, f2, n2) = cache.detect_clock_from_pattern("*clk2*").expect("clk2");
        assert_eq!((p2, f2), (20, 10));
        cache.override_clock(p2, f2, &n2);
        assert_eq!(cache.clock_period_ticks, 20);
        assert_eq!(cache.first_rise_tick, 10);
        assert_eq!(cache.clock_id, "tb.clk2");
        // transition data is unaffected by a display-clock override
        assert_eq!(cache.read_transitions(0).len(), 7);
    }

    #[test]
    fn test_tick_to_cycle() {
        assert_eq!(tick_to_cycle(0, 5, 10), 0); // before the cycle base
        assert_eq!(tick_to_cycle(5, 5, 10), 1);
        assert_eq!(tick_to_cycle(14, 5, 10), 1);
        assert_eq!(tick_to_cycle(15, 5, 10), 2);
        assert_eq!(tick_to_cycle(25, 5, 10), 3);
    }

    #[test]
    fn test_value_at_tick_helper() {
        let transitions = vec![
            (0u64, "0".to_string()),
            (10, "1".to_string()),
            (20, "A".to_string()),
        ];
        assert_eq!(value_at_tick(&transitions, 0), "0");
        assert_eq!(value_at_tick(&transitions, 9), "0");
        assert_eq!(value_at_tick(&transitions, 10), "1");
        assert_eq!(value_at_tick(&transitions, 100), "A");
        assert_eq!(value_at_tick(&[], 5), "x");
    }

    #[test]
    fn test_minimal_xz() {
        assert_eq!(minimal_xz("xxxx01".to_string()), "x01");
        assert_eq!(minimal_xz("0001z".to_string()), "1z");
        assert_eq!(minimal_xz("0z1".to_string()), "0z1");
        assert_eq!(minimal_xz("zzz".to_string()), "z");
        assert_eq!(minimal_xz("0".to_string()), "0");
        assert_eq!(minimal_xz("0101".to_string()), "0101");
    }

    // -- Process-boundary contract pins ----------------------------------
    //
    // These substrings are matched by Python consumers across the process
    // boundary (src/booley/bwave/contract.py). Rewording the
    // diagnostics is fine ONLY if the marker substring survives — otherwise
    // e.g. coverage_analyst's discovery fallback turns into a hard error.
    // Change these together with _bwave_contract.py and its tests.

    #[test]
    fn no_match_message_carries_the_python_marker() {
        let cache = build_cache(SCOPED_VCD);
        let msg = no_match_message(&["nope".to_string()], &cache);
        assert!(
            msg.to_lowercase().contains("no signals match"),
            "marker NO_MATCH_MARKER lost from: {msg}"
        );
        // Nothing to suggest for a bare name: byte-identical to the old line.
        assert_eq!(
            msg,
            "no signals match pattern(s) 'nope' (4 signals in store; try `bwave list` \
             or a broader -s glob); bare names match the end of the full path; use \
             `*name*` to match a substring"
        );
    }

    #[test]
    fn no_match_message_suggests_anchored_form_before_hint() {
        let cache = build_cache(SCOPED_VCD);
        let msg = no_match_message(&["u_core.*".to_string()], &cache);
        assert_eq!(
            msg,
            "no signals match pattern(s) 'u_core.*'; did you mean 'TOP.tb.dut.u_core.*'? \
             (4 signals in store; try `bwave list` or a broader -s glob)"
        );
        // Python (contract.py DID_YOU_MEAN_MARKER) greps for this substring.
        assert!(msg.contains("did you mean"), "marker lost from: {msg}");
    }

    /// Common scope `TOP.tb.`: `dut` appears under it and again under `other`.
    const SCOPED_VCD: &str = "\
$timescale 1ns $end
$scope module TOP $end
$scope module tb $end
$var wire 1 ! clk $end
$scope module dut $end
$var wire 1 \" valid $end
$scope module u_core $end
$var wire 4 # state [3:0] $end
$upscope $end
$upscope $end
$scope module other $end
$scope module dut $end
$var wire 1 $ flag $end
$upscope $end
$upscope $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
0\"
b0 #
0$
#5
1!
";

    #[test]
    fn relative_glob_selects_list_tree_signals() {
        let cache = build_cache(SCOPED_VCD);
        assert_eq!(cache.scope_prefix(), "TOP.tb.");
        let names = |pattern: &str| -> Vec<String> {
            cache
                .match_signals(&[pattern.to_string()])
                .into_iter()
                .map(|i| cache.signals[i].name.clone())
                .collect()
        };
        // `dut.*` is what `list` prints under dut; other.dut.flag is outside it.
        assert_eq!(
            names("dut.*"),
            vec!["TOP.tb.dut.valid", "TOP.tb.dut.u_core.state[3:0]"]
        );
        // Full-path and `*`-led globs keep their meaning.
        assert_eq!(names("TOP.tb.dut.*"), names("dut.*"));
        assert_eq!(names("*dut.*").len(), 3);
        // A relative glob cannot climb above the scope.
        assert!(names("tb.*").is_empty());
    }

    #[test]
    fn list_total_miss_names_the_anchored_form() {
        let cache = build_cache(SCOPED_VCD);
        let suggestions = cache.anchored_suggestions(&["u_core.*".to_string(), "tb.*".to_string()]);
        assert_eq!(suggestions, vec!["TOP.tb.dut.u_core.*", "TOP.tb.*"]);
        assert_eq!(
            did_you_mean(&suggestions).as_deref(),
            Some("did you mean 'TOP.tb.dut.u_core.*', 'TOP.tb.*'?")
        );
        assert_eq!(did_you_mean(&[]), None);
        assert!(cache
            .anchored_suggestions(&["nothing_here.*".to_string()])
            .is_empty());
    }

    #[test]
    fn beyond_range_message_carries_the_python_marker() {
        let msg = beyond_range_message("900");
        assert!(
            msg.to_lowercase().contains("beyond simulation range"),
            "marker BEYOND_RANGE_MARKER lost from: {msg}"
        );
    }

    #[test]
    fn empty_store_message_carries_the_python_marker() {
        let msg = no_signals_in_store_message();
        assert!(
            msg.to_lowercase().contains("has no signals"),
            "marker NO_SIGNALS_IN_STORE_MARKER lost from: {msg}"
        );
    }
    #[test]
    fn issue_1100_zero_cycle_base_query_agreement() {
        const CHILD: &str = "BOOLEY_ISSUE_1100_ZERO_BASE_CHILD";
        if let Ok(query) = std::env::var(CHILD) {
            println!();
            let mut cache = build_cache("$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! sig $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#7\n1!\n#9\n0!\n#17\n1!\n#19\n0!\n#27\n1!\n#29\n0!\n");
            cache.override_clock(10, 0, "test_clock");
            let name = if query.ends_with("virtual") {
                "v"
            } else {
                "sig"
            };
            let mut cfg = ExtractConfig {
                patterns: vec![name.into()],
                with_reset: true,
                time_min: 2,
                time_max: Some(2),
                virtual_defs: vec!["v=tb.sig=='b1".into()],
                ..Default::default()
            };
            let trigger = if query.contains("literal-") {
                cfg.time_min = 1;
                cfg.time_max = Some(3);
                "0"
            } else {
                "change"
            };
            if query.starts_with("find:") {
                cfg.find_pattern = Some(name.into());
                cfg.find_value = Some(trigger.into());
                find_value_from_cache(&cache, &cfg);
            } else if query.starts_with("sample:") {
                cfg.sample_at_pattern = Some(name.into());
                cfg.sample_at_value = Some(trigger.into());
                sample_at_from_cache(&cache, &cfg);
            } else {
                cfg.distance_a = Some((name.into(), trigger.into()));
                if query.ends_with(":mixed-forward") {
                    cfg.distance_a = Some(("sig".into(), "rising".into()));
                    cfg.distance_b = Some(("v".into(), "change".into()));
                } else if query.ends_with(":mixed-reverse") {
                    cfg.distance_a = Some(("v".into(), "change".into()));
                    cfg.distance_b = Some(("sig".into(), "falling".into()));
                } else if query.ends_with(":directional-only") {
                    cfg.distance_a = Some(("sig".into(), "rising".into()));
                }
                distance_from_cache(&cache, &cfg);
            }
            return;
        }
        for kind in [
            "physical",
            "virtual",
            "mixed-forward",
            "mixed-reverse",
            "directional-only",
            "literal-physical",
            "literal-virtual",
        ] {
            for command in ["find", "sample", "distance"] {
                if !kind.contains("physical") && !kind.contains("virtual") && command != "distance"
                {
                    continue;
                }
                let mut child = std::process::Command::new(std::env::current_exe().unwrap())
                    .args([
                        "--exact",
                        "cache::tests::issue_1100_zero_cycle_base_query_agreement",
                        "--nocapture",
                        "--test-threads=1",
                    ])
                    .env(CHILD, format!("{command}:{kind}"))
                    .stdout(std::process::Stdio::piped())
                    .stderr(std::process::Stdio::piped())
                    .spawn()
                    .unwrap();
                let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
                while child.try_wait().unwrap().is_none() {
                    if std::time::Instant::now() >= deadline {
                        child.kill().unwrap();
                        panic!("zero-base query timeout");
                    }
                    std::thread::sleep(std::time::Duration::from_millis(10));
                }
                let output = child.wait_with_output().unwrap();
                assert!(
                    output.status.success(),
                    "{}",
                    String::from_utf8_lossy(&output.stderr)
                );
                let text = String::from_utf8(output.stdout).unwrap();
                let rows = text
                    .lines()
                    .filter(|line| {
                        line.starts_with("cycle ")
                            || line
                                .split_whitespace()
                                .next()
                                .is_some_and(|token| token.parse::<u64>().is_ok())
                            || line.starts_with("@ ")
                    })
                    .collect::<Vec<_>>()
                    .join("\n");
                let name = if kind.ends_with("virtual") {
                    "v"
                } else {
                    "sig"
                };
                // Raw pulses never survive the zero-based sampled grid.
                // Literal zero matches all three samples, including cycle 1.
                let expected = if kind.starts_with("literal-") {
                    match command {
                        "find" => format!("cycle 1 {name} 0\ncycle 2 {name} 0\ncycle 3 {name} 0"),
                        "sample" => format!("1 {name} 0\n2 {name} 0\n3 {name} 0"),
                        _ => "@ 1 -> @ 2  d=1\n@ 2 -> @ 3  d=1".into(),
                    }
                } else {
                    String::new()
                };
                assert_eq!(rows, expected, "{command} {kind}: {text}");
            }
        }
    }

    #[test]
    fn issue_1108_direct_diff_unit_provenance() {
        let mut cache = build_cache(BASIC_VCD);
        cache.ticks_to_ns = 0.001;
        cache.timescale_exponent = Some(-12);
        cache.sim_end_tick = 100_000;
        let mut cfg = ExtractConfig {
            async_mode: true,
            ..Default::default()
        };
        assert_eq!(
            resolve_time_to_tick(&cache, &cfg, 35, 0).map(|t| t.0),
            Some(35_000)
        );
        cfg.diff_strs = Some(("35t".to_string(), "95t".to_string()));
        assert_eq!(
            resolve_time_to_tick(&cache, &cfg, 35, 0).map(|t| t.0),
            Some(35)
        );
        for provenance in [None, Some(("0t".to_string(), "1t".to_string()))] {
            cfg.diff_strs = provenance;
            assert_eq!(resolve_time_to_tick(&cache, &cfg, -1, 0).map(|t| t.0), None);
            assert_eq!(
                resolve_time_to_tick(&cache, &cfg, 100_001, 0).map(|t| t.0),
                None
            );
        }
    }

    #[test]
    fn issue_1108_distance_summary_even_and_overflow() {
        assert_eq!(
            distance_summary(&[1, 3, 6, 15]),
            "count=4  min=1  max=15  mean=6.2  median=4.5"
        );
        assert_eq!(
            distance_summary(&[7]),
            "count=1  min=7  max=7  mean=7.0  median=7.0"
        );
        let summary = distance_summary(&[u64::MAX, u64::MAX]);
        assert!(summary.contains("count=2"));
        assert!(summary.contains("mean=18446744073709551616.0  median=18446744073709551616.0"));
    }
    #[test]
    fn time_token_exact_legacy_cache_bounds() {
        let mut cache = build_cache("$timescale 1ps $end\n$scope module tb $end\n$var wire 1 ! data $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#10000000000000000000\n1!\n");
        let cfg = ExtractConfig::default();
        assert_eq!(
            resolve_time_to_tick(&cache, &cfg, 10_000_000_000_000_000, 0).map(|t| t.0),
            Some(10_000_000_000_000_000_000)
        );
        assert_eq!(
            resolve_time_to_tick(&cache, &cfg, i64::MAX, 0).map(|t| t.0),
            None
        );
        cache.timescale_exponent = None;
        assert_eq!(
            resolve_time_to_tick(&cache, &cfg, 123, 0).map(|t| t.0),
            Some(123)
        );
    }

    #[test]
    fn time_token_exact_legacy_snapshot_unsigned() {
        const CHILD: &str = "BWAVE_EXACT_LEGACY_SNAPSHOT_CHILD";
        if std::env::var_os(CHILD).is_some() {
            let cache = build_cache("$timescale 1ps $end\n$scope module tb $end\n$var wire 1 ! data $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#10000000000000000000\n1!\n");
            snapshot_from_cache(
                &cache,
                &ExtractConfig {
                    at_time: Some(10_000_000_000_000_000),
                    json_format: true,
                    ..Default::default()
                },
            );
            diff_from_cache(
                &cache,
                &ExtractConfig {
                    diff_points: Some((9_999_999_999_999_999, 10_000_000_000_000_000)),
                    ..Default::default()
                },
            );
            return;
        }
        let mut child = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "cache::tests::time_token_exact_legacy_snapshot_unsigned",
                "--nocapture",
            ])
            .env(CHILD, "1")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .unwrap();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
        while child.try_wait().unwrap().is_none() {
            if std::time::Instant::now() >= deadline {
                child.kill().unwrap();
                panic!("snapshot timeout");
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        let output = child.wait_with_output().unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let text = String::from_utf8(output.stdout).unwrap();
        assert!(
            text.contains("\"target_tick\": 10000000000000000000"),
            "{text}"
        );
        assert!(text.contains("\"value\": \"1\""), "{text}");
        assert!(
            text.lines()
                .any(|line| line.split_whitespace().collect::<Vec<_>>()
                    == ["data", "@9999999999999999=0", "@10000000000000000=1"]),
            "{text}"
        );
    }

    #[test]
    fn time_token_exact_parent_grid_error_precedes_conversion() {
        let mut cache = build_cache("$timescale 1ps $end\n$scope module tb $end\n$var wire 1 ! rstn $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#18446744073709551615\n1!\n");
        cache.first_rise_tick = 6;
        cache.clock_period_ticks = 10;
        cache.select_reset("tb.rstn").unwrap();
        let policy = ExtractConfig::default();
        assert_eq!(
            resolve_time_token(&cache, &policy, &crate::format::TimeToken::Nano(i64::MAX))
                .unwrap_err(),
            "cycle base is beyond simulation tick range"
        );
    }

    #[test]
    fn time_token_exact_config_destinations() {
        let mut cfg = ExtractConfig {
            async_mode: true,
            time_str: Some("1369600ps:1369700ps".into()),
            at_str: Some("1369600ps".into()),
            diff_strs: Some(("1369500ps".into(), "1369600ps".into())),
            marker_tokens: vec![("edge".into(), crate::format::TimeToken::Pico(1369600))],
            ..Default::default()
        };
        let mut cache = build_cache(BASIC_VCD);
        cache.timescale_exponent = Some(-12);
        cfg.resolve_time_tokens(&cache).unwrap();
        assert_eq!((cfg.time_min, cfg.time_max), (1369600, Some(1369700)));
        assert_eq!(cfg.at_time, Some(1369600));
        assert_eq!(cfg.diff_points, Some((1369500, 1369600)));
        assert_eq!(cfg.markers, vec![("edge".into(), 1369600)]);
    }

    #[test]
    fn signal_stream_unifies_stored_and_virtual_traversal_and_range_reads() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 4 ! bus $end
$var wire 1 \" flag $end
$upscope $end
$enddefinitions $end
#0
b0000 !
0\"
#10
b0101 !
1\"
#20
bxxxx !
1\"
#30
b0101 !
0\"
#40
b0001 !
1\"
";
        let cache = build_cache(vcd);
        let cfg = ExtractConfig {
            virtual_defs: vec![
                "helper=tb.bus=='h5".into(),
                "v=helper && tb.flag=='b1".into(),
            ],
            ..Default::default()
        };
        let bank = VirtualBank::new(&cache, &cfg);
        assert_eq!(bank.names(), &["helper".to_string(), "v".to_string()]);
        assert!(bank.entries.get().is_none());

        let selection = select_streams(&cache, &bank, &["tb.bus".into(), "v".into()], false);
        assert_eq!(selection.streams.len(), 2);
        let stored_stream = selection.streams[0];
        let virtual_stream = selection.streams[1];
        assert_eq!(stored_stream.name(), "tb.bus");
        assert_eq!(virtual_stream.name(), "v");
        assert!(!stored_stream.is_virtual());
        assert!(virtual_stream.is_virtual());
        assert_eq!(stored_stream.width(), 4);
        assert_eq!(virtual_stream.width(), 1);
        assert_eq!(stored_stream.initial_value(), "x");
        assert_eq!(virtual_stream.initial_value(), "0");

        let prefix = stored_scope_prefix(&selection.streams);
        assert_eq!(prefix, "tb.");
        assert_eq!(stored_stream.display_name(&prefix), "bus");
        assert_eq!(virtual_stream.display_name(&prefix), "v");

        // Multi-bit stored + 1-bit virtual is NOT all-multi-bit.
        assert!(edge_on_multi_bit_only(
            &[stored_stream],
            TriggerMode::Rising
        ));
        assert!(!edge_on_multi_bit_only(
            &selection.streams,
            TriggerMode::Rising
        ));

        for stream in &selection.streams {
            let full = stream.transitions();
            let (before, window) = stream.read_range(10, 35);
            for tick in [10, 15, 20, 25, 30, 35] {
                assert_eq!(
                    value_in_window(before.as_deref(), &window, tick, stream.initial_value()),
                    value_at_tick(&full, tick),
                    "stream {} disagreed at tick {}",
                    stream.name(),
                    tick
                );
            }
            // Start window between transitions so tick 15 hits the `end == 0` -> `before` branch.
            let (mid_before, mid_window) = stream.read_range(15, 35);
            assert!(mid_before.is_some());
            assert_eq!(
                value_in_window(
                    mid_before.as_deref(),
                    &mid_window,
                    15,
                    stream.initial_value()
                ),
                value_at_tick(&full, 15),
                "stream {} disagreed on mid-window before value at tick 15",
                stream.name()
            );
        }
        // `before = None` with `end == 0` must fall back to `default_initial`.
        assert_eq!(value_in_window(None, &[(10, "1".into())], 5, "x"), "x");
        assert_eq!(value_in_window(None, &[(10, "1".into())], 5, "0"), "0");
        // X on tb.bus at tick 20 forces composed virtual predicate `v` to "0".
        assert_eq!(value_at_tick(&virtual_stream.transitions(), 10), "1");
        assert_eq!(value_at_tick(&virtual_stream.transitions(), 20), "0");
        assert_eq!(value_at_tick(&virtual_stream.transitions(), 40), "0");
    }

    #[test]
    fn signal_stream_point_evaluation_skips_full_virtual_materialization() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 4 ! bus $end
$var wire 1 \" flag $end
$upscope $end
$enddefinitions $end
#0
b0000 !
0\"
#10
b0101 !
1\"
#20
bxxxx !
1\"
#30
bzzzz !
1\"
";
        let cache = build_cache(vcd);
        let cfg = ExtractConfig {
            virtual_defs: vec![
                "helper=tb.bus=='h5".into(),
                "v=helper && tb.flag=='b1".into(),
            ],
            ..Default::default()
        };
        let bank = VirtualBank::new(&cache, &cfg);
        let selection = select_streams(&cache, &bank, &["tb.bus".into(), "v".into()], false);

        assert_eq!(
            evaluate_streams_at_tick(&cache, &selection.streams, 10, Some(10)),
            vec!["5".to_string(), "1".to_string()]
        );
        assert_eq!(
            evaluate_streams_at_tick(&cache, &selection.streams, 20, Some(20)),
            vec!["x".to_string(), "0".to_string()]
        );
        assert_eq!(
            evaluate_streams_at_tick(&cache, &selection.streams, 30, Some(30)),
            vec!["z".to_string(), "0".to_string()]
        );
        assert_eq!(
            evaluate_streams_at_tick(&cache, &selection.streams, 10, None),
            vec!["x".to_string(), "x".to_string()]
        );
        // Point queries must never materialize full virtual transition vectors.
        assert!(bank.entries.get().is_none());
    }
}
