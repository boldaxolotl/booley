use std::collections::HashMap;

use rayon::prelude::*;

use crate::format::{format_value_with_radix, Radix};
use crate::signal::{compile_patterns, match_signal};
use crate::ExtractConfig;

use super::diagnostics::{exit_with, explicit_glob, Diagnostics, QueryError, Shown};
use super::ColumnCache;

use std::borrow::Cow;
use std::sync::OnceLock;

use crate::virtual_signal::{
    build_virtual_transitions, evaluate_virtual_values, resolve_virtual_definitions,
    ResolvedVirtual, VirtualValue,
};

/// A virtual signal entry, with pre-built transitions.
pub struct VirtualEntry {
    pub name: String,
    pub transitions: Vec<(u64, String)>,
}

fn resolve_virtuals(
    cache: &ColumnCache,
    cfg: &ExtractConfig,
) -> Result<Vec<ResolvedVirtual>, QueryError> {
    let stored = &cache.signals[..cache.stored];
    let signal_names: Vec<String> = stored.iter().map(|s| s.name.clone()).collect();
    let signal_widths: Vec<u32> = stored.iter().map(|s| s.width).collect();
    resolve_virtual_definitions(&cfg.virtual_defs, &signal_names, &signal_widths).map_err(|error| {
        QueryError::BadVirtual {
            definition: error.definition,
            message: error.message,
        }
    })
}

fn build_virtual_entries(cache: &ColumnCache, resolved: &[ResolvedVirtual]) -> Vec<VirtualEntry> {
    let mut prior_transitions: Vec<Vec<(u64, String)>> = Vec::new();
    let mut entries: Vec<VirtualEntry> = Vec::new();

    // Lazily load only signal columns referenced by virtual expressions. The
    // old eager path decoded every signal in large traces for a two-signal
    // predicate, making simple virtual finds tens of seconds slower.
    let mut real_transitions: Vec<Vec<(u64, String)>> = vec![Vec::new(); cache.signals.len()];
    let mut loaded_real_signals = std::collections::HashSet::new();

    for resolved_entry in resolved {
        for idx in resolved_entry.referenced_signal_indices() {
            if loaded_real_signals.insert(idx) {
                real_transitions[idx] = cache.read_transitions(idx);
            }
        }

        let transitions = build_virtual_transitions(
            resolved_entry,
            &prior_transitions,
            &real_transitions,
            0,
            cache.sim_end_tick,
        );

        prior_transitions.push(transitions.clone());
        entries.push(VirtualEntry {
            name: resolved_entry.name.clone(),
            transitions,
        });
    }

    entries
}

/// Query-scoped store for resolved virtual signals.
///
/// Validates `--virtual` definitions eagerly (so an invalid expression is
/// reported before any query output) while deferring full transition materialization
/// until a stream-based traversal actually requests transitions.
pub(crate) struct VirtualBank {
    resolved: Vec<ResolvedVirtual>,
    names: Vec<String>,
    pub(super) entries: OnceLock<Vec<VirtualEntry>>,
}

impl VirtualBank {
    /// `try_new`, exiting 2 on a bad definition.
    pub(crate) fn new(cache: &ColumnCache, cfg: &ExtractConfig) -> Self {
        Self::try_new(cache, cfg).unwrap_or_else(|error| exit_with(&error))
    }

    /// `new` without exiting: a bad definition is returned.
    pub(super) fn try_new(cache: &ColumnCache, cfg: &ExtractConfig) -> Result<Self, QueryError> {
        if cfg.virtual_defs.is_empty() {
            return Ok(Self {
                resolved: Vec::new(),
                names: Vec::new(),
                entries: OnceLock::new(),
            });
        }
        let resolved = resolve_virtuals(cache, cfg)?;
        let names = resolved.iter().map(|v| v.name.clone()).collect();
        Ok(Self {
            resolved,
            names,
            entries: OnceLock::new(),
        })
    }

    pub(crate) fn names(&self) -> &[String] {
        &self.names
    }

    pub(crate) fn len(&self) -> usize {
        self.resolved.len()
    }

    pub(crate) fn ensure_materialized(&self, cache: &ColumnCache) -> &[VirtualEntry] {
        self.entries
            .get_or_init(|| build_virtual_entries(cache, &self.resolved))
    }

    pub(crate) fn referenced_signal_indices(&self) -> Vec<usize> {
        let mut referenced = std::collections::BTreeSet::new();
        for entry in &self.resolved {
            referenced.extend(entry.referenced_signal_indices());
        }
        referenced.into_iter().collect()
    }

