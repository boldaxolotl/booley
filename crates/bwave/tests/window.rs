//! `bwave window` and `bwave seek`, the modes that list every change of exact
//! signals in a tick window, thinned to columns, and find the next or previous
//! change of one exact signal. Runs the compiled binary on stores built from
//! the fixture VCDs.

#[cfg(target_os = "linux")]
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;
#[cfg(target_os = "linux")]
use std::process::Stdio;
#[cfg(target_os = "linux")]
use std::time::{Duration, Instant};

use serde_json::{json, Value};

fn run(args: &[&str]) -> (String, String, i32) {
    let out = Command::new(env!("CARGO_BIN_EXE_bwave"))
        .args(args)
        .output()
        .expect("bwave runs");
    (
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
        out.status.code().unwrap_or(-1),
    )
}

/// Build a store from a fixture VCD name, or from VCD text (it has newlines).
fn store(dir: &tempfile::TempDir, vcd: &str) -> PathBuf {
    let (source, name) = if vcd.contains('\n') {
        let path = dir.path().join("generated.vcd");
        std::fs::write(&path, vcd.as_bytes()).unwrap();
        (path, "generated".to_string())
    } else {
        let path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures")
            .join(vcd);
        (path, vcd.to_string())
    };
    let fst = dir.path().join(format!("{name}.fst"));
    let (_, err, code) = run(&[
        "build",
        source.to_str().unwrap(),
        "-o",
        fst.to_str().unwrap(),
    ]);
    assert_eq!(code, 0, "{err}");
    fst
}

fn window(store: &Path, args: &[&str]) -> Value {
    let mut all = vec!["window", store.to_str().unwrap()];
    all.extend_from_slice(args);
    let (out, err, code) = run(&all);
    assert_eq!(code, 0, "{err}");
    serde_json::from_str(out.trim_end()).expect("one JSON object")
}

/// Run `bwave seek` and parse its one JSON line.
fn seek(store: &Path, args: &[&str]) -> Value {
    let mut all = vec!["seek", store.to_str().unwrap()];
    all.extend_from_slice(args);
    let (out, err, code) = run(&all);
    assert_eq!(code, 0, "{err}");
    serde_json::from_str(out.trim_end()).expect("one JSON object")
}

/// The `change` of one seek answer.
fn found(store: &Path, signal: &str, from: &str, direction: &str, matching: &str) -> Value {
    seek(
        store,
        &[
            "-s",
            signal,
            "--from",
            from,
            "--direction",
            direction,
            "--match",
            matching,
        ],
    )["change"]
        .clone()
}

fn at(tick: u64, bits: &str, value: &str) -> Value {
    json!({"tick": tick, "bits": bits, "value": value})
}

fn ch(tick: u64, count: u64, bits: &str, value: &str) -> Value {
    json!({"tick": tick, "count": count, "bits": bits, "value": value})
}

fn row(w: &Value, index: usize) -> &Value {
    &w["rows"][index]
}

#[test]
fn window_shows_every_change_from_inside_reset() {
    let dir = tempfile::tempdir().unwrap();
    let s = store(&dir, "test_xz.vcd");
    let w = window(
        &s,
        &[
            "-s",
            "data[7:0]",
            "-s",
            "tb.tristate",
            "-t",
            "8t:45t",
            "--columns",
            "1000",
        ],
    );
    assert_eq!(
        (&w["start"], &w["end"], &w["columns"]),
        (&json!(8), &json!(45), &json!(1000))
    );
    let data = row(&w, 0);
    assert_eq!(
        (&data["name"], &data["width"]),
        (&json!("tb.data[7:0]"), &json!(8))
    );
    assert_eq!(data["initial"], json!({"bits": "xxxxxxxx", "value": "x"}));
    assert_eq!(
        data["changes"],
        json!([
            ch(10, 1, "zzzzzzz0", "z0"),
            ch(20, 1, "00000001", "1"),
            ch(30, 1, "0000001x", "1x"),
            ch(40, 1, "00000011", "3"),
        ])
    );
    let tri = row(&w, 1);
    assert_eq!(
        (&tri["name"], &tri["width"]),
        (&json!("tb.tristate"), &json!(1))
    );
    assert_eq!(tri["initial"], json!({"bits": "x", "value": "x"}));
    let values: Vec<_> = tri["changes"]
        .as_array()
        .unwrap()
        .iter()
        .map(|c| c["value"].clone())
        .collect();
    assert_eq!(values, [json!("z"), json!("0"), json!("1"), json!("x")]);
}

#[test]
fn window_edges_on_a_change() {
    let dir = tempfile::tempdir().unwrap();
    let w = window(
        &store(&dir, "test_basic.vcd"),
        &["-s", "data[7:0]", "-t", "20t:40t", "--columns", "100"],
    );
    assert_eq!(row(&w, 0)["initial"]["value"], "1");
    assert_eq!(
        row(&w, 0)["changes"],
        json!([ch(30, 1, "00000010", "2"), ch(40, 1, "00000011", "3")])
    );
}

