use std::io::{self, BufWriter, Write};

use crate::format::values_match;
use crate::ExtractConfig;

use super::super::config::{query_config, query_reset_deassert_tick};
use super::super::diagnostics::record_limit;
use super::super::streams::{build_radix_map, fmt_val};
use super::super::{exit_no_signal_match, ColumnCache};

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