    pub(crate) fn evaluate_at_tick_from_reads(
        &self,
        cache: &ColumnCache,
        tick: u64,
    ) -> Vec<VirtualValue> {
        let referenced = self.referenced_signal_indices();
        let real_values: HashMap<usize, String> = referenced
            .into_iter()
            .map(|idx| (idx, cache.value_at_tick_direct(idx, tick)))
            .collect();
        evaluate_virtual_values(&self.resolved, &|idx| real_values[&idx].clone())
    }
}

#[derive(Clone, Copy)]
enum StreamSource<'a> {
    Stored(usize),
    Virtual { bank: &'a VirtualBank, index: usize },
}

/// Unified read interface over stored cache signals and virtual signals.
#[derive(Clone, Copy)]
pub(crate) struct SignalStream<'a> {
    cache: &'a ColumnCache,
    source: StreamSource<'a>,
}

impl<'a> SignalStream<'a> {
    pub(crate) fn stored(cache: &'a ColumnCache, sig_idx: usize) -> Self {
        Self {
            cache,
            source: StreamSource::Stored(sig_idx),
        }
    }

    pub(crate) fn virtual_signal(
        cache: &'a ColumnCache,
        bank: &'a VirtualBank,
        index: usize,
    ) -> Self {
        Self {
            cache,
            source: StreamSource::Virtual { bank, index },
        }
    }

    pub(crate) fn name(&self) -> &'a str {
        match self.source {
            StreamSource::Stored(idx) => &self.cache.signals[idx].name,
            StreamSource::Virtual { bank, index } => &bank.names[index],
        }
    }

    pub(crate) fn display_name(&self, prefix: &str) -> &'a str {
        match self.source {
            StreamSource::Stored(idx) => {
                let name = self.cache.signals[idx].name.as_str();
                if !prefix.is_empty() {
                    name.strip_prefix(prefix).unwrap_or(name)
                } else {
                    name
                }
            }
            StreamSource::Virtual { bank, index } => &bank.names[index],
        }
    }

    pub(crate) fn width(&self) -> u32 {
        match self.source {
            StreamSource::Stored(idx) => self.cache.signals[idx].width,
            StreamSource::Virtual { .. } => 1,
        }
    }

    pub(crate) fn initial_value(&self) -> &'static str {
        match self.source {
            StreamSource::Stored(_) => "x",
            StreamSource::Virtual { .. } => "0",
        }
    }

    pub(crate) fn stored_index(&self) -> Option<usize> {
        match self.source {
            StreamSource::Stored(idx) => Some(idx),
            StreamSource::Virtual { .. } => None,
        }
    }

    pub(crate) fn is_virtual(&self) -> bool {
        matches!(self.source, StreamSource::Virtual { .. })
    }

    pub(crate) fn is_clock_group(&self, clock_group_id: Option<u64>) -> bool {
        match self.source {
            StreamSource::Stored(idx) => clock_group_id == Some(self.cache.signals[idx].group_id),
            StreamSource::Virtual { .. } => false,
        }
    }

    pub(crate) fn format_value(&self, val: &str, radix_map: &HashMap<usize, Radix>) -> String {
        match self.source {
            StreamSource::Stored(idx) => {
                fmt_val(val, idx, self.cache.signals[idx].width, radix_map)
            }
            StreamSource::Virtual { .. } => val.to_string(),
        }
    }

    pub(crate) fn transitions(&self) -> Cow<'a, [(u64, String)]> {
        match self.source {
            StreamSource::Stored(idx) => Cow::Owned(self.cache.read_transitions(idx)),
            StreamSource::Virtual { bank, index } => {
                Cow::Borrowed(&bank.ensure_materialized(self.cache)[index].transitions)
            }
        }
    }

    pub(crate) fn read_range(
        &self,
        tick_min: u64,
        tick_max: u64,
    ) -> (Option<String>, Vec<(u64, String)>) {
        match self.source {
            StreamSource::Stored(idx) => self.cache.read_transitions_range(idx, tick_min, tick_max),
            StreamSource::Virtual { bank, index } => crate::fst::split_window(
                &bank.ensure_materialized(self.cache)[index].transitions,
                tick_min,
                tick_max,
            ),
        }
    }
}

pub(crate) struct StreamSelection<'a> {
    pub(crate) streams: Vec<SignalStream<'a>>,
    pub(crate) warnings: Vec<String>,
}

pub(crate) fn select_streams<'a>(
    cache: &'a ColumnCache,
    bank: &'a VirtualBank,
    patterns: &[String],
    report: bool,
) -> StreamSelection<'a> {
    let mut diagnostics = Diagnostics::default();
    let result = resolve_streams(cache, bank, patterns, &mut diagnostics);
    if report {
        // Selection lines are all shown in both modes.
        diagnostics.print(false);
    }
    result.unwrap_or_else(|error| exit_with(&error))
}

