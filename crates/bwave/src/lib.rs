pub mod cache;
pub mod clock;
pub mod docs;
pub mod format;
pub mod fst;
pub mod output;
pub mod parser;
mod profile;
pub mod reset;
pub mod scope_index;
pub mod seek;
pub mod serve;
pub mod signal;
pub mod slice;
pub mod vcd_chunk;
pub mod virtual_signal;
pub mod window;

use format::{Radix, TimeToken, VerilogLiteral};

#[derive(Clone)]
pub struct ExtractConfig {
    pub patterns: Vec<String>,
    /// Whether row selectors came from explicit user input.
    pub explicit_selectors: bool,
    /// Query diagnostics to merge into supported JSON envelopes.
    pub warnings: Vec<String>,
    pub async_mode: bool,
    pub pre_edge: bool,
    pub include_stopped: bool,
    pub clock_regularity: Option<clock::ClockVerdict>,
    pub clock_stopped: Vec<clock::StoppedRange>,
    pub clock_pattern: Option<String>,
    /// `--reset` pattern. The CLI applies it to the store through
    /// `ColumnCache::select_reset` before any query runs.
    pub reset_pattern: Option<String>,
    /// The reset report of a sync query, set by the query's config resolution.
    pub reset_report: Option<reset::ResetReport>,
    pub with_reset: bool,
    pub at_time: Option<i64>,
    pub at_time_is_cycle: bool,
    pub find_pattern: Option<String>,
    pub find_value: Option<String>,
    pub first_match: bool,
    pub last_match: bool,
    pub stats_mode: bool,
    pub sample_at_pattern: Option<String>,
    pub sample_at_value: Option<String>,
    pub count_only: bool,
    pub find_stuck: Option<String>,
    /// Value literals the query compares against, each with the patterns it
    /// is compared to; used to warn when a literal cannot fit a signal.
    pub value_literals: Vec<(Vec<String>, VerilogLiteral)>,
    pub time_min: i64,
    pub time_max: Option<i64>,
    pub max_lines: usize,
    pub wave_mode: bool,
    /// Run-length-encode wave output: contiguous columns with identical
    /// values across all signals collapse to `<val>×N`. Off by default.
    pub wave_rle: bool,
    pub diff_points: Option<(i64, i64)>,
    pub distance_a: Option<(String, String)>,
    pub distance_b: Option<(String, String)>,
    /// Per-signal radix overrides: (pattern, radix), parallel to patterns
    pub signal_radixes: Vec<(String, Radix)>,
    /// Named markers for --wave display, resolved to cycles (sync) or ticks (async).
    pub markers: Vec<(String, i64)>,
    /// Marker time tokens awaiting resolution against the store header.
    pub marker_tokens: Vec<(String, TimeToken)>,
    /// Virtual signal definitions: "name = expr"
    pub virtual_defs: Vec<String>,
    /// Output format: true = JSON, false = text
    pub json_format: bool,
    // -- v0.2 Phase 4: raw time-token strings (resolved once cache is loaded)
    /// Raw `-t` argument; e.g. `"100c:200c"` or `"5us:"`. Parsed against the
    /// cache's timescale in `resolve_time_tokens()` to populate `time_min` /
    /// `time_max`.
    pub time_str: Option<String>,
    /// The query window flag as typed (`-t 5:9`, `--after 100`); `None` when
    /// the query has no window.
    pub window_flag: Option<String>,
    /// Whether the `--before`/`--after` bound is a stored Marker's cycle,
    /// which an async query maps to that cycle's tick.
    pub marker_bound: bool,
    /// Raw `--at` argument; e.g. `"100"` (sync), `"500ns"` (async). Parsed in
    /// `resolve_time_tokens()` to populate `at_time`.
    pub at_str: Option<String>,
    /// Raw `diff T1 T2`; e.g. `("100", "200")` or `("5us", "10us")`. Parsed
    /// in `resolve_time_tokens()` to populate `diff_points`.
    pub diff_strs: Option<(String, String)>,
}

/// The tick one past the trace's last, saturating at `i64::MAX`.
fn tick_past_end(sim_end_tick: u64) -> i64 {
    i64::try_from(sim_end_tick).map_or(i64::MAX, |end| end.saturating_add(1))
}

impl Default for ExtractConfig {
    fn default() -> Self {
        Self {
            patterns: vec!["*".to_string()],
            explicit_selectors: false,
            warnings: Vec::new(),
            async_mode: false,
            pre_edge: false,
            include_stopped: false,
            clock_regularity: None,
            clock_stopped: Vec::new(),
            clock_pattern: None,
            reset_pattern: None,
            reset_report: None,
            with_reset: false,
            at_time: None,
            at_time_is_cycle: false,
            find_pattern: None,
            find_value: None,
            first_match: false,
            last_match: false,
            stats_mode: false,
            sample_at_pattern: None,
            sample_at_value: None,
            count_only: false,
            find_stuck: None,
            value_literals: Vec::new(),
            time_min: 0,
            time_max: None,
            max_lines: 2000,
            wave_mode: false,
            wave_rle: false,
            diff_points: None,
            distance_a: None,
            distance_b: None,
            signal_radixes: Vec::new(),
            markers: Vec::new(),
            marker_tokens: Vec::new(),
            virtual_defs: Vec::new(),
            json_format: false,
            time_str: None,
            window_flag: None,
            marker_bound: false,
            at_str: None,
            diff_strs: None,
        }
    }
}

