//! CLI tests for the one reset rule and the reset report (issue #4696): the
//! `# reset:` header on sync text output and `overview`, the JSON `reset`
//! object, `--reset` validation, and the `find` no-match line and its notes.

use std::collections::BTreeMap;
use std::process::{Command, Stdio};

use serde_json::{json, Value};

fn run(args: &[&str]) -> (String, String, i32) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_bwave"))
        .args(args)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    while child.try_wait().unwrap().is_none() {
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

/// Build a store whose clock `tb.clk` is 0 at tick 0 and rises at 5, 15, 25,
/// ... through `end` (period 10). `vars` are `(name, width)`; a name starting
/// with `dut.` lives in the nested scope `tb.dut`. `events` are
/// `(tick, "<value> <name>")`.
fn store(vars: &[(&str, u32)], events: &[(u64, &str)], end: u64) -> (tempfile::TempDir, String) {
    let id = |name: &str| -> char {
        let at = vars.iter().position(|(n, _)| *n == name).unwrap();
        char::from(b'"' + at as u8)
    };
    let mut vcd = String::from("$timescale 1ns $end\n$scope module tb $end\n");
    vcd.push_str("$var wire 1 ! clk $end\n");
    for (i, (name, width)) in vars.iter().enumerate() {
        if !name.starts_with("dut.") {
            let c = char::from(b'"' + i as u8);
            vcd.push_str(&format!("$var wire {width} {c} {name} $end\n"));
        }
    }
    vcd.push_str("$scope module dut $end\n");
    for (i, (name, width)) in vars.iter().enumerate() {
        if let Some(leaf) = name.strip_prefix("dut.") {
            let c = char::from(b'"' + i as u8);
            vcd.push_str(&format!("$var wire {width} {c} {leaf} $end\n"));
        }
    }
    vcd.push_str("$upscope $end\n$upscope $end\n$enddefinitions $end\n");
    let mut changes: BTreeMap<u64, Vec<String>> = BTreeMap::new();
    for tick in (0..=end).step_by(5) {
        if tick == 0 || tick % 10 == 0 {
            changes.entry(tick).or_default().push("0!".into());
        } else {
            changes.entry(tick).or_default().push("1!".into());
        }
    }
    for (tick, event) in events {
        let (value, name) = event.split_once(' ').unwrap();
        let value = if value.starts_with('b') {
            format!("{value} ")
        } else {
            value.to_string()
        };
        changes
            .entry(*tick)
            .or_default()
            .push(format!("{value}{}", id(name)));
    }
    for (tick, lines) in changes {
        vcd.push_str(&format!("#{tick}\n{}\n", lines.join("\n")));
    }
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("source.vcd");
    let fst = dir.path().join("source.fst");
    std::fs::write(&source, vcd).unwrap();
    let (_, err, code) = run(&[
        "build",
        source.to_str().unwrap(),
        "-o",
        fst.to_str().unwrap(),
    ]);
    assert_eq!(code, 0, "{err}");
    (dir, fst.to_str().unwrap().to_string())
}

/// Active-low `rst_n` low at 0 and high at 25: deasserts at tick 25, two
/// cycles after the first rise at 5. `flag` pulses high at 12.
fn auto_store() -> (tempfile::TempDir, String) {
    store(
        &[("rst_n", 1), ("flag", 1)],
        &[
            (0, "0 rst_n"),
            (0, "0 flag"),
            (12, "1 flag"),
            (18, "0 flag"),
            (25, "1 rst_n"),
        ],
        100,
    )
}

fn reset_lines(text: &str) -> Vec<&str> {
    text.lines().filter(|l| l.starts_with("# reset:")).collect()
}

fn json_of(args: &[&str]) -> Value {
    let (out, err, code) = run(args);
    assert_eq!(code, 0, "{args:?}: {err}");
    serde_json::from_str(&out).unwrap()
}

const AUTO_LINE: &str = "# reset: tb.rst_n (active-low by name, auto) deasserts @ 25ns; 2 cycles skipped (--with-reset to include)";

#[test]
fn reset_option_drives_store_boundary_and_queries() {
    // `a_rst` (auto pick) deasserts at 12, off the clock; `b_rst` deasserts at
    // 25, on a clock rise. `clk_aux` is declared before the selected clock and
    // rises only at 25.
    let both = store(
        &[("clk_aux", 1), ("a_rst", 1), ("b_rst", 1), ("data", 1)],
        &[
            (0, "0 clk_aux"),
            (0, "1 a_rst"),
            (0, "1 b_rst"),
            (0, "0 data"),
            (12, "0 a_rst"),
            (20, "1 data"),
            (25, "0 b_rst"),
            (25, "1 clk_aux"),
            (30, "0 clk_aux"),
        ],
        100,
    );
    let only_b = store(
        &[("clk_aux", 1), ("b_rst", 1), ("data", 1)],
        &[
            (0, "0 clk_aux"),
            (0, "1 b_rst"),
            (0, "0 data"),
            (20, "1 data"),
            (25, "0 b_rst"),
            (25, "1 clk_aux"),
            (30, "0 clk_aux"),
        ],
        100,
    );
    let transitions = |store: &str, extra: &[&str]| -> Vec<(String, u64)> {
        let mut args = vec!["stats", store, "-s", "clk*", "--format", "json"];
        args.extend_from_slice(extra);
        json_of(&args)["data"]["signals"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| {
                (
                    s["name"].as_str().unwrap().to_string(),
                    s["transitions"].as_u64().unwrap(),
                )
            })
            .collect()
    };
    let chosen = transitions(&both.1, &["--reset", "tb.b_rst"]);
    assert_eq!(chosen, transitions(&only_b.1, &[]));
    assert_eq!(chosen.iter().find(|(n, _)| n == "tb.clk_aux").unwrap().1, 2);

    let (_, err, code) = run(&["find", &both.1, "data", "'b1", "--reset", "tb.b_rst"]);
    assert_eq!(code, 0, "{err}");
    assert_eq!(
        reset_lines(&err),
        [
            "# reset: tb.b_rst (active-high by name, --reset) deasserts @ 25ns; 2 cycles skipped (--with-reset to include)"
        ]
    );
}

#[test]
fn reset_names_are_auto_detected() {
    for (name, signal) in [("reset", "tb.reset"), ("dut.reset", "tb.dut.reset")] {
        let (_dir, path) = store(
            &[(name, 1)],
            &[(0, &format!("1 {name}")), (22, &format!("0 {name}"))],
            100,
        );
        let json = json_of(&["overview", &path, "--format", "json"]);
        assert_eq!(json["reset"]["signal"], signal);
        assert_eq!(json["reset"]["deassert_tick"], 22);
        let (_, err, code) = run(&["signal", &path, "-s", "clk"]);
        assert_eq!(code, 0, "{err}");
        assert_eq!(
            reset_lines(&err),
            [format!(
                "# reset: {signal} (active-high by name, auto) deasserts @ 22ns; 2 cycles skipped (--with-reset to include)"
            )]
        );
    }
}

/// A store with `rst_sig` driven by `rst`, plus the shared `flag` and
/// `gclk` (a clock with no edges from 56 to 94) signals.
fn pulse_store(rst_sig: &str, rst: &[(u64, &str)]) -> (tempfile::TempDir, String) {
    let mut events: Vec<(u64, String)> = vec![
        (0, "0 flag".into()),
        (12, "1 flag".into()),
        (18, "0 flag".into()),
    ];
    for tick in (5..=100).step_by(5).filter(|t| *t <= 55 || *t >= 95) {
        let value = if tick % 10 == 5 { 1 } else { 0 };
        events.push((tick, format!("{value} gclk")));
    }
    for (tick, value) in rst {
        events.push((*tick, format!("{value} {rst_sig}")));
    }
    let events: Vec<(u64, &str)> = events.iter().map(|(t, e)| (*t, e.as_str())).collect();
    store(&[(rst_sig, 1), ("flag", 1), ("gclk", 1)], &events, 100)
}

#[test]
fn reset_pulse_from_inactive_deasserts_where_it_ends() {
    // `asserted` is the reference: asserted from tick 0, deasserted at 25.
    let (_a, asserted) = pulse_store("rst", &[(0, "1"), (25, "0")]);
    let (_p, pulse) = pulse_store("rst", &[(0, "0"), (7, "1"), (25, "0")]);
    let (_n, pulse_n) = pulse_store("rst_n", &[(0, "1"), (7, "0"), (25, "1")]);
    let (_t, twice) = pulse_store(
        "rst",
        &[(0, "0"), (7, "1"), (25, "0"), (60, "1"), (70, "0")],
    );
    let commands: [&[&str]; 4] = [
        &["signal", "-s", "flag"],
        &["signal", "-s", "flag", "-t", "2c:4c"],
        &["stats", "-s", "flag"],
        &["value", "--async", "--at", "2c", "-s", "flag"],
    ];
    let body = |text: &str| -> String {
        text.lines()
            .filter(|l| !l.starts_with("# reset:"))
            .collect::<Vec<_>>()
            .join("\n")
    };
    let sources: [(&str, &str, &[&str], &str, &str); 4] = [
        ("pulse", &pulse, &[], "tb.rst", "active-high"),
        ("pulse_n", &pulse_n, &[], "tb.rst_n", "active-low"),
        ("twice", &twice, &[], "tb.rst", "active-high"),
        (
            "pulse --reset",
            &pulse,
            &["--reset", "tb.rst"],
            "tb.rst",
            "active-high",
        ),
    ];
    for (label, path, extra, signal, polarity) in sources {
        for command in commands {
            let run_on = |path: &str| {
                let mut args = vec![command[0], path];
                args.extend_from_slice(&command[1..]);
                args.extend_from_slice(extra);
                let (out, err, code) = run(&args);
                assert_eq!(code, 0, "{label} {args:?}: {err}");
                (body(&out), body(&err))
            };
            assert_eq!(run_on(path), run_on(&asserted), "{label} {command:?}");
        }
        let chosen = if extra.is_empty() { "auto" } else { "--reset" };
        let mut args = vec!["signal", path, "-s", "flag"];
        args.extend_from_slice(extra);
        let (_, err_extra, _) = run(&args);
        let line = format!(
            "# reset: {signal} ({polarity} by name, {chosen}) deasserts @ 25ns; 2 cycles skipped (--with-reset to include)"
        );
        assert_eq!(reset_lines(&err_extra), [line.as_str()], "{label}");
        let mut args = vec!["overview", path, "--format", "json"];
        args.extend_from_slice(extra);
        let reset = &json_of(&args)["reset"];
        assert_eq!(reset["deassert_tick"], 25, "{label}");
        assert_eq!(reset["skipped_cycles"], 2, "{label}");
    }
}

#[test]
fn polarity_follows_low_marker_names() {
    let names = [
        "rst_n", "rstn", "rst_ni", "reset_b", "rst", "reset", "rst_gen", "rst_in", "reset_en",
    ];
    let vars: Vec<(&str, u32)> = names.iter().map(|n| (*n, 1)).collect();
    let events: Vec<(u64, String)> = names
        .iter()
        .flat_map(|n| [(0, format!("0 {n}")), (30, format!("1 {n}"))])
        .collect();
    let events: Vec<(u64, &str)> = events.iter().map(|(t, e)| (*t, e.as_str())).collect();
    let (_dir, path) = store(&vars, &events, 100);
    for name in names {
        let low = ["rst_n", "rstn", "rst_ni", "reset_b"].contains(&name);
        let json = json_of(&[
            "overview",
            &path,
            "--reset",
            &format!("tb.{name}"),
            "--format",
            "json",
        ]);
        let reset = &json["reset"];
        assert_eq!(reset["signal"], format!("tb.{name}"), "{name}");
        assert_eq!(
            reset["polarity"],
            if low { "active_low" } else { "active_high" },
            "{name}"
        );
        assert_eq!(
            reset["deassert_tick"],
            if low { json!(30) } else { Value::Null },
            "{name}"
        );
    }
}

#[test]
fn x_initial_reset_waits_for_inactive_value() {
    let (_dir, path) = store(
        &[("rst_n", 1)],
        &[(0, "x rst_n"), (10, "0 rst_n"), (40, "1 rst_n")],
        100,
    );
    let json = json_of(&["overview", &path, "--format", "json"]);
    assert_eq!(
        json["reset"],
        json!({
            "signal": "tb.rst_n",
            "polarity": "active_low",
            "chosen_by": "auto",
            "deassert_tick": 40,
            "deassert_time": "40ns",
            "skipped_cycles": 4,
            "with_reset": false
        })
    );
    let (out, err, code) = run(&["signal", &path, "-s", "rst_n", "-t", "1:1"]);
    assert_eq!(code, 0, "{err}");
    assert_eq!(out.trim(), "1 rst_n 1");
}

#[test]
fn sync_text_and_overview_print_one_reset_line() {
    let (_dir, path) = auto_store();
    let commands: [&[&str]; 9] = [
        &["signal", "-s", "flag"],
        &["wave", "-s", "flag"],
        &["value", "-s", "flag", "--at", "1"],
        &["find", "flag", "'b1"],
        &["sample", "flag", "change", "-s", "flag"],
        &["diff", "1", "3", "-s", "flag"],
        &["distance", "flag", "change"],
        &["stats", "-s", "flag"],
        &["stuck", "'b0"],
    ];
    for command in commands {
        let mut args = vec![command[0], path.as_str()];
        args.extend_from_slice(&command[1..]);
        let (_, err, code) = run(&args);
        assert_eq!(code, 0, "{args:?}: {err}");
        assert_eq!(reset_lines(&err), [AUTO_LINE], "{args:?}");

        args.push("--with-reset");
        let (_, err, _) = run(&args);
        assert_eq!(
            reset_lines(&err),
            ["# reset: tb.rst_n (active-low by name, auto) deasserts @ 25ns; reset phase included (--with-reset)"],
            "{args:?}"
        );
    }
    for command in [
        ["signal", "-s", "flag"],
        ["wave", "-s", "flag"],
        ["stats", "-s", "flag"],
        ["find", "flag", "'b1"],
    ] {
        let mut args = vec![command[0], path.as_str()];
        args.extend_from_slice(&command[1..]);
        args.push("--async");
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{args:?}: {err}");
        assert!(
            !err.contains("# reset:") && !out.contains("# reset:"),
            "{args:?}"
        );
    }

    let (out, _, code) = run(&["overview", &path]);
    assert_eq!(code, 0);
    assert_eq!(reset_lines(&out), [AUTO_LINE]);
    let (out, _, _) = run(&["overview", &path, "--with-reset"]);
    assert_eq!(
        reset_lines(&out),
        ["# reset: tb.rst_n (active-low by name, auto) deasserts @ 25ns; reset phase included (--with-reset)"]
    );

    let (_idle, idle_path) = store(
        &[("rst", 1), ("flag", 1)],
        &[(0, "0 rst"), (12, "1 flag")],
        100,
    );
    let idle_line = "# reset: tb.rst (active-high by name, auto) never asserts; no cycles skipped";
    let (_, err, _) = run(&["signal", &idle_path, "-s", "flag"]);
    assert_eq!(reset_lines(&err), [idle_line]);

    let (_none, none_path) = store(&[("flag", 1)], &[(0, "0 flag"), (12, "1 flag")], 100);
    let none_line = "# reset: none detected; no cycles skipped";
    let (_, err, _) = run(&["signal", &none_path, "-s", "flag"]);
    assert_eq!(reset_lines(&err), [none_line]);
    let (out, _, _) = run(&["overview", &none_path]);
    assert_eq!(reset_lines(&out), [none_line]);
}

#[test]
fn json_reset_object_matches_header() {
    let (_dir, path) = auto_store();
    let auto = json!({
        "signal": "tb.rst_n",
        "polarity": "active_low",
        "chosen_by": "auto",
        "deassert_tick": 25,
        "deassert_time": "25ns",
        "skipped_cycles": 2,
        "with_reset": false
    });
    let commands: [&[&str]; 3] = [
        &["find", "flag", "'b1"],
        &["stats", "-s", "flag"],
        &["overview"],
    ];
    for command in commands {
        let mut args = vec![command[0], path.as_str()];
        args.extend_from_slice(&command[1..]);
        args.extend(["--format", "json"]);
        assert_eq!(json_of(&args)["reset"], auto, "{args:?}");
    }
    let chosen = json_of(&["overview", &path, "--reset", "tb.flag", "--format", "json"]);
    assert_eq!(
        chosen["reset"],
        json!({
            "signal": "tb.flag",
            "polarity": "active_high",
            "chosen_by": "--reset",
            "deassert_tick": 18,
            "deassert_time": "18ns",
            "skipped_cycles": 2,
            "with_reset": false
        })
    );
    let with = json_of(&[
        "find",
        &path,
        "flag",
        "'b1",
        "--with-reset",
        "--format",
        "json",
    ]);
    assert_eq!(
        with["reset"],
        json!({
            "signal": "tb.rst_n",
            "polarity": "active_low",
            "chosen_by": "auto",
            "deassert_tick": 25,
            "deassert_time": "25ns",
            "skipped_cycles": 0,
            "with_reset": true
        })
    );
    let (_none, none_path) = store(&[("flag", 1)], &[(0, "0 flag")], 100);
    assert_eq!(
        json_of(&["overview", &none_path, "--format", "json"])["reset"],
        json!({
            "signal": null,
            "polarity": null,
            "chosen_by": "auto",
            "deassert_tick": null,
            "deassert_time": null,
            "skipped_cycles": 0,
            "with_reset": false
        })
    );
    let asynchronous = json_of(&["find", &path, "flag", "'b1", "--async", "--format", "json"]);
    assert!(asynchronous.get("reset").is_none());
    assert!(json_of(&["list", &path, "--format", "json"])
        .get("reset")
        .is_none());
}

#[test]
fn bad_reset_pattern_exits_2_naming_it() {
    let (_dir, path) = store(
        &[("rst_n", 1), ("bus", 8)],
        &[(0, "0 rst_n"), (0, "b00000000 bus"), (25, "1 rst_n")],
        100,
    );
    let commands: [&[&str]; 4] = [
        &["signal", "-s", "clk"],
        &["signal", "-s", "clk", "--async"],
        &["overview"],
        &["list"],
    ];
    for pattern in ["no_such", "tb.bus", "[bad"] {
        for command in commands {
            let mut args = vec![command[0], path.as_str()];
            args.extend_from_slice(&command[1..]);
            args.extend(["--reset", pattern]);
            let (_, err, code) = run(&args);
            assert_eq!(code, 2, "{args:?}: {err}");
            assert!(
                err.contains(&format!("--reset '{pattern}'")),
                "{args:?}: {err}"
            );
        }
    }
}

#[test]
fn find_no_match_hint_follows_skipped_cycles() {
    let (_dir, path) = auto_store();
    let (_, err, code) = run(&["find", &path, "flag", "'b1"]);
    assert_eq!(code, 0, "{err}");
    let hint =
        "# No matches found; 2 cycles skipped before reset deasserts (--with-reset to include)";
    let lines: Vec<&str> = err.lines().collect();
    let at = lines.iter().position(|l| *l == hint).expect(&err);
    assert_eq!(
        lines.get(at + 1),
        Some(&"# NOTE: 'b1 was never held in this window")
    );
    let (out, err, _) = run(&["find", &path, "flag", "'b1", "--with-reset"]);
    assert_eq!(out.trim(), "cycle 2 flag 1");
    assert!(!err.contains("No matches"), "{err}");

    // Reset deasserts at 3, before the first rise at 5: nothing is skipped.
    let (_early, early_path) = store(
        &[("rst_n", 1), ("flag", 1)],
        &[(0, "0 rst_n"), (0, "0 flag"), (3, "1 rst_n")],
        100,
    );
    let (_, err, code) = run(&["find", &early_path, "flag", "'b1"]);
    assert_eq!(code, 0, "{err}");
    let lines: Vec<&str> = err.lines().collect();
    let at = lines
        .iter()
        .position(|l| *l == "# No matches found")
        .expect(&err);
    assert_eq!(
        lines.get(at + 1),
        Some(&"# NOTE: 'b1 was never held in this window")
    );
    assert!(!err.contains("skipped before"), "{err}");
}

/// `data` holds `'hAA` only at ticks 21-22, between the clock edges at 15 and
/// 25; `data2` holds `'hBB` from tick 40.
fn notes_store() -> (tempfile::TempDir, String) {
    store(
        &[("data", 8), ("data2", 8)],
        &[
            (0, "b0 data"),
            (0, "b0 data2"),
            (21, "b10101010 data"),
            (22, "b0 data"),
            (40, "b10111011 data2"),
        ],
        100,
    )
}

#[test]
fn find_no_match_notes_say_why() {
    let (_dir, path) = notes_store();
    let notes = |extra: &[&str]| -> (String, Vec<String>) {
        let mut args = vec!["find", path.as_str()];
        args.extend_from_slice(extra);
        let (out, err, code) = run(&args);
        assert_eq!(code, 0, "{args:?}: {err}");
        let notes = err
            .lines()
            .filter(|l| l.starts_with("# NOTE:"))
            .map(String::from);
        (out, notes.collect())
    };
    let never = |literal: &str| format!("# NOTE: {literal} was never held in this window");
    let between = "# NOTE: 'hAA was held in this window but no sampled cycle matched; --async matches raw transitions";

    assert_eq!(notes(&["data", "'hEE"]).1, [never("'hEE")]);
    let (out, counted) = notes(&["data", "'hEE", "--count"]);
    assert_eq!((out.trim(), counted), ("0", vec![never("'hEE")]));
    assert_eq!(notes(&["*data*", "'hEE"]).1, [never("'hEE")]);
    assert_eq!(notes(&["data", "'hAA"]).1, [between]);
    let (out, asynced) = notes(&["data", "'hAA", "--async"]);
    assert_eq!((out.trim(), asynced.len()), ("21 data AA", 0));
    // The pulse at 21-22 is cycle 2, before the window.
    assert_eq!(notes(&["data", "'hAA", "-t", "3:4"]).1, [never("'hAA")]);
    // Held at the window start.
    assert!(notes(&["data2", "'hBB", "--async", "-t", "50t:60t"])
        .1
        .is_empty());
    // The width and window warnings already explain the miss.
    assert!(notes(&["data", "'h1FF"]).1.is_empty());
    assert!(notes(&["data", "'hEE", "-t", "500:600"]).1.is_empty());

    let warnings = |literal: &str| {
        json_of(&["find", &path, "data", literal, "--format", "json"])["warnings"].clone()
    };
    assert_eq!(
        warnings("'hEE"),
        json!(["'hEE was never held in this window"])
    );
    assert_eq!(
        warnings("'hAA"),
        json!(["'hAA was held in this window but no sampled cycle matched; --async matches raw transitions"])
    );
}

#[test]
fn deassert_time_does_not_saturate_for_large_ticks() {
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("big.vcd");
    let fst = dir.path().join("big.fst");
    std::fs::write(
        &source,
        "$timescale 100fs $end\n$scope module tb $end\n$var wire 1 ! clk $end\n\
         $var wire 1 \" rst $end\n$upscope $end\n$enddefinitions $end\n\
         #0\n0!\n1\"\n#200000000000000000\n0\"\n1!\n",
    )
    .unwrap();
    let (_, err, code) = run(&[
        "build",
        source.to_str().unwrap(),
        "-o",
        fst.to_str().unwrap(),
    ]);
    assert_eq!(code, 0, "{err}");
    let json = json_of(&["overview", fst.to_str().unwrap(), "--format", "json"]);
    assert_eq!(json["reset"]["deassert_tick"], 200000000000000000u64);
    assert_eq!(json["reset"]["deassert_time"], "20000000000000000000fs");
}

/// `a` and `b` stay 0; `c` and `d` rise at tick 5.
fn stuck_store() -> (tempfile::TempDir, String) {
    store(
        &[("a", 1), ("b", 1), ("c", 1), ("d", 1)],
        &[
            (0, "0 a"),
            (0, "0 b"),
            (0, "0 c"),
            (0, "0 d"),
            (5, "1 c"),
            (5, "1 d"),
        ],
        30,
    )
}

/// `diff`, `stuck`, `sample`, and `find` interleave stdout and stderr in a fixed
/// order when both go to one stream.
#[test]
fn queries_keep_stream_order() {
    let (dir, fst) = stuck_store();
    let reset = "# reset: none detected; no cycles skipped\n";
    let limit = "# WARNING: limit (1) reached, output truncated\n";
    for (command, args, expected) in [
        (
            "diff",
            &["0", "2", "--limit", "1"][..],
            format!(
                "{reset}{limit}# diff cycle 0 vs 2\n\
                 clk                                      @0=x            @2=1\n\
                 # scope: tb\n\
                 # 1 signal(s) differ\n"
            ),
        ),
        (
            "stuck",
            &["--limit", "1"],
            format!(
                "{reset}{limit}# Stuck signals: 2 of 5 analyzed\n  \
                 a  1-bit  stuck at 0  (100%, 3 cycles)\n"
            ),
        ),
        (
            "sample",
            &["c", "1", "-s", "a", "-s", "b", "--limit", "1"],
            format!(
                "{reset}1 a 0\n# scope: tb\n# sample: 1 trigger signal(s)\n\
                 {limit}# 1 trigger events\n"
            ),
        ),
        (
            "wave",
            &["--async", "--limit", "1"],
            format!(
                "time  0\n clk  0\n   a  0\n   b  0\n   c  0\n   d  0\n# scope: tb\n{limit}# 5 signals, 1 columns\n"
            ),
        ),
    ] {
        let path = dir.path().join(format!("{command}.log"));
        let file = std::fs::File::create(&path).unwrap();
        let status = Command::new(env!("CARGO_BIN_EXE_bwave"))
            .args([command, &fst])
            .args(args)
            .stdout(file.try_clone().unwrap())
            .stderr(file)
            .status()
            .unwrap();
        assert_eq!(status.code(), Some(0), "{command}");
        let text = std::fs::read_to_string(&path).unwrap();
        assert_eq!(text, expected, "{command}");
    }

    // A short truncated `find` output: the warning precedes the buffered rows.
    let combined = |fst: &str, limit: &str| {
        let path = dir.path().join("find.log");
        let file = std::fs::File::create(&path).unwrap();
        let status = Command::new(env!("CARGO_BIN_EXE_bwave"))
            .args(["find", fst, "clk", "rising", "--async", "--limit", limit])
            .stdout(file.try_clone().unwrap())
            .stderr(file)
            .status()
            .unwrap();
        assert_eq!(status.code(), Some(0), "find --limit {limit}");
        std::fs::read_to_string(&path).unwrap()
    };
    assert_eq!(
        combined(&fst, "1"),
        format!("{limit}5 clk 1\n# scope: tb\n# 1 matches found\n")
    );
    // A long one: the warning lands where the row buffer stood, between the
    // flushed rows and the buffered tail. 16373 ends the last whole row that
    // two 8 KiB row buffers had handed to line-buffered stdout.
    let (_long_dir, long) = store(&[("data", 1)], &[(0, "0 data")], 30000);
    let mut rows: String = (0..1500)
        .map(|i| format!("{} clk 1\n", 5 + 10 * i))
        .collect();
    rows.insert_str(16373, "# WARNING: limit (1500) reached, output truncated\n");
    assert_eq!(
        combined(&long, "1500"),
        format!("{rows}# scope: tb\n# 1500 matches found\n")
    );
}

/// A `wave` elision note larger than the 8 KiB stderr buffer goes out before
/// the grid.
#[test]
fn oversized_wave_note_precedes_the_grid() {
    let names: Vec<String> = (0..90).map(|i| format!("bus{i:0>100}")).collect();
    let vars: Vec<(&str, u32)> = names.iter().map(|n| (n.as_str(), 100)).collect();
    let high = format!("b{}", "1".repeat(100));
    let events: Vec<String> = names.iter().map(|n| format!("{high} {n}")).collect();
    let events: Vec<(u64, &str)> = events.iter().map(|e| (0, e.as_str())).collect();
    let (dir, fst) = store(&vars, &events, 15);
    let path = dir.path().join("wave.log");
    let file = std::fs::File::create(&path).unwrap();
    let status = Command::new(env!("CARGO_BIN_EXE_bwave"))
        .args(["wave", &fst])
        .stdout(file.try_clone().unwrap())
        .stderr(file)
        .status()
        .unwrap();
    assert_eq!(status.code(), Some(0));
    let text = std::fs::read_to_string(&path).unwrap();
    let head = "# reset: none detected; no cycles skipped\n# scope: tb\n# NOTE: values elided";
    assert!(text.starts_with(head), "{text:.300}");
}

/// Stderr lines a text query prints fail the run when stderr is unwritable;
/// lines shown in both output modes are dropped instead.
#[cfg(target_os = "linux")]
#[test]
fn unwritable_stderr_keeps_each_exit_code() {
    let (_dir, fst) = store(&[("data", 1)], &[(0, "0 data")], 30);
    let full = || {
        std::fs::File::options()
            .write(true)
            .open("/dev/full")
            .unwrap()
    };
    for (command, args, code) in [
        ("signal", &["-s", "data"][..], 101),
        // The `wave` scope and footer lines are dropped; its reset line and
        // `--virtual` error are not.
        ("wave", &[], 101),
        ("wave", &["--async"], 0),
        ("wave", &["--format", "json"], 0),
        ("wave", &["--async", "--limit", "1", "--format", "json"], 0),
        ("wave", &["-s", "nomatch", "--format", "json"], 2),
        ("wave", &["--virtual", "v=nosuch"], 101),
        ("signal", &["-s", "data", "--async"], 101),
        ("signal", &["-s", "[oops", "--format", "json"], 101),
        (
            "signal",
            &["-s", "data", "-s", "nomatch", "--format", "json"],
            0,
        ),
        ("signal", &["-s", "nomatch", "--format", "json"], 2),
        // The `list` scope line and footer are dropped instead.
        ("list", &[], 0),
        ("list", &["--format", "json"], 0),
        ("list", &["-s", "[oops"], 101),
        // The `value` scope line and total-miss error are dropped; its other
        // errors are not.
        ("value", &["-s", "data", "--at", "1t", "--async"], 0),
        ("value", &["-s", "data", "--at", "99t", "--async"], 101),
        (
            "value",
            &["-s", "nomatch", "--at", "1t", "--async", "--format", "json"],
            2,
        ),
        (
            "value",
            &[
                "-s",
                "data",
                "--at",
                "1t",
                "--async",
                "--virtual",
                "v=nosuch",
            ],
            101,
        ),
        // `data` never rises here; `clk` rises at 5, 15, 25.
        ("distance", &["clk", "rising", "--async"], 0),
        (
            "distance",
            &["clk", "rising", "--async", "--limit", "1"],
            101,
        ),
        ("distance", &["data", "rising", "--format", "json"], 101),
        (
            "distance",
            &["clk", "rising", "--to", "data", "rising", "--async"],
            101,
        ),
        (
            "distance",
            &[
                "clk", "rising", "--to", "data", "rising", "--async", "--format", "json",
            ],
            0,
        ),
        // The `stats` scope line is dropped; its reset line panics.
        ("stats", &[], 101),
        ("stats", &["--async"], 0),
        ("stats", &["-s", "nomatch", "--format", "json"], 2),
        // The `sample` result and selection lines are dropped; its reset line
        // and its trigger-miss and `--virtual` errors are not.
        (
            "sample",
            &["clk", "rising", "-s", "data", "--async", "--limit", "1"],
            0,
        ),
        (
            "sample",
            &["nomatch", "rising", "-s", "data", "--async"],
            101,
        ),
        ("sample", &["clk", "rising", "-s", "nomatch", "--async"], 2),
        (
            "sample",
            &[
                "clk",
                "rising",
                "-s",
                "data",
                "--async",
                "--virtual",
                "v=nosuch",
            ],
            101,
        ),
        ("sample", &["clk", "rising", "-s", "data"], 101),
        // `find` drops its scope line and summary; the text limit warning and
        // the reset line panic.
        ("find", &["clk", "rising", "--async"], 0),
        (
            "find",
            &[
                "clk", "rising", "--async", "--limit", "1", "--format", "json",
            ],
            0,
        ),
        ("find", &["data", "1"], 101),
        ("find", &["nomatch", "1", "--async", "--format", "json"], 2),
    ] {
        let status = Command::new(env!("CARGO_BIN_EXE_bwave"))
            .args([command, &fst])
            .args(args)
            .stdout(Stdio::null())
            .stderr(full())
            .status()
            .unwrap();
        assert_eq!(status.code(), Some(code), "{command} {args:?}");
    }
    // `diff`, `stuck`, `sample`, and `find` keep the stdout written before a failed
    // stderr line.
    let (_stuck_dir, stuck_fst) = stuck_store();
    let clk = "clk                                      @0=0            @5=1\n";
    let row = |name: &str| {
        format!("{name}                                        @0=0            @5=1\n")
    };
    let diff = format!("# diff time 0 vs 5\n{clk}{}{}", row("c"), row("d"));
    let truncated = format!("# diff time 0 vs 5\n{clk}");
    let header = "# Stuck signals: 2 of 5 analyzed\n";
    let stuck = format!(
        "{header}  a  1-bit  stuck at 0  (100%, 30ns)\n  b  1-bit  stuck at 0  (100%, 30ns)\n"
    );
    for (command, args, code, stdout) in [
        ("diff", &["0t", "5t", "--async"][..], 0, diff.as_str()),
        (
            "diff",
            &["0t", "5t", "--async", "--limit", "1"],
            101,
            &truncated,
        ),
        ("diff", &["0t", "999t", "--async"], 101, ""),
        ("stuck", &["--async"], 0, &stuck),
        ("stuck", &["--async", "--limit", "1"], 101, header),
        (
            "sample",
            &[
                "clk", "rising", "-s", "a", "-s", "b", "--async", "--limit", "1",
            ],
            0,
            "5 a 0\n",
        ),
        (
            "find",
            &["clk", "rising", "--async", "--limit", "1"],
            101,
            "5 clk 1\n",
        ),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_bwave"))
            .args([command, &stuck_fst])
            .args(args)
            .stderr(full())
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(code), "{command} {args:?}");
        assert_eq!(
            String::from_utf8_lossy(&output.stdout),
            stdout,
            "{command} {args:?}"
        );
    }

    // The stdout written before the failed stderr line survives the panic.
    let stdout_of = |args: &[&str]| {
        let output = Command::new(env!("CARGO_BIN_EXE_bwave"))
            .args(["distance", &fst])
            .args(args)
            .stderr(full())
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(101), "{args:?}");
        String::from_utf8(output.stdout).unwrap()
    };
    assert_eq!(
        stdout_of(&["clk", "rising", "--async", "--limit", "1"]),
        "# same-signal: clk rising\n@ 5 -> @ 15  d=10\n"
    );
    let empty: Value =
        serde_json::from_str(&stdout_of(&["data", "rising", "--format", "json"])).unwrap();
    assert_eq!(empty["data"]["count"], 0);
}

#[test]
fn sync_distance_reports_on_stderr_before_its_rows() {
    let (_dir, fst) = store(
        &[("data", 1)],
        &[
            (0, "0 data"),
            (10, "1 data"),
            (20, "0 data"),
            (30, "1 data"),
            (40, "0 data"),
            (50, "1 data"),
        ],
        60,
    );
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("combined.txt");
    let combined = std::fs::File::create(&path).unwrap();
    let status = Command::new(env!("CARGO_BIN_EXE_bwave"))
        .args(["distance", &fst, "data", "rising", "--limit", "1"])
        .stdout(combined.try_clone().unwrap())
        .stderr(combined)
        .status()
        .unwrap();
    assert_eq!(status.code(), Some(0));
    assert_eq!(
        std::fs::read_to_string(&path).unwrap(),
        "# reset: none detected; no cycles skipped\n\
         # WARNING: limit (1) reached, output truncated\n\
         # 2 pairs, unit: cycles\n\
         # same-signal: data rising\n\
         @ 2 -> @ 4  d=2\n"
    );
}
