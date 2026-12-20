use std::collections::HashMap;

use crate::reset::{Deassertion, ResetReport};
use crate::signal::compile_patterns;
use crate::virtual_signal::resolve_virtual_definitions;
use crate::ExtractConfig;

use super::diagnostics::{explicit_glob, report_or_exit, Diagnostics, QueryError, Shown};
use super::grid::{cycle_base, sampled_cycle_window, window_outside_trace};
use super::{tick_to_cycle, ColumnCache, SyncGrid};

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
) -> Result<Vec<String>, QueryError> {
    let mut warnings = Vec::new();
    // Alias analysis reports no selection misses, so its lines are dropped.
    let rows = cache
        .select_signals(patterns, &[], &mut Diagnostics::default())?
        .stored;
    for pattern in patterns.iter().filter(|p| explicit_glob(p)) {
        let matchers = compile_patterns(std::slice::from_ref(pattern), cache.scope_prefix())
            .map_err(QueryError::BadPattern)?;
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
    Ok(warnings)
}

/// Shared advisory metadata: analysis never changes a query's chosen mode.
pub fn clock_query_config(cache: &ColumnCache, original: &ExtractConfig) -> ExtractConfig {
    let mut diagnostics = Diagnostics::default();
    let cfg = resolve_clock_config(cache, original, &mut diagnostics);
    diagnostics.print(cfg.json_format);
    cfg
}

/// `clock_query_config` with its stderr lines collected.
pub(super) fn resolve_clock_config(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> ExtractConfig {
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
        diagnostics.push(Shown::Text, warning.clone());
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
        if cfg.diff_points.is_some() {
            for r in &cfg.clock_stopped {
                let line = format!("# clk stopped {}:{}", r.from_cycle, r.to_cycle);
                diagnostics.push(Shown::Text, line);
            }
        }
        if cfg.find_pattern.is_some() || cfg.sample_at_pattern.is_some() {
            for r in &cfg.clock_stopped {
                let line = format!(
                    "# clk stopped {}:{}{}",
                    r.from_cycle,
                    r.to_cycle,
                    if cfg.include_stopped {
                        " (included in level matching)"
                    } else {
                        " (excluded from level matching)"
                    }
                );
                diagnostics.push(Shown::Text, line);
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

pub(super) fn query_config(cache: &ColumnCache, original: &ExtractConfig) -> ExtractConfig {
    let mut diagnostics = Diagnostics::default();
    let result = resolve_query_config(cache, original, &mut diagnostics);
    report_or_exit(&diagnostics, original.json_format, result)
}

/// `query_config` without side effects: the stderr lines go to `diagnostics`
/// and a bad glob is returned, after the lines that precede it.
pub(super) fn resolve_query_config(
    cache: &ColumnCache,
    original: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> Result<ExtractConfig, QueryError> {
    let mut cfg = resolve_clock_config(cache, original, diagnostics);
    if let Some(text) = window_outside_trace(cache, &cfg) {
        diagnostics.push(Shown::Text, format!("# WARNING: {text}"));
        cfg.warnings = crate::output::merge_warnings(cfg.warnings, &[text]);
    }
    if !cfg.async_mode && cache.clock_period_ticks == 0 {
        // The finding's detail names the next step; `resolve_clock_config`
        // skips it so this is the only warning for it.
        let detail = cfg
            .clock_regularity
            .iter()
            .flat_map(|v| &v.findings)
            .find(|f| f.reason == "insufficient_edges");
        if let Some(detail) = detail {
            let text = format!("no usable clock: {}", detail.detail);
            diagnostics.push(Shown::Text, format!("# WARNING: {text}"));
            cfg.warnings = crate::output::merge_warnings(cfg.warnings, &[text]);
        }
    }
    if !cfg.async_mode {
        let report = reset_report(cache, cfg.with_reset);
        diagnostics.push(Shown::Text, report.text());
        cfg.reset_report = Some(report);
    }
    let mut budget = AliasBudget::default();
    let mut warnings = if cfg.explicit_selectors {
        alias_warnings(cache, &cfg.patterns, false, &mut budget)?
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
    warnings.extend(alias_warnings(cache, &event_patterns, true, &mut budget)?);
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
    for warning in &warnings {
        diagnostics.push(Shown::Text, warning.clone());
    }
    cfg.warnings = crate::output::merge_warnings(cfg.warnings, &warnings);
    let fit = literal_fit_warnings(cache, &cfg)?;
    for warning in &fit {
        diagnostics.push(Shown::Text, format!("# WARNING: {warning}"));
    }
    cfg.warnings = crate::output::merge_warnings(cfg.warnings, &fit);
    Ok(cfg)
}

/// Warnings for value literals that overflow their width prefix or cannot
/// fit the signals they are compared with, then the `--virtual` comparison
/// warnings. Virtual Signals targeted by a pattern count as 1-bit.
fn literal_fit_warnings(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
) -> Result<Vec<String>, QueryError> {
    let stored = &cache.signals[..cache.stored];
    let signal_names: Vec<String> = stored.iter().map(|s| s.name.clone()).collect();
    let signal_widths: Vec<u32> = stored.iter().map(|s| s.width).collect();
    // A bad definition is rejected, with exit code 2, where `VirtualBank` is built.
    let resolved = resolve_virtual_definitions(&cfg.virtual_defs, &signal_names, &signal_widths)
        .unwrap_or_default();
    let virtual_names: Vec<String> = resolved.iter().map(|v| v.name.clone()).collect();
    let mut warnings = Vec::new();
    for (patterns, literal) in &cfg.value_literals {
        let Some(bits) = literal.bits() else {
            continue;
        };
        let selection =
            cache.select_signals(patterns, &virtual_names, &mut Diagnostics::default())?;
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
    Ok(warnings)
}

pub(super) fn query_reset_deassert_tick(cache: &ColumnCache, cfg: &ExtractConfig) -> Option<u64> {
    if !cfg.with_reset && !cfg.async_mode {
        cache.reset_deassert_tick()
    } else {
        None
    }
}