/// `select_streams` without I/O: its lines go to `diagnostics`.
pub(super) fn resolve_streams<'a>(
    cache: &'a ColumnCache,
    bank: &'a VirtualBank,
    patterns: &[String],
    diagnostics: &mut Diagnostics,
) -> Result<StreamSelection<'a>, QueryError> {
    let selection = cache.select_signals(patterns, bank.names(), diagnostics)?;
    let mut streams = Vec::with_capacity(selection.stored.len() + selection.extra.len());
    streams.extend(
        selection
            .stored
            .into_iter()
            .map(|idx| SignalStream::stored(cache, idx)),
    );
    streams.extend(
        selection
            .extra
            .into_iter()
            .map(|idx| SignalStream::virtual_signal(cache, bank, idx)),
    );
    Ok(StreamSelection {
        streams,
        warnings: selection.warnings,
    })
}

pub(crate) fn select_target_streams<'a>(
    cache: &'a ColumnCache,
    bank: &'a VirtualBank,
    pattern: &str,
) -> Vec<SignalStream<'a>> {
    let matchers = match compile_patterns(&[pattern.to_string()], cache.scope_prefix()) {
        Ok(m) => m,
        Err(error) => {
            eprintln!("ERROR: {error}");
            std::process::exit(2);
        }
    };
    let mut seen = std::collections::HashSet::new();
    let mut streams: Vec<SignalStream<'a>> = cache
        .signals
        .iter()
        .enumerate()
        .filter(|(_, s)| s.matches(&matchers))
        .filter(|(_, s)| seen.insert(s.group_id))
        .map(|(idx, _)| SignalStream::stored(cache, idx))
        .collect();
    streams.extend(
        bank.names()
            .iter()
            .enumerate()
            .filter(|(_, name)| match_signal(name, &matchers))
            .map(|(idx, _)| SignalStream::virtual_signal(cache, bank, idx)),
    );
    streams
}

