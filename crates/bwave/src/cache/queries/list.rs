use std::io::{self, BufWriter, Write};

use crate::ExtractConfig;

use super::super::config::clock_query_config;
use super::super::diagnostics::{
    did_you_mean, limit_warning, list_miss_message, no_signals_in_store_message,
    unmatched_pattern_warnings,
};
use super::super::ColumnCache;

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
