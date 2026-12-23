//! End-to-end CLI reproducers for seven fixed bwave CLI issues. Each
//! `issue_N_*` test runs the compiled binary against a fixture VCD and
//! asserts the user-visible behavior the fix promised.
//!
//! Also includes a help-example regression test: every virtual-signal
//! example in the `--help` long_about must parse cleanly through the live
//! parser, so doc drift can't ship.

use std::path::PathBuf;
use std::process::{Command, Stdio};

#[cfg(unix)]
use std::io::{Read, Write};

// -- Test harness ----------------------------------------------------

/// Path to the binary cargo just built for THIS test run — see the same helper
/// in integration_test.rs for why this is not `target/debug/bwave`.
fn exe_path() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_bwave"))
}

fn fixture(name: &str) -> PathBuf {
    let mut p = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    p.push("tests");
    p.push("fixtures");
    p.push(name);
    p
}

/// Build an `.fst` store from a fixture VCD; returns the store path. Uses a
/// unique suffix per test to avoid parallel collisions. (Runs against the FST
/// backend — the primary store after the migration.)
fn build_bwave(vcd_name: &str, test_id: &str) -> PathBuf {
    let vcd = fixture(vcd_name);
    let bwave = vcd.with_extension(format!("{}.fst", test_id));
    let _ = std::fs::remove_file(&bwave);
    // v0.2: `build INPUT -o OUTPUT`
    let out = Command::new(exe_path())
        .args(&[
            "build",
            vcd.to_str().unwrap(),
            "-o",
            bwave.to_str().unwrap(),
        ])
        .output()
        .expect("build failed to execute");
    assert!(
        out.status.success(),
        "build failed for {}: {}",
        vcd_name,
        String::from_utf8_lossy(&out.stderr)
    );
    bwave
}

/// Run the CLI; return (stdout, stderr, exit_code).
fn run(args: &[&str]) -> (String, String, i32) {
    let out = Command::new(exe_path())
        .args(args)
        .output()
        .expect("failed to execute bwave");
    (
        String::from_utf8_lossy(&out.stdout).to_string(),
        String::from_utf8_lossy(&out.stderr).to_string(),
        out.status.code().unwrap_or(-1),
    )
}

fn live_usage(help: &str) -> &str {
    help.rsplit_once("\nUsage:")
        .map(|(_, usage)| usage)
        .unwrap_or(help)
}

#[test]
fn build_default_uses_parallel_engine() {
    let vcd = fixture("small_clocked.vcd");
    let default_store = vcd.with_extension("default_engine.fst");
    let parallel_store = vcd.with_extension("explicit_parallel.fst");
    for store in [&default_store, &parallel_store] {
        let _ = std::fs::remove_file(store);
    }

    let (_, default_stderr, default_code) = run(&[
        "build",
        vcd.to_str().unwrap(),
        "-o",
        default_store.to_str().unwrap(),
    ]);
    let (_, parallel_stderr, parallel_code) = run(&[
        "build",
        "--engine",
        "parallel",
        vcd.to_str().unwrap(),
        "-o",
        parallel_store.to_str().unwrap(),
    ]);

    assert_eq!(default_code, 0, "default build failed: {default_stderr}");
    assert_eq!(parallel_code, 0, "parallel build failed: {parallel_stderr}");
    for stderr in [&default_stderr, &parallel_stderr] {
        assert!(!stderr.contains("WARNING:"), "clean trace warned: {stderr}");
    }
    assert_eq!(
        std::fs::read(&default_store).unwrap(),
        std::fs::read(&parallel_store).unwrap()
    );
    for store in [default_store, parallel_store] {
        let _ = std::fs::remove_file(store);
    }
}

const UNUSABLE_HEADER: &str = "$timescale 1ns $end\n$scope module tb $end\n\
$var wire 1 ! clk $end\n$var wire 8 # data $end\n$var wire 1 % out $end\n\
$upscope $end\n$scope module other $end\n$var wire 1 & o $end\n$upscope $end\n\
$enddefinitions $end";

/// Body of the unusable-value-change trace. The header is 207 bytes, so the
/// body starts at byte 207. The text has no final newline.
const UNUSABLE_BODY: &str = "#0\n0!\nb00000000 #\n0&\n\
#10\n1!\n1?\nb0101\n1\nr1.5\n\
$comment\n1?\n1%\n#10\nsee $enddefinitions\nb0101\n$end\n\
#20\n0!\n$dumpoff\n1?\nb1 \nb11   \n$end\n$dumpon\n\
#30\n1!\nb0010001";

fn warning_lines(stderr: &str) -> Vec<&str> {
    stderr
        .lines()
        .filter(|line| line.starts_with("WARNING:"))
        .collect()
}

#[test]
fn build_counts_unusable_value_changes_identically_in_both_engines() {
    let dir = tempfile::tempdir().unwrap();
    let vcd = dir.path().join("unusable.vcd");
    std::fs::write(&vcd, format!("{UNUSABLE_HEADER}\n{UNUSABLE_BODY}")).unwrap();
    let header_only = dir.path().join("header_only.vcd");
    std::fs::write(&header_only, UNUSABLE_HEADER).unwrap();
    let expected = [
        "WARNING: 6 malformed value-change line(s) skipped (first at byte 238)",
        "WARNING: 2 value change(s) for an identifier the header does not declare skipped \
         (first at byte 235)",
        "WARNING: input does not end with a newline; the final line (byte 351) may be a \
         truncated record",
    ];
    let header_only_expected = [
        "WARNING: input does not end with a newline; the final line (byte 186) may be a \
          truncated record",
    ];

    let configs = [
        ("serial", None),
        ("parallel", Some("8")),
        ("parallel", Some("17")),
        ("parallel", Some("64")),
        ("parallel", None),
    ];
    for (engine, chunk) in configs {
        for (input, want) in [
            (&vcd, &expected[..]),
            (&header_only, &header_only_expected[..]),
        ] {
            let store = dir.path().join("out.fst");
            let _ = std::fs::remove_file(&store);
            let mut args = vec!["build", "--engine", engine, "--scope", "tb"];
            if let Some(chunk) = chunk {
                args.extend(["--chunk-bytes", chunk]);
            }
            args.extend([input.to_str().unwrap(), "-o", store.to_str().unwrap()]);
            let (_, stderr, code) = run(&args);
            let label = format!("{engine} chunk {chunk:?} {}", input.display());
            assert_eq!(code, 0, "{label}: {stderr}");
            assert_eq!(warning_lines(&stderr), want, "{label}: {stderr}");
            let wrote = stderr.find("# wrote").expect("wrote line");
            assert!(stderr.rfind("WARNING:").unwrap() < wrote, "{label}");
            if input == &vcd {
                let cache = bwave::cache::ColumnCache::load_from_file(&store).unwrap();
                let out = cache
                    .signals
                    .iter()
                    .position(|signal| signal.name == "tb.out")
                    .expect("tb.out is stored");
                assert_eq!(
                    cache.read_transitions(out),
                    vec![(0, "x".to_string()), (10, "1".to_string())],
                    "{label}: a declared id inside a comment is still stored"
                );
            }
        }
    }
}

// -- Issue 1: `find` silently mixes signals via substring match -----

#[test]
fn issue_1_find_no_silent_mix() {
    // Two 13-bit signals: `dmem_addr` (value 0x0C1C at t≥20) and
    // `dmem_addr_next` (constant ≠ 0x0C1C). Bare pattern `dmem_addr`
    // must suffix-match — and find the value only in the real `dmem_addr`,
    // NOT in `dmem_addr_next`.
    let bwave = build_bwave("test_ambiguous_names.vcd", "issue1");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&["find", &bp, "dmem_addr", "'h0C1C", "--async"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "command failed: stderr={}", stderr);

    // Each match line is prefixed with `# signal: <name>` (per the existing
    // multi-signal find format), or the matched name appears on the value
    // line. Either way: the *plain* sibling must NOT appear in the output.
    assert!(
        !stdout.contains("dmem_addr_next"),
        "bare pattern leaked into `dmem_addr_next`:\n{}",
        stdout
    );
    // And the real signal must produce output (we know 0x0C1C is set at t=20).
    assert!(
        !stdout.is_empty(),
        "expected at least one match in dmem_addr, got empty"
    );
}

// -- Issue 2: value literals reject bare `1` and `1'b1` ---------------

#[test]
fn issue_2_bare_decimal_accepted() {
    // `find ... 1` (bare decimal) must parse and not exit with a literal error.
    let bwave = build_bwave("test_unpacked_array.vcd", "issue2_dec");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&["find", &bp, "dmem_wr[0]", "1", "--async"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(
        code, 0,
        "bare decimal '1' should be accepted: stderr={}",
        stderr
    );
}

#[test]
fn issue_2_width_prefixed_accepted() {
    // `1'b1` is a width-prefixed Verilog literal.
    let bwave = build_bwave("test_unpacked_array.vcd", "issue2_wp");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&["find", &bp, "dmem_wr[0]", "1'b1", "--async"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(
        code, 0,
        "width-prefixed `1'b1` should be accepted: stderr={}",
        stderr
    );
}

#[test]
fn issue_2_bare_hex_rejected_with_hint() {
    // Bare hex `C1C` must still error, with a "decimal-only" hint.
    let bwave = build_bwave("test_ambiguous_names.vcd", "issue2_hex");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&["find", &bp, "dmem_addr", "C1C", "--async"]);
    let _ = std::fs::remove_file(&bwave);
    assert_ne!(code, 0, "bare hex `C1C` must be rejected");
    assert!(
        stderr.contains("decimal-only"),
        "expected 'decimal-only' hint in error, got: {}",
        stderr
    );
}

// -- Issue 3: `list scope.*` used to produce a confusing error -------

#[test]
fn issue_3_list_accepts_positional_pattern() {
    // `bwave list FILE -s <pattern>` must not error on the pattern filter.
    let bwave = build_bwave("test_ambiguous_names.vcd", "issue3");
    let bp = bwave.to_string_lossy().to_string();
    // v0.2: the old positional pattern shortcut is gone — pass via -s explicitly.
    let (stdout, stderr, code) = run(&["list", &bp, "-s", "tb.dut.*"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(
        code, 0,
        "pattern via -s should work with list: stderr={}",
        stderr
    );
    // Both signals are under tb.dut → both should appear.
    assert!(
        stdout.contains("dmem_addr"),
        "should list dmem_addr: {}",
        stdout
    );
}

// -- Issue 4a: bit-indexed signal resolution -------------------------

#[test]
fn issue_4a_single_index_resolves_to_literal_name() {
    // Virtual `*dmem_wr[0]` must resolve to the LITERAL scalar signal
    // `tb.dut.dmem_wr[0]`, not silently fall back to a bit slice of some
    // wider name. Probe via `find any_wr 1`: at least one cycle must see
    // dmem_wr[0] or dmem_wr[1] high.
    let bwave = build_bwave("test_unpacked_array.vcd", "issue4a");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "find",
        &bp,
        "any_wr",
        "1",
        "--with-reset",
        "--virtual",
        "any_wr = *dmem_wr[0] | *dmem_wr[1]",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "virtual + find should succeed: stderr={}", stderr);
    assert!(
        stdout.contains("any_wr 1"),
        "expected at least one cycle with any_wr=1, got stdout: {}",
        stdout
    );
    // Crucially: stderr must NOT show a "matches N signals" error — that's
    // the failure mode the fix avoided.
    assert!(
        !stderr.contains("matches") || !stderr.contains("signals (must be exactly 1)"),
        "literal-name resolution silently fell back, stderr={}",
        stderr
    );
}

#[test]
fn issue_4a_ambiguous_literal_hard_errors() {
    // `*wr[0]` matches BOTH `dmem_wr[0]` and `imem_wr[0]` literally → hard
    // error from build_virtuals (logged to stderr; process now exits 2 so
    // CI/scripts can detect bad `--virtual` defs without scraping stderr).
    let bwave = build_bwave("test_unpacked_array.vcd", "issue4a_amb");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&[
        "find",
        &bp,
        "v",
        "1",
        "--with-reset",
        "--virtual",
        "v = *wr[0]",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert!(
        stderr.contains("ERROR: --virtual")
            && (stderr.contains("literal") || stderr.contains("must be exactly 1")),
        "expected literal-multimatch error in stderr, got: {}",
        stderr
    );
    assert_eq!(
        code, 2,
        "bad --virtual must exit non-zero, got {} (stderr={})",
        code, stderr
    );
}

// -- Issue 4b: `(*sig) == val` must parse ----------------------------

#[test]
fn issue_4b_paren_single_signal_compare_parses() {
    // Probe via find: if parse fails, build_virtuals emits an ERROR to
    // stderr and the virtual is dropped. A clean parse produces no
    // "ERROR: --virtual" line.
    let bwave = build_bwave("test_unpacked_array.vcd", "issue4b_ok");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&[
        "find",
        &bp,
        "v",
        "1",
        "--with-reset",
        "--virtual",
        "v = (*dmem_wr[0]) == 'h1",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "stderr: {}", stderr);
    assert!(
        !stderr.contains("ERROR: --virtual"),
        "paren-wrapped single signal compare should parse cleanly, stderr={}",
        stderr
    );
}

#[test]
fn issue_4b_paren_combine_compare_rejects() {
    let bwave = build_bwave("test_unpacked_array.vcd", "issue4b_bad");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&[
        "find",
        &bp,
        "v",
        "1",
        "--with-reset",
        "--virtual",
        "v = (*dmem_wr[0] & *dmem_wr[1]) == 'h0",
    ]);
    let _ = std::fs::remove_file(&bwave);
    let lower = stderr.to_lowercase();
    assert!(
        stderr.contains("ERROR: --virtual")
            && (lower.contains("single signal atom")
                || lower.contains("paren")
                || lower.contains("cannot be compared")),
        "expected paren-pointing parse error in stderr, got: {}",
        stderr
    );
    // Bad --virtual must surface as non-zero exit, not just stderr noise.
    assert_eq!(
        code, 2,
        "bad --virtual must exit non-zero, got {} (stderr={})",
        code, stderr
    );
}

// -- Issue 4c: sliced equality with X/Z outside slice ----------------

#[test]
fn issue_4c_sliced_eq_with_xz_outside_slice() {
    // 32-bit `addr` has X in upper 8 bits while lower 13 bits = 0x0C1C.
    // Slice [12:0] == 13'h0C1C must be true despite upper-bit X.
    let bwave = build_bwave("test_wide_xz_outside_slice.vcd", "issue4c");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "find",
        &bp,
        "hit",
        "1",
        "--with-reset",
        "--virtual",
        "hit = *addr[12:0] == 13'h0C1C",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "find must succeed: stderr={}", stderr);
    assert!(
        stdout.contains("hit 1"),
        "expected at least one match where slice [12:0] == 0x0C1C, got: {}",
        stdout
    );
}

// -- Issue 5: `list` gets a count hint -------------------------------

#[test]
fn issue_5_list_emits_count_hint() {
    let bwave = build_bwave("test_ambiguous_names.vcd", "issue5");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&["list", &bp]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0);
    assert!(
        stderr.contains("signals")
            && stderr.contains("narrow with -s")
            && stderr.contains("--tree"),
        "expected count-with-hint footer, got stderr: {}",
        stderr
    );
}

#[test]
fn issue_5_tree_flag_suppresses_leaves() {
    // `list FILE --tree` prints scopes only, no leaf signal names.
    let bwave = build_bwave("test_ambiguous_names.vcd", "issue5_tree");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&["list", &bp, "--tree"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "stderr={}", stderr);
    // Scope nodes appear as "<name> (N signals)" lines; leaf signal lines
    // are formatted as "<name> wire/reg N-bit" — those must NOT show up.
    assert!(
        !stdout.contains("wire") && !stdout.contains("-bit"),
        "tree mode should suppress per-leaf detail, got: {}",
        stdout
    );
}

// -- Issue 6352: hidden `list --children` scope listing ---------------

/// `list STORE --children [--scope PATH]`: (parsed stdout, stderr, exit code).
fn children(store: &str, scope: Option<&str>) -> (serde_json::Value, String, i32) {
    let mut args = vec!["list", store, "--children"];
    args.extend(scope.map(|s| ["--scope", s]).into_iter().flatten());
    let (out, err, code) = run(&args);
    (
        serde_json::from_str(&out).expect("stdout is JSON"),
        err,
        code,
    )
}

/// Names and widths of a listing's signals, or its child scope names.
fn listed(listing: &serde_json::Value, key: &str) -> Vec<String> {
    let name = |e: &serde_json::Value| e["name"].as_str().unwrap().to_string();
    let width = |e: &serde_json::Value| format!("{}:{}", name(e), e["width"]);
    let entries = listing[key].as_array().unwrap();
    entries
        .iter()
        .map(|e| if key == "signals" { width(e) } else { name(e) })
        .collect()
}

#[test]
fn list_children_lists_top_nested_and_leaf_scopes() {
    let deep = build_bwave("test_deep_hierarchy.vcd", "6352-levels");
    let d = deep.to_str().unwrap();
    let (top, err, code) = children(d, None);
    assert_eq!(code, 0, "{err}");
    let want =
        r#"{"scope":null,"scopes":[{"name":"tb","path":"tb","has_children":true}],"signals":[]}"#;
    assert_eq!(
        top,
        serde_json::from_str::<serde_json::Value>(want).unwrap()
    );
    let (tb, _, _) = children(d, Some("tb"));
    assert_eq!(listed(&tb, "scopes"), ["dut"]);
    assert_eq!(listed(&tb, "signals"), ["tb.tb_done:1"]);
    let (core, _, _) = children(d, Some("tb.dut.core"));
    assert_eq!(listed(&core, "scopes"), ["ctrl"]);
    assert_eq!(core["scopes"][0]["path"], "tb.dut.core.ctrl");
    assert_eq!(listed(&core, "signals"), ["tb.dut.core.data_bus[31:0]:32"]);
    let (leaf, _, _) = children(d, Some("tb.dut.core.ctrl.fsm.subunit"));
    assert_eq!(listed(&leaf, "scopes"), Vec::<String>::new());
    // byte order by name, the reverse of declaration order
    let sub = "tb.dut.core.ctrl.fsm.subunit";
    let want = [
        format!("{sub}.counter[7:0]:8"),
        format!("{sub}.state_bit:1"),
    ];
    assert_eq!(listed(&leaf, "signals"), want);
    let _ = std::fs::remove_file(deep);

    let fst = fixture("native_verilator_counter.fst");
    let f = fst.to_str().unwrap();
    let (top, _, _) = children(f, None);
    assert_eq!(listed(&top, "scopes"), ["counter_4bit_tb"]);
    let (tb, _, _) = children(f, Some("counter_4bit_tb"));
    assert_eq!(listed(&tb, "scopes"), ["dut"]);
    assert_eq!(tb["scopes"][0]["has_children"], true);
    let (dut, _, _) = children(f, Some("counter_4bit_tb.dut"));
    assert_eq!(listed(&dut, "scopes"), Vec::<String>::new());
    let leaves = [
        "carry_out:1",
        "clk:1",
        "count[3:0]:4",
        "enable:1",
        "rst_n:1",
    ];
    let want: Vec<String> = leaves
        .iter()
        .map(|l| format!("counter_4bit_tb.dut.{l}"))
        .collect();
    assert_eq!(listed(&dut, "signals"), want);
}

#[test]
fn list_children_refuses_unknown_scope() {
    let deep = build_bwave("test_deep_hierarchy.vcd", "6352-unknown");
    let d = deep.to_str().unwrap();
    for scope in ["tb.nope", "tb.du", "tb.tb_done", ""] {
        let (stdout, err, code) = run(&["list", d, "--children", "--scope", scope]);
        assert_eq!(code, 2, "{scope}: {err}");
        assert_eq!(stdout, "", "{scope}");
        let want = format!(
            "ERROR: no scope named '{scope}' in the store; list its parent to see the scopes it holds"
        );
        assert_eq!(err.trim_end(), want);
    }
    assert_eq!(run(&["list", d, "--scope", "tb"]).2, 2);
    assert_eq!(run(&["list", d, "--children", "--tree"]).2, 2);
    let _ = std::fs::remove_file(deep);
}

#[test]
fn list_children_of_one_scope_ignores_other_scopes() {
    let mut vcd = String::from("$timescale 1ns $end\n$scope module top $end\n");
    for n in 0..300 {
        vcd += &format!("$scope module s{n:03} $end\n$var wire 1 ! v $end\n");
        vcd += "$scope module inner $end\n$var wire 1 \" a $end\n$upscope $end\n$upscope $end\n";
    }
    vcd += "$upscope $end\n$enddefinitions $end\n#0\n0!\n0\"\n";
    let dir = tempfile::tempdir().unwrap();
    let (vcd_path, fst_path) = (dir.path().join("many.vcd"), dir.path().join("many.fst"));
    std::fs::write(&vcd_path, vcd).unwrap();
    let (_, err, code) = run(&[
        "build",
        vcd_path.to_str().unwrap(),
        "-o",
        fst_path.to_str().unwrap(),
    ]);
    assert_eq!(code, 0, "{err}");
    let f = fst_path.to_str().unwrap();
    let (one, _, _) = children(f, Some("top.s001"));
    let want = r#"{"scope":"top.s001","scopes":[{"name":"inner","path":"top.s001.inner","has_children":true}],"signals":[{"name":"top.s001.v","width":1}]}"#;
    assert_eq!(
        one,
        serde_json::from_str::<serde_json::Value>(want).unwrap()
    );
    let (all, _, _) = children(f, Some("top"));
    assert_eq!(listed(&all, "scopes").len(), 300);
    assert_eq!(listed(&all, "signals").len(), 0);
    assert!(all["scopes"]
        .as_array()
        .unwrap()
        .iter()
        .all(|c| !c["path"].as_str().unwrap().ends_with(".inner")));
}

#[test]
fn list_children_names_select_exactly_one_signal() {
    let deep = build_bwave("test_deep_hierarchy.vcd", "6352-exact");
    for store in [deep.clone(), fixture("native_verilator_counter.fst")] {
        let s = store.to_str().unwrap();
        let mut found: Vec<String> = Vec::new();
        let mut pending: Vec<Option<String>> = vec![None];
        while let Some(scope) = pending.pop() {
            let (listing, err, code) = children(s, scope.as_deref());
            assert_eq!(code, 0, "{err}");
            found.extend(
                listed(&listing, "signals")
                    .iter()
                    .map(|n| n.rsplit_once(':').unwrap().0.to_string()),
            );
            pending.extend(
                listing["scopes"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|c| Some(c["path"].as_str().unwrap().to_string())),
            );
        }
        let (out, _, _) = run(&["list", s, "--format", "json"]);
        let all: serde_json::Value = serde_json::from_str(&out).unwrap();
        let prefix = all["data"]["scope_prefix"].as_str().unwrap();
        let full = |name: &str| format!("{prefix}.{name}");
        let mut stored: Vec<String> = all["data"]["signals"]
            .as_array()
            .unwrap()
            .iter()
            .map(|e| full(e["name"].as_str().unwrap()))
            .collect();
        stored.sort();
        found.sort();
        assert_eq!(found, stored);
        for name in &found {
            let (out, err, code) = run(&["list", s, "-s", name, "--format", "json"]);
            assert_eq!(code, 0, "{name}: {err}");
            let one: serde_json::Value = serde_json::from_str(&out).unwrap();
            assert_eq!(one["data"]["signal_count"], 1, "{name}");
            let got = &one["data"];
            let got = format!(
                "{}.{}",
                got["scope_prefix"].as_str().unwrap(),
                got["signals"][0]["name"].as_str().unwrap()
            );
            assert_eq!(&got, name);
        }
    }
    let _ = std::fs::remove_file(deep);
}

// -- Issue 6: `value --at N` single-cycle snapshot -------------------

#[test]
fn issue_6_at_flag_single_cycle_snapshot() {
    let bwave = build_bwave("test_ambiguous_names.vcd", "issue6");
    let bp = bwave.to_string_lossy().to_string();
    // Async mode: `value --at N` treats N as a timestamp. v0.2 phase 4
    // requires an explicit unit suffix in async mode — `ns` matches the
    // historical interpretation under the default 1ns timescale.
    let (stdout, stderr, code) = run(&["value", &bp, "--at", "20ns", "--async"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "stderr={}", stderr);
    assert!(
        stdout.contains("# Snapshot at"),
        "expected snapshot header, got: {}",
        stdout
    );
    // Both signals at t=20 should be reported.
    assert!(
        stdout.contains("dmem_addr"),
        "should show dmem_addr value: {}",
        stdout
    );
}

// -- Issue 7: mode-conflict error shows full "Pick one" list ---------
// REMOVED in v0.2: clap subcommands make modes mutually exclusive at the
// parser level — there's no longer a "Pick one" advisory because you can't
// even spell two query modes in the same invocation. The error surface is
// now clap's standard "subcommand expected" / "unexpected argument".

// -- Help-example regression -----------------------------------------
//
// Every virtual-signal example shipped in `--help` must parse cleanly through
// the live parser. If someone edits the long_about text without keeping the
// parser in sync, this test catches it before users do.

#[test]
fn help_virtual_examples_parse() {
    // Capture --help output (clap prints to stdout).
    // v0.2: virtual examples live under `bwave help find` (or similar
    // consumer-subcommand help). Probe top-level --help first; if that
    // doesn't surface any, walk consumer subcommands.
    let subcommands = ["", "find", "sample", "wave", "value", "distance"];
    let mut examples: Vec<String> = Vec::new();
    for sub in &subcommands {
        let mut cmd = Command::new(exe_path());
        if !sub.is_empty() {
            cmd.arg(sub);
        }
        cmd.arg("--help");
        let out = cmd.output().expect("failed to execute bwave --help");
        let help = String::from_utf8_lossy(&out.stdout);
        for line in help.lines() {
            if let Some(start) = line.find("--virtual \"") {
                let after = &line[start + "--virtual \"".len()..];
                if let Some(end) = after.find('"') {
                    examples.push(after[..end].to_string());
                }
            }
        }
    }
    assert!(
        examples.len() >= 4,
        "expected at least 4 --virtual examples across --help outputs, found {}: {:?}",
        examples.len(),
        examples
    );

    // Parse each example through the live parser. The library is the same
    // one main.rs uses, so a parse-clean example proves the help text isn't
    // showing syntax the parser would reject.
    for example in &examples {
        match bwave::virtual_signal::parse_virtual_def(example) {
            Ok(_) => {}
            Err(e) => panic!(
                "help example '{}' failed to parse: {}\n\
                 If the example is intentionally invalid, update --help long_about \
                 to remove or fix it.",
                example, e
            ),
        }
    }
}

#[test]
fn signal_and_diff_reject_virtual() {
    for subcommand in ["signal", "diff"] {
        let (help, stderr, code) = run(&[subcommand, "--help"]);
        assert_eq!(code, 0, "{subcommand} --help failed: {stderr}");
        let usage = live_usage(&help);
        assert!(
            !usage.contains("--virtual"),
            "{subcommand} must not advertise --virtual:\n{help}"
        );

        let args: Vec<&str> = if subcommand == "signal" {
            vec![subcommand, "missing.fst", "--virtual", "v = *a"]
        } else {
            vec![subcommand, "missing.fst", "1", "2", "--virtual", "v = *a"]
        };
        let (stdout, stderr, code) = run(&args);
        assert_eq!(code, 2, "{subcommand} must reject --virtual: {stderr}");
        assert!(stdout.is_empty(), "parser rejection wrote stdout: {stdout}");
        assert!(
            stderr.contains("unexpected argument '--virtual'"),
            "{subcommand} rejection did not come from clap: {stderr}"
        );
    }
}

struct MarkerCommandCase {
    name: &'static str,
    help: &'static [&'static str],
    rejection: Option<&'static [&'static str]>,
}

