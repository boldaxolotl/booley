//! bwave — Booley Wave signal database CLI.
//! Build FST waveform stores from VCD streams and query them.
//!
//! v0.2 surface: clap subcommands. No bare-invocation fallback — every query
//! routes through an explicit subcommand (`bwave signal foo.fst -s sig`,
//! `bwave wave foo.fst -t 100:200`, …). Narrative and per-command help
//! moved to embedded docs (`bwave docs`) in Phase 3.

use std::ffi::OsString;
use std::fs::File;
use std::io::{self, BufReader, Write};
use std::path::Path;
use std::process;

#[cfg(unix)]
use std::os::fd::AsRawFd;
#[cfg(unix)]
use std::os::unix::fs::FileTypeExt;

use clap::{Args, CommandFactory, FromArgMatches, Parser, Subcommand, ValueEnum};

mod gui;
mod markers;
mod registered_trace;
mod time_args;
mod trace_discovery;
mod trace_registration;

use bwave::cache::{
    diff_from_cache, distance_from_cache, find_stuck_from_cache, find_value_from_cache,
    list_signals_from_cache, sample_at_from_cache, snapshot_from_cache, stats_from_cache,
    trace_from_cache, wave_from_cache, ColumnCache,
};
use bwave::format::{
    parse_radix_suffix, parse_verilog_literal, TimeToken, TriggerMode, VerilogLiteral,
};
use bwave::parser::try_parse_header;
use bwave::ExtractConfig;

// ===================================================================
//   CLI surface
// ===================================================================

#[derive(Parser, Debug)]
#[command(
    name = "bwave",
    version,
    about = "Query FST waveform stores built from VCD traces",
    long_about = include_str!("../docs/public/intro.md"),
)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand, Debug)]
enum Command {
    /// Build an FST waveform store from VCD input
    #[command(long_about = include_str!("../docs/public/commands/build.md"))]
    Build(BuildArgs),
    /// List matching signal names (no values)
    #[command(long_about = include_str!("../docs/public/commands/list.md"))]
    List(ListArgs),
    /// Cycle-by-cycle signal trace (default query mode)
    #[command(long_about = include_str!("../docs/public/commands/signal.md"))]
    Signal(SignalArgs),
    /// Horizontal waveform table (rows=signals, cols=cycles)
    #[command(long_about = include_str!("../docs/public/commands/wave.md"))]
    Wave(WaveArgs),
    /// Internal Dashboard engine command (not part of the public surface):
    /// every change of exact signals in a tick window, thinned to columns.
    #[command(hide = true)]
    Window(WindowArgs),
    /// Internal Booley command (not part of the public surface): print a
    /// store's structural verdict.
    #[command(hide = true)]
    Inspect(InspectArgs),
    /// Internal Dashboard engine command (not part of the public surface): the
    /// next or previous change of one exact signal relative to a tick.
    #[command(hide = true)]
    Seek(SeekArgs),
    /// Internal Dashboard engine command (not part of the public surface):
    /// persistent JSON-lines query server over stdio.
    #[command(hide = true)]
    Serve,
    /// Snapshot all signals at a single time point
    #[command(long_about = include_str!("../docs/public/commands/value.md"))]
    Value(ValueArgs),
    /// Find cycles where PATTERN equals VALUE
    #[command(long_about = include_str!("../docs/public/commands/find.md"))]
    Find(FindArgs),
    /// Snapshot signals each time TRIGGER matches VALUE
    #[command(long_about = include_str!("../docs/public/commands/sample.md"))]
    Sample(SampleArgs),
    /// Compare signal values between two time points
    #[command(long_about = include_str!("../docs/public/commands/diff.md"))]
    Diff(DiffArgs),
    /// Measure time between events (same-signal or two-event A→B)
    #[command(long_about = include_str!("../docs/public/commands/distance.md"))]
    Distance(DistanceArgs),
    /// Per-signal transition counts and time-in-state
    #[command(long_about = include_str!("../docs/public/commands/stats.md"))]
    Stats(StatsArgs),
    /// Clock-grid verdict and trace metadata without walking data signals
    Overview(OverviewArgs),
    /// Find signals stuck at a constant value
    #[command(long_about = include_str!("../docs/public/commands/stuck.md"))]
    Stuck(StuckArgs),
    /// Register a trace file or sim directory under an alias as a session
    Register(RegisterArgs),
    /// Set, list, or delete named cycles on a session
    #[command(after_help = MARKERS_EXAMPLES)]
    Markers(MarkersArgs),
    /// Build a scoped Waveform Viewer URL for Booley UI's preview panel
    #[command(disable_help_flag = true)]
    Gui(GuiArgs),
    /// Print the JSON Schema describing `--format json` envelopes
    Schema,
    /// Browse embedded narrative documentation
    Docs(DocsArgs),
    /// Print the agent skill markdown to stdout
    Skill,
}

#[derive(Args, Debug)]
struct DocsArgs {
    #[command(subcommand)]
    action: DocsAction,
}

#[derive(Subcommand, Debug)]
enum DocsAction {
    /// List every doc topic (relative paths, no .md extension)
    Topics,
    /// Substring-search across the corpus (case-insensitive)
    Search {
        #[arg(value_name = "QUERY")]
        query: String,
    },
    /// Print one topic to stdout
    Show {
        #[arg(value_name = "TOPIC")]
        topic: String,
    },
}

/// `list` shows a few hundred names: they fit a caller's output window.
const LIST_LIMIT_DEFAULT: usize = 400;
/// Default `--limit` of every other query.
const QUERY_LIMIT_DEFAULT: usize = 2000;
/// Largest `--limit` a query on a session (`@ALIAS` or the default entry) keeps.
const REGISTERED_LIMIT_CAP: usize = 10_000;

// -- Shared option groups -------------------------------------------

/// Global query options — flattened into every query subcommand's args.
#[derive(Args, Debug, Clone)]
struct GlobalOpts {
    /// Async mode: VCD timescale unit timestamps, every transition.
    /// Default (sync) samples at the rising clock edge per cycle.
    #[arg(long = "async")]
    async_mode: bool,

    /// Clock signal pattern for sync mode (default: auto *clk*)
    #[arg(long)]
    clock: Option<String>,

    /// Sync observation before or after the edge (default: post-edge)
    #[arg(long, value_parser = ["post-edge", "pre-edge"], conflicts_with = "async_mode")]
    sample_mode: Option<String>,

    /// Reset signal pattern for sync mode (default: auto *rst* or *reset*)
    #[arg(long)]
    reset: Option<String>,

    /// Include reset phase in output (default: skip until reset deasserts)
    #[arg(long = "with-reset")]
    with_reset: bool,

    /// Output format: "text" (default) or "json"
    #[arg(long, default_value = "text", value_parser = ["text", "json"], hide_possible_values = true)]
    format: String,

    /// Max output records/columns (default: 2000)
    #[arg(long, value_parser = positive_limit)]
    limit: Option<usize>,

    #[arg(long, hide = true, allow_hyphen_values = true)]
    wrapper_warning: Vec<String>,
}

fn positive_count(value: &str, flag: &str) -> Result<usize, String> {
    value
        .parse::<usize>()
        .ok()
        .filter(|&n| n > 0)
        .ok_or_else(|| format!("{flag} must be a positive integer"))
}

/// A plain integer too large for `usize` counts as the largest limit, so a
/// session query caps it like any other stated limit above the cap.
fn positive_limit(value: &str) -> Result<usize, String> {
    let digits = value.strip_prefix('+').unwrap_or(value);
    match value.parse::<usize>() {
        Err(error)
            if *error.kind() == std::num::IntErrorKind::PosOverflow
                && digits.bytes().all(|byte| byte.is_ascii_digit()) =>
        {
            Ok(usize::MAX)
        }
        _ => positive_count(value, "--limit"),
    }
}

fn positive_columns(value: &str) -> Result<usize, String> {
    positive_count(value, "--columns")
}

fn text_format_only(command: &str, g: &GlobalOpts) {
    if g.format == "json" {
        eprintln!("ERROR: JSON output is not implemented for {command}; use find/value/stats/list/signal/wave/distance/overview");
        process::exit(2);
    }
}

impl Default for GlobalOpts {
    fn default() -> Self {
        Self {
            async_mode: false,
            clock: None,
            sample_mode: None,
            reset: None,
            with_reset: false,
            format: "text".to_string(),
            limit: None,
            wrapper_warning: Vec::new(),
        }
    }
}

/// Options scoped to subcommands that consume virtual signals:
/// `wave`, `find`, `sample`, `distance`, `value`.
#[derive(Args, Debug, Clone, Default)]
struct VirtualOpts {
    /// Uniquely named virtual signal: boolean predicate over existing signals (repeatable).
    /// Format: "name = expr". Verilog-subset syntax: &, |, ^, ~, ==, !=, >, etc.
    #[arg(long = "virtual", action = clap::ArgAction::Append, value_name = "DEF")]
    virtual_defs: Vec<String>,
}

