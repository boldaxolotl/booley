use std::path::Path;

use crate::format::Radix;
use crate::format::TriggerMode;
use crate::ExtractConfig;

use super::config::resolve_query_config;
use super::diagnostics::{
    beyond_range_message, did_you_mean, limit_warnings, no_match_message, no_signal_match,
    Diagnostics, QueryError,
};
use super::grid::{
    checked_cycle_base, edge_on_multi_bit_only, sampled_event_runs, sampled_events,
    union_cycle_runs, value_at_tick,
};
use super::queries::diff::{diff_result, resolve_time_to_tick};
use super::queries::distance::{
    distance_result, distance_summary, pair_summary, sampled_pair_segments, DistanceResult,
};
use super::queries::find::{find_result, FindResult};
use super::queries::list::{list_result, ListResult};
use super::queries::sample::sample_result;
use super::queries::snapshot::{value_result, ValueResult};
use super::queries::stats::{scan_stats, stats_result};
use super::queries::stuck::stuck_result;
use super::queries::trace::{signal_result, SignalResult};
use super::queries::wave::{wave_result, WaveResult};
use super::render::{render, Failed, QueryResult, TextResult};
use super::streams::{resolve_radix_map, resolve_streams, stored_scope_prefix};
use super::*;
#[test]
fn time_token_phase_checked_grid_overflow() {
    assert!(checked_cycle_base(6, 10, u64::MAX).is_err());
    assert_eq!(checked_cycle_base(5, 10, 18), Ok(25));
    assert_eq!(checked_cycle_base(5, 10, 15), Ok(15));
}

#[test]
fn issue_1098_virtual_and_real_statistics_share_occupied_run_semantics() {
    let events = vec![
        (0, "1".to_string()),
        (5, "1".to_string()),
        (10, "0".to_string()),
        (20, "1".to_string()),
        (30, "0".to_string()),
    ];
    for initial in ["x", "0"] {
        let stats = scan_stats(&events, 0, 30, false, initial, "held".into(), 1);
        assert_eq!(stats.transitions, 3);
        assert_eq!(stats.value_hist.get("1"), Some(&2));
        assert_eq!(stats.value_hist.get("0"), Some(&1));
        assert_eq!(stats.time_in_state.get("1"), Some(&20));
        assert_eq!(stats.time_in_state.get("0"), Some(&10));
        assert!(!stats.time_in_state.contains_key("x"));
    }
}

#[test]
fn issue_1098_unknown_occupancy_does_not_inflate_binary_coverage() {
    for unknown in ["x", "z"] {
        let events = vec![(10, "0".into()), (20, "1".into())];
        let stats = scan_stats(&events, 0, 30, false, unknown, "late".into(), 1);
        assert_eq!(stats.time_in_state.get(unknown), Some(&10));
        assert_eq!(stats.value_hist.get(unknown), Some(&1));
        assert_eq!(stats.value_pct, 100.0);
        let only_one = scan_stats(&[(10, "1".into())], 0, 20, false, unknown, "late".into(), 1);
        assert_eq!(only_one.value_pct, 50.0);
        assert_eq!(only_one.toggle_pct, 0.0);
        let wide = scan_stats(
            &[(10, "80".into())],
            0,
            20,
            false,
            unknown,
            "wide".into(),
            8,
        );
        assert_eq!(wide.toggle_pct, 0.0);
    }
    let mixed = scan_stats(
        &[(0, "x0".into()), (10, "z1".into())],
        0,
        20,
        false,
        "x",
        "mixed".into(),
        8,
    );
    assert_eq!(mixed.value_pct, 0.0);
    assert_eq!(mixed.toggle_pct, 12.5);
}

use std::io::BufReader;
use std::sync::atomic::{AtomicUsize, Ordering};

static TEST_COUNTER: AtomicUsize = AtomicUsize::new(0);

#[test]
fn issue_1421_sampling_uses_last_same_tick_write() {
    let transitions = vec![
        (0, "0".to_string()),
        (10, "1".to_string()),
        (10, "0".to_string()),
        (10, "1".to_string()),
        (10, "0".to_string()),
        (20, "1".to_string()),
    ];
    assert_eq!(value_at_tick(&transitions, 10), "0");
    assert_eq!(value_at_tick(&transitions, 15), "0");
    for before in 0..16 {
        for duplicates in 1..64 {
            for after in 0..16 {
                let mut records: Vec<_> = (0..before).map(|t| (t, t.to_string())).collect();
                records.extend((0..duplicates).map(|i| (20, i.to_string())));
                records.extend((0..after).map(|i| (30 + i, i.to_string())));
                assert_eq!(value_at_tick(&records, 20), (duplicates - 1).to_string());
                assert_eq!(value_at_tick(&records, 25), (duplicates - 1).to_string());
            }
        }
    }
}

#[test]
fn issue_1421_compressed_pairs_match_small_exhaustive_oracle() {
    for mask_a in 0u64..64 {
        let a: Vec<_> = (1..=6).filter(|c| mask_a & (1 << (c - 1)) != 0).collect();
        let runs_a = union_cycle_runs(a.iter().map(|&c| (c, c)).collect());
        for mask_b in 0u64..64 {
            let b: Vec<_> = (1..=6).filter(|c| mask_b & (1 << (c - 1)) != 0).collect();
            let runs_b = union_cycle_runs(b.iter().map(|&c| (c, c)).collect());
            for two_event in [false, true] {
                let expected: Vec<_> = if two_event {
                    a.iter()
                        .filter_map(|&a| b.iter().find(|&&b| b > a).map(|&b| (a, b)))
                        .collect()
                } else {
                    a.windows(2).map(|p| (p[0], p[1])).collect()
                };
                let segments =
                    sampled_pair_segments(&runs_a, two_event.then_some(runs_b.as_slice()));
                let actual: Vec<_> = segments
                    .iter()
                    .flat_map(|s| {
                        (0..s.count)
                            .map(move |i| (s.a + i, s.b + if s.consecutive_b { i } else { 0 }))
                    })
                    .collect();
                assert_eq!(actual, expected, "A={a:?} B={b:?} two={two_event}");
                if !expected.is_empty() {
                    let deltas: Vec<_> = expected.iter().map(|&(a, b)| b - a).collect();
                    assert_eq!(pair_summary(&segments), distance_summary(&deltas));
                }
            }
        }
    }
    let huge = sampled_pair_segments(
        &[(1, 100_000_000_000)],
        Some(&[(100_000_000_001, 100_000_000_001)]),
    );
    assert_eq!(huge.len(), 1);
    assert_eq!(
        pair_summary(&huge),
        "count=100000000000  min=1  max=100000000000  mean=50000000000.5  median=50000000000.5"
    );
}

#[test]
fn issue_1421_compressed_samples_match_grid_oracle() {
    let mut cache = build_cache("$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! sig $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#100\n1!\n");
    cache.override_clock(10, 0, "test_clock");
    let transitions = vec![
        (0, "0"),
        (7, "1"),
        (9, "0"),
        (20, "1"),
        (31, "x"),
        (39, "z"),
        (60, "0"),
        (91, "1"),
    ]
    .into_iter()
    .map(|(t, v)| (t, v.to_string()))
    .collect::<Vec<_>>();
    for (start_tick, base) in [(0, 0), (5, 5), (4, 5), (25, 25), (105, 105)] {
        let grid = SyncGrid {
            start: start_tick,
            base,
            period: 10,
            pre_edge: false,
        };
        for start in 0..=12 {
            for end in start..=12 {
                let cfg = ExtractConfig {
                    time_min: start,
                    time_max: Some(end),
                    ..Default::default()
                };
                for width in [1, 4] {
                    for value in ["0", "1", "x", "z", "rising", "falling", "change"] {
                        let expected: Vec<_> =
                            sampled_events(&cache, &cfg, grid, &transitions, width, value)
                                .filter_map(|(cycle, _, matched)| matched.then_some(cycle))
                                .collect();
                        let runs =
                            sampled_event_runs(&cache, &cfg, &grid, &transitions, width, value);
                        let actual: Vec<_> = runs.iter().flat_map(|&(lo, hi)| lo..=hi).collect();
                        assert_eq!(
                            actual, expected,
                            "base={base} window={start}:{end} width={width} value={value}"
                        );
                    }
                }
            }
        }
    }
}

/// Build an FST store from VCD text via the streaming build handler and
/// load it back through the query-facing `ColumnCache` interface.
fn build_cache(vcd_text: &str) -> ColumnCache {
    build_cache_with(vcd_text, ColumnCache::load_from_file)
}

fn build_cache_with(
    vcd_text: &str,
    load: fn(&Path) -> Result<ColumnCache, crate::fst::StoreLoadError>,
) -> ColumnCache {
    let n = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
    let path =
        std::env::temp_dir().join(format!("bwave_cache_test_{}_{}.fst", std::process::id(), n));
    let mut reader = BufReader::new(vcd_text.as_bytes());
    let header = crate::parser::parse_header(&mut reader);
    let mut h =
        crate::fst::FstBuildHandler::new(&header, None, &path).expect("open fst for writing");
    h.parse_bytes(&mut reader, None).unwrap();
    h.finalize_and_write().unwrap();
    let cache = load(&path).expect("load fst");
    let _ = std::fs::remove_file(&path);
    cache
}

const BASIC_VCD: &str = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 1 \" rstn $end
$var wire 8 # data [7:0] $end
$upscope $end
$enddefinitions $end
#0
0!
0\"
b00000000 #
#5
1!
#10
0!
#15
1!
1\"
#20
0!
#25
1!
b00001010 #
#30
0!
";

#[test]
fn test_load_directory_and_clock() {
    let cache = build_cache(BASIC_VCD);
    assert_eq!(cache.signals.len(), 3);
    assert_eq!(cache.signals[0].name, "tb.clk");
    assert_eq!(cache.signals[1].name, "tb.rstn");
    assert_eq!(cache.signals[2].name, "tb.data[7:0]");
    assert_eq!(cache.signals[2].width, 8);
    // clock re-derived from content: rises at 5 and 15 -> period 10
    assert_eq!(cache.clock_period_ticks, 10);
    assert_eq!(cache.first_rise_tick, 5);
    assert_eq!(cache.sim_end_tick, 30);
    assert_eq!(cache.timescale_str, "1ns");
}

#[test]
fn load_without_probe_reads_no_clock_or_reset() {
    let probed = build_cache(BASIC_VCD);
    assert_eq!(probed.clock_period_ticks, 10);
    assert!(probed.reset.is_some());
    let bare = build_cache_with(BASIC_VCD, ColumnCache::load_without_probe);
    assert_eq!(bare.clock_period_ticks, 0);
    assert!(bare.reset.is_none());
    assert_eq!(bare.read_transitions(0).len(), 7);
}

#[test]
fn test_read_transitions_canonical_values() {
    let cache = build_cache(BASIC_VCD);
    let data = cache.read_transitions(2);
    // pure-binary multi-bit values report as stripped uppercase hex
    assert_eq!(data, vec![(0, "0".to_string()), (25, "A".to_string())]);
    let clk = cache.read_transitions(0);
    assert_eq!(clk.len(), 7);
    assert_eq!(clk[0], (0, "0".to_string()));
    assert_eq!(clk[1], (5, "1".to_string()));
}

#[test]
fn test_read_transitions_range_window() {
    let cache = build_cache(BASIC_VCD);
    let (before, in_range) = cache.read_transitions_range(0, 10, 20);
    assert_eq!(before.as_deref(), Some("1")); // value entering the window
    assert_eq!(
        in_range,
        vec![
            (10, "0".to_string()),
            (15, "1".to_string()),
            (20, "0".to_string())
        ]
    );
}

