use std::io::{self, Write};

use crate::output::{merge_warnings, EnvelopeMeta, ListData, SignalEntry};
use crate::signal::SignalPattern;
use crate::ExtractConfig;

use super::super::config::resolve_clock_config;
use super::super::diagnostics::{
    did_you_mean, limit_warning, list_miss_message, no_signals_in_store_message,
    unmatched_pattern_warnings, Diagnostics, QueryError,
};
use super::super::render::{print_or_exit, QueryResult};
use super::super::ColumnCache;

/// A signal row: name, width, var type.
type Row = (String, u32, String);

/// A `list` query's result.
pub(in crate::cache) struct ListResult {
    /// Every match, scope prefix stripped.
    rows: Vec<Row>,
    /// The common scope without its trailing `.`; empty for none.
    scope: String,
    root_scopes: Vec<String>,
    clock: Option<String>,
    total_ticks: u64,
    time_unit: Option<String>,
    limit: usize,
    /// `--tree`: text shows every match as a scope tree.
    tree: bool,
    empty_store: bool,
    /// The total-miss warning and the anchored patterns it suggests.
    miss: Option<String>,
    suggestions: Vec<String>,
    meta: EnvelopeMeta,
}

impl ListResult {
    /// The stderr lines that follow the `shown` rows of the text tree.
    fn footer(&self, shown: usize) -> String {
        let mut lines = Vec::new();
        if !self.scope.is_empty() {
            lines.push(format!("# scope: {}", self.scope));
        }
        if self.empty_store {
            // The store itself is empty. Loud (ERROR:) but still exit 0:
            // `list` is the discovery tool one runs to see what is wrong.
            lines.push(format!("ERROR: {}", no_signals_in_store_message()));
        } else if shown < self.rows.len() {
            lines.push(format!(
                "# WARNING: limit ({}) reached — showing {} of {} signals; \
                 narrow with -s PATTERN, use --tree, or raise --limit",
                self.limit,
                shown,
                self.rows.len()
            ));
        } else if let Some(miss) = &self.miss {
            lines.push(format!("# WARNING: {miss}"));
            lines.extend(did_you_mean(&self.suggestions).map(|text| format!("# {text}")));
        } else {
            lines.push(format!(
                "# {} signals — narrow with -s PATTERN or use --tree",
                self.rows.len()
            ));
        }
        lines.iter().map(|line| format!("{line}\n")).collect()
    }
}

impl QueryResult for ListResult {
    const COMMAND: &'static str = "list";
    type Data = ListData;
    const TEXT_STDERR_PANICS: bool = false;

    fn write_text(&self, mut out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        // An unbounded list of a big scope overruns the caller's output
        // window, which then keeps the *tail*. Truncating keeps the head.
        let shown = if self.tree {
            self.rows.as_slice()
        } else {
            &self.rows[..self.rows.len().min(self.limit)]
        };
        let tree = if self.tree {
            crate::format::print_scope_tree(shown, &mut out)
        } else {
            crate::format::print_signal_tree(shown, &mut out)
        };
        // The rows go out before the footer, which is written even when they
        // could not be.
        let flushed = out.flush();
        let footer = err.write_all(self.footer(shown.len()).as_bytes());
        tree.and(flushed).and(footer)
    }

    fn write_json_err(&self, err: &mut dyn Write) -> io::Result<()> {
        // Also on stderr in JSON mode: a consumer that only scans stderr for
        // ERROR: must not see an empty store as a clean run.
        if self.empty_store {
            writeln!(err, "ERROR: {}", no_signals_in_store_message())?;
        }
        Ok(())
    }

    fn into_json(self) -> (ListData, EnvelopeMeta) {
        let signal_count = self.rows.len();
        let signals = self
            .rows
            .into_iter()
            .take(self.limit)
            .map(|(name, width, var_type)| SignalEntry {
                name,
                width,
                var_type,
            })
            .collect();
        let data = ListData {
            scope_prefix: self.scope,
            root_scopes: self.root_scopes,
            signal_count,
            clock: self.clock,
            total_ticks: self.total_ticks,
            time_unit: self.time_unit,
            suggestions: self.suggestions,
            signals,
        };
        (data, self.meta)
    }
}