#[test]
fn window_thins_changes_to_columns() {
    let dir = tempfile::tempdir().unwrap();
    let w = window(
        &store(&dir, "test_basic.vcd"),
        &["-s", "clk", "-t", "0t:100t", "--columns", "4"],
    );
    assert_eq!(row(&w, 0)["initial"]["value"], "0");
    assert_eq!(
        row(&w, 0)["changes"],
        json!([
            ch(25, 5, "1", "1"),
            ch(50, 5, "0", "0"),
            ch(75, 5, "1", "1"),
            ch(100, 5, "0", "0")
        ])
    );
}

#[test]
fn window_output_is_bounded_by_columns() {
    let dir = tempfile::tempdir().unwrap();
    let s = store(&dir, "medium_async.vcd");
    let names = ["-s", "sig_04[15:0]", "-s", "sig_18", "-t", "0t:"];
    let thin = window(&s, &[names.as_slice(), &["--columns", "3"]].concat());
    let full = window(&s, &[names.as_slice(), &["--columns", "1000000"]].concat());
    for i in 0..2 {
        let (t, f) = (
            row(&thin, i)["changes"].as_array().unwrap(),
            row(&full, i)["changes"].as_array().unwrap(),
        );
        assert!(t.len() <= 3 && f.len() > 100, "{} {}", t.len(), f.len());
        let sum = |c: &Vec<Value>| c.iter().map(|e| e["count"].as_u64().unwrap()).sum::<u64>();
        assert_eq!(sum(t), sum(f));
        assert_eq!(t.last().unwrap()["value"], f.last().unwrap()["value"]);
    }
    assert!(thin.to_string().len() < 1500);
}

#[test]
fn window_formats_each_radix() {
    let dir = tempfile::tempdir().unwrap();
    let s = store(&dir, "test_basic.vcd");
    for (suffix, initial, changed) in [
        ("", "10", "FF"),
        ("%h", "10", "FF"),
        ("%d", "16", "255"),
        ("%b", "10000", "11111111"),
    ] {
        let name = format!("data[7:0]{suffix}");
        let w = window(&s, &["-s", &name, "-t", "170t:190t", "--columns", "9"]);
        assert_eq!(row(&w, 0)["initial"]["value"], initial);
        assert_eq!(row(&w, 0)["changes"][0]["value"], changed);
        assert_eq!(row(&w, 0)["changes"][0]["bits"], "11111111");
    }
    let reals = window(
        &store(&dir, "test_real_values.vcd"),
        &["-s", "voltage", "-t", "5t:30t", "--columns", "9"],
    );
    assert_eq!(
        row(&reals, 0)["initial"],
        json!({"bits": null, "value": "0.0"})
    );
    let values: Vec<_> = row(&reals, 0)["changes"]
        .as_array()
        .unwrap()
        .iter()
        .map(|c| (c["bits"].clone(), c["value"].clone()))
        .collect();
    assert_eq!(
        values,
        [
            (Value::Null, json!("1.5")),
            (Value::Null, json!("3.3")),
            (Value::Null, json!("-1.2"))
        ]
    );
}

/// The text `wave --async` (its column at `tick`, which a marker adds) and
/// `value --at` print for `name`.
fn printed(s: &Path, name: &str, tick: u64, end: u64) -> (String, String) {
    let at = format!("{tick}t");
    let range = format!("{at}:{end}t");
    let path = s.to_str().unwrap();
    let (out, err, code) = run(&[
        "wave", path, "--async", "-t", &range, "--marker", "m", &at, "--format", "json", "-s", name,
    ]);
    assert_eq!(code, 0, "{err}");
    let wave: Value = serde_json::from_str(&out).unwrap();
    let column = wave["data"]["ticks"]
        .as_array()
        .unwrap()
        .iter()
        .position(|t| *t == tick)
        .unwrap();
    let (out, err, code) = run(&["value", path, "--async", "--at", &at, "-s", name]);
    assert_eq!(code, 0, "{err}");
    let shown = out
        .lines()
        .last()
        .unwrap()
        .split_once("= ")
        .unwrap()
        .1
        .trim()
        .to_string();
    (
        wave["data"]["values"][0][column]
            .as_str()
            .unwrap()
            .to_string(),
        shown,
    )
}

#[test]
fn window_values_match_wave_and_value() {
    let dir = tempfile::tempdir().unwrap();
    for (vcd, name, range) in [
        ("test_xz.vcd", "tb.data[7:0]", "8t:45t"),
        ("test_xz.vcd", "tb.tristate", "8t:45t"),
        ("test_basic.vcd", "tb.data[7:0]", "12t:200t"),
        ("test_real_values.vcd", "voltage", "5t:30t"),
    ] {
        let s = store(&dir, vcd);
        for radix in ["", "%h", "%d", "%b"] {
            let w = window(
                &s,
                &[
                    "-s",
                    &format!("{name}{radix}"),
                    "-t",
                    range,
                    "--columns",
                    "1000",
                ],
            );
            let start = w["start"].as_u64().unwrap();
            let mut points = vec![(start, row(&w, 0)["initial"]["value"].clone())];
            points.extend(
                row(&w, 0)["changes"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|c| (c["tick"].as_u64().unwrap(), c["value"].clone())),
            );
            for (tick, value) in points {
                let (wave, at) = printed(
                    &s,
                    &format!("{name}{radix}"),
                    tick,
                    w["end"].as_u64().unwrap(),
                );
                assert_eq!(
                    (value.as_str().unwrap(), value.as_str().unwrap()),
                    (wave.as_str(), at.as_str()),
                    "{name}{radix} at {tick}"
                );
            }
        }
    }
}