const MARKER_COMMAND_CASES: &[MarkerCommandCase] = &[
    MarkerCommandCase {
        name: "build",
        help: &["build", "--help"],
        rejection: Some(&[
            "build",
            "missing.vcd",
            "-o",
            "unused.fst",
            "--marker",
            "m",
            "1",
        ]),
    },
    MarkerCommandCase {
        name: "list",
        help: &["list", "--help"],
        rejection: Some(&["list", "missing.fst", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "signal",
        help: &["signal", "--help"],
        rejection: Some(&["signal", "missing.fst", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "wave",
        help: &["wave", "--help"],
        rejection: None,
    },
    MarkerCommandCase {
        name: "value",
        help: &["value", "--help"],
        rejection: Some(&["value", "missing.fst", "--at", "1", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "find",
        help: &["find", "--help"],
        rejection: Some(&["find", "missing.fst", "sig", "1", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "sample",
        help: &["sample", "--help"],
        rejection: Some(&["sample", "missing.fst", "sig", "1", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "diff",
        help: &["diff", "--help"],
        rejection: Some(&["diff", "missing.fst", "1", "2", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "distance",
        help: &["distance", "--help"],
        rejection: Some(&["distance", "missing.fst", "sig", "1", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "stats",
        help: &["stats", "--help"],
        rejection: Some(&["stats", "missing.fst", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "stuck",
        help: &["stuck", "--help"],
        rejection: Some(&["stuck", "missing.fst", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "schema",
        help: &["schema", "--help"],
        rejection: Some(&["schema", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "docs",
        help: &["docs", "topics", "--help"],
        rejection: Some(&["docs", "topics", "--marker", "m", "1"]),
    },
    MarkerCommandCase {
        name: "skill",
        help: &["skill", "--help"],
        rejection: Some(&["skill", "--marker", "m", "1"]),
    },
];

fn assert_marker_surface(case: &MarkerCommandCase) {
    let (help, stderr, code) = run(case.help);
    assert_eq!(code, 0, "{} --help failed: {stderr}", case.name);
    assert_eq!(
        live_usage(&help).contains("--marker"),
        case.rejection.is_none(),
        "unexpected --marker help surface for {}:\n{help}",
        case.name
    );
    if let Some(args) = case.rejection {
        let (stdout, stderr, code) = run(args);
        assert_eq!(code, 2, "{} accepted --marker: {stderr}", case.name);
        assert!(
            stdout.is_empty(),
            "{} parser rejection wrote stdout: {stdout}",
            case.name
        );
        assert!(
            stderr.contains("unexpected argument '--marker'"),
            "{} rejection did not come from clap: {stderr}",
            case.name
        );
    }
}

#[test]
fn marker_option_is_wave_only() {
    for case in MARKER_COMMAND_CASES {
        assert_marker_surface(case);
    }
}

#[test]
fn wave_renders_sync_marker_and_rejects_malformed_time() {
    let bwave = build_bwave("test_basic.vcd", "marker_sync");
    let store_path = bwave.to_string_lossy().to_string();

    let (stdout, stderr, code) = run(&[
        "wave",
        &store_path,
        "-s",
        "data",
        "-t",
        "4:8",
        "--with-reset",
        "--marker",
        "checkpoint",
        "6c",
    ]);
    assert_eq!(code, 0, "sync marker wave failed: {stderr}");
    assert!(
        stdout.contains("checkpoint"),
        "marker label is absent:\n{stdout}"
    );

    let (stdout, stderr, code) = run(&[
        "wave",
        &store_path,
        "-s",
        "data",
        "-t",
        "4:8",
        "--marker",
        "checkpoint",
        "nope",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 2, "malformed marker time was accepted: {stderr}");
    assert!(stdout.is_empty(), "malformed marker wrote stdout: {stdout}");
    assert!(
        stderr.contains("invalid time token"),
        "wrong error: {stderr}"
    );

    let (stdout, stderr, code) = run(&[
        "wave",
        &store_path,
        "-s",
        "data",
        "--marker",
        "before_zero",
        "-1c",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 2, "negative marker time was accepted: {stderr}");
    assert!(stdout.is_empty(), "negative marker wrote stdout: {stdout}");
    assert!(
        stderr.contains("unexpected argument '-1'"),
        "negative marker did not fail during clap parsing: {stderr}"
    );
}

#[test]
fn wave_marker_collisions_are_deterministic_and_aligned() {
    let bwave = build_bwave("test_basic.vcd", "marker_collisions");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &store_path,
        "-s",
        "data",
        "-t",
        "4:8",
        "--with-reset",
        "--marker",
        "checkpoint",
        "5c",
        "--marker",
        "checkpoint",
        "6c",
        "--marker",
        "peer",
        "6c",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "collision wave failed: {stderr}");
    assert_eq!(stdout.matches("checkpoint").count(), 1, "{stdout}");
    let marker_line = stdout
        .lines()
        .find(|line| line.contains("checkpoint,peer"))
        .unwrap();
    let cycle_line = stdout
        .lines()
        .find(|line| line.trim_start().starts_with("cycle"))
        .unwrap();
    let label_end = marker_line.find("checkpoint,peer").unwrap() + "checkpoint,peer".len();
    assert_eq!(
        cycle_line.as_bytes()[label_end - 1],
        b'6',
        "marker is misaligned:\n{stdout}"
    );
}

#[test]
fn async_marker_adds_and_preserves_a_quiet_tick_column() {
    let bwave = build_bwave("test_ps_timescale.vcd", "marker_async");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &store_path,
        "-s",
        "counter",
        "-t",
        "0t:40000t",
        "--async",
        "--rle",
        "--marker",
        "tick",
        "22500t",
        "--marker",
        "physical",
        "22500ps",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "async marker wave failed: {stderr}");
    assert!(
        stdout.contains("tick,physical"),
        "equivalent tick and picosecond markers did not share a column:\n{stdout}"
    );
}

#[test]
fn value_emits_a_selected_virtual_only_snapshot() {
    let bwave = build_bwave("test_basic.vcd", "value_virtual_only");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "value",
        &store_path,
        "--at",
        "9",
        "--with-reset",
        "-s",
        "hi",
        "--virtual",
        "helper = *data > 'd5",
        "--virtual",
        "hi = helper & *rstn",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "virtual-only value failed: {stderr}");
    assert!(stdout.contains("hi"), "virtual row is absent: {stdout}");
    assert!(stdout.contains("= 1"), "virtual value is wrong: {stdout}");
    assert!(
        !stdout.contains("helper"),
        "unselected helper leaked into value output: {stdout}"
    );
    assert!(
        !stderr.contains("no signals match"),
        "selected virtual was reported missing: {stderr}"
    );
}

#[test]
fn sample_accepts_a_virtual_trigger() {
    let bwave = build_bwave("test_basic.vcd", "sample_virtual_trigger");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "sample",
        &store_path,
        "hi",
        "rising",
        "--with-reset",
        "-s",
        "data",
        "--virtual",
        "hi = *data > 'd5",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "virtual sample trigger failed: {stderr}");
    assert!(stdout.contains("data"), "capture row is absent: {stdout}");
    assert!(
        stderr.contains("# sample: 1 trigger signal(s)"),
        "virtual trigger was not counted: {stderr}"
    );
    assert!(
        stderr.contains("# 1 trigger events"),
        "unexpected virtual trigger event count: {stderr}"
    );
}

#[test]
fn sample_emits_a_selected_virtual_capture_row() {
    let bwave = build_bwave("test_basic.vcd", "sample_virtual_capture");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "sample",
        &store_path,
        "data",
        "change",
        "--with-reset",
        "-s",
        "hi",
        "--virtual",
        "helper = *data > 'd5",
        "--virtual",
        "hi = helper & *rstn",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "virtual sample capture failed: {stderr}");
    assert!(
        stdout.contains("hi 0"),
        "false virtual rows are absent: {stdout}"
    );
    assert!(
        stdout.contains("hi 1"),
        "true virtual rows are absent: {stdout}"
    );
    assert!(
        !stdout.contains("helper"),
        "unselected helper leaked into sample output: {stdout}"
    );
    assert!(
        !stderr.contains("filter dropped"),
        "selected virtual was reported missing: {stderr}"
    );
}

#[test]
fn value_json_orders_stored_then_composed_virtual_rows_in_async_mode() {
    let bwave = build_bwave("test_basic.vcd", "value_virtual_json_async");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "value",
        &store_path,
        "--at",
        "80ns",
        "--async",
        "--format",
        "json",
        "-s",
        "data",
        "-s",
        "hi",
        "-s",
        "low",
        "--virtual",
        "hi = *data > 'd5",
        "--virtual",
        "low = ~hi",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "async JSON value failed: {stderr}");
    assert!(
        !stderr.contains("filter dropped"),
        "virtual selection produced a false warning: {stderr}"
    );
    let envelope: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    let rows = envelope["data"]["signals"].as_array().unwrap();
    let names: Vec<&str> = rows
        .iter()
        .map(|row| row["name"].as_str().unwrap())
        .collect();
    assert_eq!(names, vec!["data[7:0]", "hi", "low"]);
    assert_eq!(rows[1]["value"], "1");
    assert_eq!(rows[2]["value"], "0");
}

#[test]
fn async_level_sample_uses_selected_virtual_row_change_ticks() {
    let bwave = build_bwave("test_basic.vcd", "sample_virtual_async_level");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "sample",
        &store_path,
        "rstn",
        "1",
        "--async",
        "--with-reset",
        "-s",
        "low",
        "--virtual",
        "hi = *data > 'd5",
        "--virtual",
        "low = ~hi",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "async virtual sample failed: {stderr}");
    assert!(
        stdout.contains("70 low 0"),
        "virtual change was not sampled: {stdout}"
    );
    assert_eq!(stdout.lines().collect::<Vec<_>>(), vec!["70 low 0"]);
    assert!(
        stderr.contains("# 1 trigger events"),
        "async level callback schedule is wrong: {stderr}"
    );
}

#[test]
fn every_virtual_capable_command_rejects_a_stored_signal_name_collision() {
    let bwave = build_bwave("test_basic.vcd", "sample_virtual_collision");
    let store_path = bwave.to_string_lossy().to_string();
    let cases: Vec<Vec<&str>> = vec![
        vec![
            "wave",
            &store_path,
            "-s",
            "tb.rstn",
            "--virtual",
            "tb.rstn = *rstn",
        ],
        vec![
            "find",
            &store_path,
            "tb.rstn",
            "'h1",
            "--virtual",
            "tb.rstn = *rstn",
        ],
        vec![
            "sample",
            &store_path,
            "tb.rstn",
            "rising",
            "-s",
            "data",
            "--virtual",
            "tb.rstn = *rstn",
        ],
        vec![
            "distance",
            &store_path,
            "tb.rstn",
            "rising",
            "--virtual",
            "tb.rstn = *rstn",
        ],
        vec![
            "value",
            &store_path,
            "--at",
            "1",
            "-s",
            "tb.rstn",
            "--virtual",
            "tb.rstn = *rstn",
        ],
    ];

    for args in cases {
        let subcommand = args[0];
        let (stdout, stderr, code) = run(&args);
        assert_eq!(code, 2, "{subcommand} accepted a collision: {stderr}");
        assert!(
            stdout.is_empty(),
            "{subcommand} emitted output before rejecting the collision: {stdout}"
        );
        assert!(
            stderr.contains("virtual signal name 'tb.rstn' conflicts with stored signal 'tb.rstn'"),
            "{subcommand} collision diagnostic is unclear: {stderr}"
        );
    }

    let _ = std::fs::remove_file(&bwave);
}

#[test]
fn duplicate_virtual_signal_names_are_rejected_before_output() {
    let bwave = build_bwave("test_basic.vcd", "duplicate_virtual_name");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "value",
        &store_path,
        "--at",
        "1",
        "-s",
        "helper",
        "--virtual",
        "helper = *rstn",
        "--virtual",
        "helper = *data > 'd0",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 2, "duplicate virtual name was accepted: {stderr}");
    assert!(stdout.is_empty(), "duplicate name wrote output: {stdout}");
    assert!(
        stderr.contains("virtual signal name 'helper' is defined more than once"),
        "duplicate-name diagnostic is unclear: {stderr}"
    );
}

#[test]
fn virtual_signal_name_collision_check_uses_full_stored_names() {
    let bwave = build_bwave("test_basic.vcd", "virtual_full_name_boundary");
    let store_path = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "value",
        &store_path,
        "--at",
        "1",
        "-s",
        "rstn",
        "--virtual",
        "rstn = *rstn",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "suffix-only name overlap was rejected: {stderr}");
    assert!(
        stdout.lines().filter(|line| line.contains("rstn")).count() == 2,
        "stored and virtual rows were not both selected: {stdout}"
    );
}

#[test]
fn virtual_option_help_matches_the_five_command_contract() {
    for subcommand in ["wave", "find", "sample", "distance", "value"] {
        let (help, stderr, code) = run(&[subcommand, "--help"]);
        assert_eq!(code, 0, "{subcommand} --help failed: {stderr}");
        assert!(
            live_usage(&help).contains("--virtual"),
            "{subcommand} omits --virtual:\n{help}"
        );
    }
    for subcommand in ["list", "signal", "diff", "stats", "stuck", "build"] {
        let (help, stderr, code) = run(&[subcommand, "--help"]);
        assert_eq!(code, 0, "{subcommand} --help failed: {stderr}");
        assert!(
            !live_usage(&help).contains("--virtual"),
            "{subcommand} advertises --virtual:\n{help}"
        );
    }
}

#[test]
fn unsupported_commands_reject_virtual_during_argument_parsing() {
    let cases: Vec<Vec<&str>> = vec![
        vec!["list", "missing.fst", "--virtual", "v = *a"],
        vec!["signal", "missing.fst", "--virtual", "v = *a"],
        vec!["diff", "missing.fst", "1", "2", "--virtual", "v = *a"],
        vec!["stats", "missing.fst", "--virtual", "v = *a"],
        vec!["stuck", "missing.fst", "--virtual", "v = *a"],
        vec!["build", "missing.vcd", "--virtual", "v = *a"],
    ];
    for args in cases {
        let subcommand = args[0];
        let (stdout, stderr, code) = run(&args);
        assert_eq!(code, 2, "{subcommand} accepted --virtual: {stderr}");
        assert!(stdout.is_empty(), "{subcommand} wrote stdout: {stdout}");
        assert!(
            stderr.contains("unexpected argument '--virtual'"),
            "{subcommand} rejection did not come from clap: {stderr}"
        );
    }
}

#[test]
fn every_virtual_capable_command_rejects_bad_definitions_before_output() {
    let bwave = build_bwave("test_basic.vcd", "virtual_bad_matrix");
    let store_path = bwave.to_string_lossy().to_string();
    for bad_definition in ["bad = ", "bad = *missing_signal"] {
        let cases: Vec<Vec<&str>> = vec![
            vec![
                "wave",
                &store_path,
                "-t",
                "1:2",
                "--virtual",
                bad_definition,
            ],
            vec![
                "find",
                &store_path,
                "data",
                "1",
                "--virtual",
                bad_definition,
            ],
            vec![
                "sample",
                &store_path,
                "data",
                "change",
                "--virtual",
                bad_definition,
            ],
            vec![
                "distance",
                &store_path,
                "data",
                "change",
                "--virtual",
                bad_definition,
            ],
            vec![
                "value",
                &store_path,
                "--at",
                "1",
                "--virtual",
                bad_definition,
            ],
        ];
        for args in cases {
            let subcommand = args[0];
            let (stdout, stderr, code) = run(&args);
            assert_eq!(code, 2, "{subcommand} accepted a bad definition: {stderr}");
            assert!(
                stdout.is_empty(),
                "{subcommand} emitted partial result output: {stdout}"
            );
            assert!(
                stderr.contains(&format!("ERROR: --virtual '{bad_definition}':")),
                "{subcommand} omitted the definition error: {stderr}"
            );
        }
    }
    let _ = std::fs::remove_file(&bwave);
}

// -- Async-mode virtual find no longer silently skipped --------------
//
// Pre-fix: `find_value_from_cache` only walked virtual transitions when
// edge_mode was set OR use_cycle_walk was true. With `--async` (sync_mode
// false) and a level-value match, use_cycle_walk evaluates to false and
// edge_mode is None — both branches fell through and the virtual was
// dropped silently. Tests had to use sync + `--with-reset` to work
// around it. This test locks in the fix.
#[test]
fn async_virtual_find_emits_matches() {
    let bwave = build_bwave("test_unpacked_array.vcd", "async_virt");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "find",
        &bp,
        "any_wr",
        "1",
        "--async",
        "--virtual",
        "any_wr = *dmem_wr[0] | *dmem_wr[1]",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(
        code, 0,
        "async virtual find should succeed: stderr={}",
        stderr
    );
    assert!(
        stdout.contains("any_wr 1"),
        "expected at least one async match where any_wr=1, got stdout: {}\nstderr: {}",
        stdout,
        stderr
    );
    assert!(
        !stderr.contains("No matches found"),
        "virtual was silently skipped — async fall-through regression: stderr={}",
        stderr
    );
}

// -- Bad --virtual must produce non-zero exit code --------------------
//
// Pre-fix: parse/resolve errors in build_virtuals were logged to stderr
// but the process exited 0. CI/scripts couldn't distinguish "no matches"
// from "your virtual def was garbage" without parsing stderr.
#[test]
fn bad_virtual_def_exits_nonzero() {
    let bwave = build_bwave("test_unpacked_array.vcd", "bad_virt_exit");
    let bp = bwave.to_string_lossy().to_string();
    // Parse error: missing RHS after `=`. Use find so build_virtuals runs
    // (list doesn't touch virtuals).
    let (_stdout, stderr, code) =
        run(&["find", &bp, "v", "1", "--with-reset", "--virtual", "v = "]);
    let _ = std::fs::remove_file(&bwave);
    assert!(
        stderr.contains("ERROR: --virtual"),
        "expected ERROR: --virtual in stderr, got: {}",
        stderr
    );
    assert_eq!(
        code, 2,
        "bad --virtual must exit 2, got {} (stderr={})",
        code, stderr
    );
}

// ===================================================================
//   Field findings: silent filter drops, unreadable wide waves, empty
//   held-value windows, unbounded `list`
//   (benchmark batches 1-2 bwave usage review — see MEMORY notes)
// ===================================================================

// -- Unknown radix suffix must be an error, not a silent drop ---------
//
// Observed: a `wave` with nine `-s` filters rendered two rows. Seven
// carried `%u` (not a radix), so their patterns kept the suffix, matched
// nothing, and vanished — the header cheerfully said "2 signals".
#[test]
fn unknown_radix_suffix_exits_nonzero() {
    let bwave = build_bwave("test_wide_signals.vcd", "radix_unknown");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) =
        run(&["wave", &bp, "-s", "huge512%u", "--async", "-t", "0ns:30ns"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 2, "unknown radix must exit 2 (stderr={})", stderr);
    assert!(
        stderr.contains("unknown radix suffix '%u'"),
        "expected radix diagnostic, got: {}",
        stderr
    );
    assert!(
        stderr.contains("%d"),
        "error should name the valid radixes: {}",
        stderr
    );
}

// -- A pattern that matches nothing must say so -----------------------
//
// Even when a sibling pattern matched, so the query still produced output.
#[test]
fn unmatched_pattern_is_reported() {
    let bwave = build_bwave("test_wide_signals.vcd", "unmatched_pat");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &bp,
        "-s",
        "byte8",
        "-s",
        "no_such_signal_here",
        "--async",
        "-t",
        "0ns:30ns",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(
        code, 0,
        "query with one good pattern still runs: {}",
        stderr
    );
    assert!(!stdout.is_empty(), "matched pattern should still render");
    assert!(
        stderr.contains("no signals match 'no_such_signal_here'"),
        "dropped filter must be named on stderr, got: {}",
        stderr
    );
    assert!(
        stderr.contains("1 of 2 -s patterns matched nothing"),
        "expected drop summary, got: {}",
        stderr
    );
}

// -- Indexed array element miss carries a memory-dump hint ------------
#[test]
fn unmatched_array_element_hints_at_dumping() {
    let bwave = build_bwave("test_unpacked_array.vcd", "unmatched_arr");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, _code) = run(&[
        "signal",
        &bp,
        "-s",
        "dmem_wr[0]",
        "-s",
        "mem[56]",
        "--async",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert!(
        stderr.contains("no signals match 'mem[56]'"),
        "expected miss report, got: {}",
        stderr
    );
    assert!(
        stderr.contains("unpacked"),
        "indexed miss should explain array dumping, got: {}",
        stderr
    );
}

// -- Wide signals must not turn `wave` into a wall of padding ---------
//
// A 256-bit bus renders 64 hex chars per cell; that width was applied to
// every column, so a two-signal wave blew the output budget on spaces.
#[test]
fn wave_elides_over_wide_values() {
    let bwave = build_bwave("test_wide_signals.vcd", "wide_elide");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&["wave", &bp, "-s", "huge512", "--async", "-t", "0ns:30ns"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "wave failed: {}", stderr);
    let widest = stdout.lines().map(|l| l.len()).max().unwrap_or(0);
    assert!(
        widest < 200,
        "256-bit bus should be elided, widest line was {} chars:\n{}",
        widest,
        stdout
    );
    assert!(
        stdout.contains(".."),
        "elided cells carry a '..' marker:\n{}",
        stdout
    );
    assert!(
        stderr.contains("values elided"),
        "elision must be announced, got: {}",
        stderr
    );
}

// -- `signal` over a quiet window shows the held value ----------------
//
// `signal -s sig -t N:N` printed nothing when the signal did not change
// inside the window, which reads as "no such signal" — the agent then
// re-derived that `value --at` was the query it wanted.
#[test]
fn signal_falls_back_to_held_value() {
    let bwave = build_bwave("small_clocked.vcd", "held_value");
    let bp = bwave.to_string_lossy().to_string();
    // A one-cycle window on the clock's own steady-state neighbourhood:
    // pick a late cycle so the pre-window value is already established.
    let (stdout, stderr, code) = run(&["signal", &bp, "-s", "*", "-t", "3:3"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "signal failed: {}", stderr);
    assert!(
        !stdout.is_empty(),
        "a quiet window must still report values, stderr={}",
        stderr
    );
    if stderr.contains("no transitions") {
        assert!(
            stderr.contains("held values"),
            "fallback must explain itself, got: {}",
            stderr
        );
    }
}

// -- `list` honors --limit instead of accepting-and-ignoring it -------
#[test]
fn list_honors_limit() {
    let bwave = build_bwave("test_many_signals.vcd", "list_limit");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&["list", &bp, "--limit", "5"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "list failed: {}", stderr);
    assert!(
        stderr.contains("limit (5) reached"),
        "truncation must be explicit, got: {}",
        stderr
    );
    assert!(
        stdout.lines().count() < 40,
        "limited list should be short, got {} lines",
        stdout.lines().count()
    );
}

// -- An element-indexed name must resolve to that element -------------
//
// `-s "dmem_wr[0]"` matched nothing, though the trace declares exactly
// that name: globset read `[0]` as a character class, so the pattern also
// skipped the bare-name `*` wrap and could never match a hierarchical
// name. Array elements looked absent from every trace. The stripped-name
// fallback then also selected `dmem_wr[1]` for `dmem_wr[0]`.
#[test]
fn indexed_element_pattern_selects_only_its_element() {
    let ua = build_bwave("test_unpacked_array.vcd", "indexed_elem");
    let ps = build_bwave("test_ps_timescale.vcd", "indexed_elem_ps");
    let (ua_s, ps_s) = (ua.to_string_lossy(), ps.to_string_lossy());
    let mut cases: Vec<_> = ["list", "value", "signal", "wave"]
        .map(|c| issue_4767_query(c, &ua_s, &["dmem_wr[0]"]))
        .into();
    cases.push(vec!["find", &ua_s, "dmem_wr[0]", "1", "--async"]);
    for args in &cases {
        let (out, err, code) = run(args);
        assert_eq!(code, 0, "{args:?}: {err}");
        let only = out.contains("dmem_wr[0]") && !out.contains("dmem_wr[1]");
        assert!(only, "{args:?}: {out}");
    }
    let lists: [(&str, &str, &[&str], &[&str]); 5] = [
        (&ua_s, "tb.dut.dmem_wr[0]", &["dmem_wr[0]"], &["dmem_wr[1]"]),
        (&ua_s, "*_wr[0]", &["dmem_wr[0]"], &["dmem_wr[1]"]),
        (&ua_s, "clk[0]", &["clk"], &[]),
        (&ua_s, "dmem_wr", &["dmem_wr[0]", "dmem_wr[1]"], &[]),
        (&ps_s, "counter", &["counter[7:0]"], &[]),
    ];
    for (store, pattern, present, absent) in lists {
        let (out, err, code) = run(&["list", store, "-s", pattern]);
        assert_eq!(code, 0, "{pattern}: {err}");
        assert!(present.iter().all(|n| out.contains(n)), "{pattern}: {out}");
        assert!(!absent.iter().any(|n| out.contains(n)), "{pattern}: {out}");
    }
    // A nonexistent element is a miss.
    let (out, err, code) = run(&issue_4767_query("signal", &ua_s, &["imem_wr[1]"]));
    assert_eq!(code, 2, "{out}");
    assert!(
        err.contains("no signals match") && !out.contains("imem_wr"),
        "{err}"
    );
    let _ = (std::fs::remove_file(&ua), std::fs::remove_file(&ps));
}

// #4898: a bit range or index on a vector selects those bits, in every
// command that takes a signal pattern.
#[test]
fn bit_range_pattern_selects_the_slice() {
    let br = build_bwave("test_bit_range.vcd", "bit_range");
    let ps = build_bwave("test_ps_timescale.vcd", "bit_range_ps");
    let (b, p) = (br.to_string_lossy(), ps.to_string_lossy());
    let sig = |sel: &str| run(&["signal", &b, "-s", sel, "-t", "0:9"]);
    let (out, err, code) = run(&["find", &b, "qa.data[5:4]", "2'b11"]);
    assert_eq!(code, 0, "{err}");
    for c in ["cycle 4 ", "cycle 5 ", "cycle 6 "] {
        assert!(out.contains(&format!("{c}qa.data[5:4] 3")), "{out}");
    }
    let (out, _, _) = run(&["find", &b, "qa.data[3:0]", "8'h33"]);
    assert!(!out.contains("cycle"), "{out}");
    let (out, _, _) = sig("qa.data[5:4]");
    let rows: Vec<_> = out.lines().filter(|l| !l.starts_with('#')).collect();
    assert_eq!(rows, ["1 data[5:4] 0", "4 data[5:4] 3", "7 data[5:4] 0"]);
    assert!(sig("qa.data[5:4]%b").0.contains("data[5:4] 11"));
    let rows = sig("qa.data[3]").0;
    assert!(
        rows.contains("7 data[3] 1") && rows.contains("8 data[3] 0"),
        "{rows}"
    );
    for (whole, value) in [("qa.data[7:0]", "33"), ("qa.addr[15:8]", "A5")] {
        let (out, _, _) = sig(whole);
        assert!(out.contains(value), "{whole}: {out}");
        assert!(
            !out.contains("[7:0]") && !out.contains("data["),
            "{whole}: {out}"
        );
    }
    assert!(sig("qa.addr[11:8]").0.contains("addr[11:8] 5"));
    // Leading zeros name the same slice.
    assert_eq!(sig("qa.data[05:04]").0, sig("qa.data[5:4]").0);
    let (out, _, _) = run(&["signal", &b, "-s", "qa.data[5:4]", "--format", "json"]);
    assert!(out.contains("\"name\": \"data[5:4]\""), "{out}");
    let (out, _, _) = run(&["wave", &b, "-s", "qa.data[5:4]", "-t", "0:9"]);
    assert!(out.contains("data[5:4]  0  0  0  3  3  3"), "{out}");
    let (out, _, _) = run(&[
        "wave",
        &b,
        "-s",
        "qa.data[5:4]",
        "-t",
        "0:9",
        "--format",
        "json",
    ]);
    assert!(
        out.contains("\"data[5:4]\"") && !out.contains("\"33\""),
        "{out}"
    );
    let (out, _, _) = run(&["list", &b, "-s", "*data[5:4]", "--format", "json"]);
    assert!(
        out.contains("\"name\": \"data[5:4]\"") && out.contains("\"width\": 2"),
        "{out}"
    );
    let (out, _, _) = run(&["list", &p, "-s", "counter[3]"]);
    assert!(out.contains("counter[3]"), "{out}");
    let _ = (std::fs::remove_file(&br), std::fs::remove_file(&ps));
}

// #4898: every pattern-taking option either slices or exits 2.
#[test]
fn bit_range_pattern_in_every_option() {
    let br = build_bwave("test_bit_range.vcd", "bit_range_opts");
    let b = br.to_string_lossy();
    let ok: [(&[&str], &str); 7] = [
        (
            &["value", "--at", "5", "-s", "qa.data[5:4]"],
            "data[5:4]                                = 3\n",
        ),
        (
            &["sample", "qa.data[5:4]", "2'b11", "-s", "qa.data[3]"],
            "data[3] 0",
        ),
        (
            &["diff", "1", "4", "-s", "qa.data[5:4]"],
            "@1=0            @4=3\n",
        ),
        (
            &[
                "distance",
                "qa.data[5:4]",
                "2'b11",
                "--to",
                "qa.data[3]",
                "1'b1",
            ],
            "@ 4 -> @ 7  d=3",
        ),
        (
            &["stats", "-s", "qa.data[5:4]", "--format", "json"],
            "\"qa.data[5:4]\"",
        ),
        (&["stuck", "-s", "qa.data[7:6]"], "data[7:6]"),
        (&["list", "-s", "qa.data[3]"], "data[3]"),
    ];
    for (args, want) in ok {
        let mut full = vec![args[0], &b];
        full.extend(&args[1..]);
        let (out, err, code) = run(&full);
        assert_eq!(code, 0, "{args:?}: {err}");
        assert!(out.contains(want), "{args:?}: {out}");
    }
    let bad: [(&[&str], &str); 12] = [
        (
            &["signal", "-s", "qa.data[4294967296:0]"],
            "invalid bit select",
        ),
        (&["signal", "-s", "qa.data[5::4]"], "invalid bit select"),
        (&["signal", "-s", "qa.data[9:8]"], "8 bits"),
        (&["signal", "-s", "qa.data[4:5]"], "8 bits"),
        (&["signal", "-s", "qa.addr[7:0]"], "[15:8]"),
        (&["signal", "-s", "qa.v[1:0]"], "ascending"),
        (&["list", "-s", "*[5:4]"], "wide"),
        (
            &["distance", "qa.data[5:4]", "2'b11", "-s", "qa.data[5:4]"],
            "does not support -s",
        ),
        (&["signal", "--clock", "qa.data[0]"], "--clock"),
        (&["signal", "--reset", "qa.data[1]"], "--reset"),
        (&["overview", "--clock", "qa.data[0]"], "qa.data"),
        (&["list", "--reset", "qa.data[1]"], "qa.data"),
    ];
    for (args, want) in bad {
        let mut full = vec![args[0], &b];
        full.extend(&args[1..]);
        let (_, err, code) = run(&full);
        assert_eq!(code, 2, "{args:?}: {err}");
        assert!(err.contains(want), "{args:?}: {err}");
    }
    let _ = std::fs::remove_file(&br);
    let (dir, fst) = issue_1108_store("slice-alias");
    let f = fst.to_string_lossy();
    let count = |p: &str| run(&["find", &f, p, "change", "--async", "--count"]).0;
    assert!(count("tb.a[0]").contains(char::is_numeric));
    assert_eq!(count("tb.a*[0]"), count("tb.a[0]"));
    let _ = std::fs::remove_dir_all(dir);
}

// A real character class keeps class semantics — the index fix must not
// swallow `[0-3]`-style patterns.
#[test]
fn character_class_pattern_still_globs() {
    let bwave = build_bwave("test_unpacked_array.vcd", "char_class");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, _stderr, code) = run(&["list", &bp, "-s", "*dmem_wr[0-9]*"]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0);
    assert!(
        stdout.contains("dmem_wr"),
        "class pattern should still match: {}",
        stdout
    );
}

// -- Loud-fail: empty stores and total pattern misses -----------------
//
// A zero-signal store (header-only trace) and a query where ALL -s
// patterns miss both used to "succeed" with empty output, so the agent
// debugged the design instead of the trace or the glob. Queries now exit
// 2 for both; `list` stays exit 0 (it's the discovery tool) but names the
// empty store with an ERROR line.

/// A VCD that declares no signals at all — the exact shape a Verilator sim
/// traced via the auto-generated --main produces (header-only trace.fst).
const EMPTY_VCD: &str = "$timescale 1ns $end\n$scope module tb $end\n$upscope $end\n\
     $enddefinitions $end\n#0\n#10\n";

/// Build a header-only store IN-PROCESS via the library. `bwave build`
/// itself now refuses a zero-signal VCD (exit 2, see
/// `build_refuses_zero_signal_vcd`), but such stores still arrive from
/// external producers — Verilator's auto --main writes the FST directly —
/// so the query-side gates must keep handling them.
fn build_empty_store(test_id: &str) -> PathBuf {
    let fst = std::env::temp_dir().join(format!("bwave_empty_{}.fst", test_id));
    let mut reader = std::io::Cursor::new(EMPTY_VCD.as_bytes());
    let header = bwave::parser::parse_header(&mut reader);
    let mut handler = bwave::fst::FstBuildHandler::new(&header, None, &fst)
        .expect("in-process empty-store build failed");
    handler.parse_bytes(&mut reader, None).unwrap();
    handler.finalize_and_write().unwrap();
    fst
}

#[test]
fn build_refuses_zero_signal_vcd() {
    // Building a header-only store used to "succeed" (exit 0, `# wrote`),
    // arming a store that answers every query with silence. Now the producer
    // side fails loudly too, at the moment the mistake is cheapest to fix.
    let vcd = std::env::temp_dir().join("bwave_empty_refuse.vcd");
    let fst = std::env::temp_dir().join("bwave_empty_refuse.fst");
    std::fs::write(&vcd, EMPTY_VCD).expect("write empty vcd");
    let out = Command::new(exe_path())
        .args(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()])
        .output()
        .expect("build failed to execute");
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    let _ = std::fs::remove_file(&vcd);
    let _ = std::fs::remove_file(&fst);
    assert_eq!(
        out.status.code(),
        Some(2),
        "zero-signal build must exit 2: {}",
        stderr
    );
    assert!(
        stderr.contains("declares no signals"),
        "error must name the cause: {}",
        stderr
    );
    assert!(
        stderr.contains("--main"),
        "error should point at the Verilator auto --main trap: {}",
        stderr
    );
    assert!(!fst.exists(), "no store file may be left behind");
}

#[test]
fn build_rejects_invalid_timestamp_without_publishing_output() {
    let vcd = std::env::temp_dir().join("bwave_invalid_timestamp.vcd");
    let fst = std::env::temp_dir().join("bwave_invalid_timestamp.fst");
    let input = "$timescale 1ns $end\n\
        $scope module tb $end\n\
        $var wire 1 ! sig $end\n\
        $upscope $end\n\
        $enddefinitions $end\n\
        #12junk\n\
        1!\n";
    std::fs::write(&vcd, input).expect("write malformed VCD");
    let _ = std::fs::remove_file(&fst);

    for engine in ["serial", "parallel"] {
        let _ = std::fs::remove_file(&fst);
        let out = Command::new(exe_path())
            .args([
                "build",
                "--engine",
                engine,
                "--chunk-bytes",
                "17",
                vcd.to_str().unwrap(),
                "-o",
                fst.to_str().unwrap(),
            ])
            .output()
            .expect("build failed to execute");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(1), "{engine} stderr: {stderr}");
        assert!(
            stderr.contains("invalid VCD timestamp"),
            "{engine} stderr: {stderr}"
        );
        assert!(
            stderr.contains("trailing characters"),
            "{engine} stderr: {stderr}"
        );
        assert!(
            !fst.exists(),
            "failed {engine} build must not publish an FST"
        );
    }

    let _ = std::fs::remove_file(&vcd);
}

#[cfg(unix)]
#[test]
fn parallel_failure_cancels_a_blocked_fifo_reader() {
    let base = std::env::temp_dir().join(format!(
        "bwave_cancel_fifo_{}_{}",
        std::process::id(),
        std::thread::current().name().unwrap_or("test")
    ));
    let fifo = base.with_extension("fifo");
    let fst = base.with_extension("fst");
    let _ = std::fs::remove_file(&fifo);
    let _ = std::fs::remove_file(&fst);
    let mkfifo = Command::new("mkfifo").arg(&fifo).status().unwrap();
    assert!(mkfifo.success());

    let mut child = Command::new(exe_path())
        .args([
            "build",
            "--engine",
            "parallel",
            "--parse-jobs",
            "2",
            "--encode-jobs",
            "1",
            "--chunk-bytes",
            "8",
            "--input",
            fifo.to_str().unwrap(),
            "-o",
            fst.to_str().unwrap(),
        ])
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut writer = std::fs::File::create(&fifo).unwrap();
    writer
        .write_all(
            b"$scope module tb $end\n\
$var wire 1 ! sig $end\n\
$upscope $end\n\
$enddefinitions $end\n\
#0\n0!\n#10\n1!\n#bad\n0!\n#30\n1!\n#40\n0!\n#50\n1!\n#60\n0!\n#70\n1!\n#80\n0!\n",
        )
        .unwrap();
    writer.flush().unwrap();

    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
    let status = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break status;
        }
        if std::time::Instant::now() >= deadline {
            child.kill().unwrap();
            panic!("parallel build did not cancel while its FIFO writer remained open");
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    };
    let mut stderr = String::new();
    child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut stderr)
        .unwrap();

    let producer_error = writer.write_all(b"#90\n1!\n").unwrap_err();
    assert_eq!(producer_error.kind(), std::io::ErrorKind::BrokenPipe);
    drop(writer);
    let _ = std::fs::remove_file(&fifo);
    let output_exists = fst.exists();
    let _ = std::fs::remove_file(&fst);
    assert_eq!(status.code(), Some(1), "stderr: {stderr}");
    assert!(stderr.contains("invalid VCD timestamp"), "stderr: {stderr}");
    assert!(!output_exists, "cancelled build must not publish an FST");
}

#[cfg(unix)]
#[test]
fn parallel_failure_cancels_a_blocked_stdin_reader() {
    let fst = std::env::temp_dir().join(format!(
        "bwave_cancel_stdin_{}_{}.fst",
        std::process::id(),
        std::thread::current().name().unwrap_or("test")
    ));
    let _ = std::fs::remove_file(&fst);
    let mut child = Command::new(exe_path())
        .args([
            "build",
            "--engine",
            "parallel",
            "--parse-jobs",
            "2",
            "--encode-jobs",
            "1",
            "--chunk-bytes",
            "8",
            "-o",
            fst.to_str().unwrap(),
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut writer = child.stdin.take().unwrap();
    writer
        .write_all(
            b"$scope module tb $end\n\
$var wire 1 ! sig $end\n\
$upscope $end\n\
$enddefinitions $end\n\
#0\n0!\n#10\n1!\n#bad\n0!\n#30\n1!\n#40\n0!\n#50\n1!\n#60\n0!\n#70\n1!\n#80\n0!\n",
        )
        .unwrap();
    writer.flush().unwrap();

    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
    let status = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break status;
        }
        if std::time::Instant::now() >= deadline {
            child.kill().unwrap();
            panic!("parallel build did not cancel while its stdin writer remained open");
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    };
    let mut stderr = String::new();
    child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut stderr)
        .unwrap();

    let producer_error = writer.write_all(b"#90\n1!\n").unwrap_err();
    assert_eq!(producer_error.kind(), std::io::ErrorKind::BrokenPipe);
    drop(writer);
    let output_exists = fst.exists();
    let _ = std::fs::remove_file(&fst);
    assert_eq!(status.code(), Some(1), "stderr: {stderr}");
    assert!(stderr.contains("invalid VCD timestamp"), "stderr: {stderr}");
    assert!(!output_exists, "cancelled build must not publish an FST");
}

#[test]
fn build_refuses_scope_matching_nothing() {
    // Same refusal for a --scope that filters every signal out — previously
    // a WARNING followed by a successful write of an empty store.
    let vcd = fixture("test_basic.vcd");
    let fst = std::env::temp_dir().join("bwave_scope_refuse.fst");
    let out = Command::new(exe_path())
        .args(&[
            "build",
            vcd.to_str().unwrap(),
            "-o",
            fst.to_str().unwrap(),
            "--scope",
            "no.such.scope",
        ])
        .output()
        .expect("build failed to execute");
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    let _ = std::fs::remove_file(&fst);
    assert_eq!(
        out.status.code(),
        Some(2),
        "all-out --scope build must exit 2: {}",
        stderr
    );
    assert!(
        stderr.contains("--scope 'no.such.scope' matches none"),
        "error must name the scope: {}",
        stderr
    );
}

#[test]
fn empty_store_query_exits_2() {
    let fst = build_empty_store("query");
    let fp = fst.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&["signal", &fp]);
    let _ = std::fs::remove_file(&fst);
    assert_eq!(
        code, 2,
        "zero-signal store must be a hard error: {}",
        stderr
    );
    assert!(
        stderr.contains("ERROR: waveform store has no signals"),
        "error must name the empty store, got: {}",
        stderr
    );
    assert!(
        stderr.contains("header-only"),
        "error should explain the header-only-trace cause: {}",
        stderr
    );
}

#[test]
fn empty_store_list_stays_exit_0_but_loud() {
    let fst = build_empty_store("list");
    let fp = fst.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&["list", &fp]);
    let _ = std::fs::remove_file(&fst);
    assert_eq!(
        code, 0,
        "list must still answer on an empty store: {}",
        stderr
    );
    assert!(
        stderr.contains("ERROR: waveform store has no signals"),
        "the '# 0 signals' shrug must be a loud ERROR line, got: {}",
        stderr
    );
}

#[test]
fn total_miss_query_exits_2() {
    let bwave = build_bwave("test_wide_signals.vcd", "total_miss");
    let bp = bwave.to_string_lossy().to_string();
    let (_stdout, stderr, code) = run(&[
        "signal",
        &bp,
        "-s",
        "no_such_a",
        "-s",
        "no_such_b",
        "--async",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 2, "all-patterns-miss must exit 2: {}", stderr);
    assert!(
        stderr.contains("ERROR: no signals match pattern(s) 'no_such_a', 'no_such_b'"),
        "error must name every missed pattern, got: {}",
        stderr
    );
    assert!(
        stderr.contains("signals in store"),
        "error should say how many signals the store does have: {}",
        stderr
    );
}

#[test]
fn total_miss_json_keeps_envelope() {
    // JSON consumers (booley's coverage_analyst) still get a parseable empty
    // envelope on stdout; the exit code carries the failure.
    let bwave = build_bwave("test_wide_signals.vcd", "total_miss_json");
    let bp = bwave.to_string_lossy().to_string();
    let runs = [("stats", &[][..]), ("value", &["--at", "1"][..])].map(|(command, extra)| {
        let mut args = vec![command, &bp, "-s", "no_such_signal", "--format", "json"];
        args.extend_from_slice(extra);
        (command, run(&args))
    });
    let _ = std::fs::remove_file(&bwave);
    for (command, (stdout, stderr, code)) in runs {
        assert_eq!(code, 2, "stderr: {}", stderr);
        assert!(
            stdout.contains(&format!("\"command\": \"{command}\"")),
            "stdout: {}",
            stdout
        );
        assert!(
            stdout.contains("no signals match"),
            "warning must ride in the envelope: {}",
            stdout
        );
        assert!(
            stderr.contains("ERROR: no signals match"),
            "stderr: {}",
            stderr
        );
    }
}

#[test]
fn empty_store_list_json_is_loud_on_stderr_too() {
    // The JSON branch used to return before the stderr ERROR line, so a
    // consumer scanning stderr saw a clean run and had to parse warnings[].
    // Both channels must speak now.
    let fst = build_empty_store("list_json");
    let fp = fst.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&["list", &fp, "--format", "json"]);
    let _ = std::fs::remove_file(&fst);
    assert_eq!(code, 0, "list stays the discovery tool: {}", stderr);
    assert!(
        stdout.contains("has no signals"),
        "warning must ride the envelope: {}",
        stdout
    );
    assert!(
        stderr.contains("ERROR: waveform store has no signals"),
        "the ERROR line must reach stderr in JSON mode too: {}",
        stderr
    );
}

#[test]
fn wave_selects_a_composed_virtual_without_rendering_its_helper() {
    let bwave = build_bwave("test_basic.vcd", "virt_only_wave");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &bp,
        "-s",
        "result",
        "--virtual",
        "helper = *data > 'd0",
        "--virtual",
        "result = helper & *rstn",
    ]);
    let _ = std::fs::remove_file(&bwave);
    assert_eq!(code, 0, "virtual-only match failed: {stderr}");
    assert!(
        stdout.lines().any(|line| line.starts_with("result")),
        "the selected virtual row must render: {stdout}"
    );
    assert!(
        stdout.lines().all(|line| !line.starts_with("helper")),
        "the unselected helper leaked into the output: {stdout}"
    );
    assert!(
        !stderr.contains("no signals match"),
        "the selected virtual was reported missing: {stderr}"
    );
}

#[test]
fn wave_rejects_a_selection_that_misses_stored_and_virtual_names() {
    let bwave = build_bwave("test_wide_signals.vcd", "virt_total_miss_wave");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &bp,
        "-s",
        "no_such_signal",
        "--virtual",
        "virt = *byte8* > 'd0",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 2, "total miss must fail: {stderr}");
    assert!(stdout.is_empty(), "total miss wrote output: {stdout}");
    assert!(
        stderr.contains("ERROR: no signals match pattern(s) 'no_such_signal'"),
        "total-miss diagnostic is unclear: {stderr}"
    );
}

#[test]
fn wave_orders_stored_then_selected_virtual_rows_without_duplicates() {
    let bwave = build_bwave("test_basic.vcd", "virtual_wave_order");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &bp,
        "-t",
        "1:2",
        "-s",
        "rstn",
        "-s",
        "helper",
        "-s",
        "result",
        "-s",
        "*result*",
        "--virtual",
        "helper = *data > 'd0",
        "--virtual",
        "result = helper & *rstn",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "mixed stored/virtual wave failed: {stderr}");
    let row_names: Vec<&str> = stdout
        .lines()
        .skip(1)
        .filter_map(|line| line.split_whitespace().next())
        .collect();
    assert_eq!(row_names, vec!["rstn", "helper", "result"]);
}

#[test]
fn wave_default_selection_includes_stored_and_virtual_rows() {
    let bwave = build_bwave("test_basic.vcd", "virtual_wave_default_selection");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &bp,
        "-t",
        "1:2",
        "--virtual",
        "helper = *data > 'd0",
        "--virtual",
        "result = helper & *rstn",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "default wave selection failed: {stderr}");
    assert!(stdout.contains("rstn"), "stored row is absent: {stdout}");
    assert!(stdout.contains("helper"), "helper row is absent: {stdout}");
    assert!(
        stdout.contains("result"),
        "composed row is absent: {stdout}"
    );
}

#[test]
fn wave_reports_only_patterns_missing_from_both_signal_namespaces() {
    let bwave = build_bwave("test_basic.vcd", "virtual_wave_partial_miss");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &bp,
        "-t",
        "1:2",
        "-s",
        "data",
        "-s",
        "result",
        "-s",
        "absent",
        "--virtual",
        "helper = *data > 'd0",
        "--virtual",
        "result = helper & *rstn",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "partial-miss wave failed: {stderr}");
    assert!(stdout.contains("data"), "stored row is absent: {stdout}");
    assert!(stdout.contains("result"), "virtual row is absent: {stdout}");
    assert!(
        stderr.contains("no signals match 'absent'"),
        "missing pattern was not reported: {stderr}"
    );
    assert!(
        stderr.contains("1 of 3 -s patterns matched nothing"),
        "matched virtual pattern was falsely reported missing: {stderr}"
    );
}

#[test]
fn async_wave_columns_ignore_unselected_virtual_helper_transitions() {
    let bwave = build_bwave("test_basic.vcd", "virtual_wave_async_columns");
    let bp = bwave.to_string_lossy().to_string();
    let (stdout, stderr, code) = run(&[
        "wave",
        &bp,
        "--async",
        "--with-reset",
        "-t",
        "0ns:100ns",
        "-s",
        "result",
        "--virtual",
        "helper = *data > 'd0",
        "--virtual",
        "result = *data > 'd5",
    ]);
    let _ = std::fs::remove_file(&bwave);

    assert_eq!(code, 0, "async virtual wave failed: {stderr}");
    let headers: Vec<&str> = stdout
        .lines()
        .next()
        .expect("wave header")
        .split_whitespace()
        .collect();
    // The initial predicate value belongs to tick zero; only the actual
    // transition at 70 belongs in the selected-row event columns.
    assert_eq!(headers, vec!["time", "0", "70"]);
    let row = stdout.lines().nth(1).unwrap();
    assert_eq!(
        row.split_whitespace().collect::<Vec<_>>(),
        vec!["result", "0", "1"]
    );
    assert!(
        !stdout.contains("helper"),
        "unselected helper leaked into async output: {stdout}"
    );
}

// Partial miss (one of two patterns matches) keeps exit 0 with a per-pattern
// warning — covered above by `unmatched_pattern_is_reported`.

fn issue_1100_store(body: &str, engine: &str) -> (tempfile::TempDir, String) {
    let dir = tempfile::tempdir().unwrap();
    let vcd = dir.path().join("source.vcd");
    let fst = dir.path().join("source.fst");
    let header = "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! scalar $end\n$var wire 4 # bus $end\n$var wire 1 $ clk $end\n$var wire 1 % rst_n $end\n$upscope $end\n$enddefinitions $end\n";
    std::fs::write(&vcd, format!("{header}{body}")).unwrap();
    let (_, err, code) = issue_1100_run(&[
        "build",
        "--engine",
        engine,
        vcd.to_str().unwrap(),
        "-o",
        fst.to_str().unwrap(),
    ]);
    assert_eq!(code, 0, "{err}");
    (dir, fst.to_str().unwrap().to_string())
}

fn issue_1100_run(args: &[&str]) -> (String, String, i32) {
    let mut child = Command::new(exe_path())
        .args(args)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    loop {
        if child.try_wait().unwrap().is_some() {
            break;
        }
        if std::time::Instant::now() > deadline {
            child.kill().unwrap();
            panic!("bwave timeout: {args:?}");
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    let output = child.wait_with_output().unwrap();
    (
        String::from_utf8(output.stdout).unwrap(),
        String::from_utf8(output.stderr).unwrap(),
        output.status.code().unwrap_or(-1),
    )
}

fn issue_1100_query(
    store: &str,
    command: &str,
    signal: &str,
    trigger: &str,
    extra: &[&str],
) -> String {
    let mut args = vec![command, store, signal, trigger];
    args.extend_from_slice(extra);
    let (out, err, code) = issue_1100_run(&args);
    assert_eq!(code, 0, "{args:?}: {err}");
    out.lines()
        .filter(|line| !line.starts_with('#'))
        .collect::<Vec<_>>()
        .join("\n")
}

const ISSUE_1100_TIMELINE: &str = "#0\n0!\nb0000 #\n0$\n1%\n#5\n0!\nb0000 #\n#10\n1!\nb0001 #\n#15\n1!\nb0001 #\n#20\n0!\nb0011 #\n#30\n1!\nb0010 #\n#40\n0!\nb0000 #\n";

#[test]
fn issue_1431_same_timestamp_changes_preserve_store_policy() {
    let body = "#0\nx!\nb0000 #\n0$\n1%\n#10\n0!\n#15\n1!\n0!\n#20\nx!\n#30\nz!\n#40\n0!\n1!\n0!\n1!\nb0011 #\n";
    for engine in ["serial", "parallel"] {
        let (_dir, store) = issue_1100_store(body, engine);
        // FST retains individual writes; sample emits once per trigger tick.
        for (command, expected, count) in [
            ("find", "10 scalar 0\n15 scalar 1\n15 scalar 0\n20 scalar x\n30 scalar z\n40 scalar 0\n40 scalar 1\n40 scalar 0\n40 scalar 1", "9"),
            ("sample", "10 bus 0\n15 bus 0\n20 bus 0\n30 bus 0\n40 bus 3", "5"),
        ] {
            let mut flags = vec!["--async"];
            if command == "sample" {
                flags.extend(["-s", "bus"]);
            }
            assert_eq!(
                issue_1100_query(&store, command, "scalar", "change", &flags),
                expected,
                "{engine}: {command}"
            );
            flags.extend(["--count"]);
            assert_eq!(
                issue_1100_query(&store, command, "scalar", "change", &flags),
                count
            );
            flags.extend(["-t", "20t:30t"]);
            assert_eq!(
                issue_1100_query(&store, command, "scalar", "change", &flags),
                "2"
            );
        }
        assert_eq!(
            issue_1100_query(
                &store,
                "sample",
                "scalar",
                "change",
                &["--async", "-t", "40t:40t", "-s", "bus"]
            ),
            "40 bus 3",
            "{engine}: settled EOF snapshot"
        );
    }
}

#[test]
fn issue_1100_scalar_change_count() {
    let (_dir, store) = issue_1100_store(ISSUE_1100_TIMELINE, "parallel");
    assert_eq!(
        issue_1100_query(
            &store,
            "find",
            "scalar",
            "change",
            &["--async", "--with-reset", "--count"]
        ),
        "4"
    );
}

#[test]
fn issue_1100_bus_change_distance() {
    let (_dir, store) = issue_1100_store(ISSUE_1100_TIMELINE, "parallel");
    assert_eq!(
        issue_1100_query(
            &store,
            "distance",
            "bus",
            "change",
            &["--async", "--with-reset", "-t", "10t:30t"]
        ),
        "@ 10 -> @ 20  d=10\n@ 20 -> @ 30  d=10"
    );
}

#[test]
fn issue_1100_change_commands_agree_and_preserve_literals() {
    for engine in ["parallel", "serial"] {
        let (_dir, store) = issue_1100_store(ISSUE_1100_TIMELINE, engine);
        for signal in ["scalar", "bus"] {
            let values = if signal == "scalar" {
                ["1", "0", "1"]
            } else {
                ["1", "3", "2"]
            };
            let expected = [10, 20, 30]
                .iter()
                .zip(values)
                .map(|(tick, val)| format!("{tick} {signal} {val}"))
                .collect::<Vec<_>>()
                .join("\n");
            for keyword in ["change", "ChAnGe"] {
                let flags = ["--async", "--with-reset", "-t", "10t:30t"];
                assert_eq!(
                    issue_1100_query(&store, "find", signal, keyword, &flags),
                    expected
                );
                assert_eq!(
                    issue_1100_query(
                        &store,
                        "sample",
                        signal,
                        keyword,
                        &["--async", "--with-reset", "-t", "10t:30t", "-s", signal]
                    ),
                    expected
                );
                assert_eq!(
                    issue_1100_query(
                        &store,
                        "find",
                        signal,
                        keyword,
                        &["--async", "--count", "-t", "10t:30t"]
                    ),
                    "3"
                );
                assert_eq!(
                    issue_1100_query(
                        &store,
                        "distance",
                        signal,
                        keyword,
                        &["--async", "-t", "10t:30t", "--to", signal, keyword]
                    ),
                    "@ 10 -> @ 20  d=10\n@ 20 -> @ 30  d=10"
                );
            }
        }
        assert_eq!(
            issue_1100_query(&store, "find", "scalar", "RISING", &["--async", "--count"]),
            "2"
        );
        assert_eq!(
            issue_1100_query(&store, "find", "scalar", "FaLlInG", &["--async", "--count"]),
            "2"
        );
        for literal in ["'d3", "'h3", "'b0011"] {
            assert_eq!(
                issue_1100_query(&store, "find", "bus", literal, &["--async"]),
                "20 bus 3"
            );
        }
        for command in ["find", "sample"] {
            let extra = if command == "sample" {
                vec!["--async", "--count", "-s", "bus"]
            } else {
                vec!["--async", "--count"]
            };
            let mut args = vec![command, store.as_str(), "bus", "rising"];
            args.extend(extra);
            let (out, error, _) = issue_1100_run(&args);
            assert_eq!(out.trim(), "0");
            let note = format!("# {command}: signal(s) matched 'bus' but edge keyword 'rising' only fires on 1-bit signals; use a Verilog literal value ('hN / 'dN / 'bN) for multi-bit signals.");
            assert!(error.lines().any(|l| l == note), "{command}: {error}");
        }
        let (out, _, _) = issue_1100_run(&["find", &store, "bus", "rising", "--format", "json"]);
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        let warnings = json["warnings"].as_array().unwrap();
        let note = "find: signal(s) matched 'bus' but edge keyword 'rising' only fires on 1-bit signals; use a Verilog literal value ('hN / 'dN / 'bN) for multi-bit signals.";
        assert!(warnings.iter().any(|w| w == note), "{warnings:?}");
        let (_, error, _) = issue_1100_run(&["distance", &store, "bus", "rising", "--async"]);
        assert!(error.contains("only fires on 1-bit signals"));
    }
}

/// `issue_1100_store` signals with `clk` toggling, so sync runs have a grid.
const ISSUE_4903_CLOCKED: &str = "#0\n0!\nb0000 #\n0$\n1%\n#5\n1$\n#10\n0$\n1!\nb0001 #\n#15\n1$\n#20\n0$\n0!\nb0011 #\n#25\n1$\n#30\n0$\n1!\n#35\n1$\n#40\n0$\n";

#[test]
fn issue_4903_distance_multi_bit_edge_note_names_either_operand() {
    let (_dir, store) = issue_1100_store(ISSUE_4903_CLOCKED, "serial");
    let note = "distance: signal(s) matched 'bus' but edge keyword 'rising' only fires on 1-bit signals; use a Verilog literal value ('hN / 'dN / 'bN) for multi-bit signals.";
    let distance = |query: &[&str], mode: &[&str], json: bool| {
        let mut args = vec!["distance", store.as_str()];
        args.extend(query);
        args.extend(mode);
        if json {
            args.extend(["--format", "json"]);
        }
        let (out, err, code) = issue_1100_run(&args);
        assert_eq!(code, 0, "{args:?}: {err}");
        (out, err)
    };
    let warnings = |out: &str| {
        let json: serde_json::Value = serde_json::from_str(out).unwrap();
        assert_eq!(json["data"]["count"], 0, "{json}");
        assert_eq!(json["data"]["pairs"], serde_json::json!([]), "{json}");
        json["warnings"].clone()
    };
    for mode in [&[][..], &["--async"]] {
        for query in [
            &["bus", "rising"][..],
            &["scalar", "rising", "--to", "bus", "rising"],
        ] {
            let (out, err) = distance(query, mode, false);
            let line = format!("# {note}");
            assert!(
                out.is_empty() && err.lines().any(|l| l == line),
                "{query:?} {mode:?}: {err}"
            );
            let (out, _) = distance(query, mode, true);
            assert_eq!(
                warnings(&out),
                serde_json::json!([note]),
                "{query:?} {mode:?}"
            );
        }
        // A literal that never occurs keeps today's text, and JSON stays silent.
        let literal = ["scalar", "rising", "--to", "bus", "'hF"];
        let today = if mode.is_empty() {
            "# distance: no events found for bus F"
        } else {
            "# distance: pattern 'bus' matched but value 'F' never occurred"
        };
        let (out, err) = distance(&literal, mode, false);
        assert!(
            out.is_empty() && err.lines().any(|l| l == today),
            "{mode:?}: {err}"
        );
        assert_eq!(
            warnings(&distance(&literal, mode, true).0),
            serde_json::json!([])
        );
    }
}

#[test]
fn issue_1100_raw_pulses_unknowns_virtuals_and_fallback() {
    let pulse = "#0\n0!\nb0000 #\n0$\n1%\n#5\n1$\n#7\n1!\nb0001 #\n#9\n0!\nb0000 #\n#10\n0$\n#15\n1$\n#17\n1!\nb0001 #\n#20\n0$\n#25\n1$\n#29\n0!\nb0000 #\n";
    let (_dir, store) = issue_1100_store(pulse, "parallel");
    // Equal samples at ticks 5/15 hide the raw pulses in this window.
    for signal in ["scalar", "bus"] {
        assert_eq!(
            issue_1100_query(
                &store,
                "find",
                signal,
                "change",
                &["--with-reset", "-t", "1:2"]
            ),
            ""
        );
        assert_eq!(
            issue_1100_query(
                &store,
                "sample",
                signal,
                "change",
                &["--with-reset", "-t", "1:2", "-s", signal]
            ),
            ""
        );
        assert_eq!(
            issue_1100_query(
                &store,
                "distance",
                signal,
                "change",
                &["--with-reset", "-t", "1:2"]
            ),
            ""
        );
        assert_eq!(
            issue_1100_query(
                &store,
                "distance",
                signal,
                "change",
                &["--async", "-t", "7t:17t"]
            ),
            "@ 7 -> @ 9  d=2\n@ 9 -> @ 17  d=8"
        );
    }
    for command in ["find", "sample", "distance"] {
        let mut args = vec!["--async", "--virtual", "v=scalar=='b1", "-t", "7t:17t"];
        if command == "sample" {
            args.extend(["-s", "v"]);
        }
        let out = issue_1100_query(&store, command, "v", "change", &args);
        if command == "distance" {
            assert_eq!(out, "@ 7 -> @ 9  d=2\n@ 9 -> @ 17  d=8");
        } else {
            assert_eq!(out, "7 v 1\n9 v 0\n17 v 1");
        }
    }
    for (flag, expected) in [("--first", "7 v 1"), ("--last", "17 v 1"), ("--count", "3")] {
        assert_eq!(
            issue_1100_query(
                &store,
                "find",
                "v",
                "change",
                &[
                    "--async",
                    "--virtual",
                    "v=scalar=='b1",
                    "-t",
                    "7t:17t",
                    flag
                ]
            ),
            expected
        );
    }
    assert_eq!(
        issue_1100_query(
            &store,
            "find",
            "v",
            "change",
            &["--virtual", "v=scalar=='b1", "-t", "1:2"]
        ),
        ""
    );
    for clock in ["", "#5\n1$\n"] {
        let timeline =
            format!("#0\nx!\n0$\n0%\n{clock}#10\n0!\n#15\n1%\n#20\nx!\n#30\nz!\n#40\n1!\n");
        let (_dir, store) = issue_1100_store(&timeline, "parallel");
        assert_eq!(
            issue_1100_query(&store, "find", "scalar", "change", &["-t", "10:30"]),
            "20 scalar x\n30 scalar z"
        );
        assert_eq!(
            issue_1100_query(
                &store,
                "sample",
                "scalar",
                "change",
                &["-t", "10:30", "-s", "scalar"]
            ),
            "20 scalar x\n30 scalar z"
        );
        assert_eq!(
            issue_1100_query(&store, "distance", "scalar", "change", &["-t", "10:30"]),
            "@ 20 -> @ 30  d=10"
        );
        assert_eq!(
            issue_1100_query(&store, "find", "scalar", "change", &["--async", "--count"]),
            "4"
        );
        // Unified `'outer` stops after the first match for `--async --first`
        // even when the pattern matches both stored and virtual signals.
        assert_eq!(
            issue_1100_query(
                &store,
                "find",
                "*",
                "change",
                &[
                    "--async",
                    "--first",
                    "-t",
                    "20t:40t",
                    "--virtual",
                    "v=scalar=='b1",
                ]
            )
            .lines()
            .count(),
            1
        );
        // X/Z on scalar makes `v=scalar=='b1` stay 0 until tick 40.
        assert_eq!(
            issue_1100_query(
                &store,
                "find",
                "v",
                "'b1",
                &["--async", "--virtual", "v=scalar=='b1", "-t", "0t:40t"]
            ),
            "40 v 1"
        );
        assert_eq!(
            issue_1100_query(
                &store,
                "sample",
                "scalar",
                "change",
                &[
                    "--async",
                    "--virtual",
                    "v=scalar=='b1",
                    "-t",
                    "20t:40t",
                    "-s",
                    "scalar",
                    "-s",
                    "v",
                ]
            ),
            "20 scalar x\n20 v 0\n30 scalar z\n30 v 0\n40 scalar 1\n40 v 1"
        );
    }
}

#[test]
fn issue_1100_reset_cutoff_reassert_and_first_last_limit() {
    // The first post-reset sample is baseline; the next eligible edge
    // observes the fall, and transitions after the final edge are invisible.
    for reset in ["1%"] {
        let body = format!("#0\n0!\nb0000 #\n0$\n0%\n#5\n1$\n#7\n1!\nb0001 #\n#10\n0$\n{reset}\n1!\n#15\n1$\n#17\n0!\nb0000 #\n#20\n0$\n0%\n#25\n1$\n#27\n1!\nb0001 #\n");
        let (_dir, store) = issue_1100_store(&body, "parallel");
        for (flag, expected) in [
            ("--first", "cycle 2 v 0"),
            ("--last", "cycle 2 v 0"),
            ("--count", "1"),
        ] {
            assert_eq!(
                issue_1100_query(
                    &store,
                    "find",
                    "v",
                    "change",
                    &["--virtual", "v=scalar=='b1", "-t", "1:2", flag]
                ),
                expected
            );
        }
        for signal in ["scalar", "bus"] {
            assert_eq!(
                issue_1100_query(&store, "find", signal, "change", &[]),
                format!("cycle 2 {signal} 0")
            );
            assert_eq!(
                issue_1100_query(&store, "sample", signal, "change", &["-s", signal]),
                format!("2 {signal} 0")
            );
            assert_eq!(
                issue_1100_query(&store, "distance", signal, "change", &[]),
                ""
            );
            assert_eq!(
                issue_1100_query(
                    &store,
                    "find",
                    signal,
                    "change",
                    &["--with-reset", "--count"]
                ),
                "2"
            );
        }
    }
    let body = "#0\n0!\nb0000 #\n0$\n1%\n#10\nb0001 #\n#20\n1!\n#30\n0!\nb0011 #\n";
    let (_dir, store) = issue_1100_store(body, "parallel");
    assert_eq!(
        issue_1100_query(&store, "find", "*", "change", &["--async", "--first"]),
        "10 bus 1"
    );
    assert_eq!(
        issue_1100_query(&store, "find", "*", "change", &["--async", "--last"]),
        // Both change at 30: the earlier-walked signal wins the tie.
        "30 scalar 0"
    );
    assert_eq!(
        issue_1100_query(&store, "find", "*", "change", &["--async", "--limit", "1"]),
        "20 scalar 1"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "find",
            "*",
            "change",
            &["--async", "--limit", "1", "--count"]
        ),
        "4"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "sample",
            "scalar",
            "change",
            &["--async", "-s", "scalar", "-s", "bus", "--limit", "1"]
        ),
        "20 scalar 1"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "sample",
            "scalar",
            "change",
            &["--async", "-s", "scalar", "-s", "bus", "--limit", "1", "--count"]
        ),
        "2"
    );
}

#[test]
fn issue_1100_mixed_distance_preserves_other_mode_reset_origin() {
    let body = "#0\n0!\nb0000 #\n0$\n0%\n#7\n1!\n#10\n1%\n#17\nb0001 #\n#20\n0!\n";
    let (_dir, store) = issue_1100_store(body, "parallel");
    assert_eq!(
        issue_1100_query(
            &store,
            "distance",
            "scalar",
            "rising",
            &["--to", "bus", "change"]
        ),
        "@ 7 -> @ 17  d=10"
    );
    let body =
        "#0\n0!\nb0000 #\n0$\n0%\n#7\nb0001 #\n#9\n1!\n#10\n1%\n#12\n0!\n#17\nb0011 #\n#20\n1!\n";
    let (_dir, store) = issue_1100_store(body, "parallel");
    assert_eq!(
        issue_1100_query(
            &store,
            "distance",
            "bus",
            "change",
            &["--to", "scalar", "rising"]
        ),
        "@ 17 -> @ 20  d=3"
    );
    // Only one post-reset rising sample remains; coincident B is not later.
    let body = "#0\n0!\nb0000 #\n0$\n0%\n#5\n1$\n#7\n1!\n#9\nb0001 #\n#10\n0$\n1%\n#12\n0!\n#15\n1$\n#17\n1!\n#19\nb0011 #\n#20\n0$\n#25\n1$\n#27\n0!\n";
    let (_dir, store) = issue_1100_store(body, "parallel");
    assert_eq!(
        issue_1100_query(
            &store,
            "distance",
            "scalar",
            "rising",
            &["--to", "bus", "change"]
        ),
        ""
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "distance",
            "bus",
            "change",
            &["--to", "scalar", "falling"]
        ),
        ""
    );
}

