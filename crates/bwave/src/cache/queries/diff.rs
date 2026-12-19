use std::io::{self, BufWriter, Write};

use rayon::prelude::*;

use crate::ExtractConfig;

use super::super::config::query_config;
use super::super::diagnostics::limit_warning;
use super::super::streams::{build_radix_map, fmt_val};
use super::super::{exit_no_signal_match, ColumnCache, SyncGrid};

/// Convert a user-facing time value to a simulation tick.
/// In sync mode (is_cycle=true, clock present): time is a cycle number.
/// In async mode or no-clock fallback, native resolved points are raw ticks;
/// direct library points without string-token provenance retain nanoseconds.
/// Returns None if the time is out of simulation range, else the target
/// tick and the tick read there (`None` when nothing precedes the read).
pub(in crate::cache) fn resolve_time_to_tick(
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