const GLITCH_VCD: &str = "$timescale 1ns $end\n$scope module tb $end\n$scope module a $end\n$var wire 1 ! sig $end\n$upscope $end\n$scope module gen[0] $end\n$var wire 1 \" x $end\n$upscope $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n0\"\n#15\n1!\n0!\n#20\n1\"\n#40\n0!\n";

#[test]
fn window_takes_exact_names_and_counts_glitches() {
    let dir = tempfile::tempdir().unwrap();
    let s = store(&dir, GLITCH_VCD);
    let w = window(
        &s,
        &[
            "-s",
            "tb.a.sig",
            "-s",
            "tb.gen[0].x",
            "-t",
            "10t:30t",
            "--columns",
            "100",
        ],
    );
    assert_eq!(row(&w, 0)["initial"]["value"], "0");
    assert_eq!(row(&w, 0)["changes"], json!([ch(15, 2, "0", "0")]));
    assert_eq!(
        (&row(&w, 1)["name"], &row(&w, 1)["changes"]),
        (&json!("tb.gen[0].x"), &json!([ch(20, 1, "1", "1")]))
    );
    let at = window(&s, &["-s", "tb.a.sig", "-t", "15t:30t", "--columns", "100"]);
    assert_eq!(
        (&row(&at, 0)["initial"]["value"], &row(&at, 0)["changes"]),
        (&json!("0"), &json!([]))
    );
    let late = window(&s, &["-s", "tb.a.sig", "-t", "100t:200t", "--columns", "5"]);
    assert_eq!(
        (
            &row(&late, 0)["initial"]["value"],
            &row(&late, 0)["changes"]
        ),
        (&json!("0"), &json!([]))
    );
    let many = store(&dir, "test_many_signals.vcd");
    let w = window(
        &many,
        &["-s", "dut.misc.pc[31:0]", "-t", "0t:30t", "--columns", "3"],
    );
    assert_eq!(w["rows"].as_array().unwrap().len(), 1);
    assert_eq!(row(&w, 0)["name"], "tb.dut.misc.pc[31:0]");
}

#[test]
fn window_rejects_bad_requests() {
    let dir = tempfile::tempdir().unwrap();
    let basic = store(&dir, "test_basic.vcd");
    let amb = store(&dir, "test_ambiguous_names.vcd");
    let cases: [(&Path, &[&str], &str); 12] = [
        (
            &amb,
            &["-s", "addr", "-t", "0t:9t"],
            "no signal is named 'addr'",
        ),
        (
            &basic,
            &["-s", "data", "-t", "0t:9t"],
            "no signal is named 'data'",
        ),
        (
            &basic,
            &["-s", "nope", "-t", "0t:9t"],
            "no signal is named 'nope'",
        ),
        (
            &basic,
            &["-s", "tb.gen[0].y", "-t", "0t:9t"],
            "no signal is named 'tb.gen[0].y'",
        ),
        (
            &basic,
            &["-s", "data[7:0]%u", "-t", "0t:9t"],
            "unknown radix suffix '%u'",
        ),
        (
            &basic,
            &["-s", "da*", "-t", "0t:9t"],
            "window 'da*' is a glob; window takes exact signal names",
        ),
        (
            &basic,
            &["-s", "data[3:0]", "-t", "0t:9t"],
            "window 'data[3:0]' selects bits [3:0] of 'tb.data[7:0]'; window takes a whole signal",
        ),
        (
            &basic,
            &["-s", "clk", "-t", "40t:20t"],
            "start (40) is after end (20)",
        ),
        (
            &basic,
            &["-s", "clk", "-t", "20t:20t"],
            "empty range: start and end are both tick 20",
        ),
        (
            &basic,
            &["-s", "clk", "-t", "20:40"],
            "bare integer '20' is ambiguous",
        ),
        (
            &basic,
            &["-s", "clk", "-t", "2c:4c"],
            "cycle token requires clock-aware resolution",
        ),
        (&basic, &["-t", "0t:9t"], "--signals"),
    ];
    for (s, args, fragment) in cases {
        let mut all = vec!["window", s.to_str().unwrap()];
        all.extend_from_slice(args);
        all.extend_from_slice(&["--columns", "4"]);
        let (out, err, code) = run(&all);
        assert_eq!((code, out.as_str()), (2, ""), "{args:?}");
        assert!(err.contains(fragment), "{args:?}: {err}");
    }
    let (_, err, code) = run(&[
        "window",
        basic.to_str().unwrap(),
        "-s",
        "clk",
        "-t",
        "0t:9t",
        "--columns",
        "0",
    ]);
    assert_eq!(code, 2);
    assert!(
        err.contains("--columns must be a positive integer"),
        "{err}"
    );
    let (_, err, code) = run(&[
        "window",
        dir.path().join("none.fst").to_str().unwrap(),
        "-s",
        "clk",
        "-t",
        "0t:9t",
        "--columns",
        "4",
    ]);
    assert_eq!(code, 1);
    assert!(err.contains("cannot load waveform store"), "{err}");
    let (_, err, code) = run(&[
        "window",
        "trace.vcd",
        "-s",
        "clk",
        "-t",
        "0t:9t",
        "--columns",
        "4",
    ]);
    assert_eq!(code, 2);
    assert!(err.contains("requires a built waveform store"), "{err}");
    let broken = dir.path().join("broken.fst");
    std::fs::write(&broken, b"not a waveform store").unwrap();
    let (out, err, code) = run(&[
        "window",
        broken.to_str().unwrap(),
        "-s",
        "clk",
        "-t",
        "0t:9t",
        "--columns",
        "4",
    ]);
    assert_eq!((code, out.as_str()), (1, ""));
    assert!(err.contains("cannot load waveform store"), "{err}");
}

