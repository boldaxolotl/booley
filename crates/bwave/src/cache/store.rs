use std::collections::HashMap;
use std::path::Path;

use crate::reset::{Deassertion, Reset};
use crate::signal::{anchored_form, compile_patterns, match_signal};
use crate::slice::SliceOf;

use super::diagnostics::{
    at_scope_boundary, explicit_glob, report_or_exit, scope_depth_note, selection_diagnostics,
    selection_warnings, Diagnostics, QueryError,
};

/// Clock entry for the multi-clock table (re-derived at FST load).
#[derive(Debug, Clone)]
pub struct ClockEntry {
    pub period: u64,
    pub first_rise: u64,
    pub id: String,
}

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
    pub(super) stored: usize,
    fst: crate::fst::FstBacking,
    clock_analysis: std::sync::OnceLock<crate::clock::ClockAnalysis>,
    /// Store-wide common scope (`TOP.tb.`), computed once for `-s` matching.
    scope_prefix: std::sync::OnceLock<String>,
}

pub(super) struct SignalSelection {
    pub(super) stored: Vec<usize>,
    pub(super) extra: Vec<usize>,
    pub(super) warnings: Vec<String>,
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
    pub(super) fn anchored_suggestions(&self, patterns: &[String]) -> Vec<String> {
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

    pub(super) fn select_signals_with_names(
        &self,
        patterns: &[String],
        extra_names: &[String],
        report: bool,
    ) -> SignalSelection {
        let mut diagnostics = Diagnostics::default();
        let result = self.select_signals(patterns, extra_names, &mut diagnostics);
        let selection = report_or_exit(&Diagnostics::default(), false, result);
        // The selection collects only lines shown in both modes, so the mode
        // passed here does not matter.
        if report {
            diagnostics.print(false);
        }
        selection
    }

    /// `select_signals_with_names` without side effects: the stderr lines go
    /// to `diagnostics` and a bad glob is returned.
    pub(super) fn select_signals(
        &self,
        patterns: &[String],
        extra_names: &[String],
        diagnostics: &mut Diagnostics,
    ) -> Result<SignalSelection, QueryError> {
        let matchers =
            compile_patterns(patterns, self.scope_prefix()).map_err(QueryError::BadPattern)?;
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
        selection_diagnostics(patterns, &pattern_hit, all_empty, &notes, diagnostics);
        Ok(SignalSelection {
            warnings: selection_warnings(patterns, &pattern_hit, all_empty, &notes),
            stored: results,
            extra: extra_results,
        })
    }
}
