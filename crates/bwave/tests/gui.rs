//! `bwave gui` is handed to Booley's Waveform Viewer helper with its arguments unchanged.

#![cfg(unix)]

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::process::Command;

fn run_with_path(path: &std::path::Path, args: &[&str]) -> (String, String, i32) {
    let out = Command::new(env!("CARGO_BIN_EXE_bwave"))
        .args(args)
        .env("PATH", path)
        .output()
        .expect("bwave runs");
    (
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
        out.status.code().unwrap_or(-1),
    )
}

#[test]
fn gui_hands_its_arguments_to_the_helper_unchanged() {
    let dir = tempfile::tempdir().unwrap();
    let python = dir.path().join("python3");
    fs::write(
        &python,
        "#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done\necho helper-err >&2\nexit 3\n",
    )
    .unwrap();
    fs::set_permissions(&python, fs::Permissions::from_mode(0o755)).unwrap();

    let (out, err, code) = run_with_path(dir.path(), &["gui", "--help", "--", "-s", "a b", "@dut"]);
    assert_eq!(
        out,
        "-m\nbooley.bwave.gui_view\n--help\n--\n-s\na b\n@dut\n"
    );
    assert_eq!(err, "helper-err\n");
    assert_eq!(code, 3);

    let empty = tempfile::tempdir().unwrap();
    let (out, err, code) = run_with_path(empty.path(), &["gui", "@dut"]);
    assert_eq!(out, "");
    assert!(
        err.starts_with("ERROR: bwave gui runs Booley's Waveform Viewer helper with python3"),
        "{err}"
    );
    assert_eq!(code, 1);
}
