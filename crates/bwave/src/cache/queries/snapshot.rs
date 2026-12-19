use std::io::{self, BufWriter, Write};

use crate::ExtractConfig;

use super::super::config::query_config;
use super::super::diagnostics::{
    beyond_range_message, emit_query_json, record_limit, sync_range_hint,
};
use super::super::streams::{build_radix_map_for_streams, stored_scope_prefix};
use super::super::{
    evaluate_streams_at_tick, exit_no_signal_match, select_streams, ColumnCache, SyncGrid,
    VirtualBank,
};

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