#[test]
fn test_value_at_tick_direct() {
    let cache = build_cache(BASIC_VCD);
    assert_eq!(cache.value_at_tick_direct(2, 0), "0");
    assert_eq!(cache.value_at_tick_direct(2, 24), "0");
    assert_eq!(cache.value_at_tick_direct(2, 25), "A");
    assert_eq!(cache.value_at_tick_direct(2, 30), "A");
}

#[test]
fn test_no_transitions_signal() {
    let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 4 ! quiet [3:0] $end
$upscope $end
$enddefinitions $end
#0
#10
";
    let cache = build_cache(vcd);
    assert_eq!(cache.signals.len(), 1);
    // never dumped: the FST frame materializes x at t=0
    let t = cache.read_transitions(0);
    assert!(t.is_empty() || t == vec![(0, "x".to_string())]);
}

#[test]
fn test_alias_dedup_in_match_signals() {
    let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! sig_a $end
$var wire 1 ! sig_b $end
$var wire 1 \" other $end
$upscope $end
$enddefinitions $end
#0
0!
0\"
#5
1!
";
    let cache = build_cache(vcd);
    assert_eq!(cache.signals.len(), 3);
    // aliases share a group id; distinct signals do not
    assert_eq!(cache.signals[0].group_id, cache.signals[1].group_id);
    assert_ne!(cache.signals[0].group_id, cache.signals[2].group_id);
    // '*' keeps the LAST alias of each group plus the distinct signal
    let matched = cache.match_signals(&["*".to_string()]).expect("valid glob");
    assert_eq!(matched.len(), 2);
    assert_eq!(cache.signals[matched[0]].name, "tb.sig_b");
    assert_eq!(cache.signals[matched[1]].name, "tb.other");
    // both aliases read the same stream
    assert_eq!(cache.read_transitions(0), cache.read_transitions(1));
}

#[test]
fn test_detect_clock_from_pattern() {
    let cache = build_cache(BASIC_VCD);
    let (period, first_rise, name) = cache.detect_clock_from_pattern("*clk*").expect("detect");
    assert_eq!(period, 10);
    assert_eq!(first_rise, 5);
    assert_eq!(name, "tb.clk");
    assert!(cache.detect_clock_from_pattern("*nope*").is_err());
    // multi-bit signals are not clock candidates
    assert!(cache.detect_clock_from_pattern("*data*").is_err());
    // a stuck signal has < 2 rising edges
    assert_eq!(cache.detect_clock_from_pattern("*rstn*").unwrap().0, 0);
}

#[test]
fn test_override_clock_workflow() {
    let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 1 \" clk2 $end
$upscope $end
$enddefinitions $end
#0
0!
0\"
#5
1!
#10
0!
1\"
#15
1!
#20
0!
0\"
#25
1!
#30
0!
1\"
";
    let mut cache = build_cache(vcd);
    // primary clock: clk (period 10); clk2 has period 20
    assert_eq!(cache.clock_period_ticks, 10);
    let (p2, f2, n2) = cache.detect_clock_from_pattern("*clk2*").expect("clk2");
    assert_eq!((p2, f2), (20, 10));
    cache.override_clock(p2, f2, &n2);
    assert_eq!(cache.clock_period_ticks, 20);
    assert_eq!(cache.first_rise_tick, 10);
    assert_eq!(cache.clock_id, "tb.clk2");
    // transition data is unaffected by a display-clock override
    assert_eq!(cache.read_transitions(0).len(), 7);
}

#[test]
fn test_tick_to_cycle() {
    assert_eq!(tick_to_cycle(0, 5, 10), 0); // before the cycle base
    assert_eq!(tick_to_cycle(5, 5, 10), 1);
    assert_eq!(tick_to_cycle(14, 5, 10), 1);
    assert_eq!(tick_to_cycle(15, 5, 10), 2);
    assert_eq!(tick_to_cycle(25, 5, 10), 3);
}

#[test]
fn test_value_at_tick_helper() {
    let transitions = vec![
        (0u64, "0".to_string()),
        (10, "1".to_string()),
        (20, "A".to_string()),
    ];
    assert_eq!(value_at_tick(&transitions, 0), "0");
    assert_eq!(value_at_tick(&transitions, 9), "0");
    assert_eq!(value_at_tick(&transitions, 10), "1");
    assert_eq!(value_at_tick(&transitions, 100), "A");
    assert_eq!(value_at_tick(&[], 5), "x");
}

#[test]
fn test_minimal_xz() {
    assert_eq!(minimal_xz("xxxx01".to_string()), "x01");
    assert_eq!(minimal_xz("0001z".to_string()), "1z");
    assert_eq!(minimal_xz("0z1".to_string()), "0z1");
    assert_eq!(minimal_xz("zzz".to_string()), "z");
    assert_eq!(minimal_xz("0".to_string()), "0");
    assert_eq!(minimal_xz("0101".to_string()), "0101");
}

// -- Diagnostic wording pins -----------------------------------------
//
// These pin the wording of the native diagnostics themselves. Callers read
// the exit code and the JSON envelope, not this text.

#[test]
fn no_match_message_keeps_its_wording() {
    let cache = build_cache(SCOPED_VCD);
    let msg = no_match_message(&["nope".to_string()], &cache);
    assert!(
        msg.to_lowercase().contains("no signals match"),
        "wording lost from: {msg}"
    );
    // Nothing to suggest for a bare name: byte-identical to the old line.
    assert_eq!(
        msg,
        "no signals match pattern(s) 'nope' (4 signals in store; try `bwave list` \
         or a broader -s glob); bare names match the end of the full path; use \
         `*name*` to match a substring"
    );
}

#[test]
fn no_match_message_suggests_anchored_form_before_hint() {
    let cache = build_cache(SCOPED_VCD);
    let msg = no_match_message(&["u_core.*".to_string()], &cache);
    assert_eq!(
        msg,
        "no signals match pattern(s) 'u_core.*'; did you mean 'TOP.tb.dut.u_core.*'? \
         (4 signals in store; try `bwave list` or a broader -s glob)"
    );
}

/// Common scope `TOP.tb.`: `dut` appears under it and again under `other`.
const SCOPED_VCD: &str = "\
$timescale 1ns $end
$scope module TOP $end
$scope module tb $end
$var wire 1 ! clk $end
$scope module dut $end
$var wire 1 \" valid $end
$scope module u_core $end
$var wire 4 # state [3:0] $end
$upscope $end
$upscope $end
$scope module other $end
$scope module dut $end
$var wire 1 $ flag $end
$upscope $end
$upscope $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
0\"
b0 #
0$
#5
1!
";

#[test]
fn relative_glob_selects_list_tree_signals() {
    let cache = build_cache(SCOPED_VCD);
    assert_eq!(cache.scope_prefix(), "TOP.tb.");
    let names = |pattern: &str| -> Vec<String> {
        cache
            .match_signals(&[pattern.to_string()])
            .expect("valid glob")
            .into_iter()
            .map(|i| cache.signals[i].name.clone())
            .collect()
    };
    // `dut.*` is what `list` prints under dut; other.dut.flag is outside it.
    assert_eq!(
        names("dut.*"),
        vec!["TOP.tb.dut.valid", "TOP.tb.dut.u_core.state[3:0]"]
    );
    // Full-path and `*`-led globs keep their meaning.
    assert_eq!(names("TOP.tb.dut.*"), names("dut.*"));
    assert_eq!(names("*dut.*").len(), 3);
    // A relative glob cannot climb above the scope.
    assert!(names("tb.*").is_empty());
}

#[test]
fn list_total_miss_names_the_anchored_form() {
    let cache = build_cache(SCOPED_VCD);
    let suggestions = cache.anchored_suggestions(&["u_core.*".to_string(), "tb.*".to_string()]);
    assert_eq!(suggestions, vec!["TOP.tb.dut.u_core.*", "TOP.tb.*"]);
    assert_eq!(
        did_you_mean(&suggestions).as_deref(),
        Some("did you mean 'TOP.tb.dut.u_core.*', 'TOP.tb.*'?")
    );
    assert_eq!(did_you_mean(&[]), None);
    assert!(cache
        .anchored_suggestions(&["nothing_here.*".to_string()])
        .is_empty());
    // The JSON total miss lists them; a match leaves the field out.
    let (json, _) = list_json(&cache, &["u_core.*"], 10);
    assert_eq!(
        json["data"]["suggestions"],
        serde_json::json!(["TOP.tb.dut.u_core.*"])
    );
    let (json, _) = list_json(&cache, &["dut.*"], 10);
    assert_eq!(json["data"].get("suggestions"), None);
}

#[test]
fn beyond_range_message_keeps_its_wording() {
    let msg = beyond_range_message("900");
    assert!(
        msg.to_lowercase().contains("beyond simulation range"),
        "wording lost from: {msg}"
    );
}

#[test]
fn empty_store_message_keeps_its_wording() {
    let msg = no_signals_in_store_message();
    assert!(
        msg.to_lowercase().contains("has no signals"),
        "wording lost from: {msg}"
    );
}
#[test]
fn issue_1100_zero_cycle_base_query_agreement() {
    const CHILD: &str = "BOOLEY_ISSUE_1100_ZERO_BASE_CHILD";
    if let Ok(query) = std::env::var(CHILD) {
        println!();
        let mut cache = build_cache("$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! sig $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#7\n1!\n#9\n0!\n#17\n1!\n#19\n0!\n#27\n1!\n#29\n0!\n");
        cache.override_clock(10, 0, "test_clock");
        let name = if query.ends_with("virtual") {
            "v"
        } else {
            "sig"
        };
        let mut cfg = ExtractConfig {
            patterns: vec![name.into()],
            with_reset: true,
            time_min: 2,
            time_max: Some(2),
            virtual_defs: vec!["v=tb.sig=='b1".into()],
            ..Default::default()
        };
        let trigger = if query.contains("literal-") {
            cfg.time_min = 1;
            cfg.time_max = Some(3);
            "0"
        } else {
            "change"
        };
        if query.starts_with("find:") {
            cfg.find_pattern = Some(name.into());
            cfg.find_value = Some(trigger.into());
            find_value_from_cache(&cache, &cfg);
        } else if query.starts_with("sample:") {
            cfg.sample_at_pattern = Some(name.into());
            cfg.sample_at_value = Some(trigger.into());
            sample_at_from_cache(&cache, &cfg);
        } else {
            cfg.distance_a = Some((name.into(), trigger.into()));
            if query.ends_with(":mixed-forward") {
                cfg.distance_a = Some(("sig".into(), "rising".into()));
                cfg.distance_b = Some(("v".into(), "change".into()));
            } else if query.ends_with(":mixed-reverse") {
                cfg.distance_a = Some(("v".into(), "change".into()));
                cfg.distance_b = Some(("sig".into(), "falling".into()));
            } else if query.ends_with(":directional-only") {
                cfg.distance_a = Some(("sig".into(), "rising".into()));
            }
            distance_from_cache(&cache, &cfg);
        }
        return;
    }
    for kind in [
        "physical",
        "virtual",
        "mixed-forward",
        "mixed-reverse",
        "directional-only",
        "literal-physical",
        "literal-virtual",
    ] {
        for command in ["find", "sample", "distance"] {
            if !kind.contains("physical") && !kind.contains("virtual") && command != "distance" {
                continue;
            }
            let mut child = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "cache::tests::issue_1100_zero_cycle_base_query_agreement",
                    "--nocapture",
                    "--test-threads=1",
                ])
                .env(CHILD, format!("{command}:{kind}"))
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .unwrap();
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
            while child.try_wait().unwrap().is_none() {
                if std::time::Instant::now() >= deadline {
                    child.kill().unwrap();
                    panic!("zero-base query timeout");
                }
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            let output = child.wait_with_output().unwrap();
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            let text = String::from_utf8(output.stdout).unwrap();
            let rows = text
                .lines()
                .filter(|line| {
                    line.starts_with("cycle ")
                        || line
                            .split_whitespace()
                            .next()
                            .is_some_and(|token| token.parse::<u64>().is_ok())
                        || line.starts_with("@ ")
                })
                .collect::<Vec<_>>()
                .join("\n");
            let name = if kind.ends_with("virtual") {
                "v"
            } else {
                "sig"
            };
            // Raw pulses never survive the zero-based sampled grid.
            // Literal zero matches all three samples, including cycle 1.
            let expected = if kind.starts_with("literal-") {
                match command {
                    "find" => format!("cycle 1 {name} 0\ncycle 2 {name} 0\ncycle 3 {name} 0"),
                    "sample" => format!("1 {name} 0\n2 {name} 0\n3 {name} 0"),
                    _ => "@ 1 -> @ 2  d=1\n@ 2 -> @ 3  d=1".into(),
                }
            } else {
                String::new()
            };
            assert_eq!(rows, expected, "{command} {kind}: {text}");
        }
    }
}