pub(super) fn stored_scope_prefix(streams: &[SignalStream<'_>]) -> String {
    let all_names: Vec<String> = streams
        .iter()
        .filter(|stream| !stream.is_virtual())
        .map(|stream| stream.name().to_string())
        .collect();
    crate::signal::common_scope_prefix(&all_names)
}

pub(super) fn build_radix_map_for_streams(
    cache: &ColumnCache,
    streams: &[SignalStream<'_>],
    cfg: &ExtractConfig,
) -> (HashMap<usize, Radix>, Vec<String>) {
    let mut diagnostics = Diagnostics::default();
    let resolved = resolve_stream_radix_map(cache, streams, cfg, &mut diagnostics);
    diagnostics.print(cfg.json_format);
    resolved
}

/// `resolve_radix_map` over the stored signals among `streams`.
pub(super) fn resolve_stream_radix_map(
    cache: &ColumnCache,
    streams: &[SignalStream<'_>],
    cfg: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> (HashMap<usize, Radix>, Vec<String>) {
    let stored: Vec<usize> = streams
        .iter()
        .filter_map(SignalStream::stored_index)
        .collect();
    resolve_radix_map(cache, &stored, cfg, diagnostics)
}

pub(super) fn prefetch_streams(cache: &ColumnCache, streams: &[SignalStream<'_>], tick_max: u64) {
    let stored: Vec<usize> = streams
        .iter()
        .filter_map(SignalStream::stored_index)
        .collect();
    cache.prefetch_window(&stored, tick_max);
}

pub(crate) fn evaluate_streams_at_tick(
    cache: &ColumnCache,
    streams: &[SignalStream<'_>],
    target_tick: u64,
    sample_tick: Option<u64>,
) -> Vec<String> {
    let Some(tick) = sample_tick else {
        return vec!["x".to_string(); streams.len()];
    };
    let mut virtual_bank: Option<&VirtualBank> = None;
    let mut prefetch_indices: Vec<usize> = Vec::new();
    for stream in streams {
        assert!(
            std::ptr::eq(stream.cache, cache),
            "evaluate_streams_at_tick received a SignalStream from a different ColumnCache"
        );
        match stream.source {
            StreamSource::Stored(idx) => prefetch_indices.push(idx),
            StreamSource::Virtual { bank, .. } => {
                if let Some(existing) = virtual_bank {
                    assert!(
                        std::ptr::eq(existing, bank),
                        "evaluate_streams_at_tick received virtual streams from different VirtualBanks"
                    );
                } else {
                    virtual_bank = Some(bank);
                }
            }
        }
    }
    if let Some(bank) = virtual_bank {
        prefetch_indices.extend(bank.referenced_signal_indices());
        prefetch_indices.sort_unstable();
        prefetch_indices.dedup();
    }
    cache.prefetch_window(&prefetch_indices, target_tick.max(tick));
    let virtual_values = virtual_bank
        .map(|bank| bank.evaluate_at_tick_from_reads(cache, tick))
        .unwrap_or_default();
    streams
        .par_iter()
        .map(|stream| match stream.source {
            StreamSource::Stored(idx) => cache.value_at_tick_direct(idx, tick),
            StreamSource::Virtual { index, .. } => virtual_values[index].value.clone(),
        })
        .collect()
}

pub(crate) fn value_in_window<'a>(
    before: Option<&'a str>,
    transitions: &'a [(u64, String)],
    tick: u64,
    default_initial: &'a str,
) -> &'a str {
    let end = transitions.partition_point(|(t, _)| *t <= tick);
    if end == 0 {
        before.unwrap_or(default_initial)
    } else {
        &transitions[end - 1].1
    }
}

/// `resolve_radix_map` with its collision lines printed to stderr.
pub(super) fn build_radix_map(
    cache: &ColumnCache,
    matched: &[usize],
    cfg: &ExtractConfig,
) -> (HashMap<usize, Radix>, Vec<String>) {
    let mut diagnostics = Diagnostics::default();
    let resolved = resolve_radix_map(cache, matched, cfg, &mut diagnostics);
    diagnostics.print(cfg.json_format);
    resolved
}

/// Build a radix map: signal_index → Radix, from cfg.signal_radixes.
/// Each (pattern, radix) in signal_radixes is matched against signal names.
///
/// When the same signal index is matched by multiple `-s` patterns that
/// request *different* radixes (e.g. `-s "foo%h" -s "foo%d"`), only the last
/// radix is recorded — we can't emit the same signal twice in one snapshot
/// row. The collision is collected in `diagnostics`, shown in both modes, and
/// returned as a JSON warning, so users notice; otherwise the extra `-s` flags
/// would silently disappear and look like the radix syntax was broken.
pub(super) fn resolve_radix_map(
    cache: &ColumnCache,
    matched: &[usize],
    cfg: &ExtractConfig,
    diagnostics: &mut Diagnostics,
) -> (HashMap<usize, Radix>, Vec<String>) {
    let mut map = HashMap::new();
    let mut warnings = Vec::new();
    if cfg.signal_radixes.is_empty() {
        return (map, warnings);
    }
    // Track explicit radix requests so collisions include an explicit Hex.
    let mut requested: HashMap<usize, Vec<Radix>> = HashMap::new();
    let exact_matchers: Vec<_> = cfg
        .patterns
        .iter()
        .filter(|p| !explicit_glob(p))
        .flat_map(|p| {
            compile_patterns(std::slice::from_ref(p), cache.scope_prefix()).unwrap_or_default()
        })
        .collect();
    let retained_exact: std::collections::HashSet<usize> = matched
        .iter()
        .copied()
        .filter(|&idx| cache.signals[idx].matches(&exact_matchers))
        .collect();
    for (pat, radix) in &cfg.signal_radixes {
        if let Ok(matchers) = compile_patterns(&[pat.clone()], cache.scope_prefix()) {
            let selected_groups: std::collections::HashSet<u64> = cache
                .signals
                .iter()
                .filter(|s| s.matches(&matchers))
                .map(|s| s.group_id)
                .collect();
            for &idx in matched {
                let signal = &cache.signals[idx];
                let matches = signal.matches(&matchers);
                if (matches && !explicit_glob(pat))
                    || (explicit_glob(pat)
                        && !retained_exact.contains(&idx)
                        && selected_groups.contains(&signal.group_id))
                {
                    requested.entry(idx).or_default().push(*radix);
                    map.insert(idx, *radix);
                }
            }
        }
    }
    // Warn on collisions — multiple distinct radixes for the same signal.
    for (&idx, rads) in &requested {
        // Radix doesn't implement Hash, but the variant set is tiny — just
        // dedup by equality.
        let mut distinct: Vec<Radix> = Vec::new();
        for r in rads {
            if !distinct.contains(r) {
                distinct.push(*r);
            }
        }
        if distinct.len() > 1 {
            let warning = format!(
                "signal '{}' matched by multiple -s patterns with different radixes ({:?}); using last: {:?}",
                cache.signals[idx].name, distinct,
                map.get(&idx).copied().unwrap_or(Radix::Hex),
            );
            diagnostics.push(Shown::Both, format!("# WARNING: {warning}"));
            warnings.push(warning);
        }
    }
    (map, warnings)
}

/// Format a value for display, applying per-signal radix if set.
pub(super) fn fmt_val(
    val: &str,
    sig_idx: usize,
    width: u32,
    radix_map: &HashMap<usize, Radix>,
) -> String {
    match radix_map.get(&sig_idx) {
        Some(&radix) => format_value_with_radix(val, width, radix),
        None => val.to_string(),
    }
}