/// A store that declares no signals, built in-process because `bwave build`
/// refuses such a VCD.
#[test]
fn window_refuses_a_store_without_signals() {
    let dir = tempfile::tempdir().unwrap();
    let vcd = "$timescale 1ns $end\n$scope module tb $end\n$upscope $end\n\
        $enddefinitions $end\n#0\n#10\n";
    let fst = dir.path().join("empty.fst");
    let mut reader = std::io::Cursor::new(vcd.as_bytes());
    let header = bwave::parser::parse_header(&mut reader);
    let mut handler = bwave::fst::FstBuildHandler::new(&header, None, &fst).unwrap();
    handler.parse_bytes(&mut reader, None).unwrap();
    handler.finalize_and_write().unwrap();
    let (out, err, code) = run(&[
        "window",
        fst.to_str().unwrap(),
        "-s",
        "clk",
        "-t",
        "0t:9t",
        "--columns",
        "4",
    ]);
    assert_eq!((code, out.as_str()), (2, ""));
    assert!(err.contains("waveform store has no signals"), "{err}");
}

/// Edges of the window: an open start and end, a negative start, physical
/// units, and a trace end past `i64::MAX`.
#[test]
fn window_resolves_open_negative_and_large_bounds() {
    let dir = tempfile::tempdir().unwrap();
    let basic = store(&dir, "test_basic.vcd");
    let bounds = |range: &str| {
        let w = window(&basic, &["-s", "clk", "-t", range, "--columns", "4"]);
        (w["start"].as_u64().unwrap(), w["end"].as_u64().unwrap())
    };
    assert_eq!(bounds(":"), (0, 200));
    assert_eq!(bounds("-10t:20t"), (0, 20));
    assert_eq!(bounds("10ns:30ns"), (10, 30));
    let big = store(
        &dir,
        "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! en $end\n$upscope $end\n\
         $enddefinitions $end\n#0\n0!\n#9223372036854775808\n1!\n#18446744073709551615\n0!\n",
    );
    let w = window(&big, &["-s", "en", "-t", "0t:", "--columns", "4"]);
    assert_eq!(w["end"], u64::MAX);
    assert_eq!(
        row(&w, 0)["changes"],
        json!([
            ch(9223372036854775808, 1, "1", "1"),
            ch(u64::MAX, 1, "0", "0"),
        ])
    );
    let at_i64_max = window(
        &big,
        &[
            "-s",
            "en",
            "-t",
            "9223372036854775807t:9223372036854775808t",
            "--columns",
            "1",
        ],
    );
    assert_eq!(row(&at_i64_max, 0)["initial"]["value"], "0");
    assert_eq!(
        row(&at_i64_max, 0)["changes"],
        json!([ch(9223372036854775808, 1, "1", "1")])
    );
    let at_u64_max = window(
        &big,
        &[
            "-s",
            "en",
            "-t",
            "18446744073709551614t:18446744073709551615t",
            "--columns",
            "1",
        ],
    );
    assert_eq!(row(&at_u64_max, 0)["initial"]["value"], "1");
    assert_eq!(
        row(&at_u64_max, 0)["changes"],
        json!([ch(u64::MAX, 1, "0", "0")])
    );
    let (_, err, code) = run(&[
        "window",
        big.to_str().unwrap(),
        "-s",
        "en",
        "-t",
        "0t:18446744073709551616t",
        "--columns",
        "1",
    ]);
    assert_eq!(code, 2, "{err}");
    assert!(err.contains("invalid integer in time token"), "{err}");
}