#[test]
fn issue_1108_direct_diff_unit_provenance() {
    let mut cache = build_cache(BASIC_VCD);
    cache.ticks_to_ns = 0.001;
    cache.timescale_exponent = Some(-12);
    cache.sim_end_tick = 100_000;
    let mut cfg = ExtractConfig {
        async_mode: true,
        ..Default::default()
    };
    assert_eq!(
        resolve_time_to_tick(&cache, &cfg, 35, 0).map(|t| t.0),
        Some(35_000)
    );
    cfg.diff_strs = Some(("35t".to_string(), "95t".to_string()));
    assert_eq!(
        resolve_time_to_tick(&cache, &cfg, 35, 0).map(|t| t.0),
        Some(35)
    );
    for provenance in [None, Some(("0t".to_string(), "1t".to_string()))] {
        cfg.diff_strs = provenance;
        assert_eq!(resolve_time_to_tick(&cache, &cfg, -1, 0).map(|t| t.0), None);
        assert_eq!(
            resolve_time_to_tick(&cache, &cfg, 100_001, 0).map(|t| t.0),
            None
        );
    }
}

#[test]
fn issue_1108_distance_summary_even_and_overflow() {
    assert_eq!(
        distance_summary(&[1, 3, 6, 15]),
        "count=4  min=1  max=15  mean=6.2  median=4.5"
    );
    assert_eq!(
        distance_summary(&[7]),
        "count=1  min=7  max=7  mean=7.0  median=7.0"
    );
    let summary = distance_summary(&[u64::MAX, u64::MAX]);
    assert!(summary.contains("count=2"));
    assert!(summary.contains("mean=18446744073709551616.0  median=18446744073709551616.0"));
}
#[test]
fn time_token_exact_legacy_cache_bounds() {
    let mut cache = build_cache("$timescale 1ps $end\n$scope module tb $end\n$var wire 1 ! data $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#10000000000000000000\n1!\n");
    let cfg = ExtractConfig::default();
    assert_eq!(
        resolve_time_to_tick(&cache, &cfg, 10_000_000_000_000_000, 0).map(|t| t.0),
        Some(10_000_000_000_000_000_000)
    );
    assert_eq!(
        resolve_time_to_tick(&cache, &cfg, i64::MAX, 0).map(|t| t.0),
        None
    );
    cache.timescale_exponent = None;
    assert_eq!(
        resolve_time_to_tick(&cache, &cfg, 123, 0).map(|t| t.0),
        Some(123)
    );
}

