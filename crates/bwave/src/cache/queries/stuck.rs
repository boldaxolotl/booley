use std::io::{self, Write};

use crate::format::values_match;
use crate::ExtractConfig;

use super::super::config::{query_reset_deassert_tick, resolve_query_config};
use super::super::diagnostics::{limit_warning, no_signal_match, Diagnostics, QueryError};
use super::super::render::{print_text_or_exit, write_line_or_panic, TextResult};
use super::super::streams::{fmt_val, resolve_radix_map};
use super::super::ColumnCache;

/// A `stuck` query's result.
pub(in crate::cache) struct StuckResult {
    /// The number of selected signals.
    analyzed: usize,
    /// The value filter, when given and non-empty.
    filter: Option<String>,
    /// The number of stuck signals before the limit.
    stuck: usize,
    /// Sorted by display name, at most `limit`: name, width, formatted value.
    rows: Vec<(String, u32, String)>,
    /// More signals are stuck than `rows` holds.
    truncated: bool,
    limit: usize,
    /// `N cycles` in sync mode with a clock, else the formatted time.
    duration: String,
}

impl TextResult for StuckResult {
    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        let filter = self
            .filter
            .as_ref()
            .map_or_else(String::new, |f| format!(" (filter: {f})"));
        let mut written = writeln!(
            out,
            "# Stuck signals: {} of {} analyzed{}",
            self.stuck, self.analyzed, filter
        );
        // After the header: if this panics, unwinding still flushes it.
        if self.truncated {
            write_line_or_panic(err, &limit_warning(self.limit));
        }
        for (name, width, value) in &self.rows {
            written = written.and(writeln!(
                out,
                "  {name}  {width}-bit  stuck at {value}  (100%, {})",
                self.duration
            ));
        }
        written.and(out.flush())
    }
}

/// The selected signals with no transitions.
pub(in crate::cache) fn stuck_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> Result<StuckResult, QueryError> {
    let cfg = &resolve_query_config(cache, original, diagnostics)?;
    let matched = cache
        .select_signals(&cfg.patterns, &[], diagnostics)?
        .stored;
    if matched.is_empty() {
        // A stuck-scan over zero signals would report "nothing stuck" — a
        // false all-clear. Total miss is the same hard error as elsewhere.
        return Err(no_signal_match(&cfg.patterns, cache));
    }
    let sync_mode = !cfg.async_mode;

    let reset_deassert_tick = query_reset_deassert_tick(cache, cfg);
    let effective_start = reset_deassert_tick.unwrap_or(0);
    let total_ticks = cache.sim_end_tick.saturating_sub(effective_start);

    let (radix_map, _) = resolve_radix_map(cache, &matched, cfg, diagnostics);
    let all_names: Vec<String> = matched
        .iter()
        .map(|&i| cache.signals[i].name.clone())
        .collect();
    let prefix = crate::signal::common_scope_prefix(&all_names);

    let mut stuck: Vec<(String, u32, String, usize)> = Vec::new(); // +sig_idx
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

        let dname = if !prefix.is_empty() && sig.name.starts_with(&prefix) {
            sig.name[prefix.len()..].to_string()
        } else {
            sig.name.clone()
        };
        stuck.push((dname, sig.width, stuck_value, sig_idx));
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

    let count = stuck.len();
    stuck.sort_by(|a, b| a.0.cmp(&b.0));
    let rows = stuck
        .into_iter()
        .take(cfg.max_lines)
        .map(|(name, width, value, sig_idx)| {
            let value = fmt_val(&value, sig_idx, width, &radix_map);
            (name, width, value)
        })
        .collect();

    Ok(StuckResult {
        analyzed: matched.len(),
        filter: cfg.find_stuck.clone().filter(|f| !f.is_empty()),
        stuck: count,
        rows,
        truncated: count > cfg.max_lines,
        limit: cfg.max_lines,
        duration: duration_str,
    })
}

/// Run find-stuck query from cache.
pub fn find_stuck_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let mut diagnostics = Diagnostics::default();
    let result = stuck_result(cache, cfg, &mut diagnostics);
    print_text_or_exit(&diagnostics, result);
}