#[test]
fn seek_answers_next_and_previous_changes() {
    let dir = tempfile::tempdir().unwrap();
    let basic = store(&dir, "test_basic.vcd");
    let data = "data[7:0]";
    let next = |from: &str| found(&basic, data, from, "next", "change");
    let previous = |from: &str| found(&basic, data, from, "previous", "change");
    assert_eq!(next("0t"), at(20, "00000001", "1"));
    assert_eq!(next("20t"), at(30, "00000010", "2"));
    assert_eq!(previous("30t"), at(20, "00000001", "1"));
    assert_eq!(previous("25t"), at(20, "00000001", "1"));
    assert_eq!(previous("0t"), Value::Null);
    assert_eq!(previous("20t"), Value::Null);
    assert_eq!(next("180t"), Value::Null);
    assert_eq!(next("200t"), Value::Null);
    assert_eq!(previous("200t"), at(180, "11111111", "FF"));
    assert_eq!(
        found(&basic, "data[7:0]%d", "200t", "previous", "change"),
        at(180, "11111111", "255")
    );
    assert_eq!(
        seek(
            &basic,
            &[
                "-s",
                data,
                "--from",
                "20t",
                "--direction",
                "next",
                "--match",
                "change"
            ]
        ),
        json!({
            "name": "tb.data[7:0]", "width": 8, "from": 20, "direction": "next",
            "match": "change", "change": at(30, "00000010", "2"),
        })
    );
    let xz = store(&dir, "test_xz.vcd");
    assert_eq!(
        found(&xz, data, "0t", "next", "change"),
        at(10, "zzzzzzz0", "z0")
    );
    assert_eq!(
        found(&xz, "tb.tristate", "30t", "next", "change"),
        at(40, "x", "x")
    );
    let glitch = store(&dir, GLITCH_VCD);
    let sig = "tb.a.sig";
    assert_eq!(
        found(&glitch, sig, "10t", "next", "change"),
        at(15, "1", "1")
    );
    assert_eq!(
        found(&glitch, sig, "20t", "previous", "change"),
        at(15, "0", "0")
    );
    assert_eq!(found(&glitch, sig, "15t", "next", "change"), Value::Null);
    let big = store(
        &dir,
        "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! en $end\n$upscope $end\n\
         $enddefinitions $end\n#0\n0!\n#9223372036854775808\n1!\n#18446744073709551615\n0!\n",
    );
    assert_eq!(
        found(&big, "en", "9223372036854775808t", "next", "change"),
        at(u64::MAX, "0", "0")
    );
    assert_eq!(
        found(&big, "en", "18446744073709551615t", "previous", "change"),
        at(9223372036854775808, "1", "1")
    );
    assert_eq!(
        found(&big, "en", "18446744073709551615t", "next", "change"),
        Value::Null
    );
}

#[test]
fn seek_matches_literals() {
    let dir = tempfile::tempdir().unwrap();
    let basic = store(&dir, "test_basic.vcd");
    let data = "data[7:0]";
    for literal in ["'hFF", "'d255", "'b11111111", "8'hff", "255"] {
        let hit = at(180, "11111111", "FF");
        assert_eq!(found(&basic, data, "0t", "next", literal), hit, "{literal}");
        assert_eq!(
            found(&basic, data, "200t", "previous", literal),
            hit,
            "{literal}"
        );
    }
    assert_eq!(
        found(&basic, data, "0t", "next", "'d16"),
        at(170, "00010000", "10")
    );
    assert_eq!(found(&basic, data, "60t", "previous", "'d5"), Value::Null);
    assert_eq!(found(&basic, data, "60t", "next", "'d5"), Value::Null);
    assert_eq!(
        found(&basic, data, "59t", "next", "'d5"),
        at(60, "00000101", "5")
    );
    assert_eq!(found(&basic, data, "0t", "next", "'d99"), Value::Null);
    let xz = store(&dir, "test_xz.vcd");
    assert_eq!(
        found(&xz, data, "0t", "next", "'hx"),
        at(30, "0000001x", "1x")
    );
    assert_eq!(found(&xz, data, "30t", "previous", "'hx"), Value::Null);
    assert_eq!(
        found(&xz, data, "0t", "next", "'dz"),
        at(10, "zzzzzzz0", "z0")
    );
    assert_eq!(
        found(&xz, data, "40t", "previous", "'bz"),
        at(10, "zzzzzzz0", "z0")
    );
    assert_eq!(
        found(&xz, data, "0t", "next", "'b1x"),
        at(30, "0000001x", "1x")
    );
    assert_eq!(
        found(&xz, "tb.tristate", "0t", "next", "'hx"),
        at(40, "x", "x")
    );
}