#[test]
fn issue_1100_late_first_write_observes_fst_start_frame() {
    for engine in ["serial", "parallel"] {
        let (_dir, store) =
            issue_1100_store("#0\n0$\n1%\n#10\n1!\nb0001 #\n#20\n0!\nb0010 #\n", engine);
        let (value, error, code) =
            issue_1100_run(&["value", &store, "--async", "--at", "0t", "-s", "scalar"]);
        assert_eq!(code, 0, "{error}");
        assert!(
            value
                .lines()
                .any(|line| line.split_whitespace().collect::<Vec<_>>() == ["scalar", "=", "x"]),
            "{value}"
        );
        for signal in ["scalar", "bus"] {
            assert_eq!(
                issue_1100_query(&store, "find", signal, "change", &["--async", "--count"]),
                "2"
            );
            assert_eq!(
                issue_1100_query(
                    &store,
                    "sample",
                    signal,
                    "change",
                    &["--async", "--count", "-s", signal]
                ),
                "2"
            );
            assert_eq!(
                issue_1100_query(&store, "distance", signal, "change", &["--async"]),
                "@ 10 -> @ 20  d=10"
            );
        }
    }
}

fn issue_1108_store(label: &str) -> (PathBuf, PathBuf) {
    let dir = std::env::temp_dir().join(format!("bwave-1108-{}-{label}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let vcd = dir.join("input.vcd");
    let fst = dir.join("input.fst");
    std::fs::write(&vcd, "$timescale 1ps $end\n$scope module tb $end\n$var wire 4 ! a $end\n$var wire 4 ! alias $end\n$var wire 4 \" b $end\n$var wire 4 # c $end\n$var wire 4 $ constant $end\n$upscope $end\n$enddefinitions $end\n#0\nb0000 !\nb0000 \"\nb0000 #\nb1010 $\n#1000\nb0001 !\nb0001 \"\nb0001 #\n#3000\nb0000 !\n#4000\nb0001 !\n#5000\nb0010 \"\nb0010 #\n#9000\nb0000 !\n#10000\nb0001 !\n#20000\nb0000 !\n#25000\nb0001 !\n#100000\n").unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    (dir, fst)
}

#[test]
fn issue_1108_unsupported_json_before_io() {
    for (command, positionals) in [
        ("sample", vec!["a", "change"]),
        ("diff", vec!["1", "2"]),
        ("stuck", vec![]),
    ] {
        let mut args = vec![command, "/nonexistent/1108.fst"];
        args.extend(positionals);
        args.extend(["--format", "json"]);
        let (out, err, code) = run(&args);
        assert_eq!(code, 2, "{command}: {err}");
        assert!(out.is_empty());
        assert!(
            err.contains(&format!(
                "JSON output is not implemented for {command}; use find/value/stats/list/signal/wave/distance/overview"
            )),
            "{err}"
        );
    }
    let (_, err, code) = run(&[
        "list",
        "/nonexistent/1108.fst",
        "--tree",
        "--format",
        "json",
    ]);
    assert_eq!(code, 2, "{err}");
}

#[test]
fn issue_1108_exact_aliases_and_limits() {
    let (dir, fst) = issue_1108_store("aliases-and-limits");
    let p = fst.to_str().unwrap();
    for command in ["value", "wave", "signal", "stats", "diff", "sample"] {
        let mut args = vec![command, p];
        match command {
            "value" => args.extend(["--at", "1000t"]),
            "diff" => args.extend(["0t", "1000t"]),
            "sample" => args.extend(["a", "change"]),
            _ => {}
        }
        args.extend(["--async", "-s", "tb.a", "-s", "tb.alias", "--limit", "100"]);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{command}: {err}");
        for name in ["a", "alias"] {
            let found = out.lines().any(|line| {
                if command == "signal" || command == "sample" {
                    line.split_whitespace().nth(1) == Some(name)
                } else {
                    line.split_whitespace().next() == Some(name)
                }
            });
            assert!(found, "{command} omitted {name}: {out}");
        }
        assert!(!err.contains("shown once"));
    }
    for command in ["value", "stats"] {
        let mut args = vec![command, p, "--async", "--format", "json", "--limit", "2"];
        if command == "value" {
            args.extend(["--at", "1000t"]);
        }
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(
            json["data"]["signals"].as_array().unwrap().len(),
            2,
            "{out}"
        );
        assert!(!json["warnings"].as_array().unwrap().is_empty(), "{out}");
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_point_errors_stats_window_and_stuck_literal() {
    let (dir, fst) = issue_1108_store("points");
    let p = fst.to_str().unwrap();
    for point in ["-1t", "100001t"] {
        for command in ["value", "diff"] {
            let mut args = vec![command, p, "--async"];
            if command == "value" {
                args.extend(["--at", point]);
            } else {
                args.extend(["0t", point]);
            }
            let (_, err, code) = run(&args);
            assert_eq!(code, 2, "{command} {point}: {err}");
        }
    }
    let (out, err, code) = run(&["stuck", p, "'hA", "--async", "-s", "constant"]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("stuck at A"), "{out}");
    let (_, err, code) = run(&["stuck", p, "rising", "--async"]);
    assert_eq!(code, 2, "{err}");
    let (out, err, code) = run(&[
        "stats",
        p,
        "--async",
        "-s",
        "b",
        "-t",
        "2000t:4000t",
        "--format",
        "json",
    ]);
    assert_eq!(code, 0, "{err}");
    let json: serde_json::Value = serde_json::from_str(&out).unwrap();
    assert_eq!(json["data"]["total_ticks"], 2000, "{out}");
    assert_eq!(json["data"]["signals"][0]["transitions"], 0, "{out}");
    let (_, err, code) = run(&["sample", p, "a", "change", "-s", "missing", "--async"]);
    assert_eq!(code, 2, "{err}");
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_distance_contract() {
    let (dir, fst) = issue_1108_store("distance");
    let p = fst.to_str().unwrap();
    let (out, err, code) = run(&[
        "distance", p, "a", "'h1", "--async", "--stats", "--limit", "1",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("mean=8000.0  median=6000.0"), "{out}");
    let (out, err, code) = run(&["distance", p, "a", "'h1", "--async", "--limit", "2"]);
    assert_eq!(code, 0, "{err}");
    assert_eq!(
        out.lines().filter(|l| l.starts_with("@ ")).count(),
        2,
        "{out}"
    );
    assert!(err.contains("truncated"), "{err}");
    let (_, err, code) = run(&["distance", p, "a", "change", "-s", "b"]);
    assert_eq!(code, 2, "{err}");
    std::fs::remove_dir_all(dir).unwrap();
}

fn issue_1108_case(case: &str) {
    let (dir, fst) = issue_1108_store(case);
    let p = fst.to_str().unwrap();
    match case {
        "aliases" | "mixed" | "radix" => {
            let selectors = match case {
                "mixed" => vec!["tb.a", "tb.*"],
                "radix" => vec!["tb.*%d", "tb.a"],
                _ => vec!["tb.alias", "tb.a", "tb.a"],
            };
            let mut args = vec!["value", p, "--at", "1000t", "--async"];
            for selector in selectors {
                args.extend(["-s", selector]);
            }
            let (out, err, code) = run(&args);
            assert_eq!(code, 0, "{err}");
            assert_eq!(
                out.lines().filter(|l| l.starts_with("a ")).count(),
                1,
                "{out}"
            );
            if case == "aliases" {
                assert_eq!(
                    out.lines().filter(|l| l.starts_with("alias ")).count(),
                    1,
                    "{out}"
                );
                assert!(!err.contains("shown once"));
            } else {
                assert!(err.contains("shown once"), "{err}");
                if case == "radix" {
                    assert!(
                        out.lines()
                            .any(|line| line.starts_with("constant ") && line.ends_with("= 10")),
                        "{out}"
                    );
                }
            }
        }
        "glob_json" | "event_json" => {
            let args = if case == "glob_json" {
                vec![
                    "value", p, "--at", "1000t", "--async", "-s", "tb.*", "--format", "json",
                ]
            } else {
                vec!["find", p, "tb.*", "change", "--async", "--format", "json"]
            };
            let (out, err, code) = run(&args);
            assert_eq!(code, 0, "{err}");
            let json: serde_json::Value = serde_json::from_str(&out).unwrap();
            assert!(
                json["warnings"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|w| w.as_str().unwrap().contains("alias")),
                "{out}"
            );
            if case == "event_json" {
                assert!(!out.contains("shown once"));
            }
        }
        "stats_window" => {
            let (out, err, code) = run(&[
                "stats", p, "--async", "-s", "b", "-t", "2ns:4ns", "--format", "json",
            ]);
            assert_eq!(code, 0, "{err}");
            let json: serde_json::Value = serde_json::from_str(&out).unwrap();
            assert_eq!(json["data"]["total_ticks"], 2000, "{out}");
            assert_eq!(json["data"]["signals"][0]["transitions"], 0, "{out}");
            assert_eq!(
                json["data"]["signals"][0]["time_in_state_ticks"]["'h1"], 2000,
                "{out}"
            );
        }
        "diff_ps" => {
            let (out, err, code) = run(&["diff", p, "0ns", "1ns", "--async", "-s", "b"]);
            assert_eq!(code, 0, "{err}");
            let (ticks, _, tickcode) = run(&["diff", p, "0t", "1000t", "--async", "-s", "b"]);
            assert_eq!(tickcode, 0);
            assert_eq!(out, ticks);
            assert!(out.contains("@1000=1"), "{out}");
        }
        "stuck_literal" => {
            let (out, err, code) = run(&["stuck", p, "8'd10", "--async", "-s", "constant"]);
            assert_eq!(code, 0, "{err}");
            assert!(out.contains("stuck at A"), "{out}");
        }
        "sample_miss" => {
            let (_, err, code) = run(&["sample", p, "a", "change", "-s", "missing", "--async"]);
            assert_eq!(code, 2, "{err}");
        }
        "invalid_glob_find" | "invalid_glob_distance" => {
            let command = if case.ends_with("find") {
                "find"
            } else {
                "distance"
            };
            let (_, err, code) = run(&[command, p, "[oops", "change", "--async"]);
            assert_eq!(code, 2, "{err}");
            assert!(err.contains("invalid glob pattern"), "{err}");
        }
        "value_out" | "diff_out" => {
            let args = if case.starts_with("value") {
                vec!["value", p, "--at", "100001t", "--async", "--format", "json"]
            } else {
                vec!["diff", p, "0t", "100001t", "--async"]
            };
            let (out, err, code) = run(&args);
            assert_eq!(code, 2, "{err}");
            if case.starts_with("value") {
                // A past-the-end time publishes the marked, empty envelope.
                let json: serde_json::Value = serde_json::from_str(&out).unwrap();
                assert_eq!(json["data"]["past_end"], true, "{out}");
            } else {
                assert!(out.is_empty(), "{out}");
            }
        }
        "zero_limit" => {
            let (_, err, code) = run(&["wave", p, "--limit", "0"]);
            assert_eq!(code, 2, "{err}");
        }
        "find_limit" | "find_boundary" => {
            let limit = if case == "find_boundary" { "4" } else { "2" };
            let (out, err, code) = run(&[
                "find", p, "a", "'h1", "--async", "--format", "json", "--limit", limit,
            ]);
            assert_eq!(code, 0, "{err}");
            let json: serde_json::Value = serde_json::from_str(&out).unwrap();
            assert_eq!(json["data"]["truncated"], case == "find_limit", "{out}");
            assert_eq!(
                !json["warnings"].as_array().unwrap().is_empty(),
                case == "find_limit",
                "{out}"
            );
            assert_eq!(
                json["data"]["count"],
                limit.parse::<u64>().unwrap(),
                "{out}"
            );
        }
        "signal_boundary" | "sample_boundary" => {
            let args = if case.starts_with("signal") {
                vec!["signal", p, "--async", "-s", "b", "--limit", "3"]
            } else {
                vec![
                    "sample", p, "b", "change", "--async", "-s", "c", "--limit", "3",
                ]
            };
            let (_, err, code) = run(&args);
            assert_eq!(code, 0, "{err}");
            assert!(!err.contains("truncated"), "{err}");
        }
        "diff_limit" => {
            let (out, err, code) = run(&["diff", p, "0t", "1000t", "--async", "--limit", "2"]);
            assert_eq!(code, 0, "{err}");
            assert_eq!(
                out.lines().filter(|l| !l.starts_with('#')).count(),
                2,
                "{out}"
            );
            assert!(err.contains("truncated"), "{err}");
        }
        _ => panic!("unknown case {case}"),
    }
    std::fs::remove_dir_all(dir).unwrap();
}

macro_rules! issue_1108_cases {
    ($($name:ident => $case:literal),* $(,)?) => {$(#[test] fn $name(){issue_1108_case($case);})*};
}
issue_1108_cases! {
    issue_1108_alias_rows => "aliases", issue_1108_mixed_rows => "mixed", issue_1108_mixed_radix => "radix",
    issue_1108_glob_json => "glob_json", issue_1108_event_json => "event_json", issue_1108_stats_window => "stats_window",
    issue_1108_diff_ps => "diff_ps", issue_1108_stuck_literal => "stuck_literal", issue_1108_sample_miss => "sample_miss",
    issue_1108_invalid_glob_find => "invalid_glob_find", issue_1108_invalid_glob_distance => "invalid_glob_distance",
    issue_1108_value_out => "value_out", issue_1108_diff_out => "diff_out", issue_1108_zero_limit => "zero_limit",
    issue_1108_find_limit => "find_limit", issue_1108_find_boundary => "find_boundary", issue_1108_signal_boundary => "signal_boundary",
    issue_1108_sample_boundary => "sample_boundary", issue_1108_diff_limit => "diff_limit",
}

#[test]
fn issue_1108_documentation_goldens() {
    let (dir, fst) = issue_1108_store("doc-goldens");
    let p = fst.to_str().unwrap();
    let cases: &[(&str, &[&str])] = &[
        ("signal", &["--async", "-s", "b", "-t", "0t:5000t"]),
        ("wave", &["--async", "-s", "b", "-t", "0t:5000t"]),
        ("value", &["--async", "-s", "b", "--at", "1000t"]),
        ("find", &["--async", "b", "'h1"]),
        ("sample", &["--async", "b", "'h1", "-s", "c"]),
        ("diff", &["--async", "0t", "5000t", "-s", "b"]),
        ("stats", &["--async", "-s", "b", "-t", "0t:5000t"]),
        ("stuck", &["--async", "-s", "constant"]),
        ("distance", &["--async", "a", "'h1"]),
    ];
    for (command, options) in cases {
        let mut args = vec![*command, p];
        args.extend_from_slice(options);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        let doc = std::fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join(format!("docs/public/commands/{command}.md")),
        )
        .unwrap();
        let shape = doc.split("## Output shape").nth(1).unwrap();
        let golden = shape
            .split("```\n")
            .nth(1)
            .unwrap()
            .split("```")
            .next()
            .unwrap();
        assert_eq!(out, golden, "{command}");
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_alias_warning_budget_and_implicit_selection() {
    let (dir, fst) = issue_1108_store("many-aliases");
    let vcd = dir.join("input.vcd");
    let mut input = "$timescale 1ps $end\n$scope module tb $end\n".to_string();
    for i in 0..34 {
        input.push_str(&format!("$var wire 1 ! a{i} $end\n"));
    }
    input.push_str("$upscope $end\n$enddefinitions $end\n#0\n0!\n#1000\n1!\n#2000\n");
    std::fs::write(&vcd, input).unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    let p = fst.to_str().unwrap();
    for command in ["value", "stats", "stuck", "diff", "sample", "find"] {
        let mut args = vec![command, p, "--async"];
        match command {
            "value" => args.extend(["--at", "1000t"]),
            "diff" => args.extend(["0t", "1000t"]),
            "find" | "sample" => args.extend(["tb.a0", "change"]),
            _ => {}
        }
        let (_, err, code) = run(&args);
        assert_eq!(code, 0, "{command}: {err}");
        assert!(!err.contains("alias"), "{command}: {err}");
    }
    let (out, err, code) = run(&[
        "value", p, "--async", "--at", "1000t", "-s", "tb.*", "--format", "json",
    ]);
    assert_eq!(code, 0, "{err}");
    let json: serde_json::Value = serde_json::from_str(&out).unwrap();
    let warnings = json["warnings"].as_array().unwrap();
    assert_eq!(warnings.len(), 33, "{out}");
    assert_eq!(
        warnings[32],
        "additional 1 alias names shown once; narrow selectors for details"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_list_clock_override_metadata() {
    let fst = build_bwave("small_clocked.vcd", "1108-list-clock");
    let (out, err, code) = run(&[
        "list",
        fst.to_str().unwrap(),
        "--clock",
        "flag",
        "--format",
        "json",
    ]);
    assert_eq!(code, 0, "{err}");
    let json: serde_json::Value = serde_json::from_str(&out).unwrap();
    assert_eq!(json["data"]["clock"], "tb.dut.flag");
    std::fs::remove_file(fst).unwrap();
}

#[test]
fn issue_1108_stats_zero_duration_and_raw_window_consumers() {
    let (dir, fst) = issue_1108_store("windows");
    let p = fst.to_str().unwrap();
    for command in ["signal", "wave", "stats", "find", "sample", "distance"] {
        let mut base = vec![command, p, "--async"];
        match command {
            "find" | "sample" => base.extend(["b", "'h1"]),
            "distance" => base.extend(["a", "'h1"]),
            _ => {}
        }
        if command != "find" && command != "distance" {
            base.extend(["-s", "b"]);
        }
        let mut physical = base.clone();
        physical.extend(["-t", "1ns:5ns"]);
        let mut ticks = base;
        ticks.extend(["-t", "1000t:5000t"]);
        let (out, err, code) = run(&physical);
        let (other, othererr, othercode) = run(&ticks);
        assert_eq!(code, 0, "{command}: {err}");
        assert_eq!(othercode, 0, "{othererr}");
        assert_eq!(out, other, "{command}");
    }
    let (out, err, code) = run(&[
        "stats",
        p,
        "--async",
        "-s",
        "b",
        "-t",
        "1000t:1000t",
        "--format",
        "json",
    ]);
    assert_eq!(code, 0, "{err}");
    let json: serde_json::Value = serde_json::from_str(&out).unwrap();
    assert_eq!(json["data"]["total_ticks"], 0);
    assert_eq!(json["data"]["signals"][0]["transitions"], 1);
    assert_eq!(
        json["data"]["signals"][0]["time_in_state_ticks"],
        serde_json::json!({})
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_distance_even_public_and_all_pairs_stats() {
    let (dir, fst) = issue_1108_store("even");
    let vcd = dir.join("input.vcd");
    let input = std::fs::read_to_string(&vcd)
        .unwrap()
        .replace("#100000\n", "#26000\nb0000 !\n#27000\nb0001 !\n#100000\n");
    std::fs::write(&vcd, input).unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    let p = fst.to_str().unwrap();
    let mut expected = None;
    for limit in ["1", "4", "100"] {
        let (out, err, code) = run(&[
            "distance", p, "a", "'h1", "--async", "--stats", "--limit", limit,
        ]);
        assert_eq!(code, 0, "{err}");
        assert!(
            out.contains("count=4  min=2000  max=15000  mean=6500.0  median=4500.0"),
            "{out}"
        );
        if let Some(ref prev) = expected {
            assert_eq!(&out, prev);
        }
        expected = Some(out);
        assert!(!err.contains("truncated"));
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_stuck_limits_literals_and_unknowns() {
    let (dir, fst) = issue_1108_store("constants");
    let vcd = dir.join("input.vcd");
    std::fs::write(&vcd,"$timescale 1ns $end\n$scope module tb $end\n$var wire 8 ! aaa $end\n$var wire 8 \" bbb $end\n$var wire 8 # ccc $end\n$var wire 8 $ xxx $end\n$var wire 8 % zzz $end\n$upscope $end\n$enddefinitions $end\n#0\nb00001010 !\nb00001010 \"\nb00001010 #\nbxxxx $\nbzzzz %\n#10\n").unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    let p = fst.to_str().unwrap();
    for literal in ["'hA", "'h000a", "8'd10", "'b1010"] {
        for limit in ["2", "3"] {
            let (out, err, code) = run(&["stuck", p, literal, "--async", "--limit", limit]);
            assert_eq!(code, 0, "{err}");
            assert_eq!(
                out.lines().filter(|l| l.contains("stuck at")).count(),
                limit.parse::<usize>().unwrap(),
                "{out}"
            );
            assert_eq!(err.contains("truncated"), limit == "2", "{err}");
        }
    }
    for literal in ["x", "'hX", "z", "'hZ"] {
        let (out, err, code) = run(&["stuck", p, literal, "--async"]);
        assert_eq!(code, 0, "{err}");
        assert_eq!(
            out.lines().filter(|l| l.contains("stuck at")).count(),
            1,
            "{out}"
        );
    }
    for literal in ["rising", "change", "A", "'hQ"] {
        let (_, err, code) = run(&["stuck", p, literal, "--async"]);
        assert_eq!(code, 2, "{err}");
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_list_value_stats_limit_boundaries() {
    let (dir, fst) = issue_1108_store("limit-boundaries");
    let p = fst.to_str().unwrap();
    for command in ["list", "value", "stats"] {
        for limit in ["3", "4"] {
            let mut args = vec![
                command, p, "--limit", limit, "--format", "json", "-s", "tb.*",
            ];
            if command == "value" {
                args.extend(["--at", "1000t", "--async"]);
            } else if command == "stats" {
                args.push("--async");
            }
            let (out, err, code) = run(&args);
            assert_eq!(code, 0, "{err}");
            let json: serde_json::Value = serde_json::from_str(&out).unwrap();
            let warnings = json["warnings"].as_array().unwrap();
            let expected_total = if command == "list" { 5 } else { 4 };
            assert_eq!(
                json["data"]["signals"].as_array().unwrap().len(),
                limit.parse::<usize>().unwrap().min(expected_total),
                "{out}"
            );
            assert_eq!(
                warnings
                    .iter()
                    .filter(|w| w.as_str().unwrap().contains("truncated"))
                    .count(),
                usize::from(limit.parse::<usize>().unwrap() < expected_total),
                "{out}"
            );
        }
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_clockless_sync_and_negative_points() {
    let (dir, fst) = issue_1108_store("clockless");
    let p = fst.to_str().unwrap();
    let (a, err, code) = run(&["diff", p, "0", "1000", "-s", "b"]);
    assert_eq!(code, 0, "{err}");
    let (b, err, code) = run(&["diff", p, "0t", "1000t", "--async", "-s", "b"]);
    assert_eq!(code, 0, "{err}");
    assert_eq!(a, b);
    for mode in [vec![], vec!["--with-reset"]] {
        for format in ["text", "json"] {
            let mut args = vec!["value", p, "--at=-1", "--format", format];
            args.extend(mode.clone());
            let (out, err, code) = run(&args);
            assert_eq!(code, 2, "{err}");
            assert!(out.is_empty());
        }
    }
    let (out, err, code) = run(&[
        "sample", p, "a", "change", "-s", "missing", "--async", "--count", "--limit", "1",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(out.trim().parse::<u64>().unwrap() > 1, "{out}");
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_supplemental_documentation_goldens() {
    let (dir, fst) = issue_1108_store("extra-doc-goldens");
    let p = fst.to_str().unwrap();
    let cases: &[(&str, usize, &[&str])] = &[
        ("find", 1, &["--async", "b", "'h1", "--count"]),
        ("sample", 1, &["--async", "b", "'h1", "-s", "c", "--count"]),
        ("distance", 1, &["a", "'h1", "--to", "b", "'h2", "--async"]),
        ("distance", 2, &["a", "'h1", "--async", "--stats"]),
        (
            "wave",
            1,
            &[
                "--async", "-s", "b", "-t", "0t:5000t", "--marker", "change", "1000t",
            ],
        ),
        ("stuck", 1, &["'hA", "--async", "-s", "constant"]),
    ];
    for (command, index, options) in cases {
        let mut args = vec![*command, p];
        args.extend_from_slice(options);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        let doc = std::fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join(format!("docs/public/commands/{command}.md")),
        )
        .unwrap();
        let shape = doc.split("## Output shape").nth(1).unwrap();
        let blocks: Vec<&str> = shape
            .split("```")
            .skip(1)
            .step_by(2)
            .map(|b| b.strip_prefix('\n').unwrap_or(b))
            .collect();
        let normalized: String = out
            .lines()
            .map(|line| format!("{}\n", line.trim_end()))
            .collect();
        assert_eq!(normalized, blocks[*index], "{command}");
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_stats_clock_override_window_and_reset_policy() {
    let fst = build_bwave("small_clocked.vcd", "1108-stats-clock");
    let p = fst.to_str().unwrap();
    for (clock, expected) in [("clk", 10), ("flag", 140)] {
        let (out, err, code) = run(&[
            "stats", p, "--clock", clock, "-s", "state", "-t", "2:3", "--format", "json",
        ]);
        assert_eq!(code, 0, "{err}");
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(json["data"]["total_ticks"], expected, "{out}");
        let durations = json["data"]["signals"][0]["time_in_state_ticks"]
            .as_object()
            .unwrap()
            .values()
            .map(|v| v.as_u64().unwrap())
            .sum::<u64>();
        assert_eq!(durations, expected as u64, "{out}");
    }
    std::fs::remove_file(fst).unwrap();
}

#[test]
fn issue_1108_diff_physical_tick_equivalence_in_ps_and_ns() {
    let (dir, fst) = issue_1108_store("diff-units");
    for (scale, middle, end, lo, hi) in [
        ("1ps", 50000, 100000, "35000t", "95000t"),
        ("1ns", 50, 100, "35t", "95t"),
    ] {
        let vcd = dir.join("input.vcd");
        std::fs::write(&vcd, format!("$timescale {scale} $end\n$scope module tb $end\n$var wire 1 ! data $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n#{middle}\n1!\n#{end}\n")).unwrap();
        let p = fst.to_str().unwrap();
        let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", p]);
        assert_eq!(code, 0, "{err}");
        let (out, err, code) = run(&["diff", p, "35ns", "95ns", "--async", "-s", "data"]);
        assert_eq!(code, 0, "{err}");
        assert!(
            out.lines().any(|line| {
                let fields = line.split_whitespace().collect::<Vec<_>>();
                fields.len() == 3
                    && fields[0] == "data"
                    && fields[1].ends_with("=0")
                    && fields[2].ends_with("=1")
            }),
            "{out}"
        );
        let (other, err, code) = run(&["diff", p, lo, hi, "--async", "-s", "data"]);
        assert_eq!(code, 0, "{err}");
        assert_eq!(out, other);
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_alias_command_order_and_radix_provenance() {
    let (dir, fst) = issue_1108_store("row-order");
    let vcd = dir.join("input.vcd");
    std::fs::write(&vcd,"$timescale 1ns $end\n$scope module tb $end\n$var wire 4 ! zheld $end\n$var wire 4 ! aheld $end\n$var wire 4 \" z $end\n$var wire 4 \" a $end\n$var wire 1 # event $end\n$upscope $end\n$enddefinitions $end\n#0\nb1010 !\nb0000 \"\n0#\n#10\nb1010 \"\n1#\n#20\n0#\n").unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    let p = fst.to_str().unwrap();
    for command in [
        "value", "wave", "signal", "sample", "stats", "stuck", "diff",
    ] {
        let diff = command == "diff";
        let names = if diff { ["z", "a"] } else { ["zheld", "aheld"] };
        let mut args = vec![command, p, "--async", "-s", names[1], "-s", names[0]];
        match command {
            "value" => args.extend(["--at", "10t"]),
            "diff" => args.extend(["0t", "10t"]),
            "sample" => args.extend(["event", "rising"]),
            _ => {}
        }
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{command}: {err}");
        let rows: Vec<&str> = out
            .lines()
            .filter_map(|line| {
                let mut tokens = line.split_whitespace();
                let candidate = if command == "signal" || command == "sample" {
                    tokens.nth(1)
                } else {
                    tokens.next()
                };
                candidate.filter(|name| names.contains(name))
            })
            .collect();
        let expected = if command == "stats" || command == "stuck" {
            vec![names[1], names[0]]
        } else {
            vec![names[0], names[1]]
        };
        assert_eq!(rows, expected, "{command}: {out}");
    }
    let (out, err, code) = run(&[
        "value", p, "--async", "--at", "10t", "-s", "zheld%d", "-s", "aheld%h",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(
        out.lines()
            .any(|l| l.starts_with("zheld ") && l.ends_with("= 10")),
        "{out}"
    );
    assert!(
        out.lines()
            .any(|l| l.starts_with("aheld ") && l.ends_with("= A")),
        "{out}"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_find_combined_namespaces_warns_once() {
    let (dir, fst) = issue_1108_store("combined-find");
    let (out, err, code) = run(&[
        "find",
        fst.to_str().unwrap(),
        "*",
        "'h1",
        "--async",
        "--virtual",
        "v = b",
        "--limit",
        "2",
    ]);
    assert_eq!(code, 0, "{err}");
    assert_eq!(out.lines().count(), 2, "{out}");
    assert_eq!(err.matches("output truncated").count(), 1, "{err}");
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_exact_unsuffixed_alias_does_not_inherit_glob_radix() {
    let (dir, fst) = issue_1108_store("exact-glob-radix");
    let vcd = dir.join("input.vcd");
    let input = std::fs::read_to_string(&vcd)
        .unwrap()
        .replace("b0001 !", "b1010 !");
    std::fs::write(&vcd, input).unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    let (out, err, code) = run(&[
        "value",
        fst.to_str().unwrap(),
        "--async",
        "--at",
        "1000t",
        "-s",
        "tb.*%d",
        "-s",
        "tb.a",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(
        out.lines()
            .any(|l| l.starts_with("a ") && l.ends_with("= A")),
        "{out}"
    );
    assert!(
        out.lines()
            .any(|l| l.starts_with("constant ") && l.ends_with("= 10")),
        "{out}"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_vector_alias_names_are_exact_selectors() {
    let (dir, fst) = issue_1108_store("vector-aliases");
    let vcd = dir.join("input.vcd");
    let input = std::fs::read_to_string(&vcd)
        .unwrap()
        .replace("! a $end", "! a [3:0] $end")
        .replace("! alias $end", "! alias [3:0] $end");
    std::fs::write(&vcd, input).unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    let (out, err, code) = run(&[
        "value",
        fst.to_str().unwrap(),
        "--async",
        "--at",
        "1000t",
        "-s",
        "tb.a[3:0]",
        "-s",
        "tb.alias[3:0]",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(out.lines().any(|l| l.starts_with("a[3:0] ")), "{out}");
    assert!(out.lines().any(|l| l.starts_with("alias[3:0] ")), "{out}");
    assert!(!err.contains("shown once"), "{err}");
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_brace_glob_aliases_are_deduplicated() {
    let (dir, fst) = issue_1108_store("brace-glob");
    let (out, err, code) = run(&[
        "value",
        fst.to_str().unwrap(),
        "--async",
        "--at",
        "1000t",
        "-s",
        "{tb.a,tb.alias}",
    ]);
    assert_eq!(code, 0, "{err}");
    assert_eq!(
        out.lines().filter(|l| l.contains(" = ")).count(),
        1,
        "{out}"
    );
    assert!(err.contains("shown once"), "{err}");
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_1108_sync_signal_limits_changed_records() {
    let dir = std::env::temp_dir().join(format!("bwave-1108-sync-limit-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let vcd = dir.join("input.vcd");
    let fst = dir.join("input.fst");
    std::fs::write(&vcd, "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! clk $end\n$var wire 1 \" first $end\n$var wire 1 # later $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n0\"\n0#\n#5\n1!\n#10\n0!\n1#\n#15\n1!\n#20\n0!\n0#\n#25\n1!\n#30\n0!\n#35\n1!\n#40\n0!\n").unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    let p = fst.to_str().unwrap();
    for (window, withheld) in [("2:2", false), ("2:3", true)] {
        let (out, err, code) = run(&[
            "signal", p, "-s", "first", "-s", "later", "-t", window, "--limit", "1",
        ]);
        assert_eq!(code, 0, "{err}");
        assert_eq!(out, "2 later 1\n", "{err}");
        assert_eq!(
            err.matches("output truncated").count(),
            usize::from(withheld),
            "{err}"
        );
        assert!(!err.contains("showing held values"), "{err}");
    }
    let (out, err, code) = run(&[
        "signal", p, "-s", "first", "-s", "later", "-t", "2:3", "--limit", "2",
    ]);
    assert_eq!(code, 0, "{err}");
    assert_eq!(out, "2 later 1\n3 later 0\n");
    assert!(!err.contains("output truncated"), "{err}");
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn clockless_sync_queries_warn_once_with_next_step() {
    let store = build_bwave("test_no_clock.vcd", "clockless_warns");
    let store = store.to_str().unwrap();
    let text = "no usable clock: fewer than two rising edges; queries fall back to ticks; \
                select a clock with --clock PATTERN or use --async";
    for (command, args, has_json) in [
        ("signal", vec!["-s", "count"], true),
        ("wave", vec!["-s", "count"], true),
        ("value", vec!["--at", "10"], true),
        ("find", vec!["enable", "'h1"], true),
        ("sample", vec!["enable", "'h1", "--count"], false),
        ("distance", vec!["enable", "'h1"], true),
    ] {
        let mut tokens = vec![command, store];
        tokens.extend(&args);
        let (_, err, code) = run(&tokens);
        assert_eq!(code, 0, "{command}: {err}");
        assert_eq!(err.matches("# WARNING:").count(), 1, "{command}: {err}");
        assert!(
            err.lines().any(|l| l == format!("# WARNING: {text}")),
            "{command}: {err}"
        );
        if has_json {
            tokens.extend(["--format", "json"]);
            let (out, err, code) = run(&tokens);
            assert_eq!(code, 0, "{command}: {err}");
            let json: serde_json::Value = serde_json::from_str(&out).expect(&out);
            assert_eq!(json["warnings"], serde_json::json!([text]), "{command}");
        }
    }
    let (out, err, code) = run(&["overview", store]);
    assert_eq!(code, 0, "{err}");
    assert!(out.starts_with("# clock: <not detected>\n"), "{out}");
}

#[test]
fn issue_1108_point_errors_preserve_buffered_diagnostics() {
    let (dir, fst) = issue_1108_store("point-error-diagnostics");
    let p = fst.to_str().unwrap();
    for point in ["-1", "100001"] {
        let (out, err, code) = run(&["value", p, "--at", point, "-s", "b"]);
        assert_eq!(code, 2, "{err}");
        assert!(out.is_empty(), "{out}");
        assert!(err.contains("# scope: tb"), "{err}");
        let warning = err.find("no usable clock").expect(&err);
        let error = err.find("ERROR: value time").expect(&err);
        assert!(warning < error, "{err}");
    }
    std::fs::remove_dir_all(dir).unwrap();
}

const ISSUE_1421_TIMELINE: &str = "#0\n0!\nb0000 #\n0$\n1%\n#5\n1$\n#7\n1!\nb0001 #\n#9\n0!\nb0000 #\n#10\n0$\n#15\n1$\n#20\n0$\n#21\n1!\nb0011 #\n#25\n1$\n#30\n0$\n#31\n0!\nb0000 #\n#35\n1$\n#40\n0$\n#41\n1!\nb0011 #\n#45\n1$\n#50\n0$\n#51\n0!\nb0000 #\n#55\n1$\n#60\n0$\n";

#[test]
fn issue_1421_sampled_events_agree_across_commands_and_engines() {
    for engine in ["parallel", "serial"] {
        let (_dir, store) = issue_1100_store(ISSUE_1421_TIMELINE, engine);
        for signal in ["scalar", "v"] {
            for trigger in ["'h1", "rising", "change", "falling"] {
                let cycles: &[u64] = match trigger {
                    "falling" => &[4, 6],
                    "change" => &[3, 4, 5, 6],
                    _ => &[3, 5],
                };
                for command in ["find", "sample", "distance"] {
                    let mut flags = vec!["--with-reset", "--virtual", "v=scalar=='h1"];
                    if command == "sample" {
                        flags.extend(["-s", signal]);
                    }
                    let expected = if command == "distance" {
                        cycles
                            .windows(2)
                            .map(|p| format!("@ {} -> @ {}  d={}", p[0], p[1], p[1] - p[0]))
                            .collect::<Vec<_>>()
                            .join("\n")
                    } else {
                        cycles
                            .iter()
                            .map(|&c| {
                                format!(
                                    "{}{} {signal} {}",
                                    if command == "find" { "cycle " } else { "" },
                                    c,
                                    if c % 2 == 1 { 1 } else { 0 }
                                )
                            })
                            .collect::<Vec<_>>()
                            .join("\n")
                    };
                    assert_eq!(
                        issue_1100_query(&store, command, signal, trigger, &flags),
                        expected,
                        "{engine} {command} {signal} {trigger}"
                    );
                }
            }
        }
        assert_eq!(
            issue_1100_query(
                &store,
                "find",
                "scalar",
                "rising",
                &["--async", "--with-reset"]
            ),
            "7 scalar 1\n21 scalar 1\n41 scalar 1"
        );
        for command in ["find", "sample"] {
            let mut flags = vec!["--with-reset", "-t", "3:3"];
            if command == "sample" {
                flags.extend(["-s", "scalar"]);
            }
            assert_eq!(
                issue_1100_query(&store, command, "scalar", "rising", &flags),
                format!(
                    "{}3 scalar 1",
                    if command == "find" { "cycle " } else { "" }
                )
            );
        }
        for command in ["find", "sample", "distance"] {
            for trigger in ["rising", "falling", "change"] {
                let mut flags = vec!["--with-reset"];
                if command == "sample" {
                    flags.extend(["-s", "clk"]);
                }
                assert_eq!(
                    issue_1100_query(&store, command, "clk", trigger, &flags),
                    ""
                );
            }
        }
    }
}

#[test]
fn issue_1421_levels_pairing_unknowns_and_snapshots() {
    let body = ISSUE_1421_TIMELINE.replace("#31\n0!\nb0000 #\n", "#31\nb0000 #\n");
    let (_dir, store) = issue_1100_store(&body, "parallel");
    for command in ["find", "sample", "distance"] {
        let mut flags = vec!["--with-reset"];
        if command == "sample" {
            flags.extend(["-s", "scalar"]);
        }
        let expected = match command {
            "find" => "cycle 3 scalar 1\ncycle 4 scalar 1\ncycle 5 scalar 1",
            "sample" => "3 scalar 1\n4 scalar 1\n5 scalar 1",
            _ => "@ 3 -> @ 4  d=1\n@ 4 -> @ 5  d=1",
        };
        assert_eq!(
            issue_1100_query(&store, command, "scalar", "'h1", &flags),
            expected
        );
    }
    assert_eq!(
        issue_1100_query(
            &store,
            "find",
            "*scalar*",
            "rising",
            &[
                "--with-reset",
                "--first",
                "--virtual",
                "scalar_v=scalar=='h1"
            ]
        ),
        "cycle 3 scalar 1"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "find",
            "*scalar*",
            "rising",
            &[
                "--with-reset",
                "--first",
                "--count",
                "--virtual",
                "scalar_v=scalar=='h1"
            ]
        ),
        "1"
    );
    // A and B coincide at cycle 3: the next strictly later B at 5 is reused.
    assert_eq!(
        issue_1100_query(
            &store,
            "distance",
            "scalar",
            "'h1",
            &["--with-reset", "--to", "bus", "'h3"]
        ),
        "@ 3 -> @ 5  d=2\n@ 4 -> @ 5  d=1"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "distance",
            "scalar",
            "'h1",
            &["--with-reset", "--to", "bus", "'h3", "--stats"]
        ),
        "count=2  min=1  max=2  mean=1.5  median=1.5"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "sample",
            "*",
            "'h1",
            &[
                "--with-reset",
                "-t",
                "3:5",
                "-s",
                "scalar",
                "--virtual",
                "v=scalar=='h1",
                "--count"
            ]
        ),
        "3"
    );
    let (value, err, code) = issue_1100_run(&[
        "value",
        &store,
        "--at",
        "3c",
        "--with-reset",
        "-s",
        "scalar",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(
        value
            .lines()
            .any(|line| line.split_whitespace().collect::<Vec<_>>() == ["scalar", "=", "1"]),
        "{value}"
    );
    let unknowns = "#0\n0!\nb0000 #\n0$\n1%\n#5\n1$\n#10\n0$\nx!\nbxxxx #\n#15\n1$\n#20\n0$\nz!\nbzzzz #\n#25\n1$\n#30\n0$\n1!\nb0011 #\n#35\n1$\n#40\n0$\n0!\nb0000 #\n#45\n1$\n#50\n0$\n";
    let (_dir, store) = issue_1100_store(unknowns, "parallel");
    for signal in ["scalar", "bus"] {
        assert_eq!(
            issue_1100_query(
                &store,
                "find",
                signal,
                "change",
                &["--with-reset", "--count"]
            ),
            "4"
        );
        assert_eq!(
            issue_1100_query(
                &store,
                "sample",
                signal,
                "change",
                &["--with-reset", "--count"]
            ),
            "4"
        );
        assert_eq!(
            issue_1100_query(&store, "distance", signal, "change", &["--with-reset"]),
            "@ 2 -> @ 3  d=1\n@ 3 -> @ 4  d=1\n@ 4 -> @ 5  d=1"
        );
        assert_eq!(
            issue_1100_query(
                &store,
                "find",
                signal,
                "rising",
                &["--with-reset", "--count"]
            ),
            "0"
        );
    }
    assert_eq!(
        issue_1100_query(&store, "find", "scalar", "falling", &["--with-reset"]),
        "cycle 5 scalar 0"
    );
}

#[test]
fn issue_1421_reset_and_exact_edge_changes() {
    for engine in ["parallel", "serial"] {
        // Initial clock high is not a rise; the first detected edge is at 10.
        let body = "#0\n1!\nb0000 #\n1$\n1%\n#5\n0$\n#10\n1$\n0!\n#15\n0$\n#20\n1$\n1!\n#25\n0$\n#30\n1$\n1!\n#35\n0$\n";
        let (_dir, store) = issue_1100_store(body, engine);
        assert_eq!(
            issue_1100_query(&store, "find", "scalar", "rising", &["--with-reset"]),
            "cycle 2 scalar 1"
        );
        assert_eq!(
            issue_1100_query(
                &store,
                "sample",
                "scalar",
                "'h1",
                &["--with-reset", "-s", "scalar"]
            ),
            "2 scalar 1\n3 scalar 1"
        );
        assert_eq!(
            issue_1100_query(&store, "distance", "scalar", "'h1", &["--with-reset"]),
            "@ 2 -> @ 3  d=1"
        );
        let reset = ISSUE_1421_TIMELINE
            .replace("1%\n", "0%\n")
            .replace("#21\n", "#21\n1%\n");
        let (_dir, store) = issue_1100_store(&reset, engine);
        assert_eq!(
            issue_1100_query(&store, "find", "scalar", "rising", &[]),
            "cycle 3 scalar 1"
        );
        assert_eq!(
            issue_1100_query(&store, "sample", "scalar", "rising", &["-s", "scalar"]),
            "3 scalar 1"
        );
        assert_eq!(
            issue_1100_query(&store, "find", "scalar", "'h1", &[]),
            "cycle 1 scalar 1\ncycle 3 scalar 1"
        );
        assert_eq!(
            issue_1100_query(&store, "distance", "scalar", "'h1", &[]),
            "@ 1 -> @ 3  d=2"
        );
        // Reset deasserts after the last edge: no eligible samples exist.
        let past = "#0\n0!\n0$\n0%\n#5\n1$\n#10\n0$\n#15\n1$\n#20\n0$\n#21\n1%\n1!\n#22\n";
        let (_dir, store) = issue_1100_store(past, engine);
        assert_eq!(issue_1100_query(&store, "find", "scalar", "'h1", &[]), "");
        assert_eq!(
            issue_1100_query(&store, "sample", "scalar", "'h1", &["-s", "scalar"]),
            ""
        );
    }
}

#[test]
fn issue_1421_sparse_late_window_and_first_are_bounded() {
    // A trillion-tick store has only a few raw records. Querying its late
    // window must seed the direct predecessor instead of walking the prefix.
    let body = "#0\n0!\nb0000 #\n0$\n1%\n#5\n1$\n#10\n0$\n#15\n1$\n#20\n0$\n#21\n1!\n#25\n1$\n#30\n0$\n#999999999991\n0!\n#1000000000000\n";
    let (_dir, store) = issue_1100_store(body, "parallel");
    let (stdout, stderr, code) = issue_1100_run(&[
        "sample",
        &store,
        "scalar",
        "rising",
        "--with-reset",
        "-s",
        "scalar",
        "-s",
        "bus",
        "--limit",
        "1",
    ]);
    assert_eq!(code, 0, "{stderr}");
    assert!(stdout.contains("3 scalar 1"), "{stdout}");
    assert!(stderr.contains("truncated"), "{stderr}");
    for command in ["find", "sample"] {
        let mut flags = vec!["--with-reset", "--first"];
        if command == "sample" {
            flags.extend(["-s", "scalar"]);
        }
        assert_eq!(
            issue_1100_query(&store, command, "scalar", "rising", &flags),
            format!(
                "{}3 scalar 1",
                if command == "find" { "cycle " } else { "" }
            )
        );
        assert_eq!(
            issue_1100_query(&store, command, "scalar", "'h1", &flags),
            format!(
                "{}3 scalar 1",
                if command == "find" { "cycle " } else { "" }
            )
        );
        flags.retain(|&flag| flag != "--first");
        flags.extend(["-t", "100000000000:100000000000"]);
        assert_eq!(
            issue_1100_query(&store, command, "scalar", "falling", &flags),
            format!(
                "{}100000000000 scalar 0",
                if command == "find" { "cycle " } else { "" }
            )
        );
        assert_eq!(
            issue_1100_query(&store, command, "scalar", "rising", &flags),
            ""
        );
    }
    assert_eq!(
        issue_1100_query(
            &store,
            "distance",
            "scalar",
            "'h1",
            &["--with-reset", "-t", "99999999998:99999999999"]
        ),
        "@ 99999999998 -> @ 99999999999  d=1"
    );
}

#[test]
fn issue_1421_compressed_full_range_queries() {
    let body = "#0\n0!\nb0000 #\n0$\n1%\n#5\n1$\n#10\n0$\n#15\n1$\n#20\n0$\n#21\n1!\nb0001 #\n#25\n1$\n#30\n0$\n#1000000000000\n";
    let (_dir, store) = issue_1100_store(body, "parallel");
    let (out, err, code) = issue_1100_run(&[
        "find",
        &store,
        "scalar",
        "rising",
        "--with-reset",
        "--limit",
        "1",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(
        out.contains("cycle 3 scalar 1") && !err.contains("truncated"),
        "{out} {err}"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "find",
            "scalar",
            "falling",
            &["--with-reset", "--first"]
        ),
        ""
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "find",
            "scalar",
            "'h1",
            &["--with-reset", "--count"]
        ),
        "99999999998"
    );
    assert_eq!(
        issue_1100_query(&store, "find", "scalar", "'h1", &["--with-reset", "--last"]),
        "cycle 100000000000 scalar 1"
    );
    let (out, err, code) = issue_1100_run(&[
        "find",
        &store,
        "*scalar*",
        "'h1",
        "--with-reset",
        "--virtual",
        "scalar_v=scalar=='h1",
        "--last",
        "--format",
        "json",
    ]);
    assert_eq!(code, 0, "{err}");
    let json: serde_json::Value = serde_json::from_str(&out).unwrap();
    assert_eq!(json["data"]["count"], 199999999996u64);
    assert_eq!(json["data"]["matches"][0]["time"], 100000000000u64);
    // `scalar` and `scalar_v` match at the same cycle: the earlier-walked wins.
    assert_eq!(json["data"]["matches"][0]["name"], "scalar");
    assert_eq!(json["data"]["truncated"], false);
    // A single event fills one row exactly: absence of a later event must
    // be established from transitions rather than scanning the clock grid.
    let (out, err, code) = issue_1100_run(&[
        "sample",
        &store,
        "scalar",
        "rising",
        "--with-reset",
        "-s",
        "scalar",
        "--limit",
        "1",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("3 scalar 1"), "{out}");
    assert!(
        err.contains("1 trigger events") && !err.contains("truncated"),
        "{err}"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "sample",
            "scalar",
            "falling",
            &["--with-reset", "--count"]
        ),
        "0"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "sample",
            "scalar",
            "'h1",
            &["--with-reset", "--count"]
        ),
        "99999999998"
    );
    assert_eq!(
        issue_1100_query(
            &store,
            "sample",
            "scalar",
            "'h1",
            &["--with-reset", "--last", "-s", "scalar"]
        ),
        "100000000000 scalar 1"
    );
    let (out, err, code) = issue_1100_run(&[
        "sample",
        &store,
        "*scalar*",
        "'h1",
        "--with-reset",
        "--virtual",
        "scalar_v=scalar=='h1",
        "-s",
        "scalar",
        "--limit",
        "1",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("3 scalar 1"), "{out}");
    assert!(
        err.contains("2 trigger events") && err.contains("truncated"),
        "{err}"
    );
    let (out, err, code) = issue_1100_run(&[
        "sample",
        &store,
        "scalar",
        "falling",
        "--with-reset",
        "-s",
        "scalar",
        "--limit",
        "1",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(
        out.is_empty() && err.contains("0 trigger events"),
        "{out} {err}"
    );
    let (out, err, code) = issue_1100_run(&[
        "sample",
        &store,
        "scalar",
        "rising",
        "--with-reset",
        "--virtual",
        "v=scalar=='h1",
        "-s",
        "scalar",
        "-s",
        "v",
        "--limit",
        "1",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("3 scalar 1"), "{out}");
    assert!(
        err.contains("1 trigger events") && err.contains("truncated"),
        "{err}"
    );
    let late = body.replace(
        "#1000000000000\n",
        "#999999999971\n0!\n#999999999981\n1!\n#1000000000000\n",
    );
    let (_late_dir, late_store) = issue_1100_store(&late, "parallel");
    let (out, err, code) = issue_1100_run(&[
        "sample",
        &late_store,
        "scalar",
        "rising",
        "--with-reset",
        "-s",
        "scalar",
        "--limit",
        "1",
    ]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("3 scalar 1"), "{out}");
    assert!(
        err.contains("2 trigger events") && err.contains("truncated"),
        "{err}"
    );
    for signal in ["scalar", "v"] {
        for two_event in [false, true] {
            let mut args = vec![
                "distance",
                &store,
                signal,
                "'h1",
                "--with-reset",
                "--virtual",
                "v=scalar=='h1",
                "--limit",
                "1",
            ];
            if two_event {
                args.extend(["--to", "v", "'h1"]);
            }
            let (out, err, code) = issue_1100_run(&args);
            assert_eq!(code, 0, "{err}");
            assert!(out.contains("@ 3 -> @ 4  d=1"), "{out}");
            assert!(
                err.contains("99999999997 pairs") && err.contains("truncated"),
                "{err}"
            );
            args.push("--stats");
            let (out, err, code) = issue_1100_run(&args);
            assert_eq!(code, 0, "{err}");
            assert!(
                out.contains("count=99999999997  min=1  max=1  mean=1.0  median=1.0"),
                "{out}"
            );
        }
    }
}

fn issue_1423_store() -> (tempfile::TempDir, String) {
    let dir = tempfile::tempdir().unwrap();
    let vcd = dir.path().join("input.vcd");
    let fst = dir.path().join("input.fst");
    std::fs::write(&vcd, "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! a $end\n$var wire 1 \" b $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n0\"\n#10\n1!\n1\"\n#20\n0!\n0\"\n").unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    (dir, fst.to_str().unwrap().to_string())
}

#[test]
fn issue_1423_text_byte_oracles() {
    let (_dir, fst) = issue_1423_store();
    // Raw stdout/stderr/exit captured from the unmodified parent commit.
    let cases: &[(&[&str], &str, &str, i32)] = &[
        (&["list", "-s", "tb.a", "-s", "tb.b"], "a                              wire     1-bit\nb                              wire     1-bit\n", "# scope: tb\n# 2 signals — narrow with -s PATTERN or use --tree\n", 0),
        (&["list", "-s", "tb.a", "-s", "missing"], "a                              wire     1-bit\n", "# scope: tb\n# 1 signals — narrow with -s PATTERN or use --tree\n", 0),
        (&["list", "-s", "tb.a", "-s", "missing*"], "a                              wire     1-bit\n", "# scope: tb\n# 1 signals — narrow with -s PATTERN or use --tree\n", 0),
        (&["list", "-s", "missing"], "", "# WARNING: no signals match pattern(s) 'missing'\n", 0),
        (&["list", "-s", "tb.a", "-s", "mem[56]", "-s", "mem[57]"], "a                              wire     1-bit\n", "# scope: tb\n# 1 signals — narrow with -s PATTERN or use --tree\n", 0),
        (&["list", "-s", "[oops"], "", "ERROR: invalid glob pattern '[oops': error parsing glob '[oops': unclosed character class; missing ']'\n", 2),
        (&["list", "-s", "tb.a%b", "-s", "tb.a%h"], "a                              wire     1-bit\n", "# scope: tb\n# 1 signals — narrow with -s PATTERN or use --tree\n", 0),
        (&["value", "--at", "10t", "--async", "-s", "tb.a", "-s", "tb.b"], "# Snapshot at 10\na                                        = 1\nb                                        = 1\n", "# scope: tb\n", 0),
        (&["value", "--at", "10t", "--async", "-s", "tb.a", "-s", "missing"], "# Snapshot at 10\na                                        = 1\n", "# WARNING: no signals match 'missing' — filter dropped\n# 1 of 2 -s patterns matched nothing\n# rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`\n# scope: tb\n", 0),
        (&["value", "--at", "10t", "--async", "-s", "tb.a", "-s", "missing*"], "# Snapshot at 10\na                                        = 1\n", "# WARNING: no signals match 'missing*' — filter dropped\n# 1 of 2 -s patterns matched nothing\n# rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`\n# scope: tb\n", 0),
        (&["value", "--at", "10t", "--async", "-s", "missing"], "", "ERROR: no signals match pattern(s) 'missing' (2 signals in store; try `bwave list` or a broader -s glob); bare names match the end of the full path; use `*name*` to match a substring\n", 2),
        (&["value", "--at", "10t", "--async", "-s", "tb.a", "-s", "mem[56]", "-s", "mem[57]"], "# Snapshot at 10\na                                        = 1\n", "# WARNING: no signals match 'mem[56]' — filter dropped\n#   (indexed element: simulators do not dump unpacked array/memory elements by default — probe the element into a wire, or check `bwave list -s '*mem*'` for what was dumped)\n# WARNING: no signals match 'mem[57]' — filter dropped\n# 2 of 3 -s patterns matched nothing\n# scope: tb\n", 0),
        (&["value", "--at", "10t", "--async", "-s", "[oops"], "", "ERROR: invalid glob pattern '[oops': error parsing glob '[oops': unclosed character class; missing ']'\n", 2),
        (&["value", "--at", "10t", "--async", "-s", "tb.a%b", "-s", "tb.a%h"], "# Snapshot at 10\na                                        = 1\n", "# scope: tb\n# WARNING: signal 'tb.a' matched by multiple -s patterns with different radixes ([Bin, Hex]); using last: Hex\n", 0),
        (&["stats", "--async", "-s", "tb.a", "-s", "tb.b"], "# Simulation: 20ns\n# 2 signals analyzed\n\na  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\nb  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\n", "# scope: tb\n", 0),
        (&["stats", "--async", "-s", "tb.a", "-s", "missing"], "# Simulation: 20ns\n# 1 signals analyzed\n\na  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\n", "# WARNING: no signals match 'missing' — filter dropped\n# 1 of 2 -s patterns matched nothing\n# rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`\n# scope: tb\n", 0),
        (&["stats", "--async", "-s", "tb.a", "-s", "missing*"], "# Simulation: 20ns\n# 1 signals analyzed\n\na  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\n", "# WARNING: no signals match 'missing*' — filter dropped\n# 1 of 2 -s patterns matched nothing\n# rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`\n# scope: tb\n", 0),
        (&["stats", "--async", "-s", "missing"], "", "ERROR: no signals match pattern(s) 'missing' (2 signals in store; try `bwave list` or a broader -s glob); bare names match the end of the full path; use `*name*` to match a substring\n", 2),
        (&["stats", "--async", "-s", "tb.a", "-s", "mem[56]", "-s", "mem[57]"], "# Simulation: 20ns\n# 1 signals analyzed\n\na  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\n", "# WARNING: no signals match 'mem[56]' — filter dropped\n#   (indexed element: simulators do not dump unpacked array/memory elements by default — probe the element into a wire, or check `bwave list -s '*mem*'` for what was dumped)\n# WARNING: no signals match 'mem[57]' — filter dropped\n# 2 of 3 -s patterns matched nothing\n# scope: tb\n", 0),
        (&["stats", "--async", "-s", "[oops"], "", "ERROR: invalid glob pattern '[oops': error parsing glob '[oops': unclosed character class; missing ']'\n", 2),
        (&["stats", "--async", "-s", "tb.a%b", "-s", "tb.a%h"], "# Simulation: 20ns\n# 1 signals analyzed\n\na  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\n", "# WARNING: signal 'tb.a' matched by multiple -s patterns with different radixes ([Bin, Hex]); using last: Hex\n# scope: tb\n", 0),
        (&["value", "--at", "10t", "--async", "--virtual", "helper = tb.a", "--virtual", "v = helper", "-s", "tb.a", "-s", "v"], "# Snapshot at 10\na                                        = 1\nv                                        = 1\n", "# scope: tb\n", 0),
        (&["value", "--at", "10t", "--async", "--virtual", "helper = tb.a", "--virtual", "v = helper", "-s", "v", "-s", "missing"], "# Snapshot at 10\nv                                        = 1\n", "# WARNING: no signals match 'missing' — filter dropped\n# 1 of 2 -s patterns matched nothing\n# rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`\n", 0),
        (&["value", "--at", "10t", "--async", "--virtual", "helper = tb.a", "--virtual", "v = helper", "-s", "helper"], "# Snapshot at 10\nhelper                                   = 1\n", "", 0),
        (&["find", "tb.a", "rising", "--async"], "10 a 1\n", "# scope: tb\n# 1 matches found\n", 0),
        (&["find", "missing", "rising", "--async"], "", "ERROR: no signals match pattern(s) 'missing' (2 signals in store; try `bwave list` or a broader -s glob); bare names match the end of the full path; use `*name*` to match a substring\n", 2),
        (&["find", "[oops", "rising", "--async"], "", "ERROR: invalid glob pattern '[oops': error parsing glob '[oops': unclosed character class; missing ']'\n", 2),
        (&["find", "*", "rising", "--async"], "10 a 1\n10 b 1\n", "# scope: tb\n# 2 matches found\n", 0),
    ];
    for (args, stdout, stderr, code) in cases {
        let out = Command::new(exe_path())
            .arg(args[0])
            .arg(&fst)
            .args(&args[1..])
            .output()
            .unwrap();
        assert_eq!(out.stdout, stdout.as_bytes(), "{args:?}");
        assert_eq!(out.stderr, stderr.as_bytes(), "{args:?}");
        assert_eq!(out.status.code(), Some(*code), "{args:?}");
    }
}

#[test]
fn issue_1423_json_dropped_and_radix_warnings() {
    let (_dir, fst) = issue_1423_store();
    for command in ["list", "value", "stats"] {
        for missing in ["missing", "missing*"] {
            let mut args = vec![
                command,
                fst.as_str(),
                "-s",
                "tb.a",
                "-s",
                missing,
                "--format",
                "json",
            ];
            if command == "value" {
                args.extend(["--at", "10t"]);
            }
            if command == "find" {
                args.extend(["tb.a", "rising"]);
            }
            if command != "list" {
                args.push("--async");
            }
            let (out, err, code) = run(&args);
            assert_eq!(code, 0, "{err}");
            let json: serde_json::Value = serde_json::from_str(&out).unwrap();
            let mut expected = vec![format!("no signals match '{missing}' — filter dropped")];
            if command != "list" {
                expected.push(ISSUE_4767_ROWS_HINT.to_string());
            }
            assert_eq!(
                json["warnings"],
                serde_json::json!(expected),
                "{command}: {out}"
            );
        }
    }
    for command in ["value", "stats"] {
        let mut args = vec![
            command,
            fst.as_str(),
            "-s",
            "tb.a%b",
            "-s",
            "tb.a%h",
            "--format",
            "json",
            "--async",
        ];
        if command == "value" {
            args.extend(["--at", "10t"]);
        }
        if command == "find" {
            args.extend(["tb.a", "rising"]);
        }
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        let expected = err
            .lines()
            .find_map(|l| l.strip_prefix("# WARNING: "))
            .unwrap();
        assert!(
            json["warnings"]
                .as_array()
                .unwrap()
                .iter()
                .any(|w| w.as_str() == Some(expected)),
            "{command}: {out}"
        );
    }
}

const ISSUE_4767_BARE_HINT: &str =
    "bare names match the end of the full path; use `*name*` to match a substring";
const ISSUE_4767_ROWS_HINT: &str = "rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`";

fn issue_4767_store() -> (tempfile::TempDir, String) {
    let dir = tempfile::tempdir().unwrap();
    let vcd = dir.path().join("input.vcd");
    let fst = dir.path().join("input.fst");
    let text = "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! o_data $end\n$var wire 1 \" r_data $end\n$scope module dut $end\n$var wire 1 # o_data $end\n$upscope $end\n$scope module a $end\n$var wire 1 $ o_data $end\n$upscope $end\n$scope module b $end\n$var wire 1 % o_data $end\n$upscope $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n0\"\n0#\n0$\n0%\n#10\n1!\n1\"\n1#\n1$\n1%\n";
    std::fs::write(&vcd, text.as_bytes()).unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    (dir, fst.to_str().unwrap().to_string())
}

/// Args for each query command that takes `-s`, with the pattern args given.
fn issue_4767_query<'a>(command: &'a str, fst: &'a str, selectors: &[&'a str]) -> Vec<&'a str> {
    let mut args = vec![command, fst];
    match command {
        "value" => args.extend(["--at", "10t"]),
        "signal" | "wave" => args.extend(["-t", "0t:10t"]),
        _ => {}
    }
    for selector in selectors {
        args.extend(["-s", selector]);
    }
    args.push("--async");
    args
}

#[test]
fn issue_4767_total_miss_bare_name_hint() {
    let (_dir, fst) = issue_4767_store();
    for (pattern, hinted) in [("nope", true), ("*nope*", false)] {
        let mut cases = vec![
            issue_4767_query("value", &fst, &[pattern]),
            issue_4767_query("stats", &fst, &[pattern]),
            vec!["find", &fst, pattern, "rising", "--async"],
        ];
        for args in cases.drain(..) {
            let (_, err, code) = run(&args);
            assert_eq!(code, 2, "{args:?}: {err}");
            assert!(
                err.starts_with(&format!("ERROR: no signals match pattern(s) '{pattern}'")),
                "{args:?}: {err}"
            );
            assert_eq!(
                err.matches(ISSUE_4767_BARE_HINT).count(),
                usize::from(hinted),
                "{args:?}: {err}"
            );
        }
    }
}

#[test]
fn issue_4767_partial_miss_rows_hint() {
    let (_dir, fst) = issue_4767_store();
    let dropped = "# WARNING: no signals match 'nope' — filter dropped\n# WARNING: no signals match 'gone' — filter dropped\n# 2 of 3 -s patterns matched nothing\n";
    for command in ["value", "stats"] {
        let args = issue_4767_query(command, &fst, &["tb.r_data", "nope", "gone"]);
        let (_, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        assert!(
            err.starts_with(&format!("{dropped}# {ISSUE_4767_ROWS_HINT}\n")),
            "{command}: {err}"
        );
        assert_eq!(err.matches(ISSUE_4767_ROWS_HINT).count(), 1, "{err}");
        let args = issue_4767_query(command, &fst, &["tb.r_data", "mem[3]"]);
        let (_, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        assert!(!err.contains(ISSUE_4767_ROWS_HINT), "{command}: {err}");
    }
    for command in ["value", "stats", "signal", "wave"] {
        let mut args = issue_4767_query(command, &fst, &["tb.r_data", "nope", "gone"]);
        args.extend(["--format", "json"]);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{command}: {err}");
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(
            json["warnings"],
            serde_json::json!([
                "no signals match 'nope' — filter dropped",
                "no signals match 'gone' — filter dropped",
                ISSUE_4767_ROWS_HINT
            ]),
            "{command}: {out}"
        );
    }
}

#[test]
fn issue_4767_scope_depth_note() {
    let (_dir, fst) = issue_4767_store();
    let note = |pattern: &str| {
        format!(
            "# NOTE: '{pattern}' matches 4 signals in different scopes: tb.o_data, tb.dut.o_data, tb.a.o_data (+1 more); pass the full path to pick one\n"
        )
    };
    let (_, err, code) = run(&issue_4767_query(
        "value",
        &fst,
        &["tb.dut.o_data", "tb.o_data"],
    ));
    assert_eq!(code, 0, "{err}");
    assert!(!err.contains("NOTE"), "{err}");
    for pattern in ["o_data", "o_data[0]"] {
        for command in ["value", "stats"] {
            let (_, err, code) = run(&issue_4767_query(command, &fst, &[pattern]));
            assert_eq!(code, 0, "{err}");
            assert_eq!(err.matches(&note(pattern)).count(), 1, "{command}: {err}");
        }
    }
    for pattern in ["data", "*o_data"] {
        let (_, err, code) = run(&issue_4767_query("value", &fst, &[pattern]));
        assert_eq!(code, 0, "{err}");
        assert!(!err.contains("NOTE"), "{pattern}: {err}");
    }
    let body = note("o_data");
    let body = body.strip_prefix("# NOTE: ").unwrap().trim_end();
    for command in ["value", "signal", "wave"] {
        let mut args = issue_4767_query(command, &fst, &["o_data"]);
        args.extend(["--format", "json"]);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{command}: {err}");
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert!(
            json["warnings"]
                .as_array()
                .unwrap()
                .iter()
                .any(|w| w.as_str() == Some(body)),
            "{command}: {out}"
        );
    }
    let (_, err, code) = run(&["list", &fst, "-s", "o_data"]);
    assert_eq!(code, 0, "{err}");
    assert!(!err.contains("NOTE"), "{err}");
    let (out, _, _) = run(&["list", &fst, "-s", "o_data", "--format", "json"]);
    assert!(!out.contains("different scopes"), "{out}");
}

#[test]
fn issue_4767_skill_drops_pattern_errors() {
    let (out, err, code) = run(&["skill"]);
    assert_eq!(code, 0, "{err}");
    for gone in [
        "Bare-name patterns use suffix-match",
        "— filter dropped",
        "A bare name matches at every scope depth",
    ] {
        assert!(!out.contains(gone), "skill still has {gone:?}");
    }
}

#[test]
fn issue_1423_find_library_child() {
    let Ok(store) = std::env::var("BWAVE_1423_STORE") else {
        return;
    };
    let case = std::env::var("BWAVE_1423_CASE").unwrap();
    let cache = bwave::cache::ColumnCache::load_from_file(std::path::Path::new(&store)).unwrap();
    let mut cfg = bwave::ExtractConfig {
        async_mode: true,
        json_format: std::env::var("BWAVE_1423_TEXT").is_err(),
        explicit_selectors: true,
        patterns: vec!["tb.a".into(), "missing".into()],
        find_pattern: Some(
            if case.starts_with("early") {
                "no_target"
            } else {
                "tb.a"
            }
            .into(),
        ),
        find_value: Some("rising".into()),
        ..Default::default()
    };
    if case == "radix" {
        cfg.patterns = vec!["tb.a".into()];
        cfg.signal_radixes = vec![
            ("tb.a".into(), bwave::format::Radix::Bin),
            ("tb.a".into(), bwave::format::Radix::Hex),
        ];
    }
    if case == "limit" {
        cfg.max_lines = 0;
        cfg.warnings = vec!["inherited query warning".into()];
    }
    if case.contains("virtual") {
        cfg.virtual_defs = vec!["helper = tb.a".into(), "v = helper".into()];
        cfg.patterns = if case.contains("missing") {
            vec!["v".into(), "missing".into()]
        } else {
            vec!["tb.a".into(), "v".into()]
        };
    }
    if case == "empty" {
        cfg.patterns = vec!["missing".into()];
    }
    if case == "all-matching" {
        cfg.patterns = vec!["tb.a".into(), "tb.b".into()];
    }
    if case == "array" {
        cfg.patterns = vec!["tb.a".into(), "mem[56]".into(), "mem[57]".into()];
    }
    if case == "helper-virtual" {
        cfg.patterns = vec!["helper".into()];
    }
    if case.starts_with("early-malformed") {
        cfg.patterns = vec!["[oops".into()];
        cfg.explicit_selectors = case.ends_with("explicit");
    }
    if case.starts_with("stats") {
        bwave::cache::stats_from_cache(&cache, &cfg);
    } else {
        bwave::cache::find_value_from_cache(&cache, &cfg);
    }
    std::process::exit(0);
}

#[test]
fn issue_1423_find_library_warnings() {
    let (_dir, fst) = issue_1423_store();
    for case in [
        "partial",
        "early",
        "radix",
        "virtual-missing",
        "stats-virtual-missing",
        "limit",
    ] {
        let out = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "issue_1423_find_library_child", "--nocapture"])
            .env("BWAVE_1423_STORE", &fst)
            .env("BWAVE_1423_CASE", case)
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(if case == "early" { 2 } else { 0 }));
        let stdout = String::from_utf8(out.stdout).unwrap();
        let begin = stdout.find('{').unwrap();
        let mut deserializer =
            serde_json::Deserializer::from_str(&stdout[begin..]).into_iter::<serde_json::Value>();
        let json = deserializer.next().unwrap().unwrap();
        let warnings = json["warnings"].as_array().unwrap();
        if case == "radix" {
            let stderr = String::from_utf8(out.stderr).unwrap();
            let warning = stderr
                .lines()
                .find_map(|l| l.strip_prefix("# WARNING: "))
                .unwrap();
            assert!(
                warnings.iter().any(|w| w.as_str() == Some(warning)),
                "{json}"
            );
        } else {
            assert!(
                warnings.contains(&serde_json::json!(
                    "no signals match 'missing' — filter dropped"
                )),
                "{json}"
            );
            if case == "limit" {
                assert!(
                    warnings
                        .iter()
                        .any(|w| w.as_str().unwrap().contains("truncated")),
                    "{json}"
                );
                assert!(
                    warnings.contains(&serde_json::json!("inherited query warning")),
                    "{json}"
                );
            }
        }
    }
}

#[test]
fn issue_1423_array_virtual_and_limit_warnings() {
    let (_dir, fst) = issue_1423_store();
    for command in ["list", "value", "stats"] {
        let base = |selectors: &[&'static str]| {
            let mut args = vec![command, fst.as_str(), "--format", "json"];
            if command != "list" {
                args.push("--async");
            }
            if command == "value" {
                args.extend(["--at", "10t"]);
            }
            for selector in selectors {
                args.extend(["-s", selector]);
            }
            args
        };
        let args = base(&["tb.a", "mem[56]", "mem[57]"]);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        let warnings = json["warnings"].as_array().unwrap();
        assert_eq!(warnings.len(), 2, "{out}");
        for (warning, index) in warnings.iter().zip([56, 57]) {
            let warning = warning.as_str().unwrap();
            assert!(
                warning.starts_with(&format!("no signals match 'mem[{index}]' — filter dropped"))
            );
            assert!(warning.contains("indexed element: simulators do not dump"));
            assert!(!warning.contains("# WARNING:"));
        }
        if command != "list" {
            assert_eq!(err.matches("indexed element:").count(), 1);
        }
        let args = base(&["tb.a", "tb.b"]);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(json["warnings"], serde_json::json!([]));
        let mut args = base(&["tb.a", "tb.b", "missing"]);
        args.extend(["--limit", "1"]);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{err}");
        let json: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert!(json["warnings"]
            .as_array()
            .unwrap()
            .iter()
            .any(|w| w.as_str().unwrap().contains("truncated")));
        assert!(json["warnings"]
            .as_array()
            .unwrap()
            .contains(&serde_json::json!(
                "no signals match 'missing' — filter dropped"
            )));
        if command == "value" {
            for selectors in [["tb.a", "v"], ["v", "missing"]] {
                let mut args = base(&selectors);
                args.extend(["--virtual", "helper = tb.a", "--virtual", "v = helper"]);
                let (out, err, code) = run(&args);
                assert_eq!(code, 0, "{err}");
                let json: serde_json::Value = serde_json::from_str(&out).unwrap();
                let expected = if selectors[1] == "missing" {
                    serde_json::json!([
                        "no signals match 'missing' — filter dropped",
                        ISSUE_4767_ROWS_HINT
                    ])
                } else {
                    serde_json::json!([])
                };
                assert_eq!(json["warnings"], expected, "{command}: {out}");
            }
        }
    }
}

#[test]
fn issue_1423_library_text_byte_oracles() {
    let (_dir, fst) = issue_1423_store();
    let cases: &[(&str, &str, &str, i32)] = &[
("partial","\nrunning 1 test\n10 a 1\n","# WARNING: no signals match 'missing' — filter dropped\n# 1 of 2 -s patterns matched nothing\n# rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`\n# scope: tb\n# 1 matches found\n",0),
("early","\nrunning 1 test\n","ERROR: no signals match pattern(s) 'no_target' (2 signals in store; try `bwave list` or a broader -s glob); bare names match the end of the full path; use `*name*` to match a substring\n",2),
("radix","\nrunning 1 test\n10 a 1\n","# WARNING: signal 'tb.a' matched by multiple -s patterns with different radixes ([Bin, Hex]); using last: Hex\n# scope: tb\n# 1 matches found\n",0),
("empty","\nrunning 1 test\n10 tb.a 1\n","# 1 matches found\n",0),
("virtual","\nrunning 1 test\n10 a 1\n","# WARNING: no signals match 'v' — filter dropped\n# 1 of 2 -s patterns matched nothing\n# rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`\n# scope: tb\n# 1 matches found\n",0),
("virtual-missing","\nrunning 1 test\n10 tb.a 1\n","# 1 matches found\n",0),
("stats-virtual","\nrunning 1 test\n# Simulation: 20ns\n# 3 signals analyzed\n\nhelper  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\ntb.a  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\nv  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\n","# WARNING: no signals match 'v' — filter dropped\n# 1 of 2 -s patterns matched nothing\n# rows for these patterns are missing from the result; the signal may never have been dumped — check `bwave list`\n",0),
("stats-virtual-missing","\nrunning 1 test\n# Simulation: 20ns\n# 2 signals analyzed\n\nhelper  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\nv  1-bit;  2 transitions;  2 unique values;\n\nToggle coverage: 100%\nValue coverage: 100%\n\n0: 50% (10ns)\n1: 50% (10ns)\n\n","",0),
    ];
    for (case, stdout, stderr, code) in cases {
        let out = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "issue_1423_find_library_child", "--nocapture"])
            .env("BWAVE_1423_STORE", &fst)
            .env("BWAVE_1423_CASE", case)
            .env("BWAVE_1423_TEXT", "1")
            .output()
            .unwrap();
        assert_eq!(out.stdout, stdout.as_bytes(), "{case}");
        assert_eq!(out.stderr, stderr.as_bytes(), "{case}");
        assert_eq!(out.status.code(), Some(*code), "{case}");
    }
}

#[test]
fn issue_1423_data_and_total_miss_policies() {
    let (_dir, fst) = issue_1423_store();
    for command in ["list", "value", "stats"] {
        let query = |selectors: &[&str]| {
            let mut args = vec![command, fst.as_str(), "--format", "json"];
            if command != "list" {
                args.push("--async");
            }
            if command == "value" {
                args.extend(["--at", "10t"]);
            }
            for selector in selectors {
                args.extend(["-s", selector]);
            }
            let (out, err, code) = run(&args);
            let json: serde_json::Value = serde_json::from_str(&out).unwrap();
            (json, err, code)
        };
        let (matched, _, code) = query(&["tb.a"]);
        assert_eq!(code, 0);
        let (partial, _, code) = query(&["tb.a", "missing"]);
        assert_eq!(code, 0);
        assert_eq!(partial["data"], matched["data"], "{command}");
        let (empty, err, code) = query(&["missing"]);
        assert_eq!(code, if command == "list" { 0 } else { 2 }, "{err}");
        assert!(!empty["warnings"]
            .as_array()
            .unwrap()
            .iter()
            .any(|w| w.as_str().unwrap().contains("filter dropped")));
        if command == "list" {
            assert_eq!(
                empty["warnings"],
                serde_json::json!(["no signals match pattern(s) 'missing'"])
            );
        }
    }
}

#[test]
fn issue_1423_find_json_edges() {
    let (_dir, fst) = issue_1423_store();
    for case in [
        "all-matching",
        "array",
        "empty",
        "helper-virtual",
        "early-malformed",
        "early-malformed-explicit",
    ] {
        let out = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "issue_1423_find_library_child", "--nocapture"])
            .env("BWAVE_1423_STORE", &fst)
            .env("BWAVE_1423_CASE", case)
            .output()
            .unwrap();
        let stdout = String::from_utf8(out.stdout).unwrap();
        let stderr = String::from_utf8(out.stderr).unwrap();
        assert_eq!(
            out.status.code(),
            Some(if case.starts_with("early") { 2 } else { 0 }),
            "{case}: {stderr}"
        );
        if case == "early-malformed-explicit" {
            assert!(!stdout.contains('{'), "{stdout}");
            assert!(stderr.contains("invalid glob pattern '[oops'"), "{stderr}");
            continue;
        }
        let begin = stdout
            .find('{')
            .unwrap_or_else(|| panic!("{case}: missing envelope: {stdout}; {stderr}"));
        let json = serde_json::Deserializer::from_str(&stdout[begin..])
            .into_iter::<serde_json::Value>()
            .next()
            .unwrap()
            .unwrap();
        if case == "array" {
            let warnings = json["warnings"].as_array().unwrap();
            assert_eq!(warnings.len(), 2);
            for (warning, index) in warnings.iter().zip([56, 57]) {
                let warning = warning.as_str().unwrap();
                assert!(warning
                    .starts_with(&format!("no signals match 'mem[{index}]' — filter dropped")));
                assert!(warning.contains("indexed element:"));
            }
        } else if case == "early-malformed" {
            assert_eq!(
                json["warnings"],
                serde_json::json!(["no signals match pattern 'no_target'"])
            );
            assert!(stderr.contains("ERROR: no signals match pattern(s) 'no_target'"));
            assert!(!stderr.contains("invalid glob"));
        } else {
            assert_eq!(json["warnings"], serde_json::json!([]), "{case}: {json}");
            assert_eq!(json["data"]["count"], 1, "{case}: {json}");
        }
    }
}

fn issue_1418_store(scale: &str, ticks: &[u64]) -> (tempfile::TempDir, PathBuf) {
    let dir = tempfile::tempdir().unwrap();
    let vcd = dir.path().join("input.vcd");
    let fst = dir.path().join("store.fst");
    let mut trace = format!("$timescale {scale} $end\n$scope module tb $end\n$var wire 1 ! data $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n");
    for (tick, value) in ticks.iter().zip([1, 0, 1, 0]) {
        trace.push_str(&format!("#{tick}\n{value}!\n"));
    }
    trace.push_str(&format!("#{}\n", ticks[3] + 10000));
    std::fs::write(&vcd, trace).unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    (dir, fst)
}

fn issue_1418_wave(store: &str, options: &[&str], ticks: &[u64], values: &[&str]) {
    let mut args = vec!["wave", store, "-s", "data%b"];
    args.extend_from_slice(options);
    let (out, err, code) = run(&args);
    assert_eq!(code, 0, "{err}");
    assert!(!err.contains("No data in range"), "{err}");
    let rows: Vec<Vec<&str>> = out
        .lines()
        .map(|line| line.split_whitespace().collect())
        .collect();
    let headers = rows
        .iter()
        .find(|row| row.first() == Some(&"time"))
        .expect(&out);
    assert_eq!(
        headers[1..],
        ticks.iter().map(u64::to_string).collect::<Vec<_>>(),
        "{out}"
    );
    let data = rows
        .iter()
        .find(|row| row.first() == Some(&"data"))
        .expect(&out);
    assert_eq!(&data[1..], values, "{out}");
}

#[test]
fn issue_1418_async_ranges_and_cross_command_ticks() {
    for (scale, ticks, windows) in [
        (
            "1ps",
            [1369000, 1369600, 1369601, 1381000],
            ["1360ns:1380ns", "1360000ps:1380000ps", "1360000t:1380000t"],
        ),
        (
            "1ns",
            [1369, 1370, 1371, 1381],
            ["1360ns:1380ns", "1360000ps:1380000ps", "1360t:1380t"],
        ),
    ] {
        let (_dir, fst) = issue_1418_store(scale, &ticks);
        let p = fst.to_str().unwrap();
        for window in windows {
            issue_1418_wave(p, &["--async", "-t", window], &ticks[..3], &["1", "0", "1"]);
            let (out, err, code) = run(&["signal", p, "--async", "-s", "data%b", "-t", window]);
            assert_eq!(code, 0, "{err}");
            let events: Vec<Vec<&str>> = out
                .lines()
                .map(|line| line.split_whitespace().collect())
                .collect();
            let expected: Vec<Vec<String>> = ticks[..3]
                .iter()
                .zip(["1", "0", "1"])
                .map(|(tick, value)| vec![tick.to_string(), "data".into(), value.into()])
                .collect();
            assert_eq!(events, expected, "{out}");
            for (tick, value) in ticks[..3].iter().zip(["1", "0", "1"]) {
                let point = format!("{tick}t");
                let (out, err, code) =
                    run(&["value", p, "--async", "-s", "data%b", "--at", &point]);
                assert_eq!(code, 0, "{err}");
                assert!(
                    out.lines()
                        .any(|line| line.split_whitespace().collect::<Vec<_>>()
                            == ["data", "=", value]),
                    "{out}"
                );
            }
        }
        let tight = format!("{}t:{}t", ticks[0], ticks[2]);
        issue_1418_wave(p, &["--async", "-t", &tight], &ticks[..3], &["1", "0", "1"]);
        let omitted = format!("{}t:", ticks[2]);
        issue_1418_wave(p, &["--async", "-t", &omitted], &ticks[2..], &["1", "0"]);
    }
}

#[test]
fn issue_1418_raw_headers_and_clockless_legacy_bounds() {
    let ticks = [1369000, 1369600, 1369601, 1381000];
    let (_dir, fst) = issue_1418_store("1ps", &ticks);
    let p = fst.to_str().unwrap();
    let all = [0, 1369000, 1369600, 1369601, 1381000];
    issue_1418_wave(p, &["--async"], &all, &["0", "1", "0", "1", "0"]);
    issue_1418_wave(p, &[], &all, &["0", "1", "0", "1", "0"]);
    issue_1418_wave(p, &["-t", "1360c:1380c"], &ticks[..3], &["1", "0", "1"]);
    for window in ["1360ns:1380ns", "1360000t:1380000t"] {
        let (_, _, code) = run(&["wave", p, "-s", "data", "-t", window]);
        assert_eq!(code, 2);
    }
}

#[test]
fn issue_1418_signed_bounds() {
    let (_dir, fst) = issue_1418_store("1ps", &[1369000, 1369600, 1369601, 1381000]);
    let p = fst.to_str().unwrap();
    let (out, err, code) = run(&["wave", p, "--async", "-s", "data", "-t=-2t:-1t"]);
    assert_eq!(code, 0, "{err}");
    assert!(out.is_empty(), "{out}");
    assert!(err.contains("No data in range"), "{err}");
    issue_1418_wave(p, &["--async", "-t=-1t:0t"], &[0], &["0"]);
}

#[test]
fn find_no_match_note_counts_same_tick_writes_and_skips_negative_windows() {
    let body = "#0\n0!\nb0000 #\n0$\n1%\n#5\n1$\n#10\n0$\n#15\n1$\n1!\n0!\n1!\n0!\n#20\n0$\n";
    let (_dir, store) = issue_1100_store(body, "serial");
    let note = |extra: &[&str]| {
        let mut args = vec!["find", store.as_str(), "scalar", "'h1"];
        args.extend_from_slice(extra);
        let (out, err, code) = issue_1100_run(&args);
        assert_eq!(code, 0, "{args:?}: {err}");
        assert!(out.is_empty(), "{out}");
        err.lines()
            .filter(|l| l.starts_with("# NOTE:"))
            .collect::<Vec<_>>()
            .join("\n")
    };
    // Tick 15 writes 1 then 0: the transient 1 is held inside the window.
    let held = note(&["--with-reset", "-t", "2:2"]);
    assert!(held.contains("was held in this window"), "{held}");
    // A window wholly before tick 0 holds nothing, whatever tick 0 holds.
    let (_, err, code) =
        issue_1100_run(&["find", &store, "scalar", "'h0", "--async", "-t=-2t:-1t"]);
    assert_eq!(code, 0, "{err}");
    assert!(
        err.contains("# NOTE: 'h0 was never held in this window"),
        "{err}"
    );
}

#[test]
fn issue_1421_same_tick_samples_zero_window_and_reset_round_trip() {
    for engine in ["serial", "parallel"] {
        let body = "#0\n0!\nb0000 #\n0$\n1%\n#5\n1$\n#10\n0$\n#15\n1$\n1!\n0!\n1!\n0!\n#20\n0$\n#25\n1$\n1!\n0!\n1!\n#30\n0$\n#35\n1$\n#40\n0$\n";
        let (_dir, store) = issue_1100_store(body, engine);
        for command in ["find", "sample", "distance"] {
            let mut flags = vec!["--with-reset"];
            if command == "sample" {
                flags.extend(["-s", "scalar"]);
            }
            let expected = match command {
                "find" => "cycle 3 scalar 1",
                "sample" => "3 scalar 1",
                _ => "",
            };
            assert_eq!(
                issue_1100_query(&store, command, "scalar", "rising", &flags),
                expected
            );
            flags.extend(["-t", "0:0"]);
            assert_eq!(
                issue_1100_query(&store, command, "scalar", "'h1", &flags),
                ""
            );
        }
        assert_eq!(
            issue_1100_query(
                &store,
                "find",
                "scalar",
                "change",
                &["--async", "--with-reset", "--count"]
            ),
            "7"
        );
        for extra in [vec![], vec!["--to", "scalar", "rising"]] {
            let mut args = vec!["distance", &store, "scalar", "rising", "--with-reset"];
            args.extend(extra.iter().copied());
            let (out, err, code) = issue_1100_run(&args);
            assert_eq!(code, 0, "{err}");
            let expected = if extra.is_empty() {
                "# no pairs found (need at least 2 events, found 1)"
            } else {
                "# no pairs found"
            };
            assert!(out.lines().any(|line| line == expected), "{out}");
        }
        for (trigger, expected) in [
            ("change", "15 scalar 0\n25 scalar 1"),
            ("'h1", "25 scalar 1"),
        ] {
            assert_eq!(
                issue_1100_query(
                    &store,
                    "sample",
                    "scalar",
                    trigger,
                    &["--async", "--with-reset", "-s", "scalar"]
                ),
                expected
            );
        }
        for (cycle, value) in [("2c", "0"), ("3c", "1")] {
            let (out, err, code) = issue_1100_run(&[
                "value",
                &store,
                "--with-reset",
                "--at",
                cycle,
                "-s",
                "scalar",
            ]);
            assert_eq!(code, 0, "{err}");
            assert!(out.lines().any(|line| line.starts_with("scalar") && line.ends_with(&format!("= {value}"))), "{out}");
        }
        let reset = ISSUE_1421_TIMELINE
            .replace("1%\n", "0%\n")
            .replace("#21\n", "#21\n1%\n");
        let (_dir, store) = issue_1100_store(&reset, engine);
        for cycle in ["1c", "3c"] {
            let (out, err, code) =
                issue_1100_run(&["value", &store, "--at", cycle, "-s", "scalar"]);
            assert_eq!(code, 0, "{err}");
            assert!(
                out.lines()
                    .any(|line| line.starts_with("scalar") && line.ends_with("= 1")),
                "{out}"
            );
        }
    }
}

/// Minimal valid arguments (after the store path) for every command that
/// takes `--format`, against `small_clocked.vcd`.
const FORMAT_COMMANDS: [(&str, &[&str]); 11] = [
    ("list", &[]),
    ("signal", &[]),
    ("wave", &[]),
    ("value", &["--at", "10"]),
    ("find", &["tb.dut.flag", "rising"]),
    ("sample", &["tb.dut.flag", "rising"]),
    ("diff", &["1c", "3c"]),
    ("distance", &["tb.dut.flag", "rising"]),
    ("stats", &[]),
    ("overview", &[]),
    ("stuck", &[]),
];

/// #3648: a command's `--format` help carries "JSON requests exit 2" exactly
/// when `--format json` really is rejected, and every other command really
/// returns a JSON envelope.
#[test]
fn issue_3648_help_matches_json_support() {
    let store = build_bwave("small_clocked.vcd", "3648-help");
    let p = store.to_str().unwrap();
    for (command, extra) in FORMAT_COMMANDS {
        let mut args = vec![command, p];
        args.extend(extra);
        args.extend(["--format", "json"]);
        let (out, err, code) = run(&args);
        let rejects_json =
            code == 2 && err.contains(&format!("JSON output is not implemented for {command}"));
        if !rejects_json {
            // An unrelated failure must fail the test, not pass it.
            assert_eq!(code, 0, "{command}: {err}");
            let json: serde_json::Value = serde_json::from_str(&out).unwrap();
            assert_eq!(json["command"], command, "{out}");
        }
        for flag in ["-h", "--help"] {
            let (help, _, help_code) = run(&[command, flag]);
            assert_eq!(help_code, 0, "{command} {flag}");
            assert_eq!(
                help.contains("JSON requests exit 2"),
                rejects_json,
                "{command} {flag} help disagrees with JSON behavior: {help}"
            );
            assert!(
                !live_usage(&help).contains("possible values: text, json"),
                "{help}"
            );
        }
    }

    // `list --tree` is the one JSON rejection inside a JSON-capable command.
    let (help, _, _) = run(&["list", "--help"]);
    assert!(
        help.contains("--tree --format json exits with code 2"),
        "{help}"
    );
    let (_, err, code) = run(&["list", p, "--tree", "--format", "json"]);
    assert_eq!(code, 2, "{err}");
    // The hidden scope listing stays out of help.
    assert!(
        !help.contains("--children") && !help.contains("--scope"),
        "{help}"
    );
    let _ = std::fs::remove_file(store);
}

/// #3648: a store that cannot be loaded names the cause and how to rebuild it,
/// in one stderr line, with the existing exit code 1 (cut points: a cut
/// inside the header, a cut after the hierarchy that FST open alone accepts,
/// and an empty file that only FST open rejects).
#[test]
fn issue_3648_truncated_store_names_cause_and_rebuild_hint() {
    let store = build_bwave("small_clocked.vcd", "3648-truncated");
    let bytes = std::fs::read(&store).unwrap();
    // A TempDir removes itself even when an assertion below panics.
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let rebuild = "rebuild it with `bwave build";
    for (label, percent, cause) in [
        ("early", 10, "store is truncated"),
        // Past the hierarchy: FST open alone accepts it (the silent-empty case).
        ("late", 80, "store is truncated"),
        ("empty", 0, "failed to fill whole buffer"),
    ] {
        let cut = dir.join(format!("{label}.fst"));
        std::fs::write(&cut, &bytes[..bytes.len() * percent / 100]).unwrap();
        let p = cut.to_str().unwrap();
        for args in [vec!["list", p], vec!["overview", p], vec!["signal", p]] {
            let (_, err, code) = run(&args);
            assert_eq!(code, 1, "{label} {args:?}: {err}");
            assert_eq!(err.trim_end().lines().count(), 1, "{label}: {err}");
            for needle in ["cannot load waveform store", cause, rebuild] {
                assert!(err.contains(needle), "{label} {args:?}: {err}");
            }
        }
    }

    let missing = dir.join("missing.fst");
    let (_, err, code) = run(&["list", missing.to_str().unwrap()]);
    assert_eq!(code, 1, "{err}");
    assert_eq!(err.trim_end().lines().count(), 1, "{err}");
    assert!(err.contains("build it with `bwave build"), "{err}");

    // Not an FST at all (VCD text saved as .fst): say so, never "truncated".
    let vcd_text = dir.join("text.fst");
    std::fs::write(&vcd_text, b"$date today $end\n$timescale 1ns $end\n").unwrap();
    let (_, err, code) = run(&["list", vcd_text.to_str().unwrap()]);
    assert_eq!(code, 1, "{err}");
    assert!(err.contains("not an FST file"), "{err}");
    assert!(!err.contains("truncated"), "{err}");
    let _ = std::fs::remove_file(store);
}

// -- Query windows outside the trace ----------------------------------

/// The six windowed commands with selectors that work on every fixture;
/// `{}` marks where the store path goes.
const WINDOW_COMMANDS: &[(&str, &[&str])] = &[
    ("signal", &["signal", "{}", "-s", "*"]),
    ("find", &["find", "{}", "*", "'h1"]),
    ("wave", &["wave", "{}", "-s", "*"]),
    ("sample", &["sample", "{}", "*", "rising", "-s", "*"]),
    ("stats", &["stats", "{}"]),
    ("distance", &["distance", "{}", "*", "'h1"]),
];

const ALL: &[&str] = &["signal", "find", "wave", "sample", "stats", "distance"];
const BOUND_FLAGS: &[&str] = &["find", "sample"];
const SYNC_PAST_END: &str = "lies outside the trace: counted cycles are 1..19 \
     (counted after reset), and the trace ends at 200ns";
const SYNC_WITH_RESET_PAST_END: &str = "lies outside the trace: counted cycles are 1..20 \
     (counted from the first clock edge), and the trace ends at 200ns";
const TICK_PAST_END: &str = "lies outside the trace: the trace ends at tick 200 (200ns)";

/// (fixture, commands, window args, flag as typed when a warning is expected).
type WindowRow = (
    usize,
    &'static [&'static str],
    &'static [&'static str],
    Option<&'static str>,
);

fn window_rows() -> Vec<WindowRow> {
    vec![
        (0, ALL, &["-t", "5000:6000"], Some("-t 5000:6000 ")),
        (
            0,
            ALL,
            &["-t", "5000t:6000t", "--async"],
            Some("-t 5000t:6000t "),
        ),
        (1, ALL, &["-t", "5000:6000"], Some("-t 5000:6000 ")),
        (0, ALL, &["-t", "0:999999"], None),
        (0, ALL, &["-t", "0:5"], None),
        (0, ALL, &["-t", "0t:999999t", "--async"], None),
        // Cycle 0 exists after a detected reset, so `-t 0:0` is inside the trace.
        (0, &["signal", "wave"], &["-t", "0:0"], None),
        (
            0,
            &["signal", "wave"],
            &["-t", "0:0", "--with-reset"],
            Some("-t 0:0 "),
        ),
        // `--before 0` ends at cycle 0, which exists after a detected reset.
        (0, BOUND_FLAGS, &["--before", "0"], None),
        (
            0,
            BOUND_FLAGS,
            &["--before", "0", "--with-reset"],
            Some("--before 0 "),
        ),
        (0, BOUND_FLAGS, &["--after", "1000"], Some("--after 1000 ")),
        (1, BOUND_FLAGS, &["--after", "1000"], Some("--after 1000 ")),
        (
            0,
            &["signal"],
            &["--time", "5000:6000"],
            Some("--time 5000:6000 "),
        ),
        (
            2,
            &["signal"],
            &["-t", "60000:70000"],
            Some("-t 60000:70000 "),
        ),
        (2, &["wave"], &["-t", "60000:70000"], None),
    ]
}

/// The warning each row expects: the flag as typed plus the trace's extent.
fn window_expected(fixture: usize, window: &[&str], flag: &str) -> String {
    let extent = match (fixture, window.contains(&"--async")) {
        (0, false) if window.contains(&"--with-reset") => SYNC_WITH_RESET_PAST_END,
        (0, false) => SYNC_PAST_END,
        (2, _) => "lies outside the trace: the trace ends at tick 52962 (529620ns)",
        _ => TICK_PAST_END,
    };
    format!("{flag}{extent}")
}

#[test]
fn window_outside_trace_warning_by_command_and_mode() {
    let stores = [
        build_bwave("test_basic.vcd", "window_outside"),
        build_bwave("test_no_clock.vcd", "window_outside"),
        build_bwave("medium_async.vcd", "window_outside"),
    ];
    for (fixture, commands, window, flag) in window_rows() {
        let store = stores[fixture].to_str().unwrap();
        for (name, template) in WINDOW_COMMANDS.iter().filter(|(n, _)| commands.contains(n)) {
            let mut args: Vec<&str> = template
                .iter()
                .map(|a| if *a == "{}" { store } else { *a })
                .collect();
            args.extend_from_slice(window);
            let (_, stderr, code) = run(&args);
            let context = format!("{name} {window:?} on fixture {fixture}: {stderr}");
            assert_eq!(code, 0, "{context}");
            match &flag {
                Some(flag) => {
                    let want = format!("# WARNING: {}", window_expected(fixture, window, flag));
                    assert_eq!(stderr.lines().next(), Some(want.as_str()), "{context}");
                    assert_eq!(stderr.matches("outside the trace").count(), 1, "{context}");
                    if *name == "signal" && window.contains(&"--async") {
                        assert!(
                            stderr.contains(
                                "# no transitions in range — showing held values at time 5000"
                            ),
                            "{context}"
                        );
                    }
                }
                None => assert!(!stderr.contains("outside the trace"), "{context}"),
            }
        }
    }
}

#[test]
fn window_outside_trace_warning_in_json_envelope() {
    let store = build_bwave("test_basic.vcd", "window_outside_json");
    let want = format!("-t 5000:6000 {SYNC_PAST_END}");
    for (name, template) in WINDOW_COMMANDS.iter().filter(|(n, _)| *n != "sample") {
        let mut args: Vec<&str> = template
            .iter()
            .map(|a| {
                if *a == "{}" {
                    store.to_str().unwrap()
                } else {
                    *a
                }
            })
            .collect();
        args.extend_from_slice(&["-t", "5000:6000", "--format", "json"]);
        let (stdout, stderr, code) = run(&args);
        assert_eq!(code, 0, "{name}: {stderr}");
        let json: serde_json::Value = serde_json::from_str(&stdout)
            .unwrap_or_else(|error| panic!("{name} stdout is not JSON ({error}): {stdout:?}"));
        assert_eq!(json["warnings"], serde_json::json!([want]), "{name}");
        assert!(!stderr.contains("outside the trace"), "{name}: {stderr}");
    }
}

#[test]
fn window_outside_trace_warning_names_typed_flag_beside_option_like_store_name() {
    let store = build_bwave("test_basic.vcd", "window_outside_name");
    let dir = tempfile::tempdir().unwrap();
    std::fs::copy(&store, dir.path().join("--time=trace.fst")).unwrap();
    let out = Command::new(exe_path())
        .current_dir(dir.path())
        .args([
            "signal",
            "-s",
            "*",
            "-t",
            "5000:6000",
            "--",
            "--time=trace.fst",
        ])
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(out.status.success(), "{stderr}");
    let want = format!("# WARNING: -t 5000:6000 {SYNC_PAST_END}");
    assert_eq!(stderr.lines().next(), Some(want.as_str()), "{stderr}");
}

// -- Issue 4703: one validating Verilog-literal parser ---------------

fn issue_4703_store(label: &str) -> (PathBuf, PathBuf) {
    let dir = std::env::temp_dir().join(format!("bwave-4703-{}-{label}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let vcd = dir.join("input.vcd");
    let fst = dir.join("input.fst");
    std::fs::write(&vcd, "$timescale 1ns $end\n$scope module tb $end\n$var wire 8 ! data $end\n$var wire 8 \" hi $end\n$var wire 8 # lo $end\n$upscope $end\n$enddefinitions $end\n#0\nb00001111 !\nb11111111 \"\nb11110000 #\n#10\nb11111111 !\n#20\nb11110000 !\n#30\nb0000001x !\n#40\nbzzzzzzzz !\n#50\n").unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    (dir, fst)
}

/// Every command that takes a value literal, with `lit` as that literal.
fn issue_4703_runs(p: &str, lit: &str) -> Vec<(&'static str, (String, String, i32))> {
    let def = format!("v = *data == {lit}");
    vec![
        ("find", run(&["find", p, "data", lit, "--async", "--first"])),
        ("sample", run(&["sample", p, "data", lit, "--async"])),
        (
            "distance",
            run(&["distance", p, "data", lit, "--to", "data", "'hF", "--async"]),
        ),
        (
            "distance --to",
            run(&["distance", p, "data", "'hF", "--to", "data", lit, "--async"]),
        ),
        ("stuck", run(&["stuck", p, lit, "--async"])),
        (
            "--virtual",
            run(&[
                "find",
                p,
                "v",
                "'h1",
                "--virtual",
                &def,
                "--async",
                "--first",
            ]),
        ),
    ]
}

#[test]
fn issue_4703_malformed_literals_exit_2_naming_the_literal() {
    let (dir, fst) = issue_4703_store("malformed");
    let p = fst.to_str().unwrap();
    for lit in ["'h F", "'hF'd15", "'hG", "'d1x"] {
        for (name, (_, err, code)) in issue_4703_runs(p, lit) {
            assert_eq!(code, 2, "{name} {lit}: {err}");
            assert!(
                err.contains(&format!("invalid Verilog literal '{lit}'")),
                "{name} {lit}: {err}"
            );
        }
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_4703_valid_literals_match() {
    let (dir, fst) = issue_4703_store("valid");
    let p = fst.to_str().unwrap();
    for (lit, time) in [
        ("'hF", "0"),
        ("'hff", "10"),
        ("8'd255", "10"),
        ("255", "10"),
        ("'hx", "30"),
        ("'h1x", "30"),
        ("'bx", "30"),
        ("'b1x", "30"),
        ("'dx", "30"),
        ("8'b0000001x", "30"),
        ("'dz", "40"),
    ] {
        let (out, err, code) = run(&["find", p, "data", lit, "--async", "--first"]);
        assert_eq!(code, 0, "{lit}: {err}");
        assert!(
            out.starts_with(&format!("{time} data ")),
            "{lit}: expected a first match at {time}, got {out}"
        );
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_4703_underscores_are_ignored_in_every_command() {
    let (dir, fst) = issue_4703_store("underscores");
    let p = fst.to_str().unwrap();
    for (with, without, time, stuck) in [
        ("'hF_F", "'hFF", "10", "hi  8-bit  stuck at FF"),
        (
            "8'b1111_0000",
            "8'b11110000",
            "20",
            "lo  8-bit  stuck at F0",
        ),
    ] {
        let plain = issue_4703_runs(p, without);
        for ((name, (out, err, code)), (_, (expected, _, _))) in
            issue_4703_runs(p, with).into_iter().zip(plain)
        {
            assert_eq!(code, 0, "{name} {with}: {err}");
            assert_eq!(out, expected, "{name} {with}");
            if name == "find" {
                assert!(out.starts_with(&format!("{time} data ")), "{with}: {out}");
            }
            if name == "stuck" {
                assert!(out.contains(stuck), "{with}: {out}");
            }
        }
    }
    std::fs::remove_dir_all(dir).unwrap();
}

// -- Issue 4698: warn on value literals that cannot fit ---------------

/// Warnings of a `--format json` run (exit 0), plus its stdout.
fn issue_4698_json(args: &[&str]) -> (serde_json::Value, Vec<String>) {
    let mut full = args.to_vec();
    full.extend(["--format", "json"]);
    let (out, err, code) = run(&full);
    assert_eq!(code, 0, "{args:?}: {err}");
    let json: serde_json::Value = serde_json::from_str(&out).unwrap();
    let warnings = json["warnings"]
        .as_array()
        .unwrap()
        .iter()
        .map(|w| w.as_str().unwrap().to_string())
        .collect();
    (json, warnings)
}

#[test]
fn issue_4698_oversized_literals_warn_in_every_command() {
    let (dir, fst) = issue_4703_store("4698-every");
    let p = fst.to_str().unwrap();
    for (lit, both) in [("8'd300", true), ("'h1FF", false)] {
        let expected = if both {
            format!(
                "{lit} needs 9 bits, more than its 8-bit width, and never matches tb.data (8-bit)"
            )
        } else {
            format!("{lit} needs 9 bits and never matches tb.data (8-bit)")
        };
        for (name, (_, err, code)) in issue_4703_runs(p, lit) {
            assert_eq!(code, 0, "{name} {lit}: {err}");
            let lead = if name == "--virtual" {
                format!(
                    "# WARNING: virtual 'v': tb.data == {lit} never matches: {lit} needs 9 bits"
                )
            } else {
                format!("# WARNING: {lit} needs 9 bits")
            };
            assert!(err.contains(&lead), "{name} {lit}: {err}");
            assert!(
                err.lines()
                    .filter(|line| line.starts_with("# WARNING"))
                    .all(|line| !line.contains("12C")),
                "{name} {lit}: {err}"
            );
        }
        let (_, find) = issue_4698_json(&["find", p, "data", lit, "--async"]);
        assert_eq!(find, vec![expected.clone()]);
        let (_, dist) =
            issue_4698_json(&["distance", p, "data", lit, "--to", "data", "'hF", "--async"]);
        assert!(dist.contains(&expected), "{dist:?}");
        let def = format!("v = *data == {lit}");
        let (_, virt) = issue_4698_json(&["find", p, "v", "'h1", "--virtual", &def, "--async"]);
        let virt = without_never_held_notes(virt);
        assert_eq!(virt.len(), 1, "{virt:?}");
        assert!(
            virt[0].starts_with(&format!(
                "virtual 'v': tb.data == {lit} never matches: {lit} needs 9 bits"
            )),
            "{virt:?}"
        );
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_4698_literal_over_its_own_prefix_warns_and_still_matches() {
    let (dir, fst) = issue_4703_store("4698-prefix");
    let p = fst.to_str().unwrap();
    let expected = "1'd255 needs 8 bits, more than its 1-bit width; it is compared untruncated";
    let (json, warnings) = issue_4698_json(&["find", p, "hi", "1'd255", "--async", "--count"]);
    assert_eq!(json["data"]["count"], 1, "{json}");
    assert_eq!(warnings, vec![expected.to_string()]);
    let (json, warnings) = issue_4698_json(&[
        "find",
        p,
        "v",
        "'h1",
        "--virtual",
        "v = *hi == 1'd255",
        "--async",
        "--count",
    ]);
    assert_eq!(json["data"]["count"], 1, "{json}");
    assert_eq!(warnings, vec![format!("virtual 'v': {expected}")]);
    std::fs::remove_dir_all(dir).unwrap();
}

/// The literal-width warnings are asserted here, not the #4748 no-match note.
fn without_never_held_notes(warnings: Vec<String>) -> Vec<String> {
    let note = |w: &String| w.ends_with(" was never held in this window");
    warnings.into_iter().filter(|w| !note(w)).collect()
}

#[test]
fn issue_4698_one_warning_lists_only_signals_the_literal_cannot_fit() {
    let fst = build_bwave("small_clocked.vcd", "4698_multi");
    let p = fst.to_str().unwrap();
    let (_, warnings) = issue_4698_json(&["find", p, "*a*", "'h1F"]);
    assert_eq!(
        without_never_held_notes(warnings),
        vec!["'h1F needs 5 bits and never matches tb.dut.enable (1-bit), tb.dut.flag (1-bit), tb.dut.state[3:0] (4-bit)".to_string()]
    );
    let _ = std::fs::remove_file(fst);

    let (dir, fst) = issue_4703_store("4698-multi");
    let p = fst.to_str().unwrap();
    let (_, warnings) =
        issue_4698_json(&["find", p, "v", "'h1FF", "--virtual", "v = *data", "--async"]);
    assert_eq!(
        warnings,
        vec!["'h1FF needs 9 bits and never matches v (1-bit)".to_string()]
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_4698_virtual_comparison_with_oversized_literal_states_its_result() {
    let (dir, fst) = issue_4703_store("4698-virtual");
    let p = fst.to_str().unwrap();
    let base = "needs 9 bits and tb.data is 8-bit";
    for (op, claim, ones, zeros) in [
        ("==", "never matches", 0, 1),
        ("!=", "is always true", 1, 0),
        (">", "is always false", 0, 1),
        (">=", "is always false", 0, 1),
        (
            "<",
            "is always true, except while tb.data has X or Z bits",
            1,
            1,
        ),
        (
            "<=",
            "is always true, except while tb.data has X or Z bits",
            1,
            1,
        ),
    ] {
        let def = format!("v = *data {op} 'h1FF");
        let expected = format!("virtual 'v': tb.data {op} 'h1FF {claim}: 'h1FF {base}");
        for (value, count) in [("'h1", ones), ("'h0", zeros)] {
            let (json, warnings) = issue_4698_json(&[
                "find",
                p,
                "v",
                value,
                "--virtual",
                &def,
                "--async",
                "--count",
            ]);
            let warnings = without_never_held_notes(warnings);
            assert_eq!(warnings, vec![expected.clone()], "{op}");
            assert_eq!(json["data"]["count"], count, "{op} {value}: {json}");
        }
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn issue_4698_wide_prefix_literal_that_fits_matches_without_warning() {
    let fst = build_bwave("small_clocked.vcd", "4698_fits");
    let p = fst.to_str().unwrap();
    let (json, warnings) = issue_4698_json(&["find", p, "flag", "8'd1", "--count"]);
    assert_eq!(json["data"]["count"], 22, "{json}");
    assert!(warnings.iter().all(|w| !w.contains("8'd1")), "{warnings:?}");
    let _ = std::fs::remove_file(fst);
}

#[test]
fn issue_4698_hex_literal_of_ones_and_zeros_compares_as_hex() {
    let fst = build_bwave("small_clocked.vcd", "4698_hex");
    let p = fst.to_str().unwrap();
    let (json, warnings) = issue_4698_json(&["find", p, "addr", "'h100", "--count"]);
    assert_eq!(json["data"]["count"], 0, "{json}");
    assert_eq!(
        warnings,
        vec!["'h100 needs 9 bits and never matches tb.dut.addr[7:0] (8-bit)".to_string()]
    );
    let _ = std::fs::remove_file(fst);
}

#[test]
fn issue_4705_wave_help_time_is_optional() {
    let (help, _, code) = run(&["wave", "--help"]);
    assert_eq!(code, 0);
    let option = help
        .split("-t, --time <TIME>")
        .nth(1)
        .and_then(|rest| rest.lines().nth(1))
        .expect("wave --help lists -t");
    assert!(!option.contains("required"), "{option}");
    assert!(option.contains("Optional"), "{option}");
}

#[test]
fn issue_4705_value_past_end_names_at_and_the_typed_time() {
    let fst = build_bwave("test_basic.vcd", "issue4705");
    let p = fst.to_str().unwrap();
    let range = "In sync mode, --at selects a clock cycle (0..19). \
                 Simulation time range: 15ns..200ns";
    let rows: [(&[&str], &str, Option<String>); 5] = [
        (
            &["--at", "30"],
            "30",
            Some(format!("did you mean --at 30t --async? {range}")),
        ),
        (&["--at", "500"], "500", Some(range.to_string())),
        (&["--at", "5000c"], "5000c", Some(range.to_string())),
        (&["--at", "5000ns"], "5000ns", Some(range.to_string())),
        (&["--at", "500ns", "--async"], "500ns", None),
    ];
    for (extra, typed, hint) in rows {
        let mut args = vec!["value", p, "-s", "*"];
        args.extend(extra);
        let (_, err, code) = run(&args);
        assert_eq!(code, 2, "{err}");
        let error = format!("ERROR: value time {typed} is beyond simulation range");
        assert!(err.lines().any(|line| line == error), "{err}");
        let hints: Vec<&str> = err.lines().filter(|l| l.starts_with("HINT:")).collect();
        match hint {
            Some(text) => assert_eq!(hints, [format!("HINT: {text}")], "{err}"),
            None => assert!(hints.is_empty(), "{err}"),
        }
        assert!(!err.contains("--at-time"), "{err}");
    }
    let (out, err, code) = run(&["value", p, "--at", "30t", "--async", "-s", "*"]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("# Snapshot at 30"), "{out}");
    let _ = std::fs::remove_file(fst);
}

#[test]
fn issue_4764_stats_cycle_window_matches_wave() {
    let fst = build_bwave("small_clocked.vcd", "4764-stats-window");
    let p = fst.to_str().unwrap();
    let query = |command: &str, window: &[&str], extra: &[&str]| {
        let mut args = vec![command, p, "-s", "state"];
        args.extend(window);
        args.extend(extra);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{command} {window:?}: {err}");
        out
    };
    let json = |command: &str, window: &[&str]| -> serde_json::Value {
        serde_json::from_str(&query(command, window, &["--format", "json"])).unwrap()
    };
    for (window, shown) in [
        (&["-t", "0:10"][..], 11),
        (&["-t", "3:10"], 8),
        (&["--with-reset", "-t", "0:10"], 10),
        (&[], 49),
    ] {
        let wave = json("wave", window);
        assert_eq!(
            wave["data"]["columns"].as_array().unwrap().len(),
            shown,
            "{window:?}"
        );
        let stats = json("stats", window);
        let signal = &stats["data"]["signals"][0];
        let sampled: u64 = [
            "time_in_state_clocked_cycles",
            "time_in_state_stopped_cycles",
        ]
        .iter()
        .flat_map(|key| signal[key].as_object().unwrap().values())
        .map(|n| n.as_u64().unwrap())
        .sum();
        assert_eq!(stats["data"]["total_cycles"], shown, "{window:?}");
        assert_eq!(sampled, shown as u64, "{window:?}");
        let text = query("stats", window, &[]);
        assert!(
            text.contains(&format!(", {shown} cycles (")),
            "{window:?}: {text}"
        );
        let text_sampled: u64 = text
            .lines()
            .filter_map(|line| line.split_once("% (")?.1.strip_suffix(" stopped cycles)"))
            .flat_map(|counts| counts.split(" clocked, "))
            .map(|n| n.parse::<u64>().unwrap())
            .sum();
        assert_eq!(text_sampled, shown as u64, "{window:?}: {text}");
    }
    // value_hist counts held runs: 'h0 holds all four cycles as one run.
    let stats = json("stats", &["--with-reset", "-t", "0:4"]);
    let signal = &stats["data"]["signals"][0];
    assert_eq!(signal["value_hist"], serde_json::json!({"'h0": 1}));
    assert_eq!(
        signal["time_in_state_clocked_cycles"],
        serde_json::json!({"'h0": 4})
    );
    // Cycle 0 reads before the reset tick: wave's column 0 for clk is 0, cycle 1 is 1.
    let args = ["stats", p, "-s", "clk", "-t", "0:4", "--format", "json"];
    let (out, err, code) = run(&args);
    assert_eq!(code, 0, "{err}");
    let stats: serde_json::Value = serde_json::from_str(&out).unwrap();
    assert_eq!(
        stats["data"]["signals"][0]["time_in_state_clocked_cycles"],
        serde_json::json!({"'h0": 1, "'h1": 4})
    );
    let _ = std::fs::remove_file(fst);
}

fn fractional_clock_store(half_period: u64) -> (tempfile::TempDir, String) {
    let dir = tempfile::tempdir().unwrap();
    let vcd = dir.path().join("frac.vcd");
    let fst = dir.path().join("frac.fst");
    let mut text = String::from("$timescale 1ps $end\n$scope module tb $end\n$var wire 1 ! clk $end\n$var wire 1 \" d $end\n$var wire 1 # k $end\n$var wire 1 $ rst_n $end\n$upscope $end\n$enddefinitions $end\n");
    text.push_str("#0\n0!\n0\"\n0#\n0$\n#500\n1$\n");
    let mut last = 500;
    for i in 0..40u64 {
        let t = (i + 1) * half_period;
        text.push_str(&format!("#{t}\n{}!\n", (i + 1) % 2));
        if i == 12 {
            text.push_str("1\"\n");
        }
        last = t;
    }
    text.push_str(&format!("#{}\n", last + 100));
    std::fs::write(&vcd, text).unwrap();
    let (_, err, code) = run(&["build", vcd.to_str().unwrap(), "-o", fst.to_str().unwrap()]);
    assert_eq!(code, 0, "{err}");
    (dir, fst.to_str().unwrap().to_string())
}

#[test]
fn tick_times_keep_fractional_nanoseconds() {
    let (_dir, fst) = fractional_clock_store(3200);
    // (args, read stderr, expected substring) on a 1ps store with a 6400-tick clock.
    let cases: &[(&[&str], bool, &str)] = &[
        (
            &["signal", "-s", "tb.d", "--clock", "tb.clk"],
            true,
            "# sync: period=6.4ns",
        ),
        (
            &["stats", "-s", "tb.d"],
            false,
            "# Simulation: 127.6ns, 21 cycles (6.4ns period)",
        ),
        (
            &["stats", "-s", "tb.d", "--async"],
            false,
            "# Simulation: 128.1ns",
        ),
        (&["stats", "-s", "tb.d", "--async"], false, "(86.5ns)"),
        (&["stuck", "--async"], false, "(100%, 128.1ns)"),
        (
            &["value", "-s", "tb.d", "--at", "999"],
            true,
            "Simulation time range: 0.5ns..128.1ns",
        ),
        (
            &["signal", "-s", "tb.d", "-t", "500:600"],
            true,
            "the trace ends at 128.1ns",
        ),
        (
            &["signal", "-s", "tb.d", "--async", "-t", "999999t:9999999t"],
            true,
            "the trace ends at tick 128100 (128.1ns)",
        ),
    ];
    for (args, use_err, expected) in cases {
        let mut full: Vec<&str> = vec![args[0], &fst];
        full.extend_from_slice(&args[1..]);
        let (out, err, _) = run(&full);
        let text = if *use_err { &err } else { &out };
        assert!(
            text.contains(expected),
            "{args:?}: want {expected:?}\nstdout: {out}\nstderr: {err}"
        );
    }
    let (_dir, fst) = fractional_clock_store(5000);
    let (_, err, _) = run(&["signal", &fst, "-s", "tb.d"]);
    assert!(err.lines().any(|l| l == "# sync: period=10ns"), "{err}");
}

#[test]
fn every_virtual_capable_command_evaluates_star_and_bare_composition_identically() {
    let bwave = build_bwave("test_basic.vcd", "star_bare_virtual_all_cmds");
    let bp = bwave.to_string_lossy().to_string();
    let commands: &[(&str, &[&str])] = &[
        ("wave", &["-s", "hi"]),
        ("find", &["hi", "'h1", "--with-reset"]),
        ("sample", &["hi", "rising", "--with-reset", "-s", "hi"]),
        ("distance", &["hi", "'h1", "--with-reset"]),
        ("value", &["--at", "9", "--with-reset", "-s", "hi"]),
    ];
    for (cmd, extra) in commands {
        let mut star_args = vec![
            *cmd,
            &bp,
            "--virtual",
            "helper = *data > 'd5",
            "--virtual",
            "hi = *helper & *rstn",
        ];
        star_args.extend_from_slice(extra);
        let mut bare_args = vec![
            *cmd,
            &bp,
            "--virtual",
            "helper = *data > 'd5",
            "--virtual",
            "hi = helper & *rstn",
        ];
        bare_args.extend_from_slice(extra);
        let (s_out, s_err, s_code) = run(&star_args);
        let (b_out, b_err, b_code) = run(&bare_args);
        assert_eq!(b_code, 0, "{cmd} bare failed: {b_err}");
        assert_eq!(s_code, 0, "{cmd} star failed: {s_err}");
        assert!(!s_out.is_empty(), "{cmd} emitted empty stdout");
        assert_eq!(
            s_out, b_out,
            "{cmd} stdout differed between *helper and helper"
        );
        assert_eq!(
            s_err, b_err,
            "{cmd} stderr differed between *helper and helper"
        );
    }
    let _ = std::fs::remove_file(&bwave);
}