#[derive(Args, Debug, Clone, Default)]
struct MarkerOpts {
    /// Named wave annotation: --marker NAME TIME (repeatable)
    #[arg(long = "marker", num_args = 2, action = clap::ArgAction::Append,
          value_names = &["NAME", "TIME"])]
    markers: Vec<String>,
}

// -- Per-subcommand argument structs --------------------------------

#[derive(Args, Debug)]
struct BuildArgs {
    /// VCD input path (use --input for FIFOs; stdin if neither given)
    #[arg(value_name = "VCD_FILE")]
    vcd_file: Option<String>,

    /// Output store path (.fst)
    #[arg(
        short = 'o',
        long = "output",
        value_name = "STORE_FILE",
        required = true
    )]
    output: String,

    /// Read VCD from this path (for named pipes / FIFOs needing blocking open)
    #[arg(long = "input", value_name = "PATH", conflicts_with = "vcd_file")]
    input: Option<String>,

    /// Limit build to signals within this hierarchical scope (e.g. "tb.dut")
    #[arg(long)]
    scope: Option<String>,

    /// Hidden converter selection for diagnostics and serial-oracle checks
    #[arg(long, value_enum, default_value_t = BuildEngine::Parallel, hide = true)]
    engine: BuildEngine,

    /// Temporary total worker-budget override
    #[arg(long, hide = true)]
    jobs: Option<usize>,

    /// Temporary parser worker-count override
    #[arg(long, hide = true)]
    parse_jobs: Option<usize>,

    /// Temporary section-encoder worker-count override
    #[arg(long, hide = true)]
    encode_jobs: Option<usize>,

    /// Temporary per-signal compression worker-count override
    #[arg(long, hide = true)]
    pack_jobs: Option<usize>,

    /// Temporary timestamp-aligned chunk-size override
    #[arg(long, hide = true)]
    chunk_bytes: Option<usize>,

    /// Temporary output-section coalescing override
    #[arg(long, hide = true)]
    section_bytes: Option<usize>,
}

#[derive(Args, Debug)]
struct RegisterArgs {
    /// A built .fst store, a .vcd with --build, or a sim directory
    #[arg(value_name = "PATH")]
    file: String,

    /// Alias for @ALIAS in queries
    #[arg(long = "as", value_name = "ALIAS")]
    alias: String,

    /// Build the .fst store beside a .vcd and register that
    #[arg(long)]
    build: bool,
}

const MARKERS_EXAMPLES: &str = "\
Actions:
  set NAME CYCLE   Name a cycle: bwave markers @dut set irq_start 120
  list             Show the named cycles, earliest first: bwave markers @dut list
  delete NAME      Remove a name: bwave markers @dut delete irq_start

Without @ALIAS the last registered trace is used.";

#[derive(Args, Debug)]
struct MarkersArgs {
    /// `[@ALIAS] set NAME CYCLE`, `[@ALIAS] list`, or `[@ALIAS] delete NAME`
    #[arg(
        value_name = "ARGS",
        trailing_var_arg = true,
        allow_hyphen_values = true
    )]
    extra: Vec<String>,
}

#[derive(Args, Debug)]
struct GuiArgs {
    /// Arguments for the helper: `bwave gui --help` lists them
    #[arg(
        value_name = "ARGS",
        trailing_var_arg = true,
        allow_hyphen_values = true
    )]
    args: Vec<OsString>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, ValueEnum)]
enum BuildEngine {
    Serial,
    Parallel,
}

#[derive(Args, Debug)]
struct OverviewArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,
    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct ListArgs {
    /// Path to an FST waveform store
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Signal glob pattern (repeatable)
    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN")]
    signals: Vec<String>,

    /// List only scopes (modules), no leaf signals; text only (--tree --format json exits with code 2)
    #[arg(long)]
    tree: bool,

    /// Refuse a pattern that selects bits of a vector (set by `bwave gui`)
    #[arg(long, hide = true)]
    no_bit_slices: bool,

    /// List one scope's child scopes and signals as JSON (hidden mode)
    #[arg(long, hide = true, conflicts_with_all = ["signals", "tree", "no_bit_slices"])]
    children: bool,

    /// With --children, the full dotted scope path; the top level when absent
    #[arg(long, hide = true, requires = "children", value_name = "PATH")]
    scope: Option<String>,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct InspectArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,
}

#[derive(Args, Debug)]
struct WindowArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Exact signal name (repeatable), as `list` prints it. Append %d/%b/%h for radix.
    #[arg(short = 's', long = "signals", required = true, action = clap::ArgAction::Append,
          value_name = "NAME[%RADIX]")]
    signals: Vec<String>,

    /// Tick window START:END (Nt ticks or physical units; an open side is the trace bound)
    #[arg(
        short = 't',
        long = "time",
        allow_hyphen_values = true,
        value_name = "START:END"
    )]
    time: String,

    /// Number of columns the window's changes are thinned to
    #[arg(long, value_parser = positive_columns)]
    columns: usize,
}

#[derive(Clone, Copy, Debug, ValueEnum)]
enum SeekDirection {
    Next,
    Previous,
}

#[derive(Args, Debug)]
struct SeekArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Exact signal name, as `list` prints it. Append %d/%b/%h for radix.
    #[arg(
        short = 's',
        long = "signal",
        required = true,
        value_name = "NAME[%RADIX]"
    )]
    signal: String,

    /// Reference tick (Nt ticks or physical units); the answer is strictly after
    /// or before it
    #[arg(long, allow_hyphen_values = true, value_name = "TICK")]
    from: String,

    #[arg(long, value_enum)]
    direction: SeekDirection,

    /// `change` (any change, X and Z included) or a Verilog literal
    #[arg(long = "match", value_name = "change|LITERAL")]
    matching: String,
}

#[derive(Args, Debug)]
struct SignalArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Signal glob pattern (repeatable). Append %d/%b/%h for radix display.
    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN[%RADIX]")]
    signals: Vec<String>,

    /// Time range START:END (sync: cycles, async: timescale units)
    #[arg(short = 't', long = "time")]
    time: Option<String>,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct WaveArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Stored or virtual signal row pattern (repeatable). Append %d/%b/%h for radix display.
    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN[%RADIX]")]
    signals: Vec<String>,

    /// Optional time range START:END; without it, --limit bounds the column count
    #[arg(short = 't', long = "time")]
    time: Option<String>,

    /// Run-length-encode the wave: contiguous columns where every signal
    /// holds the same value collapse to `<val>Ã—N`, so a 5000-cycle wave
    /// of a quiet signal is one column instead of 5000.
    #[arg(long = "rle")]
    rle: bool,

    #[command(flatten)]
    virtuals: VirtualOpts,

    #[command(flatten)]
    marker: MarkerOpts,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct ValueArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Snapshot at time point. Accepts cycle counts (sync mode, bare integer
    /// or `Nc`), simulation ticks (`Nt`), or physical time (`Nns`/`us`/`ms`/`ps`).
    /// In async mode a unit suffix is required — bare integers are rejected.
    ///
    /// Accept hyphen-prefixed time tokens for explicit range validation;
    /// negative points precede the physical origin and exit with code 2.
    #[arg(long, value_name = "T", required = true, allow_hyphen_values = true)]
    at: String,

    /// Stored or virtual signal row pattern (repeatable). Append %d/%b/%h for radix display.
    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN[%RADIX]")]
    signals: Vec<String>,

    #[command(flatten)]
    virtuals: VirtualOpts,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct MatchModifiers {
    /// Time range START:END
    #[arg(short = 't', long = "time")]
    time: Option<String>,

    /// Return only the earliest match
    #[arg(long)]
    first: bool,

    /// Return only the last match
    #[arg(long)]
    last: bool,

    /// Select the last match at or before cycle/time N (sets -t :N)
    #[arg(long, value_name = "N", value_parser = clap::value_parser!(i64))]
    before: Option<i64>,

    /// Select the first match at or after cycle/time N (sets -t N:)
    #[arg(long, value_name = "N", value_parser = clap::value_parser!(i64))]
    after: Option<i64>,

    /// Print only match count
    #[arg(long)]
    count: bool,
}

#[derive(Args, Debug)]
struct FindArgs {
    /// Include interior stopped grid points in literal trigger matching
    #[arg(long)]
    include_stopped: bool,
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Signal pattern to search
    #[arg(value_name = "PATTERN")]
    pattern: String,

    /// Value to match — Verilog literal ('d255, 'hFF, 'b1010, 8'd255) or
    /// edge keyword (rising, falling, change)
    #[arg(value_name = "VALUE")]
    value: String,

    #[command(flatten)]
    modifiers: MatchModifiers,

    #[command(flatten)]
    virtuals: VirtualOpts,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct SampleArgs {
    /// Include interior stopped grid points in literal trigger matching
    #[arg(long)]
    include_stopped: bool,
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Trigger signal pattern
    #[arg(value_name = "TRIGGER_PAT")]
    trigger: String,

    /// Trigger value or edge keyword
    #[arg(value_name = "TRIGGER_VAL")]
    value: String,

    /// Stored or virtual signal row pattern to snapshot (repeatable)
    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN[%RADIX]")]
    signals: Vec<String>,

    #[command(flatten)]
    modifiers: MatchModifiers,

    #[command(flatten)]
    virtuals: VirtualOpts,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct DiffArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// First time point. Accepts cycle/tick/ns/us/ms/ps tokens — see
    /// `bwave docs show reference/time-tokens`.
    #[arg(value_name = "T1")]
    t1: String,

    /// Second time point. Same grammar as T1.
    #[arg(value_name = "T2")]
    t2: String,

    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN[%RADIX]")]
    signals: Vec<String>,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct DistanceArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Start-event signal pattern
    #[arg(value_name = "PATTERN")]
    pattern: String,

    /// Start-event value
    #[arg(value_name = "VALUE")]
    value: String,

    /// End-event for two-event A→B latency: --to PATTERN VALUE
    #[arg(long = "to", num_args = 2, value_names = &["PATTERN", "VALUE"])]
    distance_to: Option<Vec<String>>,

    /// Summary statistics instead of raw pairs
    #[arg(long)]
    stats: bool,

    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN[%RADIX]")]
    signals: Vec<String>,

    #[arg(short = 't', long = "time")]
    time: Option<String>,

    #[command(flatten)]
    virtuals: VirtualOpts,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct StatsArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN[%RADIX]")]
    signals: Vec<String>,

    #[arg(short = 't', long = "time")]
    time: Option<String>,

    #[command(flatten)]
    global: GlobalOpts,
}

#[derive(Args, Debug)]
struct StuckArgs {
    #[arg(value_name = "STORE_FILE")]
    bwave: String,

    /// Optional value filter — only signals stuck at VALUE
    #[arg(value_name = "VALUE")]
    value: Option<String>,

    #[arg(short = 's', long = "signals", action = clap::ArgAction::Append,
          value_name = "PATTERN[%RADIX]")]
    signals: Vec<String>,

    #[command(flatten)]
    global: GlobalOpts,
}