#[test]
fn seek_takes_exact_names() {
    let dir = tempfile::tempdir().unwrap();
    let s = store(
        &dir,
        "$timescale 1ns $end\n$scope module top $end\n$var wire 1 ! x $end\n\
         $scope module u $end\n$scope module top $end\n$var wire 1 \" x $end\n\
         $upscope $end\n$upscope $end\n$upscope $end\n$enddefinitions $end\n\
         #0\n0!\n0\"\n#5\n1\"\n#10\n1!\n#20\n0\"\n#30\n0!\n",
    );
    for name in ["top.x", "x"] {
        let next = seek(
            &s,
            &[
                "-s",
                name,
                "--from",
                "1t",
                "--direction",
                "next",
                "--match",
                "change",
            ],
        );
        assert_eq!(next["name"], "top.x", "{name}");
        assert_eq!(next["change"], at(10, "1", "1"), "{name}");
        assert_eq!(
            found(&s, name, "25t", "previous", "change"),
            at(10, "1", "1"),
            "{name}"
        );
    }
    for name in ["top.u.top.x", "u.top.x"] {
        let next = seek(
            &s,
            &[
                "-s",
                name,
                "--from",
                "1t",
                "--direction",
                "next",
                "--match",
                "change",
            ],
        );
        assert_eq!(next["name"], "top.u.top.x", "{name}");
        assert_eq!(next["change"], at(5, "1", "1"), "{name}");
        assert_eq!(
            found(&s, name, "25t", "previous", "change"),
            at(20, "0", "0"),
            "{name}"
        );
    }
}

#[test]
fn seek_rejects_bad_requests() {
    let dir = tempfile::tempdir().unwrap();
    let basic = store(&dir, "test_basic.vcd");
    let path = basic.to_str().unwrap();
    // (signal, from, direction, match, stderr fragment)
    let cases = [
        ("da*", "20t", "next", "change", "seek 'da*' is a glob"),
        ("nope", "20t", "next", "change", "no signal is named 'nope'"),
        ("data", "20t", "next", "change", "no signal is named 'data'"),
        ("data[3:0]", "20t", "next", "change", "selects bits [3:0]"),
        (
            "data[7:0]",
            "20t",
            "next",
            "'hG",
            "invalid Verilog literal ''hG'",
        ),
        ("data[7:0]", "20t", "next", "'d1x", "''d1x'"),
        (
            "data[7:0]",
            "20t",
            "next",
            "rising",
            "--match takes change or a Verilog literal, not 'rising'",
        ),
        ("data[7:0]", "abc", "next", "change", "--from 'abc'"),
        ("data[7:0]", "20", "next", "change", "--from '20'"),
        ("data[7:0]", "2c", "next", "change", "--from '2c'"),
        (
            "data[7:0]",
            "-5t",
            "next",
            "change",
            "--from '-5t': a reference tick cannot be negative",
        ),
        (
            "data[7:0]",
            "18446744073709551616t",
            "next",
            "change",
            "--from '18446744073709551616t'",
        ),
        ("data[7:0]", "20t", "up", "change", "invalid value 'up'"),
    ];
    for (signal, from, direction, matching, fragment) in cases {
        let (out, err, code) = run(&[
            "seek",
            path,
            "-s",
            signal,
            "--from",
            from,
            "--direction",
            direction,
            "--match",
            matching,
        ]);
        assert_eq!(code, 2, "{signal} {from} {matching}: {err}");
        assert_eq!(out, "", "{signal} {from} {matching}");
        assert!(err.contains(fragment), "{fragment}: {err}");
    }
    let (out, err, code) = run(&[
        "seek",
        path,
        "-s",
        "clk",
        "-s",
        "rstn",
        "--from",
        "20t",
        "--direction",
        "next",
        "--match",
        "change",
    ]);
    assert_eq!((code, out.as_str()), (2, ""), "{err}");
}

#[test]
fn window_is_hidden_from_help() {
    for args in [["--help"], ["help"]] {
        let (out, _, code) = run(&args);
        assert_eq!(code, 0);
        assert!(
            !out.lines().any(|l| l.trim_start().starts_with("window")),
            "{out}"
        );
    }
    let (out, _, code) = run(&["window", "--help"]);
    assert_eq!(code, 0);
    assert!(
        out.contains("--columns")
            && out.contains("Internal Dashboard engine command")
            && out.contains("not part of the public surface"),
        "{out}"
    );
    for args in [["--help"], ["help"]] {
        let (out, _, _) = run(&args);
        assert!(
            !out.lines().any(|l| l.trim_start().starts_with("seek")),
            "{out}"
        );
    }
    let (out, _, code) = run(&["seek", "--help"]);
    assert_eq!(code, 0);
    assert!(
        out.contains("Internal Dashboard engine command")
            && out.contains("not part of the public surface"),
        "{out}"
    );
}

/// Build `vcd` into `<dir>/<name>.fst` with the hidden size overrides.
fn build_sized(dir: &tempfile::TempDir, vcd: &Path, name: &str, bytes: &str) -> PathBuf {
    let fst = dir.path().join(format!("{name}.fst"));
    let args = [
        "build",
        vcd.to_str().unwrap(),
        "-o",
        fst.to_str().unwrap(),
        "--chunk-bytes",
        bytes,
        "--section-bytes",
        bytes,
    ];
    let (_, err, code) = run(&args);
    assert_eq!(code, 0, "{err}");
    fst
}

/// Start and end tick of every value-change block of a store, from its block
/// headers (type byte, big-endian length, then the block's start and end).
fn blocks(store: &Path) -> Vec<(u64, u64)> {
    let bytes = std::fs::read(store).unwrap();
    let be = |at: usize| u64::from_be_bytes(bytes[at..at + 8].try_into().unwrap());
    let (mut at, mut found) = (0, Vec::new());
    while at < bytes.len() {
        if matches!(bytes[at], 1 | 5 | 8) {
            found.push((be(at + 9), be(at + 17)));
        }
        at += 1 + be(at + 1) as usize;
    }
    found
}