impl ExtractConfig {
    /// Every signal pattern the query names, radix suffixes removed.
    pub fn signal_patterns(&self) -> Vec<String> {
        let mut all = self.patterns.clone();
        all.extend(self.find_pattern.clone());
        all.extend(self.sample_at_pattern.clone());
        all.extend(self.distance_a.iter().map(|d| d.0.clone()));
        all.extend(self.distance_b.iter().map(|d| d.0.clone()));
        all
    }

    /// Parse the raw time-token strings (`time_str`, `at_str`, `diff_strs`)
    /// against the cache's timescale, counted clock grid, and reset policy.
    /// Populates `time_min`, `time_max`, `at_time`, and `diff_points` in
    /// place. Returns a human-readable error on bad syntax or
    /// timescale-missing conditions. No-op when the relevant string field
    /// is `None`.
    ///
    /// Sync vs async: when `self.async_mode` is true, time bounds resolve to
    /// raw simulation ticks; in sync mode they resolve to cycle numbers.
    pub fn resolve_time_tokens(&mut self, cache: &cache::ColumnCache) -> Result<(), String> {
        use format::{parse_time_range, TimeToken};

        let policy = ExtractConfig {
            async_mode: self.async_mode,
            with_reset: self.with_reset,
            ..Default::default()
        };
        let resolve = |tok: &TimeToken| cache::resolve_time_token(cache, &policy, tok);

        let mut markers = Vec::with_capacity(self.marker_tokens.len());
        for (name, token) in &self.marker_tokens {
            let position = resolve(token)
                .map_err(|error| format!("--marker {name}: cannot resolve marker time: {error}"))?;
            // Repeating a name updates its position. Retaining insertion order
            // keeps distinct marker labels deterministic for rendering.
            markers.retain(|(existing, _)| existing != name);
            markers.push((name.clone(), position));
        }
        self.markers = markers;

        if let Some(s) = self.time_str.clone() {
            let (lo, hi) = parse_time_range(&s, self.async_mode)?;
            if let Some(t) = lo {
                self.time_min = resolve(&t)?;
            }
            self.time_max = match hi {
                Some(t) => Some(resolve(&t)?),
                None => None,
            };
            // Reject reversed ranges (`-t 1000:500`) — silent empty output is
            // worse than an upfront error.
            if let Some(hi) = self.time_max {
                if self.time_min > hi {
                    return Err(format::reversed_range_message(&s, self.time_min, hi));
                }
            }
        }

        if self.marker_bound && self.async_mode {
            // A cycle past the end maps to one tick past it: `--before` then
            // keeps every match and `--after` none.
            let (option, cycle) = match self.time_max {
                Some(cycle) => ("--before", cycle),
                None => ("--after", self.time_min),
            };
            let past_end = tick_past_end(cache.sim_end_tick);
            let tick = resolve(&TimeToken::Cycle(cycle))
                .map_err(|error| format!("{option} {cycle}c: {error}"))?
                .min(past_end);
            match self.time_max {
                Some(_) => self.time_max = Some(tick),
                None => self.time_min = tick,
            }
            self.window_flag = Some(format!("{option} {tick}"));
        }

        if let Some(s) = self.at_str.clone() {
            let tok = TimeToken::parse(&s, self.async_mode)?;
            // Resolve once to a cycle in sync mode or a raw tick in async;
            // snapshot_from_cache must not apply the timescale a second time.
            let v = resolve(&tok).map_err(|error| format!("--at {s}: {error}"))?;
            self.at_time = Some(v);
        }

        if let Some((a, b)) = self.diff_strs.clone() {
            let ta = TimeToken::parse(&a, self.async_mode)?;
            let tb = TimeToken::parse(&b, self.async_mode)?;
            let (ra, rb) = (resolve(&ta)?, resolve(&tb)?);
            // Normalize ordering so `diff bp 10 1` == `diff bp 1 10`.
            self.diff_points = Some(if ra <= rb { (ra, rb) } else { (rb, ra) });
        }

        Ok(())
    }
}

impl ExtractConfig {
    /// Preserve the edge tick as row identity, shifting only the observation.
    pub fn sample_tick(&self, edge: u64) -> Option<u64> {
        if self.pre_edge && !self.async_mode {
            edge.checked_sub(1)
        } else {
            Some(edge)
        }
    }
}

#[cfg(test)]
mod tick_past_end_tests {
    use super::tick_past_end;

    #[test]
    fn saturates_instead_of_overflowing() {
        assert_eq!(tick_past_end(535), 536);
        assert_eq!(tick_past_end(i64::MAX as u64), i64::MAX);
        assert_eq!(tick_past_end(u64::MAX), i64::MAX);
    }
}