// ===================================================================
//   Patterns / values shared parsing helpers
// ===================================================================

/// Split the radix suffix from a raw -s value. Exit rather than skip: a
/// mistyped radix used to silently remove that signal from the query's
/// result set.
fn parse_radix_or_exit(raw: &str) -> (String, bwave::format::Radix) {
    parse_radix_suffix(raw).unwrap_or_else(|error| {
        eprintln!("ERROR: {error}");
        process::exit(2);
    })
}

/// Build (patterns, signal_radixes) from a raw -s list. Empty list defaults
/// to the wildcard pattern.
fn split_patterns_and_radixes(
    signals: &[String],
) -> (Vec<String>, Vec<(String, bwave::format::Radix)>) {
    if signals.is_empty() {
        return (vec!["*".to_string()], Vec::new());
    }
    let pairs: Vec<_> = signals.iter().map(|s| parse_radix_or_exit(s)).collect();
    let pats = pairs.iter().map(|(p, _)| p.clone()).collect();
    let rads = pairs
        .into_iter()
        .zip(signals)
        .filter(|(_, raw)| raw.contains('%'))
        .map(|(pair, _)| pair)
        .collect();
    (pats, rads)
}

/// Normalize a Verilog literal (or pass-through edge keyword) → canonical hex,
/// with the parsed literal when there is one.
fn normalize_value(val: &str) -> (String, Option<VerilogLiteral>) {
    if TriggerMode::classify(val) != TriggerMode::Literal {
        return (val.to_string(), None);
    }
    match parse_verilog_literal(val) {
        Ok(lit) => (lit.hex.clone(), Some(lit)),
        Err(e) => {
            eprintln!("ERROR: {}", e);
            process::exit(2);
        }
    }
}

fn normalize_stuck_value(value: &str) -> (String, Option<VerilogLiteral>) {
    if value.eq_ignore_ascii_case("x") || value.eq_ignore_ascii_case("z") {
        return (value.to_lowercase(), None);
    }
    if TriggerMode::classify(value) != TriggerMode::Literal {
        eprintln!("ERROR: stuck requires a constant Verilog literal, not an edge keyword");
        process::exit(2);
    }
    normalize_value(value)
}

/// Parse repeatable `--marker NAME TIME` pairs before touching the store.
fn parse_markers(raw: &[String], async_mode: bool) -> Result<Vec<(String, TimeToken)>, String> {
    let (chunks, remainder) = raw.as_chunks::<2>();
    let markers = chunks
        .iter()
        .map(|chunk| {
            let token = TimeToken::parse(&chunk[1], async_mode)
                .map_err(|error| format!("--marker {} {}: {error}", chunk[0], chunk[1]))?;
            Ok((chunk[0].clone(), token))
        })
        .collect::<Result<Vec<_>, String>>()?;
    debug_assert!(remainder.is_empty(), "clap groups markers in pairs");
    Ok(markers)
}

// ===================================================================
//   Store-file gate (most query subcommands require a built waveform
//   store — .fst — not raw VCD)
// ===================================================================

/// True when `path` names a built waveform store that loads through
/// `ColumnCache`.
fn is_store_path(path: &str) -> bool {
    path.ends_with(".fst")
}

/// The v7 columnar `.bwave` format was retired after the FST migration.
/// `.bwave` files were ephemeral
/// per-run caches, always regenerable from the VCD.
fn reject_legacy_bwave(path: &str) {
    if path.ends_with(".bwave") {
        eprintln!("ERROR: the .bwave format was replaced by FST; rebuild with `bwave build <vcd> -o trace.fst`");
        process::exit(2);
    }
}

fn require_bwave(path: &str, cmd: &str) {
    reject_legacy_bwave(path);
    if !is_store_path(path) {
        eprintln!(
            "ERROR: `{}` requires a built waveform store (got: {})",
            cmd, path
        );
        eprintln!("  Build one first:  bwave build {} -o trace.fst", path);
        process::exit(2);
    }
}

// ===================================================================
//   build (VCD → FST store)
// ===================================================================

fn build_bwave_from_reader(
    output_path: &str,
    reader: &mut (impl io::BufRead + Send),
    scope: Option<&str>,
    engine: BuildEngine,
    jobs: Option<usize>,
    parse_jobs: Option<usize>,
    encode_jobs: Option<usize>,
    pack_jobs: Option<usize>,
    chunk_bytes: Option<usize>,
    section_bytes: Option<usize>,
    fifo_descriptor: Option<i32>,
) -> Result<(), BuildFailure> {
    let out = Path::new(output_path);
    let header = match try_parse_header(reader) {
        Ok(header) => header,
        Err(error) => return Err(BuildFailure::new(1, format!("ERROR: {error}"))),
    };
    if engine == BuildEngine::Parallel {
        if let Some(descriptor) = fifo_descriptor {
            make_descriptor_nonblocking(descriptor).map_err(|e| {
                BuildFailure::new(1, format!("ERROR: cannot configure FIFO input: {e}"))
            })?;
        }
    }
    // Refuse to build an unqueryable store. A VCD that declares no signals
    // produces a header-only .fst that answers every query with silence —
    // the caller then debugs the design instead of the trace setup. Same
    // for a --scope that filters everything out. Exit 2: caller-input
    // class, matching the query-side empty-store gate.
    if header.signals.is_empty() {
        return Err(BuildFailure::new(
            2,
            "ERROR: input VCD declares no signals — refusing to build a \
             header-only (unqueryable) store. The classic producer is a \
             Verilator sim traced via the auto-generated --main, which opens \
             the dump and writes only the header; trace via a custom C++ \
             --exe main instead.",
        ));
    }
    if let Some(s) = scope {
        if bwave::signal::signals_in_scope(&header.signals, s).is_empty() {
            return Err(BuildFailure::new(
                2,
                format!(
                    "ERROR: --scope '{}' matches none of the {} signal(s) in the \
                     input VCD — refusing to build an empty store. Drop --scope, \
                     or check the hierarchy with `bwave build` + `bwave list`.",
                    s,
                    header.signals.len()
                ),
            ));
        }
    }
    // Heartbeat sidecar so external stall monitors (Booley FIFO watchdog)
    // see liveness during VCD parsing — the store itself isn't written
    // until finalize_and_write() at EOF.
    let heartbeat = out.with_file_name(format!(
        "{}.progress",
        out.file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("trace.fst")
    ));
    let _ = std::fs::remove_file(&heartbeat);
    let mut handler = match bwave::fst::FstBuildHandler::new(&header, scope, out) {
        Ok(h) => h,
        Err(e) => return Err(BuildFailure::new(1, format!("ERROR: {}", e))),
    };
    let parse_result = match engine {
        BuildEngine::Serial => handler.parse_bytes(reader, Some(&heartbeat)),
        BuildEngine::Parallel => {
            let total_jobs = jobs.unwrap_or_else(default_build_jobs);
            let (parse_jobs, encode_jobs, pack_jobs) =
                match parallel_worker_counts(total_jobs, parse_jobs, encode_jobs, pack_jobs) {
                    Ok(counts) => counts,
                    Err(error) => return Err(BuildFailure::new(2, format!("ERROR: {error}"))),
                };
            handler.parse_bytes_parallel(
                reader,
                Some(&heartbeat),
                parse_jobs,
                encode_jobs,
                pack_jobs,
                chunk_bytes.unwrap_or(bwave::fst::PARALLEL_VCD_CHUNK_TARGET),
                section_bytes.unwrap_or(bwave::fst::PARALLEL_FST_SECTION_TARGET),
                fifo_descriptor,
            )
        }
    };
    if let Err(error) = parse_result {
        drop(handler);
        let _ = std::fs::remove_file(out);
        let _ = std::fs::remove_file(&heartbeat);
        return Err(BuildFailure::new(1, format!("ERROR: {error}")));
    }
    if let Err(error) = handler.finalize_and_write() {
        let _ = std::fs::remove_file(out);
        let _ = std::fs::remove_file(&heartbeat);
        return Err(BuildFailure::new(1, format!("ERROR: {error}")));
    }
    let _ = std::fs::remove_file(&heartbeat);
    Ok(())
}