#[test]
fn window_reads_a_store_written_before_8092_exactly() {
    // `bwave build test_section_repeat_timestamp.vcd --chunk-bytes 31
    // --section-bytes 89` by B-Wave 0.6.0 before #8092: each later block's time
    // table starts at the block's start tick.
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures");
    let old = fixtures.join("pre_8092_sections.fst");
    let dir = tempfile::tempdir().unwrap();
    let one = store(&dir, "test_section_repeat_timestamp.vcd");
    let ranges = blocks(&old);
    assert!(ranges.len() >= 3, "{ranges:?}");
    for &(start, end) in &ranges[1..] {
        for lo in [start, start + 1, (start + end) / 2] {
            let text = format!("{lo}t:");
            let mut args = vec!["-s", "tb.clk", "-s", "tb.held", "-s", "tb.count[23:0]"];
            args.extend(["--columns", "1000", "-t", &text]);
            assert_eq!(window(&old, &args), window(&one, &args), "{text}");
        }
    }
}

#[test]
fn window_seeking_matches_a_single_block_store() {
    let dir = tempfile::tempdir().unwrap();
    let mut vcd = String::from(
        "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! clk $end\n\
         $var wire 32 \" cnt [31:0] $end\n$var wire 1 # slow $end\n$var real 64 $ volt $end\n\
         $var real 64 % unset $end\n$var wire 32 \" alias [31:0] $end\n$upscope $end\n\
         $enddefinitions $end\n#0\n0!\nb0 \"\n0#\nr1.5 $\n",
    );
    for step in 1..6000u32 {
        vcd += &format!("#{}\n{}!\n", step * 5, step % 2);
        if step % 2 == 0 {
            vcd += &format!("b{:b} \"\n", step * 7);
        }
        if step == 7 {
            vcd += "1#\n";
        }
    }
    let source = dir.path().join("many.vcd");
    std::fs::write(&source, vcd.as_bytes()).unwrap();
    let one = build_sized(&dir, &source, "one", "1073741824");
    let many = build_sized(&dir, &source, "many", "4096");
    assert_eq!(blocks(&one).len(), 1);
    let ranges = blocks(&many);
    assert!(ranges.len() >= 4, "{ranges:?}");
    let ticks: Vec<u64> = ranges.iter().flat_map(|&(a, b)| [a, b]).collect();
    let mut windows: Vec<(u64, Option<u64>)> = vec![(0, None), (ranges[3].0 + 1, None)];
    for pair in ticks.windows(2).filter(|p| p[0] < p[1]) {
        windows.push((pair[0], Some(pair[1])));
    }
    for &b in &ticks {
        windows.push((b, Some(b + 7)));
        windows.push((b.saturating_sub(7), Some(b.max(7))));
    }
    let last = ranges.last().unwrap();
    windows.push((last.0, Some(last.1)));
    windows.push((last.1 + 100, Some(last.1 + 200)));
    let names =
        ["clk", "cnt[31:0]", "slow", "volt", "unset", "alias[31:0]"].map(|n| format!("tb.{n}"));
    let selection: Vec<&str> = names.iter().flat_map(|n| ["-s", n]).collect();
    for (lo, hi) in windows {
        let text = format!("{lo}t:{}", hi.map_or(String::new(), |h| format!("{h}t")));
        for columns in ["3", "1000"] {
            let mut args = selection.clone();
            args.extend(["--columns", columns, "-t", &text]);
            assert_eq!(
                window(&many, &args),
                window(&one, &args),
                "{text} columns {columns}"
            );
        }
    }
    // Both stores agree on a lost frame only by accident, so pin the values.
    let inside = format!("{}t:{}t", last.0 + 1, last.0 + 8);
    let w = window(
        &many,
        &[
            "-s",
            "tb.slow",
            "-s",
            "tb.volt",
            "-t",
            &inside,
            "--columns",
            "9",
        ],
    );
    assert_eq!(row(&w, 0)["initial"]["value"], "1");
    assert_eq!(row(&w, 1)["initial"]["value"], "1.5");
}

