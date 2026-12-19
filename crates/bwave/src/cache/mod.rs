//! Query layer over the FST waveform store.
//!
//! `ColumnCache` presents header metadata (sim range, timescale, clock
//! table) plus transition-read primitives, and the ten `*_from_cache`
//! query functions implement the CLI's query surface on top of them. The
//! on-disk format is plain FST (see `crate::fst`); this module holds no
//! format knowledge of its own — it replaced the retired `.bwave` columnar
//! format, whose writer/reader lived here through v0.2.

mod config;
mod diagnostics;
mod grid;
mod queries;
mod render;
mod store;
mod streams;
#[cfg(test)]
mod tests;

pub use config::{clock_query_config, reset_report};
pub use diagnostics::no_signals_in_store_message;
pub use grid::resolve_time_token;
pub use queries::{
    diff_from_cache, distance_from_cache, find_stuck_from_cache, find_value_from_cache,
    list_signals_from_cache, sample_at_from_cache, snapshot_from_cache, stats_from_cache,
    trace_from_cache, wave_from_cache, CacheStatsEntry,
};
pub use store::{CachedSignal, ClockEntry, ColumnCache};
pub use streams::VirtualEntry;

pub(crate) use diagnostics::exit_no_signal_match;
pub(crate) use grid::{tick_to_cycle, EventCollect, SyncGrid};
pub(crate) use store::minimal_xz;
pub(crate) use streams::{
    evaluate_streams_at_tick, select_streams, select_target_streams, value_in_window, SignalStream,
    VirtualBank,
};
// Preserves the pre-split `crate::cache::StreamSelection` crate-internal
// re-export alongside `select_streams`; rustc `-D warnings` otherwise flags
// a `pub(crate) use` whose type name is only named inside `streams.rs`.
#[allow(unused_imports)]
pub(crate) use streams::StreamSelection;