/// A failed build: the message to print on stderr and the exit code.
pub(crate) struct BuildFailure {
    code: i32,
    message: String,
}

impl BuildFailure {
    fn new(code: i32, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }

    /// The text a caller prints for this failure.
    pub(crate) fn message(&self) -> &str {
        &self.message
    }

    /// The exit code `bwave build` ends with for this failure.
    pub(crate) fn code(&self) -> i32 {
        self.code
    }
}

/// Print the clock verdict of the store a build just wrote, or why there is none.
fn report_clock_verdict(out: &Path) {
    match ColumnCache::load_from_file(out) {
        Ok(cache) => {
            let cfg = bwave::cache::clock_query_config(
                &cache,
                &ExtractConfig {
                    with_reset: true,
                    json_format: true,
                    ..Default::default()
                },
            );
            if let Some(verdict) = cfg.clock_regularity {
                eprintln!("{}", bwave::clock::verdict_text(&verdict));
            }
        }
        Err(error) => {
            eprintln!("# clock summary unavailable ({error}); store conversion succeeded");
        }
    }
}

/// Build `out` from the VCD at `vcd` with the defaults of `bwave build -o OUT < VCD`.
pub(crate) fn build_store(vcd: &Path, out: &Path) -> Result<(), BuildFailure> {
    let file = File::open(vcd).map_err(|e| {
        BuildFailure::new(1, format!("ERROR: cannot open '{}': {}", vcd.display(), e))
    })?;
    let descriptor = fifo_descriptor(&file).map_err(|e| {
        BuildFailure::new(
            1,
            format!("ERROR: cannot inspect input '{}': {}", vcd.display(), e),
        )
    })?;
    let mut reader = BufReader::with_capacity(256 * 1024, file);
    build_bwave_from_reader(
        &out.to_string_lossy(),
        &mut reader,
        None,
        BuildEngine::Parallel,
        None,
        None,
        None,
        None,
        None,
        None,
        descriptor,
    )
}

fn default_build_jobs() -> usize {
    std::thread::available_parallelism()
        .map(|count| count.get().clamp(2, 6))
        .unwrap_or(2)
}

fn parallel_worker_counts(
    total_jobs: usize,
    parse_jobs: Option<usize>,
    encode_jobs: Option<usize>,
    pack_jobs: Option<usize>,
) -> Result<(usize, usize, usize), String> {
    let default_pack = if total_jobs >= 6 && encode_jobs.is_none_or(|jobs| jobs == 1) {
        2
    } else {
        1
    };
    let pack = pack_jobs.unwrap_or(default_pack);
    let default_encode = if pack > 1 {
        1
    } else {
        total_jobs
            .div_ceil(4)
            .min(7)
            .min(total_jobs.saturating_sub(1).max(1))
    };
    let encode = encode_jobs.unwrap_or(default_encode);
    let parse = parse_jobs.unwrap_or(total_jobs.saturating_sub(encode.max(pack)).max(1));
    if parse == 0 || encode == 0 || pack == 0 {
        return Err("parallel worker counts must be positive".to_string());
    }
    if parse.saturating_add(encode) > total_jobs {
        return Err(format!(
            "parse jobs ({parse}) plus encode jobs ({encode}) exceed --jobs {total_jobs}"
        ));
    }
    if pack > 1 && encode != 1 {
        return Err("the compression prototype requires exactly one encode job".to_string());
    }
    if pack > 1 && parse.saturating_add(pack) > total_jobs {
        return Err(format!(
            "parse jobs ({parse}) plus pack jobs ({pack}) exceed --jobs {total_jobs}"
        ));
    }
    Ok((parse, encode, pack))
}

#[cfg(unix)]
fn fifo_descriptor(file: &File) -> io::Result<Option<i32>> {
    if !file.metadata()?.file_type().is_fifo() {
        return Ok(None);
    }
    Ok(Some(file.as_raw_fd()))
}

#[cfg(not(unix))]
fn fifo_descriptor(_file: &File) -> io::Result<Option<i32>> {
    Ok(None)
}

#[cfg(unix)]
fn stdin_descriptor(stdin: &io::Stdin) -> Option<i32> {
    Some(stdin.as_raw_fd())
}

#[cfg(not(unix))]
fn stdin_descriptor(_stdin: &io::Stdin) -> Option<i32> {
    None
}