/// The JSON warnings of the query itself, before the inherited and clock ones.
fn list_warnings(
    cache: &ColumnCache,
    patterns: &[String],
    matchers: &[SignalPattern],
    result: &ListResult,
) -> Vec<String> {
    // An empty *store* (not an empty match) rides along as a warning so JSON
    // consumers can tell "bad pattern" from "bad trace".
    let mut warnings = if result.empty_store {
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
    let matched = result.rows.len();
    warnings.extend(unmatched_pattern_warnings(patterns, &hits, matched == 0));
    warnings.extend(result.miss.iter().cloned());
    warnings.extend(did_you_mean(&result.suggestions));
    if matched > result.limit {
        warnings.push(limit_warning(result.limit));
    }
    warnings
}

/// Every stored signal a pattern selects, under its full name.
fn matching_rows(cache: &ColumnCache, matchers: &[SignalPattern]) -> Vec<Row> {
    let matched = cache.signals.iter().filter(|s| s.matches(matchers));
    matched
        .map(|s| (s.name.clone(), s.width, s.var_type.clone()))
        .collect()
}

/// Strip the rows' common scope; return it without its trailing `.`, with the
/// root scopes of the full names.
fn strip_scope(rows: &mut [Row]) -> (String, Vec<String>) {
    let names: Vec<String> = rows.iter().map(|(name, _, _)| name.clone()).collect();
    let mut scope = crate::signal::common_scope_prefix(&names);
    for (name, _, _) in rows {
        name.drain(..scope.len());
    }
    scope.pop();
    (scope, crate::signal::top_scopes(&names))
}

/// Run `list` without reading the output mode or writing anything.
pub(in crate::cache) fn list_result(
    cache: &ColumnCache,
    patterns: &[String],
    tree: bool,
    limit: usize,
    inherited_warnings: &[String],
    diagnostics: &mut Diagnostics,
) -> Result<ListResult, QueryError> {
    let cfg = ExtractConfig {
        with_reset: true,
        ..Default::default()
    };
    let cfg = resolve_clock_config(cache, &cfg, diagnostics);
    let matchers = crate::signal::compile_patterns(patterns, cache.pattern_scope())
        .map_err(QueryError::BadPattern)?;
    let mut rows = matching_rows(cache, &matchers);
    // A total miss on a non-empty store: `list` stays exit 0, but names the
    // anchored form so the next query can paste it.
    let total_miss = rows.is_empty() && !cache.signals.is_empty();
    let (scope, root_scopes) = strip_scope(&mut rows);
    let mut result = ListResult {
        rows,
        scope,
        root_scopes,
        clock: Some(cache.clock_id.clone()).filter(|id| !id.is_empty()),
        total_ticks: cache.sim_end_tick,
        time_unit: cache
            .timescale_exponent
            .map(|_| cache.timescale_str.clone()),
        limit,
        tree,
        empty_store: cache.signals.is_empty(),
        miss: total_miss.then(|| list_miss_message(patterns)),
        suggestions: if total_miss {
            cache.anchored_suggestions(patterns)
        } else {
            Vec::new()
        },
        // Not `query_meta`: `list` reports no stopped ranges and no reset.
        meta: EnvelopeMeta {
            warnings: Vec::new(),
            clock_regularity: cfg.clock_regularity,
            clock_stopped: Vec::new(),
            reset: None,
        },
    };
    let warnings = list_warnings(cache, patterns, &matchers, &result);
    let warnings = merge_warnings(warnings, inherited_warnings);
    result.meta.warnings = merge_warnings(warnings, &cfg.warnings);
    Ok(result)
}

pub fn list_signals_from_cache(
    cache: &ColumnCache,
    patterns: &[String],
    tree_only: bool,
    json_format: bool,
    limit: usize,
    inherited_warnings: &[String],
) {
    let mut diagnostics = Diagnostics::default();
    let result = list_result(
        cache,
        patterns,
        tree_only,
        limit,
        inherited_warnings,
        &mut diagnostics,
    );
    print_or_exit(&diagnostics, json_format, result);
}