#[test]
fn time_token_exact_legacy_snapshot_unsigned() {
    const CHILD: &str = "BWAVE_EXACT_LEGACY_SNAPSHOT_CHILD";
    if std::env::var_os(CHILD).is_some() {
        let cache = build_cache("$timescale 1ps $end\n$scope module tb $end\n$var wire 1 ! data $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#10000000000000000000\n1!\n");
        snapshot_from_cache(
            &cache,
            &ExtractConfig {
                at_time: Some(10_000_000_000_000_000),
                json_format: true,
                ..Default::default()
            },
        );
        diff_from_cache(
            &cache,
            &ExtractConfig {
                diff_points: Some((9_999_999_999_999_999, 10_000_000_000_000_000)),
                ..Default::default()
            },
        );
        return;
    }
    let mut child = std::process::Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "cache::tests::time_token_exact_legacy_snapshot_unsigned",
            "--nocapture",
        ])
        .env(CHILD, "1")
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .unwrap();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    while child.try_wait().unwrap().is_none() {
        if std::time::Instant::now() >= deadline {
            child.kill().unwrap();
            panic!("snapshot timeout");
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let text = String::from_utf8(output.stdout).unwrap();
    assert!(
        text.contains("\"target_tick\": 10000000000000000000"),
        "{text}"
    );
    assert!(text.contains("\"value\": \"1\""), "{text}");
    assert!(
        text.lines()
            .any(|line| line.split_whitespace().collect::<Vec<_>>()
                == ["data", "@9999999999999999=0", "@10000000000000000=1"]),
        "{text}"
    );
}

#[test]
fn time_token_exact_parent_grid_error_precedes_conversion() {
    let mut cache = build_cache("$timescale 1ps $end\n$scope module tb $end\n$var wire 1 ! rstn $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#18446744073709551615\n1!\n");
    cache.first_rise_tick = 6;
    cache.clock_period_ticks = 10;
    cache.select_reset("tb.rstn").unwrap();
    let policy = ExtractConfig::default();
    assert_eq!(
        resolve_time_token(&cache, &policy, &crate::format::TimeToken::Nano(i64::MAX)).unwrap_err(),
        "cycle base is beyond simulation tick range"
    );
}

#[test]
fn time_token_exact_config_destinations() {
    let mut cfg = ExtractConfig {
        async_mode: true,
        time_str: Some("1369600ps:1369700ps".into()),
        at_str: Some("1369600ps".into()),
        diff_strs: Some(("1369500ps".into(), "1369600ps".into())),
        marker_tokens: vec![("edge".into(), crate::format::TimeToken::Pico(1369600))],
        ..Default::default()
    };
    let mut cache = build_cache(BASIC_VCD);
    cache.timescale_exponent = Some(-12);
    cfg.resolve_time_tokens(&cache).unwrap();
    assert_eq!((cfg.time_min, cfg.time_max), (1369600, Some(1369700)));
    assert_eq!(cfg.at_time, Some(1369600));
    assert_eq!(cfg.diff_points, Some((1369500, 1369600)));
    assert_eq!(cfg.markers, vec![("edge".into(), 1369600)]);
}

#[test]
fn signal_stream_unifies_stored_and_virtual_traversal_and_range_reads() {
    let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 4 ! bus $end
$var wire 1 \" flag $end
$upscope $end
$enddefinitions $end
#0
b0000 !
0\"
#10
b0101 !
1\"
#20
bxxxx !
1\"
#30
b0101 !
0\"
#40
b0001 !
1\"
";
    let cache = build_cache(vcd);
    let cfg = ExtractConfig {
        virtual_defs: vec![
            "helper=tb.bus=='h5".into(),
            "v=helper && tb.flag=='b1".into(),
        ],
        ..Default::default()
    };
    let bank = VirtualBank::try_new(&cache, &cfg).expect("valid virtuals");
    assert_eq!(bank.names(), &["helper".to_string(), "v".to_string()]);
    assert!(bank.entries.get().is_none());

    let selection = resolve_streams(
        &cache,
        &bank,
        &["tb.bus".into(), "v".into()],
        &mut Diagnostics::default(),
    )
    .expect("valid patterns");
    assert_eq!(selection.streams.len(), 2);
    let stored_stream = selection.streams[0];
    let virtual_stream = selection.streams[1];
    assert_eq!(stored_stream.name(), "tb.bus");
    assert_eq!(virtual_stream.name(), "v");
    assert!(!stored_stream.is_virtual());
    assert!(virtual_stream.is_virtual());
    assert_eq!(stored_stream.width(), 4);
    assert_eq!(virtual_stream.width(), 1);
    assert_eq!(stored_stream.initial_value(), "x");
    assert_eq!(virtual_stream.initial_value(), "0");

    let prefix = stored_scope_prefix(&selection.streams);
    assert_eq!(prefix, "tb.");
    assert_eq!(stored_stream.display_name(&prefix), "bus");
    assert_eq!(virtual_stream.display_name(&prefix), "v");

    // Multi-bit stored + 1-bit virtual is NOT all-multi-bit.
    assert!(edge_on_multi_bit_only(
        &[stored_stream],
        TriggerMode::Rising
    ));
    assert!(!edge_on_multi_bit_only(
        &selection.streams,
        TriggerMode::Rising
    ));

    for stream in &selection.streams {
        let full = stream.transitions();
        let (before, window) = stream.read_range(10, 35);
        for tick in [10, 15, 20, 25, 30, 35] {
            assert_eq!(
                value_in_window(before.as_deref(), &window, tick, stream.initial_value()),
                value_at_tick(&full, tick),
                "stream {} disagreed at tick {}",
                stream.name(),
                tick
            );
        }
        // Start window between transitions so tick 15 hits the `end == 0` -> `before` branch.
        let (mid_before, mid_window) = stream.read_range(15, 35);
        assert!(mid_before.is_some());
        assert_eq!(
            value_in_window(
                mid_before.as_deref(),
                &mid_window,
                15,
                stream.initial_value()
            ),
            value_at_tick(&full, 15),
            "stream {} disagreed on mid-window before value at tick 15",
            stream.name()
        );
    }
    // `before = None` with `end == 0` must fall back to `default_initial`.
    assert_eq!(value_in_window(None, &[(10, "1".into())], 5, "x"), "x");
    assert_eq!(value_in_window(None, &[(10, "1".into())], 5, "0"), "0");
    // X on tb.bus at tick 20 forces composed virtual predicate `v` to "0".
    assert_eq!(value_at_tick(&virtual_stream.transitions(), 10), "1");
    assert_eq!(value_at_tick(&virtual_stream.transitions(), 20), "0");
    assert_eq!(value_at_tick(&virtual_stream.transitions(), 40), "0");
}

#[test]
fn signal_stream_point_evaluation_skips_full_virtual_materialization() {
    let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 4 ! bus $end
$var wire 1 \" flag $end
$upscope $end
$enddefinitions $end
#0
b0000 !
0\"
#10
b0101 !
1\"
#20
bxxxx !
1\"
#30
bzzzz !
1\"
";
    let cache = build_cache(vcd);
    let cfg = ExtractConfig {
        virtual_defs: vec![
            "helper=tb.bus=='h5".into(),
            "v=helper && tb.flag=='b1".into(),
        ],
        ..Default::default()
    };
    let bank = VirtualBank::try_new(&cache, &cfg).expect("valid virtuals");
    let selection = resolve_streams(
        &cache,
        &bank,
        &["tb.bus".into(), "v".into()],
        &mut Diagnostics::default(),
    )
    .expect("valid patterns");

    assert_eq!(
        evaluate_streams_at_tick(&cache, &selection.streams, 10, Some(10)),
        vec!["5".to_string(), "1".to_string()]
    );
    assert_eq!(
        evaluate_streams_at_tick(&cache, &selection.streams, 20, Some(20)),
        vec!["x".to_string(), "0".to_string()]
    );
    assert_eq!(
        evaluate_streams_at_tick(&cache, &selection.streams, 30, Some(30)),
        vec!["z".to_string(), "0".to_string()]
    );
    assert_eq!(
        evaluate_streams_at_tick(&cache, &selection.streams, 10, None),
        vec!["x".to_string(), "x".to_string()]
    );
    // Point queries must never materialize full virtual transition vectors.
    assert!(bank.entries.get().is_none());
}

const RESET_LINE: &str = "# reset: tb.rstn (active-low by name, auto) deasserts @ 15ns; \
     1 cycle skipped (--with-reset to include)";
const MEM_HINT: &str = "(indexed element: simulators do not dump unpacked array/memory elements \
     by default — probe the element into a wire, or check `bwave list -s '*mem*'` for what was \
     dumped)";

fn owned(patterns: &[&str]) -> Vec<String> {
    patterns.iter().map(|p| p.to_string()).collect()
}

#[test]
fn query_context_diagnostics_show_in_text_mode_only() {
    let cache = build_cache(BASIC_VCD);
    let cfg = ExtractConfig {
        patterns: owned(&["data"]),
        window_flag: Some("-t 99:100".into()),
        time_min: 99,
        time_max: Some(100),
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let resolved = resolve_query_config(&cache, &cfg, &mut diagnostics).expect("valid query");
    let window = "-t 99:100 lies outside the trace: counted cycles are 1..2 (counted after \
                  reset), and the trace ends at 30ns";
    assert_eq!(
        diagnostics.lines(false),
        [format!("# WARNING: {window}").as_str(), RESET_LINE]
    );
    assert!(diagnostics.lines(true).is_empty());
    assert_eq!(resolved.warnings, [window]);
    assert!(resolved.reset_report.is_some());
}

#[test]
fn selection_reports_misses_in_both_modes() {
    let cache = build_cache(BASIC_VCD);
    let mut diagnostics = Diagnostics::default();
    let selection = cache
        .select_signals(
            &owned(&["data", "nomatch", "mem[3]", "mem[4]"]),
            &[],
            &mut diagnostics,
        )
        .expect("partial miss");
    assert_eq!(selection.stored, [2]);
    let hint = format!("#   {MEM_HINT}");
    let expected = [
        "# WARNING: no signals match 'nomatch' — filter dropped",
        "# WARNING: no signals match 'mem[3]' — filter dropped",
        hint.as_str(),
        "# WARNING: no signals match 'mem[4]' — filter dropped",
        "# 3 of 4 -s patterns matched nothing",
        "# rows for these patterns are missing from the result; the signal may never have \
         been dumped — check `bwave list`",
    ];
    assert_eq!(diagnostics.lines(false), expected);
    assert_eq!(diagnostics.lines(true), expected);
}

#[test]
fn bad_glob_and_total_miss_are_query_errors() {
    let cache = build_cache(BASIC_VCD);
    let bad_glob = "ERROR: invalid glob pattern '[oops': error parsing glob '[oops': unclosed \
                    character class; missing ']'";
    let error = cache
        .select_signals(&owned(&["[oops"]), &[], &mut Diagnostics::default())
        .err()
        .expect("bad glob");
    assert!(matches!(error, QueryError::BadPattern(_)));
    assert_eq!(error.lines(), [bad_glob]);

    let miss = no_signal_match(&owned(&["mem[3]", "mem[4]"]), &cache);
    assert_eq!(
        miss.lines(),
        [
            "ERROR: no signals match pattern(s) 'mem[3]', 'mem[4]' (3 signals in store; try \
             `bwave list` or a broader -s glob); bare names match the end of the full path; \
             use `*name*` to match a substring"
                .to_string(),
            format!("  {MEM_HINT}"),
        ]
    );

    let cfg = ExtractConfig {
        patterns: owned(&["[oops"]),
        explicit_selectors: true,
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let error = resolve_query_config(&cache, &cfg, &mut diagnostics)
        .err()
        .expect("bad glob");
    assert!(matches!(error, QueryError::BadPattern(_)));
    assert_eq!(diagnostics.lines(false), [RESET_LINE]);
}

#[test]
fn radix_collision_and_limit_diagnostics() {
    let cache = build_cache(BASIC_VCD);
    let cfg = ExtractConfig {
        patterns: owned(&["data", "data"]),
        signal_radixes: vec![("data".into(), Radix::Hex), ("data".into(), Radix::Dec)],
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let (radixes, warnings) = resolve_radix_map(&cache, &[2], &cfg, &mut diagnostics);
    let collision = "signal 'tb.data[7:0]' matched by multiple -s patterns with different \
                     radixes ([Hex, Dec]); using last: Dec";
    assert_eq!(radixes.get(&2), Some(&Radix::Dec));
    assert_eq!(warnings, [collision]);
    let line = format!("# WARNING: {collision}");
    assert_eq!(diagnostics.lines(false), [line.as_str()]);
    assert_eq!(diagnostics.lines(true), [line.as_str()]);

    let cfg = ExtractConfig {
        max_lines: 1,
        ..Default::default()
    };
    let limit = "# WARNING: limit (1) reached, output truncated";
    let mut diagnostics = Diagnostics::default();
    assert!(limit_warnings(&cfg, 1, &mut diagnostics).is_empty());
    assert!(diagnostics.lines(false).is_empty());
    assert_eq!(limit_warnings(&cfg, 2, &mut diagnostics), [limit]);
    assert_eq!(diagnostics.lines(false), [limit]);
    assert!(diagnostics.lines(true).is_empty());
}

/// Period 10, then no edge between ticks 15 and 55.
const STOPPED_VCD: &str = "$timescale 1ns $end\n$scope module tb $end\n\
    $var wire 1 ! clk $end\n$upscope $end\n$enddefinitions $end\n\
    #0\n0!\n#5\n1!\n#10\n0!\n#15\n1!\n#20\n0!\n#55\n1!\n#60\n0!\n";

#[test]
fn clock_stopped_lines_show_in_text_mode_only() {
    let cache = build_cache(STOPPED_VCD);
    for (cfg, line) in [
        (
            ExtractConfig {
                find_pattern: Some("clk".into()),
                ..Default::default()
            },
            "# clk stopped 3:5 (excluded from level matching)",
        ),
        (
            ExtractConfig {
                diff_points: Some((0, 6)),
                ..Default::default()
            },
            "# clk stopped 3:5",
        ),
    ] {
        let mut diagnostics = Diagnostics::default();
        resolve_query_config(&cache, &cfg, &mut diagnostics).expect("valid query");
        assert!(diagnostics.lines(false).contains(&line), "{diagnostics:?}");
        assert!(diagnostics.lines(true).is_empty());
    }
}

/// Run `signal` in process: its diagnostics, then what the renderer writes to
/// stdout and stderr in the output mode.
fn run_signal(cache: &ColumnCache, cfg: &ExtractConfig) -> (Diagnostics, String, String) {
    let mut diagnostics = Diagnostics::default();
    let result: SignalResult = signal_result(cache, cfg, &mut diagnostics).expect("valid query");
    let (out, err) = rendered(result, cfg.json_format);
    (diagnostics, out, err)
}

/// What the renderer writes to stdout and stderr in the output mode.
fn rendered<R: QueryResult>(result: R, json_format: bool) -> (String, String) {
    let (mut out, mut err) = (Vec::new(), Vec::new());
    render(result, json_format, &mut out, &mut err).expect("in-memory writers");
    let text = |bytes| String::from_utf8(bytes).expect("UTF-8 output");
    (text(out), text(err))
}

fn run_list(
    cache: &ColumnCache,
    patterns: &[&str],
    tree: bool,
    limit: usize,
    json_format: bool,
) -> (String, String) {
    let mut diagnostics = Diagnostics::default();
    let inherited = owned(&["# WRAPPED"]);
    let result: ListResult = list_result(
        cache,
        &owned(patterns),
        tree,
        limit,
        &inherited,
        &mut diagnostics,
    )
    .expect("valid query");
    assert!(diagnostics.lines(false).is_empty(), "{diagnostics:?}");
    rendered(result, json_format)
}

/// The `list` envelope, after checking that nothing went to stderr unless the
/// store is empty.
fn list_json(cache: &ColumnCache, patterns: &[&str], limit: usize) -> (serde_json::Value, String) {
    let (out, err) = run_list(cache, patterns, false, limit, true);
    let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
    assert_eq!(json["command"], "list");
    if !cache.signals.is_empty() {
        assert_eq!(err, "", "{patterns:?}");
    }
    (json, err)
}

#[test]
fn list_result_renders_text_and_json() {
    let cache = build_cache(BASIC_VCD);
    let rows = "clk                            wire     1-bit\n\
                rstn                           wire     1-bit\n";
    let footer = "# scope: tb\n# WARNING: limit (2) reached — showing 2 of 3 signals; \
                  narrow with -s PATTERN, use --tree, or raise --limit\n";
    assert_eq!(
        run_list(&cache, &["*"], false, 2, false),
        (rows.to_string(), footer.to_string())
    );

    let (json, _) = list_json(&cache, &["*"], 2);
    assert_eq!(
        json["data"],
        serde_json::json!({
            "scope_prefix": "tb",
            "root_scopes": ["tb"],
            "signal_count": 3,
            "clock": "tb.clk",
            "total_ticks": 30,
            "time_unit": "1ns",
            "signals": [
                {"name": "clk", "width": 1, "var_type": "wire"},
                {"name": "rstn", "width": 1, "var_type": "wire"},
            ],
        })
    );
    assert_eq!(
        json["warnings"],
        serde_json::json!([
            "# WARNING: limit (2) reached, output truncated",
            "# WRAPPED"
        ])
    );
    assert_eq!(json["clock_regularity"]["clock"], "tb.clk");

    // A failed stdout write is returned, and the footer is still written.
    let result = list_result(
        &cache,
        &owned(&["*"]),
        false,
        2,
        &[],
        &mut Diagnostics::default(),
    )
    .expect("valid query");
    let mut err = Vec::new();
    let error =
        render(result, false, &mut FailsOnce::default(), &mut err).expect_err("first row fails");
    assert_eq!(error.kind(), std::io::ErrorKind::WouldBlock);
    assert_eq!(err, footer.as_bytes());

    // `list` reports the clock verdict without the stopped ranges or the reset.
    let (json, _) = list_json(&build_cache(STOPPED_VCD), &["*"], 10);
    assert_eq!(json["clock_regularity"]["stopped"]["stretches"], 1);
    assert_eq!(json.get("clock_stopped"), None);
    assert_eq!(json.get("reset"), None);

    // The tree shows every match whatever the limit.
    let scoped = build_cache(SCOPED_VCD);
    let (out, err) = run_list(&scoped, &["*"], true, 1, false);
    assert_eq!(
        out,
        "dut                            (2 signals)\n  \
         u_core                         (1 signals)\n\
         other                          (1 signals)\n  \
         dut                            (1 signals)\n"
    );
    assert_eq!(
        err,
        "# scope: TOP.tb\n# 4 signals — narrow with -s PATTERN or use --tree\n"
    );

    let miss = "no signals match pattern(s) 'u_core.*'";
    let suggestion = "did you mean 'TOP.tb.dut.u_core.*'?";
    assert_eq!(
        run_list(&scoped, &["u_core.*"], false, 10, false),
        (
            String::new(),
            format!("# WARNING: {miss}\n# {suggestion}\n")
        )
    );
    let (json, _) = list_json(&scoped, &["u_core.*"], 10);
    assert_eq!(
        json["warnings"],
        serde_json::json!([miss, suggestion, "# WRAPPED"])
    );

    let (json, _) = list_json(&cache, &["clk", "nomatch"], 10);
    assert_eq!(
        json["warnings"],
        serde_json::json!(["no signals match 'nomatch' — filter dropped", "# WRAPPED"])
    );

    let empty = build_cache(
        "$timescale 1ns $end\n$scope module tb $end\n$upscope $end\n\
         $enddefinitions $end\n#0\n#10\n",
    );
    let message = crate::cache::diagnostics::no_signals_in_store_message();
    let line = format!("ERROR: {message}\n");
    assert_eq!(
        run_list(&empty, &["*"], false, 10, false),
        (String::new(), line.clone())
    );
    let (json, err) = list_json(&empty, &["*"], 10);
    assert_eq!(err, line);
    assert_eq!(json["warnings"], serde_json::json!([message, "# WRAPPED"]));
    assert_eq!(json["data"]["signal_count"], 0);

    let bad = list_result(
        &cache,
        &owned(&["[oops"]),
        false,
        10,
        &[],
        &mut Diagnostics::default(),
    );
    assert!(matches!(bad, Err(QueryError::BadPattern(_))));
}

#[test]
fn value_result_renders_text_and_json() {
    let cache = build_cache(BASIC_VCD);
    let run = |cfg: &ExtractConfig| {
        let mut diagnostics = Diagnostics::default();
        let result: Result<ValueResult, Failed<ValueResult>> =
            value_result(&cache, cfg, &mut diagnostics);
        (diagnostics, result)
    };
    let mut cfg = ExtractConfig {
        patterns: owned(&["data", "clk"]),
        signal_radixes: vec![("data".to_string(), Radix::Dec)],
        at_time: Some(2),
        at_str: Some("2".to_string()),
        at_time_is_cycle: true,
        ..Default::default()
    };
    let (diagnostics, result) = run(&cfg);
    assert_eq!(diagnostics.lines(false), [RESET_LINE, "# scope: tb"]);
    assert!(diagnostics.lines(true).is_empty());
    let result = result.ok().expect("valid query");
    let rows = format!(
        "# Snapshot at cycle 2\n{:<40} = 1\n{:<40} = 10\n",
        "clk", "data[7:0]"
    );
    assert_eq!(rendered(result, false), (rows, String::new()));

    cfg.json_format = true;
    let (out, err) = rendered(run(&cfg).1.ok().expect("valid query"), true);
    assert_eq!(err, "");
    let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
    assert_eq!(json["command"], "value");
    assert_eq!(
        json["data"],
        serde_json::json!({
            "scope_prefix": "tb",
            "mode": "sync",
            "at": 2,
            "at_unit": "cycle",
            "target_tick": 25,
            "sample_tick": 25,
            "time_label": "cycle 2",
            "signals": [
                {"name": "clk", "value": "1"},
                {"name": "data[7:0]", "value": "A"},
            ],
        })
    );
    assert_eq!(json["warnings"], serde_json::json!([]));
    assert_eq!(json["reset"]["signal"], "tb.rstn");
    assert_eq!(json["clock_regularity"]["clock"], "tb.clk");

    cfg.patterns = owned(&["nomatch"]);
    cfg.at_time = Some(1);
    cfg.at_str = Some("1".to_string());
    // A total miss is an error that still carries the empty JSON result.
    let Err(Failed {
        error,
        json: Some(empty),
    }) = run(&cfg).1
    else {
        panic!("total miss");
    };
    assert!(matches!(error, QueryError::NoSignalMatch { .. }));
    let (out, err) = rendered(*empty, true);
    assert_eq!(err, "");
    let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
    assert_eq!(
        json["data"],
        serde_json::json!({
            "scope_prefix": "",
            "mode": "sync",
            "at": 1,
            "at_unit": "cycle",
            "target_tick": 0,
            "sample_tick": null,
            "time_label": "",
            "signals": [],
        })
    );
    assert_eq!(
        json["warnings"],
        serde_json::json!(["no signals match pattern"])
    );
    cfg.patterns = owned(&["data"]);
    cfg.at_time = Some(9);
    cfg.at_str = Some("9".to_string());
    let (diagnostics, result) = run(&cfg);
    assert_eq!(diagnostics.lines(false), [RESET_LINE, "# scope: tb"]);
    let past_end = result.err().expect("past the end");
    // The failed query's own envelope: marked, no signals, no total-miss text.
    let (out, _) = rendered(*past_end.json.expect("past-end envelope"), true);
    let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
    assert_eq!(json["data"]["past_end"], true);
    assert_eq!(json["data"]["mode"], "sync");
    assert_eq!(json["data"]["at_unit"], "cycle");
    assert_eq!(json["data"]["scope_prefix"], "tb");
    assert_eq!(json["data"]["signals"], serde_json::json!([]));
    assert!(!json["warnings"].to_string().contains("no signals match"));
    assert_eq!(
        past_end.error.lines(),
        [
            "ERROR: value time 9 is beyond simulation range",
            "HINT: did you mean --at 9t --async? In sync mode, --at selects a clock cycle \
             (0..2). Simulation time range: 15ns..30ns",
        ]
    );

    cfg.async_mode = true;
    cfg.at_time_is_cycle = false;
    let error_lines = |cfg: &ExtractConfig| run(cfg).1.err().expect("query error").error.lines();
    for (time, line, past_end) in [
        (
            -1,
            "ERROR: value time -1 is outside simulation range",
            false,
        ),
        (99, "ERROR: value time 99 is beyond simulation range", true),
    ] {
        cfg.at_time = Some(time);
        cfg.at_str = Some(time.to_string());
        assert_eq!(error_lines(&cfg), [line]);
        // Only a time past the end publishes the `past_end` envelope.
        let failed = run(&cfg).1.err().expect("query error");
        assert_eq!(failed.json.is_some(), past_end);
        if let Some(envelope) = failed.json {
            let (out, _) = rendered(*envelope, true);
            let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
            assert_eq!(json["data"]["past_end"], true);
            assert_eq!(json["data"]["mode"], "async");
            assert_eq!(json["data"]["at_unit"], "tick");
        }
    }

    cfg.virtual_defs = owned(&["v=nosuch"]);
    assert_eq!(
        error_lines(&cfg),
        ["ERROR: --virtual 'v=nosuch': virtual 'v': no signal matches 'nosuch'"]
    );
}

/// `tb.clk` rises every 10ns up to 75ns; the 100-bit `tb.bus` drops from all
/// ones to 1 at 40ns.
const WAVE_VCD: &str = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 100 # bus [99:0] $end
$upscope $end
$enddefinitions $end
#0
0!
b1111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111 #
#5
1!
#10
0!
#15
1!
#20
0!
#25
1!
#30
0!
#35
1!
#40
0!
b0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000001 #
#45
1!
#50
0!
#55
1!
#60
0!
#65
1!
#70
0!
#75
1!
";

#[test]
fn wave_result_renders_text_and_json() {
    let cache = build_cache(WAVE_VCD);
    let base = ExtractConfig {
        wave_mode: true,
        patterns: owned(&["*"]),
        ..Default::default()
    };
    let run = |cache: &ColumnCache, cfg: &ExtractConfig| {
        let mut diagnostics = Diagnostics::default();
        let result: Result<WaveResult, QueryError> = wave_result(cache, cfg, &mut diagnostics);
        (diagnostics, result)
    };
    let text = |cache: &ColumnCache, cfg: &ExtractConfig| {
        rendered(run(cache, cfg).1.expect("valid query"), false)
    };
    let json = |cache: &ColumnCache, cfg: &ExtractConfig| {
        let cfg = ExtractConfig {
            json_format: true,
            ..cfg.clone()
        };
        let (out, err) = rendered(run(cache, &cfg).1.expect("valid query"), true);
        let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
        assert_eq!(json["command"], "wave");
        (json, err)
    };
    let note = "# NOTE: values elided to 24 chars (bus[99:0]) \u{2014} use `value --at CYCLE` \
                or `signal` for full width\n";

    // Elided cells in text, raw values in JSON.
    assert_eq!(
        run(&cache, &base).0.lines(false),
        ["# reset: none detected; no cycles skipped"]
    );
    let (out, err) = text(&cache, &base);
    assert_eq!(
        out,
        concat!(
            "    cycle                         1                         2                         3                         4  5  6  7  8\n",
            "      clk                         1                         1                         1                         1  1  1  1  1\n",
            "bus[99:0]  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  1  1  1  1\n",
        )
    );
    assert_eq!(err, format!("# scope: tb\n{note}# 2 signals, 8 columns\n"));
    let (envelope, err) = json(&cache, &base);
    assert_eq!(err, "# scope: tb\n");
    let data = &envelope["data"];
    assert_eq!(data["mode"], "sync");
    assert_eq!(
        data["columns"],
        serde_json::json!(["1", "2", "3", "4", "5", "6", "7", "8"])
    );
    assert_eq!(
        data["ticks"],
        serde_json::json!([5, 15, 25, 35, 45, 55, 65, 75])
    );
    assert_eq!(data["names"], serde_json::json!(["clk", "bus[99:0]"]));
    assert_eq!(data["values"][1][0], "F".repeat(25));
    assert_eq!(data["values"][1][4], "1");

    // RLE keeps the marker's column.
    let rle = ExtractConfig {
        wave_rle: true,
        markers: vec![("go".to_string(), 3)],
        ..base.clone()
    };
    let (out, err) = text(&cache, &rle);
    assert_eq!(
        out,
        concat!(
            "                                                                 go      \n",
            "    cycle                            1                            3     5\n",
            "      clk                          1×2                          1×2   1×4\n",
            "bus[99:0]   FFFFFFFFFFF..FFFFFFFFFFF×2   FFFFFFFFFFF..FFFFFFFFFFF×2   1×4\n",
        )
    );
    assert_eq!(err, format!("# scope: tb\n{note}# 2 signals, 3 columns\n"));
    // JSON ignores RLE: every column, raw values.
    let data = &json(&cache, &rle).0["data"];
    assert_eq!(data["columns"].as_array().map(Vec::len), Some(8));
    assert_eq!(data["values"][1][0], "F".repeat(25));

    // An async marker adds a column where nothing changes.
    let marked = ExtractConfig {
        async_mode: true,
        markers: vec![("q".to_string(), 12)],
        ..base.clone()
    };
    let (out, _) = text(&cache, &marked);
    assert_eq!(
        out,
        concat!(
            "                                                                                                                q                                                                                                                                                                  \n",
            "     time                         0                         5                        10                        12                        15                        20                        25                        30                        35  40  45  50  55  60  65  70  75\n",
            "      clk                         0                         1                         0                         0                         1                         0                         1                         0                         1   0   1   0   1   0   1   0   1\n",
            "bus[99:0]  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF  FFFFFFFFFFF..FFFFFFFFFFF   1   1   1   1   1   1   1   1\n",
        )
    );
    let (envelope, _) = json(&cache, &marked);
    assert_eq!(envelope["data"]["mode"], "async");
    assert_eq!(envelope["data"]["columns"][3], "12");
    assert_eq!(envelope["data"]["ticks"][3], 12);

    // An empty window reports before the envelope.
    let empty = ExtractConfig {
        time_min: 50,
        time_max: Some(60),
        ..base.clone()
    };
    let no_data = "# scope: tb\n# No data in range\n";
    assert_eq!(text(&cache, &empty), (String::new(), no_data.to_string()));
    let (envelope, err) = json(&cache, &empty);
    assert_eq!(err, no_data);
    assert_eq!(
        envelope["data"],
        serde_json::json!({"mode": "sync", "columns": [], "ticks": [], "names": [], "values": []})
    );
    assert_eq!(envelope["warnings"], serde_json::json!([]));

    // The long-wave hint and the column limit.
    let mut vcd = String::from(
        "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! clk $end\n\
         $upscope $end\n$enddefinitions $end\n",
    );
    for half in 0..420 {
        vcd.push_str(&format!("#{}\n{}!\n", 5 * half, half % 2));
    }
    let long = build_cache(&vcd);
    let hint =
        |n: usize| format!("# hint: {n} columns \u{2014} pass --rle to collapse identical runs\n");
    let (_, err) = text(&long, &base);
    assert_eq!(
        err,
        format!("# scope: tb\n{}# 1 signals, 210 columns\n", hint(210))
    );
    assert_eq!(json(&long, &base).1, "# scope: tb\n");

    let limit = |n: usize| format!("# WARNING: limit ({n}) reached, output truncated");
    let cut = ExtractConfig {
        async_mode: true,
        max_lines: 300,
        ..base.clone()
    };
    let (envelope, err) = json(&long, &cut);
    assert_eq!(err, format!("# scope: tb\n{}\n{}", limit(300), hint(300)));
    assert_eq!(envelope["warnings"], serde_json::json!([]));

    let cut = ExtractConfig {
        max_lines: 205,
        ..base.clone()
    };
    let diagnostics = run(&long, &cut).0;
    assert!(diagnostics.lines(false).contains(&limit(205).as_str()));
    assert!(diagnostics.lines(true).is_empty());
    let (envelope, err) = json(&long, &cut);
    assert_eq!(err, "# scope: tb\n");
    assert_eq!(envelope["warnings"], serde_json::json!([]));

    let miss = ExtractConfig {
        patterns: owned(&["nosuch"]),
        ..base.clone()
    };
    assert!(matches!(
        run(&cache, &miss).1,
        Err(QueryError::NoSignalMatch { .. })
    ));
}

#[test]
fn find_result_renders_text_and_json() {
    let cache = build_cache(BASIC_VCD);
    let run = |cfg: &ExtractConfig| {
        let mut diagnostics = Diagnostics::default();
        let result: Result<FindResult, Failed<FindResult>> =
            find_result(&cache, cfg, &mut diagnostics);
        (diagnostics, result)
    };
    let text = |cfg: &ExtractConfig| rendered(run(cfg).1.ok().expect("valid query"), false);
    let json = |cfg: &ExtractConfig| {
        let cfg = ExtractConfig {
            json_format: true,
            ..cfg.clone()
        };
        let (out, err) = rendered(run(&cfg).1.ok().expect("valid query"), true);
        assert_eq!(err, "");
        let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
        assert_eq!(json["command"], "find");
        json
    };
    let pair = |out: &str, err: &str| (out.to_string(), err.to_string());

    let rising = ExtractConfig {
        find_pattern: Some("clk".to_string()),
        find_value: Some("rising".to_string()),
        async_mode: true,
        ..Default::default()
    };
    assert_eq!(
        text(&rising),
        pair(
            "5 clk 1\n15 clk 1\n25 clk 1\n",
            "# scope: tb\n# 3 matches found\n"
        )
    );
    let first = ExtractConfig {
        first_match: true,
        ..rising.clone()
    };
    assert_eq!(text(&first), pair("5 clk 1\n", "# scope: tb\n"));
    let data = json(&first)["data"].clone();
    assert_eq!(data["count"], 1);
    assert_eq!(data["first_only"], true);
    assert_eq!(
        data["matches"],
        serde_json::json!([{"time": 5, "name": "clk", "value": "1"}])
    );
    let count = ExtractConfig {
        count_only: true,
        ..rising.clone()
    };
    assert_eq!(text(&count), pair("3\n", "# scope: tb\n"));
    let data = json(&count)["data"].clone();
    assert_eq!(data["count"], 3);
    assert_eq!(data["matches"], serde_json::json!([]));
    assert_eq!(data["count_only"], true);

    let truncated = ExtractConfig {
        max_lines: 1,
        ..rising.clone()
    };
    assert_eq!(
        text(&truncated),
        pair(
            "5 clk 1\n",
            "# WARNING: limit (1) reached, output truncated\n\
             # scope: tb\n# 1 matches found\n"
        )
    );
    let envelope = json(&truncated);
    assert_eq!(
        envelope["data"],
        serde_json::json!({
            "scope_prefix": "tb",
            "pattern": "clk",
            "value": "rising",
            "mode": "async",
            "unit": "tick",
            "count": 1,
            "matches": [{"time": 5, "name": "clk", "value": "1"}],
            "truncated": true,
            "first_only": false,
            "last_only": false,
            "count_only": false,
        })
    );
    assert_eq!(
        envelope["warnings"],
        serde_json::json!(["# WARNING: limit (1) reached, output truncated"])
    );

    // Text shows the chosen radix, JSON the raw value.
    let last = ExtractConfig {
        find_pattern: Some("data".to_string()),
        find_value: Some("A".to_string()),
        signal_radixes: vec![("data".to_string(), Radix::Dec)],
        last_match: true,
        ..Default::default()
    };
    assert_eq!(run(&last).0.lines(false), [RESET_LINE]);
    assert_eq!(text(&last), pair("cycle 2 data[7:0] 10\n", "# scope: tb\n"));
    let data = json(&last)["data"].clone();
    assert_eq!(
        data["matches"],
        serde_json::json!([{"time": 2, "name": "data[7:0]", "value": "A"}])
    );
    assert_eq!(data["count"], 1);
    assert_eq!(data["unit"], "cycle");
    assert_eq!(data["last_only"], true);

    let none = ExtractConfig {
        find_pattern: Some("data".to_string()),
        find_value: Some("C8".to_string()),
        ..Default::default()
    };
    assert_eq!(
        text(&none),
        pair(
            "",
            "# scope: tb\n# No matches found; 1 cycle skipped before reset deasserts \
             (--with-reset to include)\n# NOTE: C8 was never held in this window\n"
        )
    );
    let envelope = json(&none);
    assert_eq!(envelope["data"]["count"], 0);
    assert_eq!(envelope["data"]["matches"], serde_json::json!([]));
    assert_eq!(
        envelope["warnings"],
        serde_json::json!(["C8 was never held in this window"])
    );

    // A total miss is an error that still carries the empty JSON result.
    let miss = ExtractConfig {
        find_pattern: Some("nosuch".to_string()),
        find_value: Some("1".to_string()),
        json_format: true,
        ..Default::default()
    };
    let Err(Failed {
        error,
        json: Some(empty),
    }) = run(&miss).1
    else {
        panic!("total miss");
    };
    assert!(matches!(error, QueryError::NoSignalMatch { .. }));
    let (out, err) = rendered(*empty, true);
    assert_eq!(err, "");
    let envelope: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
    assert_eq!(
        envelope["data"],
        serde_json::json!({
            "scope_prefix": "",
            "pattern": "nosuch",
            "value": "1",
            "mode": "sync",
            "unit": "tick",
            "count": 0,
            "matches": [],
            "truncated": false,
            "first_only": false,
            "last_only": false,
            "count_only": false,
        })
    );
    assert_eq!(
        envelope["warnings"],
        serde_json::json!(["no signals match pattern 'nosuch'"])
    );
}

#[test]
fn signal_result_renders_text_and_json() {
    let cache = build_cache(BASIC_VCD);
    let mut cfg = ExtractConfig {
        patterns: owned(&["data", "nomatch"]),
        explicit_selectors: true,
        ..Default::default()
    };
    let misses = [
        "# WARNING: no signals match 'nomatch' — filter dropped",
        "# 1 of 2 -s patterns matched nothing",
        "# rows for these patterns are missing from the result; the signal may never have \
         been dumped — check `bwave list`",
    ];

    let (diagnostics, out, err) = run_signal(&cache, &cfg);
    let mut lines = vec![RESET_LINE];
    lines.extend(misses);
    lines.push("# scope: tb");
    assert_eq!(diagnostics.lines(false), lines);
    assert_eq!(out, "0 data[7:0] 0\n2 data[7:0] A\n");
    assert_eq!(err, "# sync: period=10ns\n");

    cfg.json_format = true;
    let (diagnostics, out, err) = run_signal(&cache, &cfg);
    assert_eq!(diagnostics.lines(true), misses);
    assert_eq!(err, "");
    let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
    assert_eq!(json["command"], "signal");
    assert_eq!(
        json["data"],
        serde_json::json!({
            "mode": "sync",
            "records": [
                {"kind": "value", "time": 0, "name": "data[7:0]", "value": "0"},
                {"kind": "value", "time": 2, "name": "data[7:0]", "value": "A"},
            ],
            "truncated": false,
        })
    );
    assert_eq!(
        json["warnings"],
        serde_json::json!([
            "no signals match 'nomatch' — filter dropped",
            "rows for these patterns are missing from the result; the signal may never have \
             been dumped — check `bwave list`",
        ])
    );
    assert_eq!(json["reset"]["signal"], "tb.rstn");
    assert_eq!(json["clock_regularity"]["clock"], "tb.clk");

    let mut cfg = ExtractConfig {
        patterns: owned(&["*"]),
        explicit_selectors: true,
        async_mode: true,
        time_min: 1,
        time_max: Some(2),
        max_lines: 1,
        ..Default::default()
    };
    let limit = "# WARNING: limit (1) reached, output truncated";
    let (diagnostics, out, err) = run_signal(&cache, &cfg);
    assert_eq!(
        diagnostics.lines(false),
        [
            "# scope: tb",
            "# no transitions in range — showing held values at time 1",
            limit,
        ]
    );
    assert_eq!(out, "1 clk 0\n");
    assert_eq!(err, "");

    cfg.json_format = true;
    let (diagnostics, out, err) = run_signal(&cache, &cfg);
    assert!(diagnostics.lines(true).is_empty());
    assert_eq!(err, "");
    // Pins the public `--format json` bytes, which this renderer must keep.
    let envelope = r##"{
  "$schema": "https://raw.githubusercontent.com/boldaxolotl/booley/v0.6.0/crates/bwave/schema/bwave.json",
  "command": "signal",
  "data": {
    "mode": "async",
    "records": [
      {
        "kind": "value",
        "time": 1,
        "name": "clk",
        "value": "0"
      }
    ],
    "truncated": true
  },
  "warnings": [
    "# WARNING: limit (1) reached, output truncated"
  ]
}
"##;
    assert_eq!(out, envelope);

    let cfg = ExtractConfig {
        patterns: owned(&["nomatch"]),
        explicit_selectors: true,
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let result = signal_result(&cache, &cfg, &mut diagnostics);
    assert!(matches!(result, Err(QueryError::NoSignalMatch { .. })));
    assert_eq!(diagnostics.lines(false), [RESET_LINE]);
}

/// A writer whose first write fails, as on a full nonblocking pipe.
#[derive(Default)]
struct FailsOnce {
    failed: bool,
    written: Vec<u8>,
}

impl std::io::Write for FailsOnce {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        if !std::mem::replace(&mut self.failed, true) {
            return Err(std::io::ErrorKind::WouldBlock.into());
        }
        self.written.extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[test]
fn signal_text_rows_continue_after_a_failed_write() {
    let cache = build_cache(BASIC_VCD);
    let cfg = ExtractConfig {
        patterns: owned(&["data"]),
        explicit_selectors: true,
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let result = signal_result(&cache, &cfg, &mut diagnostics).expect("valid query");
    let mut out = FailsOnce::default();
    let error = render(result, false, &mut out, &mut Vec::new()).expect_err("first row fails");
    assert_eq!(error.kind(), std::io::ErrorKind::WouldBlock);
    assert_eq!(out.written, b"2 data[7:0] A\n");
}

/// The clock stops from 50ns to 85ns and `rstn` deasserts at 15ns.
const DISTANCE_VCD: &str = "\
$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! clk $end\n\
$var wire 1 \" rstn $end\n$var wire 1 # pulse $end\n$var wire 1 $ ack $end\n\
$var wire 8 % bus [7:0] $end\n$upscope $end\n$enddefinitions $end\n\
#0\n0!\n0\"\n0#\n0$\nb0 %\n#5\n1!\n#10\n0!\n#15\n1!\n1\"\n#20\n0!\n\
#25\n1!\n1#\n#30\n0!\n0#\n#35\n1!\n1$\n#40\n0!\n0$\n#45\n1!\n1#\n\
#50\n0!\n0#\n#85\n1!\n1$\n#90\n0!\n0$\n#95\n1!\n";

/// Run `distance` in process, as `run_signal` does.
fn run_distance(cache: &ColumnCache, cfg: &ExtractConfig) -> (Diagnostics, String, String) {
    let mut diagnostics = Diagnostics::default();
    let result: DistanceResult =
        distance_result(cache, cfg, &mut diagnostics).expect("valid query");
    let (out, err) = rendered(result, cfg.json_format);
    (diagnostics, out, err)
}

fn distance_cfg(a: (&str, &str), b: Option<(&str, &str)>) -> ExtractConfig {
    let event = |(pattern, value): (&str, &str)| (pattern.to_string(), value.to_string());
    ExtractConfig {
        distance_a: Some(event(a)),
        distance_b: b.map(event),
        ..Default::default()
    }
}

fn distance_envelope(out: &str) -> serde_json::Value {
    let json: serde_json::Value = serde_json::from_str(out).expect("JSON envelope");
    assert_eq!(json["command"], "distance");
    json
}

/// A stderr whose reader is gone.
struct Closed;

impl std::io::Write for Closed {
    fn write(&mut self, _: &[u8]) -> std::io::Result<usize> {
        Err(std::io::ErrorKind::BrokenPipe.into())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[test]
fn distance_footer_failure_ends_only_a_sync_run() {
    let cache = build_cache(DISTANCE_VCD);
    let mut cfg = distance_cfg(("pulse", "rising"), None);
    for async_mode in [false, true] {
        cfg.async_mode = async_mode;
        let result =
            distance_result(&cache, &cfg, &mut Diagnostics::default()).expect("valid query");
        let rendering = std::panic::AssertUnwindSafe(|| {
            render(result, false, &mut Vec::new(), &mut Closed).expect("stdout is writable");
        });
        assert_eq!(std::panic::catch_unwind(rendering).is_err(), !async_mode);
    }
}

#[test]
fn distance_result_renders_text_and_json() {
    let cache = build_cache(DISTANCE_VCD);
    let limit = "# WARNING: limit (1) reached, output truncated";

    // Sync pairs, across the stopped clock.
    let mut cfg = distance_cfg(("pulse", "rising"), Some(("ack", "rising")));
    let header = "# A: pulse rising -> B: ack rising\n";
    let (diagnostics, out, err) = run_distance(&cache, &cfg);
    assert_eq!(diagnostics.lines(false), [RESET_LINE]);
    assert_eq!(
        out,
        format!("{header}@ 2 -> @ 3  d=1\n@ 4 -> @ 8  d=4 cycles (3 stopped)\n")
    );
    assert_eq!(err, "# 2 pairs, unit: cycles\n");

    // A failed stdout row does not stop the later rows or the footer.
    let result = distance_result(&cache, &cfg, &mut Diagnostics::default()).expect("valid query");
    let (mut failing, mut err) = (FailsOnce::default(), Vec::new());
    let error = render(result, false, &mut failing, &mut err).expect_err("header fails");
    assert_eq!(error.kind(), std::io::ErrorKind::WouldBlock);
    assert_eq!(
        failing.written,
        b"@ 2 -> @ 3  d=1\n@ 4 -> @ 8  d=4 cycles (3 stopped)\n"
    );
    assert_eq!(err, b"# 2 pairs, unit: cycles\n");

    cfg.json_format = true;
    let (_, out, err) = run_distance(&cache, &cfg);
    assert_eq!(err, "");
    let json = distance_envelope(&out);
    assert_eq!(
        json["data"],
        serde_json::json!({
            "unit": "cycles",
            "count": 2,
            "pairs": [
                {"from": 2, "to": 3, "elapsed": 1, "stopped_cycles": 0},
                {"from": 4, "to": 8, "elapsed": 4, "stopped_cycles": 3},
            ],
            "summary": "count=2  min=1  max=4  mean=2.5  median=2.5",
            "stopped_cycles": 3,
            "truncated": false,
        })
    );
    assert_eq!(json["warnings"], serde_json::json!([]));

    cfg.json_format = false;
    cfg.stats_mode = true;
    let (_, out, err) = run_distance(&cache, &cfg);
    assert_eq!(
        out,
        format!("{header}count=2  min=1  max=4  mean=2.5  median=2.5  stopped_cycles=3\n")
    );
    assert_eq!(err, "");

    // Async pairs over the limit.
    cfg.stats_mode = false;
    cfg.async_mode = true;
    cfg.max_lines = 1;
    let (diagnostics, out, err) = run_distance(&cache, &cfg);
    assert!(diagnostics.lines(false).is_empty(), "{diagnostics:?}");
    assert_eq!(out, format!("{header}@ 25 -> @ 35  d=10\n"));
    assert_eq!(err, format!("{limit}\n# 2 pairs, unit: ticks\n"));

    cfg.json_format = true;
    let (_, out, err) = run_distance(&cache, &cfg);
    assert_eq!(err, "");
    let json = distance_envelope(&out);
    assert_eq!(
        json["data"],
        serde_json::json!({
            "unit": "ticks",
            "count": 2,
            "pairs": [{"from": 25, "to": 35, "elapsed": 10, "stopped_cycles": 0}],
            "summary": "count=2  min=10  max=40  mean=25.0  median=25.0",
            "stopped_cycles": 0,
            "truncated": true,
        })
    );
    assert_eq!(json["warnings"], serde_json::json!([limit]));

    // Same-signal with a single event.
    let mut cfg = distance_cfg(("rstn", "rising"), None);
    cfg.async_mode = true;
    let (_, out, err) = run_distance(&cache, &cfg);
    assert_eq!(
        out,
        "# same-signal: rstn rising\n# no pairs found (need at least 2 events, found 1)\n"
    );
    assert_eq!(err, "");

    // Event A never occurs: text reports it through the diagnostics only, JSON
    // writes the line after the envelope.
    let mut cfg = distance_cfg(("bus", "FF"), None);
    let never = "# distance: pattern 'bus' matched but value 'FF' never occurred";
    let (diagnostics, out, err) = run_distance(&cache, &cfg);
    assert_eq!(diagnostics.lines(false), [RESET_LINE, never]);
    assert_eq!((out.as_str(), err.as_str()), ("", ""));

    cfg.json_format = true;
    let (diagnostics, out, err) = run_distance(&cache, &cfg);
    assert!(diagnostics.lines(true).is_empty(), "{diagnostics:?}");
    let data = &distance_envelope(&out)["data"];
    assert_eq!(
        (&data["count"], &data["unit"]),
        (&0.into(), &"cycles".into())
    );
    assert_eq!(err, format!("{never}\n"));

    // Event B never occurs, then a multi-bit edge on B.
    let mut cfg = distance_cfg(("pulse", "rising"), Some(("bus", "FF")));
    let (diagnostics, out, _) = run_distance(&cache, &cfg);
    assert_eq!(
        diagnostics.lines(false),
        [RESET_LINE, "# distance: no events found for bus FF"]
    );
    assert_eq!(out, "");
    cfg.json_format = true;
    let (_, _, err) = run_distance(&cache, &cfg);
    assert_eq!(err, "");

    let mut cfg = distance_cfg(("pulse", "rising"), Some(("bus", "rising")));
    cfg.async_mode = true;
    cfg.json_format = true;
    let (_, out, err) = run_distance(&cache, &cfg);
    assert_eq!(err, "");
    let json = distance_envelope(&out);
    assert_eq!(
        (&json["data"]["count"], &json["data"]["unit"]),
        (&0.into(), &"ticks".into())
    );
    assert_eq!(
        json["warnings"],
        serde_json::json!([
            "distance: signal(s) matched 'bus' but edge keyword 'rising' only fires on 1-bit \
             signals; use a Verilog literal value ('hN / 'dN / 'bN) for multi-bit signals."
        ])
    );

    // Errors.
    let cfg = distance_cfg(("pulse", "rising"), Some(("nomatch", "1")));
    let result = distance_result(&cache, &cfg, &mut Diagnostics::default());
    assert!(matches!(result, Err(QueryError::NoSignalMatch { .. })));

    let mut cfg = distance_cfg(("pulse", "rising"), None);
    cfg.virtual_defs = owned(&["broken"]);
    let mut diagnostics = Diagnostics::default();
    let error = distance_result(&cache, &cfg, &mut diagnostics)
        .err()
        .expect("bad virtual");
    assert_eq!(diagnostics.lines(false), [RESET_LINE]);
    assert_eq!(
        error.lines(),
        ["ERROR: --virtual 'broken': virtual signal definition must contain '=': broken"]
    );
}

#[test]
fn stats_result_renders_text_and_json() {
    let cache = build_cache(BASIC_VCD);
    let mut cfg = ExtractConfig {
        patterns: owned(&["data", "nomatch"]),
        signal_radixes: vec![("data".into(), Radix::Dec)],
        explicit_selectors: true,
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let result = stats_result(&cache, &cfg, &mut diagnostics)
        .ok()
        .expect("valid query");
    assert_eq!(diagnostics.lines(false)[0], RESET_LINE);
    let (out, err) = rendered(result, false);
    assert!(out.starts_with("# clock: tb.clk (auto-detected"), "{out}");
    assert!(
        out.ends_with(
            "# Simulation: 15ns, 3 cycles (10ns period)\n# 1 signals analyzed\n\n\
             data[7:0]  8-bit;  1 transitions;  2 unique values;\n\n\
             Toggle coverage: 25%\nValue coverage: 1%\n\n\
             0: 67% (2 clocked, 0 stopped cycles)\n\
             10: 33% (1 clocked, 0 stopped cycles)\n\n"
        ),
        "{out}"
    );
    assert_eq!(err, "# scope: tb\n");

    cfg.json_format = true;
    let result = stats_result(&cache, &cfg, &mut Diagnostics::default())
        .ok()
        .expect("valid query");
    let (out, err) = rendered(result, true);
    assert_eq!(err, "");
    let json: serde_json::Value = serde_json::from_str(&out).expect("JSON envelope");
    assert_eq!(json["command"], "stats");
    assert_eq!(
        json["data"],
        serde_json::json!({
            "simulation_ns": 15,
            "total_ticks": 15,
            "total_cycles": 3,
            "clock_period_ns": 10,
            "signals": [{
                "name": "tb.data[7:0]",
                "width": 8,
                "transitions": 1,
                "toggle_pct": 25.0,
                "value_pct": 0.78125,
                "value_hist": {"'d0": 1, "'d10": 1},
                "time_in_state_ticks": {"'d0": 10, "'d10": 5},
                "time_in_state_ns": {"'d0": 10, "'d10": 5},
                "time_in_state_clocked_cycles": {"'d0": 2, "'d10": 1},
                "time_in_state_stopped_cycles": {},
            }],
        })
    );
    assert_eq!(
        json["warnings"][0],
        "no signals match 'nomatch' — filter dropped"
    );
    assert_eq!(json["reset"]["signal"], "tb.rstn");

    // Async: durations instead of cycles; the limit line is text-only.
    let cfg = ExtractConfig {
        patterns: owned(&["*"]),
        explicit_selectors: true,
        async_mode: true,
        max_lines: 1,
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let result = stats_result(&cache, &cfg, &mut diagnostics)
        .ok()
        .expect("valid query");
    assert!(diagnostics.lines(false).is_empty());
    assert_eq!(
        rendered(result, false),
        (
            "# Simulation: 30ns\n# 3 signals analyzed\n\n\
             clk  1-bit;  6 transitions;  2 unique values;\n\n\
             Toggle coverage: 100%\nValue coverage: 100%\n\n\
             0: 50% (15ns)\n1: 50% (15ns)\n\n"
                .to_string(),
            "# WARNING: limit (1) reached, output truncated\n# scope: tb\n".to_string()
        )
    );

    // A bad virtual definition is an error after the collected context lines.
    let cfg = ExtractConfig {
        virtual_defs: owned(&["bad"]),
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let Err(Failed { error, json: None }) = stats_result(&cache, &cfg, &mut diagnostics) else {
        panic!("bad virtual");
    };
    assert!(matches!(error, QueryError::BadVirtual { .. }));
    assert_eq!(diagnostics.lines(false), [RESET_LINE]);

    // A total miss is an error that still carries the empty JSON result.
    let cfg = ExtractConfig {
        patterns: owned(&["nomatch"]),
        explicit_selectors: true,
        ..Default::default()
    };
    let Err(Failed {
        error,
        json: Some(empty),
    }) = stats_result(&cache, &cfg, &mut Diagnostics::default())
    else {
        panic!("total miss");
    };
    assert!(matches!(error, QueryError::NoSignalMatch { .. }));
    let json: serde_json::Value = serde_json::from_str(&rendered(*empty, true).0).expect("JSON");
    assert_eq!(json["data"]["signals"], serde_json::json!([]));
    assert_eq!(json["data"]["total_cycles"], 3);
    assert_eq!(
        json["warnings"],
        serde_json::json!([
            "no signals match pattern(s) 'nomatch' (3 signals in store; try `bwave list` \
             or a broader -s glob); bare names match the end of the full path; use \
             `*name*` to match a substring"
        ])
    );
}

/// `clk` toggles every 5ns to 30; `a` and `b` stay 0; `c` and `d` rise at 5.
const STUCK_VCD: &str = "$timescale 1ns $end\n$scope module tb $end\n\
    $var wire 1 ! clk $end\n$var wire 1 \" a $end\n$var wire 1 # b $end\n\
    $var wire 1 $ c $end\n$var wire 1 % d $end\n\
    $upscope $end\n$enddefinitions $end\n\
    #0\n0!\n0\"\n0#\n0$\n0%\n#5\n1!\n1$\n1%\n#10\n0!\n#15\n1!\n#20\n0!\n\
    #25\n1!\n#30\n0!\n";

const NO_RESET: &str = "# reset: none detected; no cycles skipped";
const LIMIT_ONE: &str = "# WARNING: limit (1) reached, output truncated\n";

/// What a text-only result writes to stdout and stderr.
fn rendered_text<R: TextResult>(result: &R) -> (String, String) {
    let (mut out, mut err) = (Vec::new(), Vec::new());
    result
        .write_text(&mut out, &mut err)
        .expect("in-memory writers");
    let text = |bytes| String::from_utf8(bytes).expect("UTF-8 output");
    (text(out), text(err))
}

#[test]
fn diff_result_renders_text() {
    let cache = build_cache(STUCK_VCD);
    let cfg = ExtractConfig {
        max_lines: 1,
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let result = diff_result(&cache, &cfg, (0, 2), &mut diagnostics).expect("valid query");
    assert_eq!(diagnostics.lines(false), [NO_RESET]);
    let out = "# diff cycle 0 vs 2\n\
               clk                                      @0=x            @2=1\n";
    let err = format!("{LIMIT_ONE}# scope: tb\n# 1 signal(s) differ\n");
    assert_eq!(rendered_text(&result), (out.to_string(), err.clone()));

    // A failed stdout write is returned, and the stderr lines are still written.
    let mut lines = Vec::new();
    let error = result
        .write_text(&mut FailsOnce::default(), &mut lines)
        .expect_err("header fails");
    assert_eq!(error.kind(), std::io::ErrorKind::WouldBlock);
    assert_eq!(lines, err.as_bytes());

    let same = diff_result(&cache, &cfg, (1, 1), &mut Diagnostics::default()).expect("valid query");
    assert_eq!(
        rendered_text(&same),
        (
            "# diff cycle 1 vs 1\n# no differences found\n".to_string(),
            "# scope: tb\n".to_string()
        )
    );

    for points in [(99, 0), (0, 99)] {
        let mut diagnostics = Diagnostics::default();
        let Err(error) = diff_result(&cache, &cfg, points, &mut diagnostics) else {
            panic!("{points:?} is beyond the trace");
        };
        assert!(matches!(error, QueryError::InvalidInput(_)), "{error:?}");
        assert_eq!(
            error.lines(),
            ["ERROR: --diff: time 99 is beyond simulation range"]
        );
        assert_eq!(diagnostics.lines(false), [NO_RESET]);
    }

    let miss = ExtractConfig {
        patterns: owned(&["nomatch"]),
        ..Default::default()
    };
    let result = diff_result(&cache, &miss, (0, 2), &mut Diagnostics::default());
    assert!(matches!(result, Err(QueryError::NoSignalMatch { .. })));
}

#[test]
fn stuck_result_renders_text() {
    let cache = build_cache(STUCK_VCD);
    let cfg = ExtractConfig {
        max_lines: 1,
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let result = stuck_result(&cache, &cfg, &mut diagnostics).expect("valid query");
    assert_eq!(diagnostics.lines(false), [NO_RESET]);
    let out = "# Stuck signals: 2 of 5 analyzed\n  a  1-bit  stuck at 0  (100%, 3 cycles)\n";
    assert_eq!(
        rendered_text(&result),
        (out.to_string(), LIMIT_ONE.to_string())
    );

    // A failed stdout write is returned, and the later writes still happen.
    let (mut failing, mut lines) = (FailsOnce::default(), Vec::new());
    let error = result
        .write_text(&mut failing, &mut lines)
        .expect_err("header fails");
    assert_eq!(error.kind(), std::io::ErrorKind::WouldBlock);
    assert_eq!(failing.written, &out.as_bytes()[out.find("  a").unwrap()..]);
    assert_eq!(lines, LIMIT_ONE.as_bytes());

    let cfg = ExtractConfig {
        async_mode: true,
        find_stuck: Some("0".into()),
        ..Default::default()
    };
    let result = stuck_result(&cache, &cfg, &mut Diagnostics::default()).expect("valid query");
    let out = "# Stuck signals: 2 of 5 analyzed (filter: 0)\n\
               \x20 a  1-bit  stuck at 0  (100%, 30ns)\n\
               \x20 b  1-bit  stuck at 0  (100%, 30ns)\n";
    assert_eq!(rendered_text(&result), (out.to_string(), String::new()));

    let miss = ExtractConfig {
        patterns: owned(&["nomatch"]),
        ..Default::default()
    };
    let result = stuck_result(&cache, &miss, &mut Diagnostics::default());
    assert!(matches!(result, Err(QueryError::NoSignalMatch { .. })));
}

#[test]
fn sample_result_renders_text() {
    let cache = build_cache(STUCK_VCD);
    let cfg = |patterns: &[&str], count_only| ExtractConfig {
        patterns: owned(patterns),
        sample_at_value: Some("1".into()),
        max_lines: 1,
        count_only,
        ..Default::default()
    };
    let mut diagnostics = Diagnostics::default();
    let result = sample_result(&cache, &cfg(&["a", "b"], false), "c", &mut diagnostics)
        .expect("valid query");
    assert_eq!(diagnostics.lines(false), [NO_RESET]);
    let out = "1 a 0\n";
    // The event cut by the limit is counted.
    let head = "# scope: tb\n# sample: 1 trigger signal(s)\n";
    let err = format!("{head}{LIMIT_ONE}# 1 trigger events\n");
    assert_eq!(rendered_text(&result), (out.to_string(), err.clone()));

    // A failed stdout write is returned, and the stderr lines are still written.
    let mut lines = Vec::new();
    let error = result
        .write_text(&mut FailsOnce::default(), &mut lines)
        .expect_err("row fails");
    assert_eq!(error.kind(), std::io::ErrorKind::WouldBlock);
    assert_eq!(lines, err.as_bytes());

    let count = sample_result(&cache, &cfg(&["a"], true), "c", &mut Diagnostics::default())
        .expect("valid query");
    assert_eq!(rendered_text(&count), ("3\n".to_string(), head.to_string()));

    // Under --count a watched miss is no error.
    let count = sample_result(
        &cache,
        &cfg(&["nomatch"], true),
        "c",
        &mut Diagnostics::default(),
    )
    .expect("valid query");
    assert_eq!(
        rendered_text(&count),
        (
            "3\n".to_string(),
            "# sample: 1 trigger signal(s)\n".to_string()
        )
    );

    let mut diagnostics = Diagnostics::default();
    let Err(error) = sample_result(&cache, &cfg(&["a"], false), "nomatch", &mut diagnostics) else {
        panic!("no trigger signal matches");
    };
    assert!(matches!(error, QueryError::InvalidInput(_)), "{error:?}");
    assert_eq!(
        error.lines(),
        ["ERROR: --sample: no signals match trigger pattern 'nomatch'"]
    );
    assert_eq!(diagnostics.lines(false), [NO_RESET]);

    let result = sample_result(
        &cache,
        &cfg(&["nomatch"], false),
        "c",
        &mut Diagnostics::default(),
    );
    assert!(matches!(result, Err(QueryError::NoSignalMatch { .. })));

    let bad_virtual = ExtractConfig {
        virtual_defs: owned(&["v=nosuch"]),
        ..cfg(&["a"], false)
    };
    let result = sample_result(&cache, &bad_virtual, "v", &mut Diagnostics::default());
    let Err(error) = result else {
        panic!("the virtual definition is bad");
    };
    assert_eq!(
        error.lines(),
        ["ERROR: --virtual 'v=nosuch': virtual 'v': no signal matches 'nosuch'"]
    );

    // An edge keyword on a multi-bit trigger ends with a note.
    let multi_bit = ExtractConfig {
        patterns: owned(&["clk"]),
        sample_at_value: Some("rising".into()),
        async_mode: true,
        ..Default::default()
    };
    let result = sample_result(
        &build_cache(BASIC_VCD),
        &multi_bit,
        "data",
        &mut Diagnostics::default(),
    )
    .expect("valid query");
    let (out, err) = rendered_text(&result);
    assert_eq!(out, "");
    assert!(
        err.ends_with(
            "# 0 trigger events\n# sample: signal(s) matched 'data' but edge keyword \
             'rising' only fires on 1-bit signals; use a Verilog literal value \
             ('hN / 'dN / 'bN) for multi-bit signals.\n"
        ),
        "{err}"
    );
}

/// The radix collision line goes to stderr around the `diff` scope line's
/// buffer: a scope that overflows the buffer gets there first, without its
/// newline, which `writeln!` leaves buffered.
#[test]
fn diff_radix_warning_keeps_its_place_around_the_scope() {
    // One FST scope name is short, so the long scope is a deep hierarchy.
    for depth in [1, 30] {
        let name = "t".repeat(400);
        let vcd = STUCK_VCD
            .replace(
                "$scope module tb $end\n",
                &format!("$scope module {name} $end\n").repeat(depth),
            )
            .replace("$upscope $end\n", &"$upscope $end\n".repeat(depth));
        let cache = build_cache(&vcd);
        let scope = vec![name; depth].join(".");
        let cfg = ExtractConfig {
            patterns: owned(&["c"]),
            signal_radixes: vec![("c".into(), Radix::Hex), ("c".into(), Radix::Dec)],
            ..Default::default()
        };
        let result =
            diff_result(&cache, &cfg, (0, 2), &mut Diagnostics::default()).expect("valid query");

        let scope_line = format!("# scope: {scope}");
        let collision = format!(
            "# WARNING: signal '{scope}.c' matched by multiple -s patterns with different \
             radixes ([Hex, Dec]); using last: Dec\n"
        );
        let ordered = if depth == 1 {
            format!("{collision}{scope_line}\n")
        } else {
            format!("{scope_line}{collision}\n")
        };
        let (_, err) = rendered_text(&result);
        assert_eq!(err, format!("{ordered}# 1 signal(s) differ\n"));
    }
}