/// Run `args`, wait up to two minutes, and return the child's peak resident
/// set in bytes, its wall time, and what it printed.
// `wait4` below reaps the child, which `std` cannot report the usage of.
#[cfg(target_os = "linux")]
#[allow(clippy::zombie_processes)]
fn measure(args: &[&str], out: &Path) -> (u64, Duration, String) {
    let file = std::fs::File::create(out).unwrap();
    let began = Instant::now();
    let mut child = Command::new(env!("CARGO_BIN_EXE_bwave"))
        .args(args)
        .stdout(Stdio::from(file))
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let pid = child.id() as libc::pid_t;
    loop {
        let (mut status, mut usage) = (0, unsafe { std::mem::zeroed::<libc::rusage>() });
        let reaped = unsafe { libc::wait4(pid, &mut status, libc::WNOHANG, &mut usage) };
        assert!(reaped >= 0, "{args:?}: wait4 failed");
        if reaped == pid {
            assert_eq!(status, 0, "{args:?} failed");
            let text = std::fs::read_to_string(out).unwrap();
            return (usage.ru_maxrss as u64 * 1024, began.elapsed(), text);
        }
        if began.elapsed() >= Duration::from_secs(120) {
            child.kill().unwrap();
            child.wait().unwrap();
            panic!("{args:?} hung");
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// Windows of a large store stay bounded and never run the clock probe
/// (a probe decodes the whole `clk` stream), and `seek next` stops early.
/// `BWAVE_WINDOW_STEPS` sets the trace length: 4,000,000 steps by default
/// (about 100 MB of VCD), and 40,000,000 (about 1 GB) for a manual run.
#[cfg(target_os = "linux")]
#[test]
fn window_reads_of_a_large_store_stay_bounded() {
    let steps: u64 = std::env::var("BWAVE_WINDOW_STEPS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(4_000_000);
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("large.vcd");
    let mut vcd = std::io::BufWriter::new(std::fs::File::create(&source).unwrap());
    vcd.write_all(
        b"$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! clk $end\n\
          $var wire 32 \" cnt [31:0] $end\n$upscope $end\n$enddefinitions $end\n",
    )
    .unwrap();
    for step in 0..steps {
        writeln!(vcd, "#{}\n{}!\nb{:b} \"", step * 5, step % 2, step).unwrap();
    }
    vcd.flush().unwrap();
    drop(vcd);
    let store = build_sized(&dir, &source, "large", "1048576");
    let end = steps * 5 - 5;
    let names = ["-s", "tb.clk", "-s", "tb.cnt[31:0]"];
    let at = format!("{end}t");
    let mut value = vec!["value", store.to_str().unwrap(), "--async", "--at", &at];
    value.extend(names);
    let (base_rss, base_time, _) = measure(&value, &dir.path().join("value.json"));
    let spans = [
        ("start", "0t:1000t".to_string()),
        ("middle", format!("{}t:{}t", end / 2, end / 2 + 1000)),
        ("end", format!("{}t:{end}t", end - 1000)),
        ("whole", "0t:".to_string()),
    ];
    for (label, span) in spans {
        let mut args = vec!["window", store.to_str().unwrap(), "-t", &span];
        args.extend(names);
        args.extend(["--columns", "1000"]);
        let (rss, time, text) = measure(&args, &dir.path().join("window.json"));
        let rows = &serde_json::from_str::<Value>(text.trim_end()).unwrap()["rows"];
        assert_eq!(rows.as_array().unwrap().len(), 2, "{label}");
        eprintln!(
            "{label}: {} KiB, {time:?}; baseline {} KiB, {base_time:?}",
            rss / 1024,
            base_rss / 1024
        );
        assert!(rss <= 64 << 20, "{label} window used {rss} bytes");
        if label != "whole" {
            assert!(
                time <= Duration::from_secs(2),
                "{label} window took {time:?}"
            );
        }
        if label == "end" || label == "whole" {
            assert!(
                rss <= base_rss / 4,
                "{label} window used {rss} of {base_rss}"
            );
        }
        if label == "end" {
            assert!(
                time <= base_time / 4,
                "{label} window took {time:?} of {base_time:?}"
            );
        } else if label == "whole" {
            assert!(
                time <= base_time,
                "{label} window took {time:?} of {base_time:?}"
            );
        }
    }
    // `seek` next stops at its answer; `previous` from the end reads the
    // whole range through the same path, so it bounds an unstopped read.
    let seek_args = |from: &str, direction: &'static str| {
        [
            "seek",
            store.to_str().unwrap(),
            "-s",
            "tb.cnt[31:0]",
            "--from",
            from,
            "--direction",
            direction,
            "--match",
            "change",
        ]
        .map(str::to_string)
    };
    let run_seek = |from: String, direction: &'static str| {
        let args = seek_args(&from, direction);
        let args: Vec<&str> = args.iter().map(String::as_str).collect();
        let (rss, time, text) = measure(&args, &dir.path().join("seek.json"));
        let answer = serde_json::from_str::<Value>(text.trim_end()).unwrap();
        (rss, time, answer["change"]["tick"].as_u64())
    };
    let (_, whole_time, last) = run_seek(format!("{end}t"), "previous");
    assert_eq!(last, Some(end - 5));
    let half = 5 * (steps / 2);
    for (from, tick) in [(0, 5), (half, half + 5)] {
        let (rss, time, got) = run_seek(format!("{from}t"), "next");
        eprintln!(
            "seek next from {from}: {} KiB, {time:?}; previous from the end {whole_time:?}",
            rss / 1024
        );
        assert_eq!(got, Some(tick));
        assert!(rss <= 64 << 20, "seek next used {rss} bytes");
        assert!(
            time <= whole_time / 4,
            "seek next took {time:?} of {whole_time:?}"
        );
    }
}