#[cfg(unix)]
fn make_descriptor_nonblocking(descriptor: i32) -> io::Result<()> {
    // SAFETY: `descriptor` belongs to the live borrowed File. F_GETFL does
    // not mutate memory, and F_SETFL changes only the descriptor status flags.
    let flags = unsafe { libc::fcntl(descriptor, libc::F_GETFL) };
    if flags == -1 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: same valid descriptor; preserve every existing flag and add
    // O_NONBLOCK so the chunker's cancellation checks can interrupt FIFO waits.
    if unsafe { libc::fcntl(descriptor, libc::F_SETFL, flags | libc::O_NONBLOCK) } == -1 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

#[cfg(not(unix))]
fn make_descriptor_nonblocking(_descriptor: i32) -> io::Result<()> {
    Ok(())
}

fn run_build(args: BuildArgs) {
    reject_legacy_bwave(&args.output);
    match build_from_args(&args) {
        Ok(()) => report_clock_verdict(Path::new(&args.output)),
        Err(failure) => {
            eprintln!("{}", failure.message());
            process::exit(failure.code());
        }
    }
}

fn build_from_args(args: &BuildArgs) -> Result<(), BuildFailure> {
    // Three input modes: --input <path>, positional <vcd>, or stdin.
    let input_path = args.input.as_deref().or(args.vcd_file.as_deref());
    if let Some(path) = input_path {
        let file = File::open(path)
            .map_err(|e| BuildFailure::new(1, format!("ERROR: cannot open '{}': {}", path, e)))?;
        let fifo_descriptor = fifo_descriptor(&file).map_err(|e| {
            BuildFailure::new(1, format!("ERROR: cannot inspect input '{}': {}", path, e))
        })?;
        let mut reader = BufReader::with_capacity(256 * 1024, file);
        build_bwave_from_reader(
            &args.output,
            &mut reader,
            args.scope.as_deref(),
            args.engine,
            args.jobs,
            args.parse_jobs,
            args.encode_jobs,
            args.pack_jobs,
            args.chunk_bytes,
            args.section_bytes,
            fifo_descriptor,
        )
    } else {
        let stdin = io::stdin();
        let input_descriptor = stdin_descriptor(&stdin);
        let mut reader = BufReader::with_capacity(256 * 1024, stdin);
        build_bwave_from_reader(
            &args.output,
            &mut reader,
            args.scope.as_deref(),
            args.engine,
            args.jobs,
            args.parse_jobs,
            args.encode_jobs,
            args.pack_jobs,
            args.chunk_bytes,
            args.section_bytes,
            input_descriptor,
        )
    }
}

// ===================================================================
//   query dispatch (store → results)
// ===================================================================

/// Load a waveform store, or print ONE stderr line naming the cause and how
/// to get a loadable store, and exit 1. One line (not ERROR plus a hint line)
/// so a caller that keeps only the last stderr line still sees both.
fn load_store_or_exit(store_path: &str) -> ColumnCache {
    load_store_with_or_exit(store_path, ColumnCache::load_from_file)
}

fn load_store_with_or_exit(
    store_path: &str,
    load: fn(&Path) -> Result<ColumnCache, bwave::fst::StoreLoadError>,
) -> ColumnCache {
    load(Path::new(store_path)).unwrap_or_else(|error| {
        let hint = match error {
            bwave::fst::StoreLoadError::Missing(_) => "build it with",
            // A simulator-written FST has no VCD to rebuild from, so the
            // first remedy is to re-run the simulation.
            bwave::fst::StoreLoadError::Unreadable(_) => "re-run the simulation or rebuild it with",
        };
        eprintln!(
            "ERROR: cannot load waveform store '{store_path}': {error}; {hint} `bwave build <trace.vcd> -o {store_path}`"
        );
        process::exit(1);
    })
}

/// Apply `--reset PATTERN` to the store; an unusable pattern is caller input,
/// so it exits 2 naming the pattern.
fn select_reset_or_exit(cache: &mut ColumnCache, pattern: Option<&str>) {
    if let Some(error) = pattern.and_then(|p| cache.select_reset(p).err()) {
        eprintln!("ERROR: {error}");
        process::exit(2);
    }
}

/// Apply `--clock PATTERN` to the store and print the override line on stderr
/// (not in JSON mode); a pattern that matches no clock is caller input.
fn select_clock_or_exit(cache: &mut ColumnCache, pattern: Option<&str>, json_format: bool) {
    let Some(pattern) = pattern else {
        return;
    };
    match cache.detect_clock_from_pattern(pattern) {
        Ok((period, first_rise, name)) => {
            cache.override_clock(period, first_rise, &name);
            if !json_format {
                eprintln!(
                    "# clock override: {name} (period={period} ticks, first_rise={first_rise})"
                );
            }
        }
        Err(e) => {
            eprintln!("ERROR: {e}");
            // A --clock pattern that doesn't fit this trace is caller
            // input, same class as a -s total miss — exit 2, not 1
            // (1 is reserved for environment/I-O failures).
            process::exit(2);
        }
    }
}

/// Add the bit-slice rows `patterns` ask for; a refused slice is caller input.
fn add_slices_or_exit(cache: &mut ColumnCache, patterns: &[String]) {
    if let Err(error) = cache.add_slices(patterns) {
        eprintln!("ERROR: {error}");
        process::exit(2);
    }
}

/// Run a query through ColumnCache (loads the store file directly).
fn query_bwave(bwave_path: &str, mut cfg: ExtractConfig) {
    let mut cache = load_store_or_exit(bwave_path);
    // A store that parses but declares zero signals answers *every* query
    // with silence — the classic producer is a Verilator sim traced via the
    // auto-generated --main, which opens the dump and writes only the
    // header. Fail loudly here; `list` (run_list) stays exit-0 so it can
    // still be used to inspect the store.
    if cache.signals.is_empty() {
        eprintln!("ERROR: {}", bwave::cache::no_signals_in_store_message());
        process::exit(2);
    }
    select_reset_or_exit(&mut cache, cfg.reset_pattern.as_deref());
    select_clock_or_exit(&mut cache, cfg.clock_pattern.as_deref(), cfg.json_format);
    add_slices_or_exit(&mut cache, &cfg.signal_patterns());
    if cfg.pre_edge && cache.clock_period_ticks == 0 {
        eprintln!("ERROR: --sample-mode pre-edge requires a usable clock");
        process::exit(2);
    }
    // Resolve time tokens now that we have the cache header.
    resolve_time_tokens_or_exit(&mut cfg, &cache);
    if cfg.wave_mode {
        wave_from_cache(&cache, &cfg);
    } else if cfg.diff_points.is_some() {
        diff_from_cache(&cache, &cfg);
    } else if cfg.distance_a.is_some() {
        distance_from_cache(&cache, &cfg);
    } else if cfg.stats_mode {
        stats_from_cache(&cache, &cfg);
    } else if cfg.find_stuck.is_some() {
        find_stuck_from_cache(&cache, &cfg);
    } else if cfg.find_pattern.is_some() {
        find_value_from_cache(&cache, &cfg);
    } else if cfg.sample_at_pattern.is_some() {
        sample_at_from_cache(&cache, &cfg);
    } else if cfg.at_time.is_some() {
        snapshot_from_cache(&cache, &cfg);
    } else {
        trace_from_cache(&cache, &cfg);
    }
}

// ===================================================================
//   Subcommand handlers
// ===================================================================

fn reject_sample_mode(command: &str, g: &GlobalOpts) {
    if g.sample_mode.is_some() {
        eprintln!("ERROR: --sample-mode is not supported for {command}");
        process::exit(2);
    }
}

fn run_overview(args: OverviewArgs) {
    let g = args.global;
    reject_sample_mode("overview", &g);
    require_bwave(&args.bwave, "bwave overview");
    let mut cache = load_store_or_exit(&args.bwave);
    select_reset_or_exit(&mut cache, g.reset.as_deref());
    select_clock_or_exit(&mut cache, g.clock.as_deref(), g.format == "json");
    let cfg = bwave::cache::clock_query_config(
        &cache,
        &ExtractConfig {
            json_format: true,
            with_reset: g.with_reset,
            reset_pattern: g.reset,
            ..Default::default()
        },
    );
    let reset = bwave::cache::reset_report(&cache, g.with_reset);
    if g.format == "json" {
        bwave::output::emit_clock_json(
            "overview",
            bwave::output::OverviewData {
                total_ticks: cache.sim_end_tick,
                signal_count: cache.unique_signal_count(),
                period_ticks: cache.clock_period_ticks,
                first_rise_tick: cache.first_rise_tick,
            },
            bwave::output::merge_warnings(cfg.warnings, &g.wrapper_warning),
            cfg.clock_regularity,
            cfg.clock_stopped,
            Some(reset),
        );
    } else {
        if let Some(verdict) = cfg.clock_regularity {
            println!("{}", bwave::clock::verdict_text(&verdict));
        }
        println!("{}", reset.text());
    }
}

/// `list --children`: one scope's direct children as one JSON line. An
/// unknown scope is caller input, exit 2.
fn print_scope_children_or_exit(cache: &ColumnCache, scope: Option<&str>) {
    // No slice rows exist yet, so every signal is a stored one.
    let listing = cache.scopes.list(scope, |i| {
        let signal = &cache.signals[i];
        (signal.name.as_str(), signal.width)
    });
    match listing {
        Ok(listing) => println!(
            "{}",
            serde_json::to_string(&listing).expect("a scope listing serializes")
        ),
        Err(error) => {
            eprintln!("ERROR: {error}");
            process::exit(2);
        }
    }
}

fn run_list(args: ListArgs) {
    let g = args.global;
    reject_sample_mode("list", &g);
    let json_format = g.format == "json";
    let (patterns, _radixes) = split_patterns_and_radixes(&args.signals);
    if args.tree && json_format {
        eprintln!("ERROR: JSON output is not implemented for list --tree; use text");
        process::exit(2);
    }
    require_bwave(&args.bwave, "bwave list");
    let mut cache = load_store_or_exit(&args.bwave);
    select_reset_or_exit(&mut cache, g.reset.as_deref());
    select_clock_or_exit(&mut cache, g.clock.as_deref(), json_format || args.children);
    if args.children {
        print_scope_children_or_exit(&cache, args.scope.as_deref());
        return;
    }
    if args.no_bit_slices {
        for pattern in &patterns {
            if let Err(error) = cache.refuse_slice(pattern, "bwave gui") {
                eprintln!("ERROR: {error}");
                process::exit(2);
            }
        }
    } else {
        add_slices_or_exit(&mut cache, &patterns);
    }
    list_signals_from_cache(
        &cache,
        &patterns,
        args.tree,
        json_format,
        g.limit.unwrap_or(LIST_LIMIT_DEFAULT),
        &g.wrapper_warning,
    );
}

fn run_signal(args: SignalArgs) {
    let g = args.global;
    require_bwave(&args.bwave, "bwave signal");
    let (patterns, signal_radixes) = split_patterns_and_radixes(&args.signals);

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        explicit_selectors: !args.signals.is_empty(),
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        window_flag: time_flag(&args.time),
        time_str: args.time,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

/// The verdict is the answer, so every verdict exits 0.
fn run_inspect(args: InspectArgs) {
    println!(
        "{}",
        trace_registration::store_structure(Path::new(&args.bwave)).token()
    );
}

fn run_window(args: WindowArgs) {
    require_bwave(&args.bwave, "bwave window");
    let radixes: Vec<_> = args
        .signals
        .iter()
        .map(|s| parse_radix_or_exit(s))
        .collect();
    let cache = load_store_with_or_exit(&args.bwave, ColumnCache::load_for_window);
    if cache.signals.is_empty() {
        eprintln!("ERROR: {}", bwave::cache::no_signals_in_store_message());
        process::exit(2);
    }
    let fail = |error: String| -> ! {
        eprintln!("ERROR: {error}");
        process::exit(2);
    };
    let names: Vec<&str> = radixes.iter().map(|(name, _)| name.as_str()).collect();
    let indices = cache
        .exact_signals(&names, "window")
        .unwrap_or_else(|error| fail(error));
    let rows: Vec<_> = indices
        .into_iter()
        .zip(radixes.into_iter().map(|(_, radix)| radix))
        .collect();
    let (start, end) =
        bwave::window::resolve_window(&args.time, &cache).unwrap_or_else(|error| fail(error));
    let window = bwave::window::window_rows(&cache, &rows, start, end, args.columns as u64);
    write_json_line(&window, "window");
}

/// Print `value` as one JSON line; a closed pipe is not an error.
fn write_json_line(value: &impl serde::Serialize, what: &str) {
    let mut out = io::BufWriter::with_capacity(64 * 1024, io::stdout().lock());
    let written = serde_json::to_writer(&mut out, value)
        .map_err(io::Error::from)
        .and_then(|()| writeln!(out))
        .and_then(|()| out.flush());
    if let Err(error) = written {
        if error.kind() != io::ErrorKind::BrokenPipe {
            eprintln!("ERROR: cannot write the {what}: {error}");
            process::exit(1);
        }
    }
}

fn run_seek(args: SeekArgs) {
    require_bwave(&args.bwave, "bwave seek");
    let fail = |error: String| -> ! {
        eprintln!("ERROR: {error}");
        process::exit(2);
    };
    let (name, radix) = parse_radix_or_exit(&args.signal);
    let target = bwave::seek::Target::parse(&args.matching).unwrap_or_else(|error| fail(error));
    let cache = load_store_with_or_exit(&args.bwave, ColumnCache::load_for_window);
    if cache.signals.is_empty() {
        fail(bwave::cache::no_signals_in_store_message().to_string());
    }
    let index = cache
        .exact_signal(&name, "seek")
        .unwrap_or_else(|error| fail(error));
    let from = bwave::window::parse_tick(&args.from, &cache).unwrap_or_else(|error| fail(error));
    let direction = match args.direction {
        SeekDirection::Next => bwave::seek::Direction::Next,
        SeekDirection::Previous => bwave::seek::Direction::Previous,
    };
    let answer = bwave::seek::seek(
        &cache,
        (index, radix),
        from,
        direction,
        &target,
        &args.matching,
    );
    write_json_line(&answer, "answer");
}

fn run_wave(args: WaveArgs) {
    let g = args.global;
    let marker_tokens = parse_markers(&args.marker.markers, g.async_mode).unwrap_or_else(|error| {
        eprintln!("ERROR: {error}");
        process::exit(2);
    });
    // Grid rendering operates on the built store.
    require_bwave(&args.bwave, "bwave wave");
    let (patterns, signal_radixes) = split_patterns_and_radixes(&args.signals);

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        explicit_selectors: !args.signals.is_empty(),
        wave_mode: true,
        wave_rle: args.rle,
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        window_flag: time_flag(&args.time),
        time_str: args.time,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        marker_tokens,
        virtual_defs: args.virtuals.virtual_defs,
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

fn run_value(args: ValueArgs) {
    let g = args.global;
    require_bwave(&args.bwave, "bwave value");
    let (patterns, signal_radixes) = split_patterns_and_radixes(&args.signals);

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        explicit_selectors: !args.signals.is_empty(),
        at_str: Some(args.at),
        // Sync values are cycles; async values are resolved to raw ticks by
        // resolve_time_tokens() before snapshot_from_cache consumes them.
        at_time_is_cycle: !g.async_mode,
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        virtual_defs: args.virtuals.virtual_defs,
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

/// Name the time-window flag the user typed. clap does not report which alias
/// matched, so a `--time` process argument before any `--` means `--time`,
/// else `-t`.
fn time_flag(time: &Option<String>) -> Option<String> {
    let value = time.as_ref()?;
    let long = std::env::args()
        .take_while(|arg| arg != "--")
        .any(|arg| arg == "--time" || arg.starts_with("--time="));
    Some(format!("{} {value}", if long { "--time" } else { "-t" }))
}

struct ResolvedMatchModifiers {
    first_match: bool,
    last_match: bool,
    count_only: bool,
    time_min: i64,
    time_max: Option<i64>,
    time_str: Option<String>,
    window_flag: Option<String>,
}

impl MatchModifiers {
    fn resolve(self) -> ResolvedMatchModifiers {
        if self.first && self.last {
            eprintln!("ERROR: --first and --last are mutually exclusive");
            process::exit(2);
        }
        if self.last && self.count {
            eprintln!("ERROR: --last and --count are mutually exclusive");
            process::exit(2);
        }
        if self.before.is_some() && self.after.is_some() {
            eprintln!("ERROR: --before and --after are mutually exclusive");
            process::exit(2);
        }
        if (self.before.is_some() || self.after.is_some()) && self.time.is_some() {
            eprintln!("ERROR: --before/--after cannot be combined with -t/--time");
            process::exit(2);
        }
        if (self.before.is_some() || self.after.is_some()) && (self.first || self.last) {
            eprintln!(
                "ERROR: --before/--after cannot be combined with --first/--last (direction is implied)"
            );
            process::exit(2);
        }
        // --before/--after take bare i64 (cycle in sync, tick in async).
        // They are bounds rather than time tokens, so the Phase-4 grammar
        // does not apply here.
        let window_flag = time_flag(&self.time);
        let (first_match, last_match, time_min, time_max, time_str, window_flag) =
            if let Some(n) = self.before {
                (false, true, 0, Some(n), None, Some(format!("--before {n}")))
            } else if let Some(n) = self.after {
                (true, false, n, None, None, Some(format!("--after {n}")))
            } else {
                (self.first, self.last, 0, None, self.time, window_flag)
            };

        ResolvedMatchModifiers {
            first_match,
            last_match,
            count_only: self.count,
            time_min,
            time_max,
            time_str,
            window_flag,
        }
    }
}

fn run_find(args: FindArgs, marker_bound: bool) {
    let g = args.global;
    require_bwave(&args.bwave, "bwave find");
    let modifiers = args.modifiers.resolve();

    let (value, literal) = normalize_value(&args.value);
    let value_literals = literal
        .map(|lit| (vec![args.pattern.clone()], lit))
        .into_iter()
        .collect();
    let (patterns, signal_radixes) = (vec!["*".to_string()], Vec::new());

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        find_pattern: Some(args.pattern),
        find_value: Some(value),
        value_literals,
        include_stopped: args.include_stopped,
        first_match: modifiers.first_match,
        last_match: modifiers.last_match,
        count_only: modifiers.count_only,
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        time_min: modifiers.time_min,
        time_max: modifiers.time_max,
        window_flag: modifiers.window_flag,
        marker_bound,
        time_str: modifiers.time_str,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        virtual_defs: args.virtuals.virtual_defs,
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

fn run_sample(args: SampleArgs, marker_bound: bool) {
    let g = args.global;
    text_format_only("sample", &g);
    require_bwave(&args.bwave, "bwave sample");
    let modifiers = args.modifiers.resolve();

    let (patterns, signal_radixes) = split_patterns_and_radixes(&args.signals);
    let (value, literal) = normalize_value(&args.value);
    let value_literals = literal
        .map(|lit| (vec![args.trigger.clone()], lit))
        .into_iter()
        .collect();

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        explicit_selectors: !args.signals.is_empty(),
        value_literals,
        sample_at_pattern: Some(args.trigger),
        sample_at_value: Some(value),
        include_stopped: args.include_stopped,
        first_match: modifiers.first_match,
        last_match: modifiers.last_match,
        count_only: modifiers.count_only,
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        time_min: modifiers.time_min,
        time_max: modifiers.time_max,
        window_flag: modifiers.window_flag,
        marker_bound,
        time_str: modifiers.time_str,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        virtual_defs: args.virtuals.virtual_defs,
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

fn run_diff(args: DiffArgs) {
    let g = args.global;
    text_format_only("diff", &g);
    // Diff operates on the built store.
    require_bwave(&args.bwave, "bwave diff");
    let (patterns, signal_radixes) = split_patterns_and_radixes(&args.signals);

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        explicit_selectors: !args.signals.is_empty(),
        diff_strs: Some((args.t1, args.t2)),
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

fn run_distance(args: DistanceArgs) {
    let g = args.global;
    if !args.signals.is_empty() {
        eprintln!("ERROR: distance does not support -s; positional event selectors select events");
        process::exit(2);
    }
    // Distance operates on the built store.
    require_bwave(&args.bwave, "bwave distance");
    let (patterns, signal_radixes) = split_patterns_and_radixes(&args.signals);

    let mut value_literals = Vec::new();
    let (value, literal) = normalize_value(&args.value);
    value_literals.extend(literal.map(|lit| (vec![args.pattern.clone()], lit)));
    let distance_a = Some((args.pattern, value));
    let distance_b = args.distance_to.map(|v| {
        let pat = v[0].clone();
        let (val, literal) = normalize_value(&v[1]);
        value_literals.extend(literal.map(|lit| (vec![pat.clone()], lit)));
        (pat, val)
    });

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        explicit_selectors: !args.signals.is_empty(),
        distance_a,
        distance_b,
        value_literals,
        stats_mode: args.stats,
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        window_flag: time_flag(&args.time),
        time_str: args.time,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        virtual_defs: args.virtuals.virtual_defs,
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

fn run_stats(args: StatsArgs) {
    let g = args.global;
    require_bwave(&args.bwave, "bwave stats");
    let (patterns, signal_radixes) = split_patterns_and_radixes(&args.signals);

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        explicit_selectors: !args.signals.is_empty(),
        stats_mode: true,
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        window_flag: time_flag(&args.time),
        time_str: args.time,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

fn run_stuck(args: StuckArgs) {
    let g = args.global;
    reject_sample_mode("stuck", &g);
    text_format_only("stuck", &g);
    require_bwave(&args.bwave, "bwave stuck");
    let (patterns, signal_radixes) = split_patterns_and_radixes(&args.signals);
    // Normalize constant literals; an empty filter means any stuck value.
    let (find_stuck, literal) = args
        .value
        .as_deref()
        .map(normalize_stuck_value)
        .unwrap_or_default();
    let find_stuck = Some(find_stuck);
    let value_literals = literal
        .map(|lit| (patterns.clone(), lit))
        .into_iter()
        .collect();

    let cfg = ExtractConfig {
        patterns,
        signal_radixes,
        explicit_selectors: !args.signals.is_empty(),
        find_stuck,
        value_literals,
        async_mode: g.async_mode,
        pre_edge: g.sample_mode.as_deref() == Some("pre-edge"),
        clock_pattern: g.clock,
        reset_pattern: g.reset,
        with_reset: g.with_reset,
        max_lines: g.limit.unwrap_or(QUERY_LIMIT_DEFAULT),
        json_format: g.format == "json",
        warnings: g.wrapper_warning,
        ..Default::default()
    };
    query_bwave(&args.bwave, cfg);
}

// ===================================================================
//   Helpers
// ===================================================================

/// Resolve `cfg`'s raw time-token strings (`time_str` / `at_str` /
/// `diff_strs`) against the simulation's timescale. Exits with code 2 on
/// any parse / unit-resolution failure. Logged as a `--time` / `--at` /
/// `diff` error to make the offending argument obvious.
fn resolve_time_tokens_or_exit(cfg: &mut ExtractConfig, cache: &ColumnCache) {
    if let Err(e) = cfg.resolve_time_tokens(cache) {
        eprintln!("ERROR: {}", e);
        process::exit(2);
    }
}

// ===================================================================
//   main()
// ===================================================================

/// Print the JSON Schema for `--format json` envelopes, generated from the
/// output structs (`schema/bwave.json` is its committed copy).
fn run_schema() {
    print!("{}", bwave::output::schema_json());
}

fn run_docs(args: DocsArgs) {
    match args.action {
        DocsAction::Topics => bwave::docs::print_topics(),
        DocsAction::Search { query } => bwave::docs::search(&query),
        DocsAction::Show { topic } => {
            if !bwave::docs::show(&topic) {
                eprintln!(
                    "ERROR: unknown topic '{}'. Run `bwave docs topics` to list available topics.",
                    topic
                );
                process::exit(1);
            }
        }
    }
}

fn run_skill() {
    print!("{}", bwave::docs::SKILL);
    if !bwave::docs::SKILL.ends_with('\n') {
        println!();
    }
}

/// Subcommands that take a store and resolve `@ALIAS` or the default session.
const QUERY_SUBCOMMANDS: [&str; 11] = [
    "list", "signal", "wave", "value", "find", "sample", "diff", "distance", "stats", "overview",
    "stuck",
];
/// Subcommands that take no store; a leading `@ALIAS` is ignored.
const META_SUBCOMMANDS: [&str; 4] = ["build", "schema", "docs", "skill"];

/// A store extension names a store; without an alias an existing path does too.
fn names_a_store(token: &str, alias: bool) -> bool {
    (!alias && Path::new(token).exists())
        || [".fst", ".vcd", ".bwave"]
            .iter()
            .any(|extension| token.ends_with(extension))
}

/// Whether the first positional token of a subcommand names a store. Options
/// before it skip the values their `Arg` takes.
fn has_explicit_store(subcommand: &clap::Command, rest: &[OsString], alias: bool) -> bool {
    let mut index = 0;
    while let Some(token) = rest.get(index) {
        let token = token.to_string_lossy();
        if token == "--" {
            return rest
                .get(index + 1)
                .is_some_and(|next| names_a_store(&next.to_string_lossy(), alias));
        }
        if !token.starts_with('-') || token == "-" {
            return names_a_store(&token, alias);
        }
        index += 1 + option_value_count(subcommand, &token);
    }
    false
}

/// How many values the option `token` takes in `subcommand` (0 for a flag, an
/// `--opt=value` form, or an unknown option).
fn option_value_count(subcommand: &clap::Command, token: &str) -> usize {
    let option = match token.strip_prefix("--") {
        Some(long) if !long.contains('=') => subcommand
            .get_arguments()
            .find(|arg| arg.get_long() == Some(long)),
        Some(_) => None,
        None if token.chars().count() == 2 => token.chars().nth(1).and_then(|short| {
            subcommand
                .get_arguments()
                .find(|arg| arg.get_short() == Some(short))
        }),
        None => None,
    };
    option
        .filter(|arg| arg.get_action().takes_values())
        .map_or(0, |arg| {
            arg.get_num_args().map_or(1, |range| range.min_values())
        })
}

/// Rewrite `[@ALIAS | STORE] --grep PATTERN [options]` to
/// `[@ALIAS] list [STORE] --signals PATTERN [options]`.
/// Only a first token that starts with `-` (after an existing store path, when
/// no alias is given) is looked at; anything else is left to clap. A pattern that
/// starts with `-` is rejected by clap.
fn expand_grep(
    args: &mut Vec<OsString>,
    at: usize,
    alias: Option<&str>,
    command: &mut clap::Command,
) {
    let text = |args: &[OsString], index: usize| -> Option<String> {
        args.get(index)?.to_str().map(str::to_string)
    };
    let store = alias.is_none()
        && text(args, at).is_some_and(|first| {
            !first.starts_with('-') && !first.is_empty() && Path::new(&first).exists()
        });
    let options = at + usize::from(store);
    if !text(args, options).is_some_and(|first| first.starts_with('-') && first != "--") {
        return;
    }
    command.build();
    let Some(list) = command.find_subcommand("list") else {
        return;
    };
    let mut index = options;
    while let Some(token) = text(args, index) {
        if token == "--" {
            return;
        }
        if token == "--grep" {
            break;
        }
        index += 1 + option_value_count(list, &token);
    }
    if text(args, index).is_none() {
        return;
    }
    let Some(pattern) = args.get(index + 1).cloned() else {
        if !store {
            // Resolve the trace first, so a bad alias exits 1.
            registered_trace::resolve(alias).unwrap_or_else(|message| {
                eprintln!("{message}");
                process::exit(1);
            });
        }
        eprintln!("ERROR: --grep requires a pattern argument");
        process::exit(2);
    };
    args.drain(index..index + 2);
    args.splice(options..options, [OsString::from("--signals"), pattern]);
    args.insert(at, OsString::from("list"));
}

/// Let `bwave @ALIAS <subcommand>` and `bwave <subcommand>` query a registered
/// trace, and `bwave STORE <subcommand>` take its store first: the store lands
/// right after the subcommand, where clap expects it.
///
/// The Markers are `Some` when the trace came from `@ALIAS` or the default
/// session: only then does `main` cap the query's `--limit`.
fn with_registered_trace(
    mut args: Vec<OsString>,
    command: &mut clap::Command,
) -> (Vec<OsString>, Option<time_args::StoredMarkers>) {
    let token = |args: &[OsString], index: usize| -> Option<String> {
        args.get(index)?.to_str().map(str::to_string)
    };
    let alias = token(&args, 1).and_then(|first| first.strip_prefix('@').map(str::to_string));
    let at = if alias.is_some() { 2 } else { 1 };
    expand_grep(&mut args, at, alias.as_deref(), command);
    let Some(subcommand) = token(&args, at) else {
        return (args, None);
    };
    if alias.is_some() && META_SUBCOMMANDS.contains(&subcommand.as_str()) {
        args.remove(1);
        return (args, None);
    }
    if alias.is_none() && !QUERY_SUBCOMMANDS.contains(&subcommand.as_str()) {
        let first_is_store = names_a_store(&subcommand, false)
            && !META_SUBCOMMANDS.contains(&subcommand.as_str())
            && !["window", "seek", "help", "markers"].contains(&subcommand.as_str());
        if first_is_store
            && token(&args, 2).is_some_and(|next| QUERY_SUBCOMMANDS.contains(&next.as_str()))
        {
            args.swap(1, 2);
        }
        return (args, None);
    }
    if !QUERY_SUBCOMMANDS.contains(&subcommand.as_str()) {
        return (args, None);
    }
    let help = args[at + 1..]
        .iter()
        .take_while(|arg| *arg != "--")
        .any(|arg| arg == "-h" || arg == "--help");
    if alias.as_deref() == Some("") {
        eprintln!(
            "ERROR: Empty alias '@'. Use @ALIAS, or omit the alias to use the last registered trace."
        );
        process::exit(1);
    }
    command.build();
    let explicit = command
        .find_subcommand(&subcommand)
        .is_some_and(|sub| has_explicit_store(sub, &args[at + 1..], alias.is_some()));
    // Help needs no session, named or default.
    let session = if help || (alias.is_none() && explicit) {
        None
    } else {
        Some(
            registered_trace::resolve(alias.as_deref()).unwrap_or_else(|message| {
                eprintln!("{message}");
                process::exit(1);
            }),
        )
    };
    if alias.is_some() {
        args.remove(1);
    }
    // Only a trace that came from the session brings its Markers.
    let markers = match session {
        Some(session) if !explicit => {
            args.insert(2, session.trace.into_os_string());
            Some(time_args::StoredMarkers::new(session.key, session.markers))
        }
        _ => None,
    };
    (args, markers)
}

impl Command {
    /// The options shared by the query subcommands; none for the others.
    fn global_mut(&mut self) -> Option<&mut GlobalOpts> {
        match self {
            Self::List(a) => Some(&mut a.global),
            Self::Signal(a) => Some(&mut a.global),
            Self::Wave(a) => Some(&mut a.global),
            Self::Value(a) => Some(&mut a.global),
            Self::Find(a) => Some(&mut a.global),
            Self::Sample(a) => Some(&mut a.global),
            Self::Diff(a) => Some(&mut a.global),
            Self::Distance(a) => Some(&mut a.global),
            Self::Stats(a) => Some(&mut a.global),
            Self::Overview(a) => Some(&mut a.global),
            Self::Stuck(a) => Some(&mut a.global),
            Self::Build(_)
            | Self::Register(_)
            | Self::Markers(_)
            | Self::Gui(_)
            | Self::Window(_)
            | Self::Inspect(_)
            | Self::Seek(_)
            | Self::Serve
            | Self::Schema
            | Self::Docs(_)
            | Self::Skill => None,
        }
    }
}

/// Cap a stated limit on a session query, and say so on stderr and in the
/// JSON `warnings`.
fn cap_registered_limit(global: &mut GlobalOpts) {
    if global
        .limit
        .is_some_and(|limit| limit > REGISTERED_LIMIT_CAP)
    {
        let warning = format!("--limit capped at {REGISTERED_LIMIT_CAP}");
        eprintln!("{warning}");
        global.limit = Some(REGISTERED_LIMIT_CAP);
        global.wrapper_warning.push(warning);
    }
}

fn main() {
    // `gui` belongs to Booley's Waveform Viewer helper: hand it every argument unchanged,
    // before any alias, `--grep`, or Marker rewriting can touch them.
    let all_args: Vec<OsString> = std::env::args_os().collect();
    if all_args.get(1).is_some_and(|first| first == "gui") {
        gui::run(&all_args[2..]);
    }
    let mut command = Cli::command();
    // Exactly the commands that call `text_format_only`; every other
    // command with `--format` keeps the default help (json is supported).
    const TEXT_ONLY_COMMANDS: [&str; 3] = ["sample", "diff", "stuck"];
    for name in TEXT_ONLY_COMMANDS {
        command = command.mut_subcommand(name, |sub| {
            sub.mut_arg("format", |arg| {
                arg.help("Output format: text (JSON requests exit 2)")
            })
        });
    }
    command = command.mut_subcommand("list", |sub| {
        sub.mut_arg("limit", |arg| arg.help("Max names listed (default: 400)"))
    });
    let (mut args, markers) = with_registered_trace(std::env::args_os().collect(), &mut command);
    let registered = markers.is_some();
    let marker_bound = time_args::rewrite(&mut args, &command, markers);
    let mut cli =
        Cli::from_arg_matches(&command.get_matches_from(args)).unwrap_or_else(|error| error.exit());
    if registered {
        if let Some(global) = cli.command.global_mut() {
            cap_registered_limit(global);
        }
    }
    match cli.command {
        Command::Build(a) => run_build(a),
        Command::List(a) => run_list(a),
        Command::Signal(a) => run_signal(a),
        Command::Wave(a) => run_wave(a),
        Command::Window(a) => run_window(a),
        Command::Inspect(a) => run_inspect(a),
        Command::Seek(a) => run_seek(a),
        Command::Serve => {
            if let Err(error) =
                bwave::serve::run_stdio(|path| trace_registration::store_structure(path).token())
            {
                if error.kind() != io::ErrorKind::BrokenPipe {
                    eprintln!("ERROR: serve failed: {error}");
                    process::exit(1);
                }
            }
        }
        Command::Value(a) => run_value(a),
        Command::Find(a) => run_find(a, marker_bound),
        Command::Sample(a) => run_sample(a, marker_bound),
        Command::Diff(a) => run_diff(a),
        Command::Distance(a) => run_distance(a),
        Command::Stats(a) => run_stats(a),
        Command::Overview(a) => run_overview(a),
        Command::Stuck(a) => run_stuck(a),
        Command::Register(a) => trace_registration::run(&a.file, &a.alias, a.build),
        Command::Markers(a) => markers::run(&a.extra),
        // `main` hands `gui` to the helper before clap parses it.
        Command::Gui(_) => unreachable!("`gui` is handed to the helper before parsing"),
        Command::Schema => run_schema(),
        Command::Docs(a) => run_docs(a),
        Command::Skill => run_skill(),
    }
}

#[cfg(test)]
mod build_worker_tests {
    use super::parallel_worker_counts;

    #[test]
    fn six_job_default_matches_promoted_topology() {
        assert_eq!(parallel_worker_counts(6, None, None, None), Ok((4, 1, 2)));
    }

    #[test]
    fn explicit_encoder_override_keeps_single_packer_default() {
        assert_eq!(
            parallel_worker_counts(6, None, Some(2), None),
            Ok((4, 2, 1))
        );
    }
}

#[cfg(test)]
mod current_help_tests {
    use super::Cli;
    use clap::CommandFactory;
    use serde::Deserialize;

    #[derive(Deserialize)]
    struct Policy {
        phrases: Vec<String>,
        version_prefixes: Vec<String>,
        fixtures: Vec<Fixture>,
    }

    #[derive(Deserialize)]
    struct Fixture {
        text: String,
        history: bool,
    }

    fn policy() -> Policy {
        serde_json::from_str(include_str!(
            "../../../tests/docs/current_version_history_policy.json"
        ))
        .expect("shared wording policy must be valid")
    }

    fn word_char(c: char) -> bool {
        c.is_alphanumeric() || c == '_'
    }

    fn has_phrase(text: &str, phrase: &str) -> bool {
        text.match_indices(phrase).any(|(index, _)| {
            text[..index]
                .chars()
                .next_back()
                .map_or(true, |c| !word_char(c))
                && text[index + phrase.len()..]
                    .chars()
                    .next()
                    .map_or(true, |c| !word_char(c))
        })
    }

    fn has_version(text: &str, prefixes: &[String]) -> bool {
        for prefix in prefixes {
            for (index, _) in text.match_indices(&format!("{prefix} ")) {
                if text[..index].chars().next_back().is_some_and(word_char) {
                    continue;
                }
                let suffix = &text[index + prefix.len() + 1..];
                let version = suffix.strip_prefix("version ").unwrap_or(suffix);
                let version = version.strip_prefix('v').unwrap_or(version);
                if let Some((major, rest)) = version.split_once('.') {
                    let minor: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
                    if !major.is_empty()
                        && major.chars().all(|c| c.is_ascii_digit())
                        && !minor.is_empty()
                    {
                        return true;
                    }
                }
            }
        }
        false
    }

    fn has_history(text: &str, policy: &Policy) -> bool {
        let normalized = text
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .to_lowercase();
        policy
            .phrases
            .iter()
            .any(|phrase| has_phrase(&normalized, phrase))
            || has_version(&normalized, &policy.version_prefixes)
    }

    fn check_help(command: &mut clap::Command, policy: &Policy) -> usize {
        let text = command.render_long_help().to_string();
        assert!(
            !has_history(&text, policy),
            "{} help contains history: {text}",
            command.get_name()
        );
        1 + command
            .get_subcommands_mut()
            .map(|child| check_help(child, policy))
            .sum::<usize>()
    }

    #[test]
    fn visible_native_help_describes_current_version() {
        assert!(check_help(&mut Cli::command(), &policy()) >= 18);
    }

    #[test]
    fn shared_wording_fixtures_match_native_guard() {
        let policy = policy();
        for fixture in &policy.fixtures {
            assert_eq!(
                has_history(&fixture.text, &policy),
                fixture.history,
                "{}",
                fixture.text
            );
        }
    }
}
