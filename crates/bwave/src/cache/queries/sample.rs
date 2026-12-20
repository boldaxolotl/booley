use std::borrow::Cow;
use std::io::{self, BufWriter, Write};

use crate::format::{values_match, TriggerMode};
use crate::ExtractConfig;

use super::super::config::resolve_query_config;
use super::super::diagnostics::{no_signal_match, Diagnostics, QueryError};
use super::super::grid::{
    edge_on_multi_bit_only, multi_bit_edge_note, run_count, sampled_event_runs, sampled_value,
    union_cycle_runs, value_at_tick,
};
use super::super::render::{print_text_or_exit, TextResult};
use super::super::streams::{resolve_stream_radix_map, resolve_streams, stored_scope_prefix};
use super::super::{ColumnCache, SignalStream, SyncGrid, VirtualBank};

/// A `sample` query's result.
pub(in crate::cache) struct SampleResult {
    /// The common scope of the stored watched signals without its trailing
    /// `.`; empty for none.
    scope: String,
    /// Trigger signals after alias deduplication.
    triggers: usize,
    /// Watched rows in order, at most `limit`: trigger tick label (cycle in
    /// sync mode), display name, formatted value.
    rows: Vec<(String, String, String)>,
    /// A trigger event had a row beyond `limit`.
    truncated: bool,
    limit: usize,
    /// Trigger events counted, including the one whose rows the limit cut.
    events: u64,
    /// `--count`: `events` goes to stdout instead of the event line.
    count_only: bool,
    /// The multi-bit edge note, without its `# `.
    edge_note: Option<String>,
}

impl TextResult for SampleResult {
    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()> {
        // Every stderr line is buffered, written after stdout, and its failure
        // ignored. A `BufWriter` flushes before a fragment that does not fit,
        // so preformatting a line would move bytes across stdout when both
        // share one stream.
        let mut quiet = BufWriter::new(err);
        if !self.scope.is_empty() {
            let _ = writeln!(quiet, "# scope: {}", self.scope);
        }
        let _ = writeln!(quiet, "# sample: {} trigger signal(s)", self.triggers);
        let mut written = Ok(());
        for (time_label, name, value) in &self.rows {
            written = written.and(writeln!(out, "{} {} {}", time_label, name, value));
        }
        if self.truncated {
            let _ = writeln!(
                quiet,
                "# WARNING: limit ({}) reached, output truncated",
                self.limit
            );
        }
        if self.count_only {
            written = written.and(writeln!(out, "{}", self.events));
        } else {
            let _ = writeln!(quiet, "# {} trigger events", self.events);
        }
        if let Some(note) = &self.edge_note {
            let _ = writeln!(quiet, "# {}", note);
        }
        written = written.and(out.flush());
        let _ = quiet.flush();
        written
    }
}

/// Run sample-at query from cache.
pub fn sample_at_from_cache(cache: &ColumnCache, cfg: &ExtractConfig) {
    let Some(trigger) = cfg.sample_at_pattern.as_deref() else {
        return;
    };
    let mut diagnostics = Diagnostics::default();
    let result = sample_result(cache, cfg, trigger, &mut diagnostics);
    print_text_or_exit(&diagnostics, result);
}

/// Sample the watched signals at each tick where `trigger` fires, without
/// terminal I/O: the stderr lines that precede the result go to `diagnostics`.
pub(in crate::cache) fn sample_result(
    cache: &ColumnCache,
    original: &ExtractConfig,
    trigger: &str,
    diagnostics: &mut Diagnostics,
) -> Result<SampleResult, QueryError> {
    let cfg = &resolve_query_config(cache, original, diagnostics)?;
    let sa_value = cfg.sample_at_value.as_deref().unwrap_or("");

    let bank = VirtualBank::try_new(cache, cfg)?;
    let trigger_patterns = [trigger.to_string()];
    let mut triggers = resolve_streams(cache, &bank, &trigger_patterns, diagnostics)?.streams;
    let mut trigger_groups = std::collections::HashSet::new();
    triggers.retain(|stream| match stream.stored_index() {
        Some(idx) => trigger_groups.insert(cache.signals[idx].group_id),
        None => true,
    });
    let watched = resolve_streams(cache, &bank, &cfg.patterns, diagnostics)?.streams;

    if triggers.is_empty() {
        // A total miss, so it exits 2 like the watched-signal miss.
        return Err(QueryError::InvalidInput(format!(
            "--sample: no signals match trigger pattern '{trigger}'"
        )));
    }

    if !cfg.count_only && watched.is_empty() {
        return Err(no_signal_match(&cfg.patterns, cache));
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
    let (radix_map, _) = resolve_stream_radix_map(cache, &watched, cfg, diagnostics);
    let prefix = stored_scope_prefix(&watched);

    let mut rows = Vec::new();
    let mut truncated = false;
    let mut events = compressed_sample_count.unwrap_or(0u64);

    'samples: for &trigger_tick in &trigger_ticks {
        events += 1;
        if cfg.count_only {
            continue;
        }

        let time_label = trigger_tick.to_string();

        for (stream, transitions) in watched.iter().zip(&watched_transitions) {
            if rows.len() >= cfg.max_lines {
                truncated = true;
                break 'samples;
            }
            let val = read(transitions, trigger_tick);
            rows.push((
                time_label.clone(),
                stream.display_name(&prefix).to_string(),
                stream.format_value(&val, &radix_map),
            ));
        }
    }

    Ok(SampleResult {
        scope: prefix.strip_suffix('.').unwrap_or(&prefix).to_string(),
        triggers: triggers.len(),
        rows,
        truncated,
        limit: cfg.max_lines,
        events,
        count_only: cfg.count_only,
        edge_note: edge_on_multi_bit_only(&triggers, mode)
            .then(|| multi_bit_edge_note("sample", trigger, sa_value)),
    })
}
