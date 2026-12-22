//! `bwave @ALIAS <subcommand>` and `bwave <subcommand>` query the registered
//! trace in one native process. Each run has its own working directory and
//! temporary directory, so no test reads the real store.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, SystemTime};

use serde_json::json;
use tempfile::TempDir;

type Output = (String, String, i32);

fn run_in(cwd: &Path, tmp: &Path, args: &[&str]) -> Output {
    let out = Command::new(env!("CARGO_BIN_EXE_bwave"))
        .args(args)
        .current_dir(cwd)
        .env("TMPDIR", tmp)
        .env_remove("TEMP")
        .env_remove("TMP")
        .output()
        .expect("bwave runs");
    (
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
        out.status.code().unwrap_or(-1),
    )
}

/// A scratch world: a working directory, a temporary directory, and a store.
struct World {
    cwd: TempDir,
    tmp: TempDir,
    store: PathBuf,
}

impl World {
    fn new() -> Self {
        let cwd = tempfile::tempdir().unwrap();
        let tmp = tempfile::tempdir().unwrap();
        let store = cwd.path().canonicalize().unwrap().join("dut.fst");
        let vcd = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/small_clocked.vcd");
        let (_, err, code) = run_in(
            cwd.path(),
            tmp.path(),
            &[
                "build",
                vcd.to_str().unwrap(),
                "-o",
                store.to_str().unwrap(),
            ],
        );
        assert_eq!(code, 0, "{err}");
        World { cwd, tmp, store }
    }

    fn run(&self, args: &[&str]) -> Output {
        run_in(self.cwd.path(), self.tmp.path(), args)
    }

    fn store(&self) -> &str {
        self.store.to_str().unwrap()
    }

    /// Register `trace` as `dut` and the default, in the temporary store.
    fn register(&self, trace: &Path) {
        let entry =
            json!({"trace": trace.to_str().unwrap(), "registered_at": "2026-01-01T00:00:00Z"});
        self.write_sessions(
            &self.tmp.path().join("bwave/bwave_sessions.json"),
            &json!({"_last": entry, "dut": entry}),
        );
    }

    fn write_sessions(&self, path: &Path, sessions: &serde_json::Value) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, sessions.to_string()).unwrap();
    }
}

#[test]
fn alias_and_default_query_the_registered_store() {
    let world = World::new();
    world.register(&world.store);

    for args in [
        vec!["list", "--format", "json"],
        vec!["find", "*clk*", "1", "--count"],
        vec!["overview"],
    ] {
        let mut explicit = vec![args[0], world.store()];
        explicit.extend_from_slice(&args[1..]);
        let want = world.run(&explicit);
        assert_eq!(want.2, 0, "{}", want.1);
        let mut alias = vec!["@dut"];
        alias.extend_from_slice(&args);
        assert_eq!(world.run(&alias), want, "{alias:?}");
        assert_eq!(world.run(&args), want, "{args:?}");
    }
}

#[test]
fn registered_trace_failures_exit_with_guidance() {
    let world = World::new();
    let sessions = world.tmp.path().join("bwave/bwave_sessions.json");
    let entry = json!({"trace": world.store()});
    let missing = world.cwd.path().join("gone.fst");
    // Written as text, in this order: `Available:` lists entries in file order.
    fs::create_dir_all(sessions.parent().unwrap()).unwrap();
    fs::write(
        &sessions,
        format!(
            r#"{{"_last": {entry}, "dut": {entry}, "bad": {{}}, "gone": {{"trace": {gone}}}}}"#,
            gone = json!(missing.to_str().unwrap())
        ),
    )
    .unwrap();
    let none = World::new();

    for (world, args, want) in [
        (&world, vec!["@", "list"], "Empty alias '@'"),
        (
            &world,
            vec!["@nope", "list"],
            "Available: @dut, @bad, @gone",
        ),
        (&none, vec!["@nope", "list"], "Available: (none)"),
        (&none, vec!["list"], "no registered session"),
        (
            &world,
            vec!["@bad", "list"],
            "Session for @bad is malformed (no trace path)",
        ),
        (
            &world,
            vec!["@gone", "list"],
            "Trace for @gone no longer exists",
        ),
    ] {
        let (out, err, code) = world.run(&args);
        assert_eq!((out.as_str(), code), ("", 1), "{args:?}: {err}");
        assert!(err.contains(want), "{args:?}: {err}");
    }
    let (_, err, _) = world.run(&["@gone", "list"]);
    assert!(err.contains("Re-register with: bwave register SIM_DIR --as gone"));

    // A hand-edited file that is not an object reads as empty.
    world.write_sessions(&sessions, &json!([1, 2]));
    let (_, err, code) = world.run(&["list"]);
    assert_eq!(code, 1);
    assert!(err.contains("no registered session"), "{err}");
}

#[test]
fn stale_registered_trace_warns() {
    let world = World::new();
    world.register(&world.store);
    let warning = "registered trace data is older than 24h";
    assert!(!world.run(&["@dut", "list"]).1.contains(warning));

    let old = SystemTime::now() - Duration::from_secs(48 * 3600);
    fs::File::options()
        .write(true)
        .open(&world.store)
        .unwrap()
        .set_modified(old)
        .unwrap();
    let (_, err, code) = world.run(&["@dut", "list"]);
    assert_eq!(code, 0, "{err}");
    assert!(err.contains(warning), "{err}");
}

#[test]
fn store_path_before_the_subcommand_and_meta_alias() {
    let world = World::new();
    let store = world.store();
    let want = world.run(&["list", store, "--format", "json"]);
    assert_eq!(want.2, 0, "{}", want.1);
    for args in [
        vec![store, "list", "--format", "json"],
        vec!["list", "--format", "json", store],
    ] {
        assert_eq!(world.run(&args), want, "{args:?}");
    }
    // An alias still resolves, and fails when unknown, before an explicit store wins.
    let (_, err, code) = world.run(&["@nope", "list", store]);
    assert_eq!(code, 1);
    assert!(err.contains("No registered alias '@nope'"), "{err}");
    world.register(&world.store);
    assert_eq!(
        world.run(&["@dut", "list", store, "--format", "json"]),
        want
    );

    let tree = world.run(&["list", store, "--tree"]);
    assert_eq!(tree.2, 0, "{}", tree.1);
    assert_eq!(world.run(&["list", "--tree", store]), tree);

    let schema = world.run(&["schema"]);
    assert_eq!(schema.2, 0);
    assert_eq!(world.run(&["@nope", "schema"]), schema);
    // Help needs no session.
    let (out, _, code) = world.run(&["list", "--help"]);
    assert_eq!(code, 0);
    assert!(out.contains("STORE_FILE"));
    // An alias still resolves for help, so an unknown one fails as in the wrapper.
    let (out, err, code) = world.run(&["@nope", "list", "--help"]);
    assert_eq!((out.as_str(), code), ("", 1), "{err}");
    assert!(err.contains("No registered alias"), "{err}");
    // A leading token that is not a store stays a clap error.
    assert_eq!(world.run(&["nothing", "list"]).2, 2);
    // A token after `--` is a store.
    assert_eq!(world.run(&["list", "--", store]).2, 0);
    // An unknown first token stays a clap error.
    assert_eq!(world.run(&["@dut", "bogus"]).2, 2);
}

#[test]
fn alias_takes_an_existing_directory_as_a_value_and_last_duplicate_wins() {
    let world = World::new();
    world.register(&world.store);
    fs::create_dir(world.cwd.path().join("clk")).unwrap();
    let (out, err, code) = world.run(&["@dut", "find", "clk", "1"]);
    assert_eq!(code, 0, "{err}");
    assert_eq!(out, world.run(&["find", world.store(), "clk", "1"]).0);

    // A repeated key keeps the last value, as Python's JSON loader does.
    let entry = |trace: &str| json!({ "trace": trace }).to_string();
    let sessions = world.tmp.path().join("bwave/bwave_sessions.json");
    fs::write(
        &sessions,
        format!(
            r#"{{"dut": {}, "dut": {}}}"#,
            entry(world.cwd.path().join("old.fst").to_str().unwrap()),
            entry(world.store())
        ),
    )
    .unwrap();
    let (_, err, code) = world.run(&["@dut", "list"]);
    assert_eq!(code, 0, "{err}");
}

#[test]
fn store_follows_the_checkout() {
    let world = World::new();
    let root = world.cwd.path().canonicalize().unwrap();
    let trace_in = |name: &str, directory: &Path| {
        let trace = directory.join(name);
        fs::copy(&world.store, &trace).unwrap();
        trace
    };
    let checkout_store = |checkout: &Path| checkout.join(".booley/build/bwave/bwave_sessions.json");
    let relative = json!({"trace": "out/dut.fst"});

    // A checkout resolves a relative entry against itself, from a subdirectory.
    let main = root.join("main");
    fs::create_dir_all(main.join(".git")).unwrap();
    fs::write(main.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
    fs::create_dir_all(main.join("out")).unwrap();
    fs::create_dir_all(main.join("rtl")).unwrap();
    trace_in("dut.fst", &main.join("out"));
    world.write_sessions(&checkout_store(&main), &json!({"_last": relative}));
    let want = run_in(&main, world.tmp.path(), &["list", "out/dut.fst"]);
    assert_eq!(want.2, 0, "{}", want.1);
    assert_eq!(run_in(&main.join("rtl"), world.tmp.path(), &["list"]), want);

    // A linked worktree without its own `.booley` reads the temporary store.
    let tree = main.join("tree");
    fs::create_dir_all(&tree).unwrap();
    fs::write(tree.join(".git"), "gitdir: /repo/.git/worktrees/tree\n").unwrap();
    let (_, err, code) = run_in(&tree, world.tmp.path(), &["list"]);
    assert_eq!(code, 1);
    assert!(err.contains("no registered session"), "{err}");
    world.register(&world.store);
    assert_eq!(run_in(&tree, world.tmp.path(), &["list"]).2, 0);

    // Booley's own source, or a source checkout as `.booley`, uses the temporary store.
    for marker_dir in [".", ".booley"] {
        let source = root.join(format!("source{}", marker_dir.len()));
        fs::create_dir_all(source.join(".git")).unwrap();
        fs::write(source.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
        fs::create_dir_all(source.join(".booley")).unwrap();
        fs::write(
            source.join(marker_dir).join("pyproject.toml"),
            "[tool.booley]\nsource_checkout = true\n",
        )
        .unwrap();
        world.write_sessions(
            &checkout_store(&source),
            &json!({"_last": {"trace": "/nonexistent"}}),
        );
        assert_eq!(
            run_in(&source, world.tmp.path(), &["list"]).2,
            0,
            "{marker_dir}"
        );
    }

    // A symlinked `.booley` is refused too.
    #[cfg(unix)]
    {
        let linked = root.join("linked");
        fs::create_dir_all(linked.join(".git")).unwrap();
        fs::write(linked.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
        std::os::unix::fs::symlink(&main.join(".booley"), linked.join(".booley")).unwrap();
        assert_eq!(run_in(&linked, world.tmp.path(), &["list"]).2, 0);
    }

    // An unusable TMPDIR falls through to TEMP, as Python's gettempdir does.
    let other = tempfile::tempdir().unwrap();
    fs::create_dir_all(other.path().join("bwave")).unwrap();
    fs::copy(
        world.tmp.path().join("bwave/bwave_sessions.json"),
        other.path().join("bwave/bwave_sessions.json"),
    )
    .unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_bwave"))
        .arg("list")
        .current_dir(&root)
        .env("TMPDIR", root.join("missing"))
        .env("TEMP", other.path())
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(0));
}

#[test]
fn stored_markers_resolve_in_time_arguments() {
    let world = World::new();
    let sessions = world.tmp.path().join("bwave/bwave_sessions.json");
    let trace = json!(world.store()).to_string();
    // Written as text: labels list Markers in file order, a repeated key keeps
    // its first position and last value, and a non-integer value is skipped.
    fs::create_dir_all(sessions.parent().unwrap()).unwrap();
    fs::write(
        &sessions,
        format!(
            r#"{{"dut": {{"trace": {trace}, "markers":
                {{"b": 3, "a": 2, "dup": 1, "bad": "x", "dup": 4, "none": null, "frac": 2.5}}}},
                "odd": {{"trace": {trace}, "markers": [1]}},
                "num": {{"trace": {trace}, "markers": 5}}}}"#
        ),
    )
    .unwrap();

    let by_name = world.run(&["@dut", "wave", "-s", "*clk*", "-t", "a:b"]);
    let by_cycle = world.run(&[
        "wave",
        world.store(),
        "-s",
        "*clk*",
        "-t",
        "2c:3c",
        "--marker",
        "b",
        "3c",
        "--marker",
        "a",
        "2c",
        "--marker",
        "dup",
        "4c",
    ]);
    assert_eq!(by_name.2, 0, "{}", by_name.1);
    assert_eq!(by_name, by_cycle);

    let at = world.run(&["@dut", "value", "-t", "a", "-s", "*clk*"]);
    assert_eq!(
        at,
        world.run(&["value", world.store(), "--at", "2", "-s", "*clk*"])
    );

    for (args, want) in [
        (
            vec!["@dut", "value", "--at", "bad", "-s", "*clk*"],
            "unknown marker 'bad' on @dut (not a stored marker or valid time token).\n\
             Available markers: a, b, dup\n",
        ),
        (
            vec!["@odd", "value", "--at", "a", "-s", "*clk*"],
            "No markers are set on @odd.\n",
        ),
        (
            vec!["@num", "value", "--at", "a", "-s", "*clk*"],
            "No markers are set on @num.\n",
        ),
    ] {
        let (_, err, code) = world.run(&args);
        assert_eq!(code, 2, "{args:?}");
        assert!(err.contains(want), "{args:?}: {err}");
    }

    // A store path of its own resolves no Markers, with or without an alias.
    for args in [
        vec!["@dut", "value", world.store(), "--at", "a", "-s", "*clk*"],
        vec!["value", world.store(), "--at", "a", "-s", "*clk*"],
    ] {
        let (_, err, code) = world.run(&args);
        assert_eq!(code, 2, "{args:?}");
        assert!(err.contains("invalid time token"), "{args:?}: {err}");
    }
}

fn sessions_path(world: &World) -> PathBuf {
    world.tmp.path().join("bwave/bwave_sessions.json")
}

#[test]
fn register_writes_the_store_queries_read() {
    let world = World::new();
    let sessions = sessions_path(&world);
    fs::create_dir_all(sessions.parent().unwrap()).unwrap();
    fs::write(&sessions, "{ not json").unwrap();

    let (out, err, code) = world.run(&["register", world.store(), "--as", "dut"]);
    assert_eq!(
        (code, out),
        (0, format!("@dut -> {}\n", world.store())),
        "{err}"
    );
    assert!(err.contains("was unreadable; kept it as"), "{err}");
    assert!(err.contains("top scope: tb.dut"), "{err}");
    let kept = fs::read_dir(sessions.parent().unwrap())
        .unwrap()
        .filter_map(|entry| entry.ok()?.file_name().into_string().ok())
        .filter(|name| name.starts_with("bwave_sessions.json.unreadable-"))
        .count();
    assert_eq!(kept, 1);
    let want = world.run(&["list", world.store(), "--format", "json"]);
    assert_eq!(world.run(&["@dut", "list", "--format", "json"]), want);

    // Markers and entries Python wrote survive a registration byte for byte.
    let old = "{\n    \"trace\": \"/x/b\\udcff.fst\",\n    \"markers\": {\n      \"big\": 18446744073709551617\n    }\n  }";
    let mut document: String = fs::read_to_string(&sessions).unwrap();
    document = document.replacen("\n}", &format!(",\n  \"old\": {old}\n}}"), 1);
    let marked = document.replacen("\"dut\": {", "\"dut\": {\n    \"markers\": {\"m\": 5},", 1);
    fs::write(&sessions, marked).unwrap();
    let (_, err, code) = world.run(&["register", world.store(), "--as", "dut"]);
    assert_eq!(code, 0, "{err}");
    let text = fs::read_to_string(&sessions).unwrap();
    assert!(text.contains(old), "{text}");
    let parsed: serde_json::Value = serde_json::from_str(&text.replace(old, "null")).unwrap();
    assert_eq!(parsed["dut"]["markers"], json!({"m": 5}));
    assert_eq!(parsed["_last"]["trace"], json!(world.store()));
    assert!(text.ends_with("}\n"));
}

#[test]
fn register_refuses_what_the_wrapper_refuses() {
    let world = World::new();
    let dir = world.cwd.path();
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures");
    fs::copy(fixtures.join("small_clocked.vcd"), dir.join("raw.vcd")).unwrap();
    fs::write(dir.join("empty.fst"), [0u8; 40]).unwrap();
    fs::write(dir.join("trace_status.json"), "boom").unwrap();
    fs::write(dir.join("notes.txt"), "x").unwrap();
    fs::create_dir(dir.join("empty-dir")).unwrap();

    for (args, code, want) in [
        (
            vec!["register", "empty.fst", "--as", "a"],
            2,
            "not a queryable waveform store",
        ),
        (
            vec!["register", "empty.fst", "--as", "a"],
            2,
            "--- trace_status.json ---",
        ),
        (
            vec!["register", "raw.vcd", "--as", "a"],
            2,
            "bwave register raw.fst --as ALIAS",
        ),
        (
            vec!["register", "empty-dir", "--as", "a"],
            1,
            "No trace file found in empty-dir",
        ),
        (
            vec!["register", "notes.txt", "--as", "a"],
            1,
            "Not a trace file or directory: notes.txt",
        ),
        (
            vec!["register", "gone.fst", "--as", "a"],
            1,
            "Not a trace file",
        ),
    ] {
        let (out, err, got) = world.run(&args);
        assert_eq!((got, out.as_str()), (code, ""), "{args:?}: {err}");
        assert!(err.contains(want), "{args:?}: {err}");
    }
    assert!(!sessions_path(&world).exists());

    let (out, err, code) = world.run(&["register", "raw.vcd", "--as", "dut", "--build"]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("[bwave] wrote raw.fst ("), "{out}");
    assert!(
        err.contains("[bwave] building raw.fst from raw.vcd (--build)"),
        "{err}"
    );
    let listed = world.run(&["@dut", "list"]);
    assert_eq!(listed.2, 0, "{}", listed.1);
    assert!(listed.0.contains("clk"), "{}", listed.0);

    let (_, err, code) = world.run(&["register", "raw.vcd", "--as", "dut", "--build"]);
    assert_eq!(code, 2);
    assert!(err.contains("refusing to overwrite"), "{err}");
}

#[test]
fn inspect_prints_the_structural_verdict() {
    let world = World::new();
    let dir = world.cwd.path();
    let header = || {
        let mut bytes = vec![0u8];
        bytes.extend(329u64.to_be_bytes());
        bytes.extend([0u8; 321]);
        bytes
    };
    let with_block = |tag: u8, length: u64, count: usize| {
        let mut bytes = header();
        for _ in 0..count {
            bytes.push(tag);
            bytes.extend(length.to_be_bytes());
        }
        bytes
    };
    let mut viable = with_block(1, 16, 1);
    viable.extend([0u8; 8]);
    for (name, bytes, want) in [
        ("empty.fst", Vec::new(), "too_small"),
        ("junk.fst", b"not-an-fst".repeat(4), "malformed"),
        ("header.fst", header(), "no_value_changes"),
        ("viable.fst", viable, "viable"),
        ("overrun.fst", with_block(9, 999, 1), "malformed"),
        ("zero.fst", with_block(9, 0, 1), "malformed"),
        ("scan-limit.fst", with_block(9, 8, 10_000), "malformed"),
        (
            "short-block.fst",
            [header(), vec![9u8; 4]].concat(),
            "malformed",
        ),
    ] {
        fs::write(dir.join(name), bytes).unwrap();
        let (out, err, code) = world.run(&["inspect", "--", name]);
        assert_eq!(
            (code, err.as_str(), out.trim_end()),
            (0, "", want),
            "{name}"
        );
    }
    fs::create_dir(dir.join("dir.fst")).unwrap();
    for (name, want) in [("gone.fst", "missing"), ("dir.fst", "not_regular")] {
        let (out, err, code) = world.run(&["inspect", "--", name]);
        assert_eq!(
            (code, err.as_str(), out.trim_end()),
            (0, "", want),
            "{name}"
        );
    }
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink("loop.fst", dir.join("loop.fst")).unwrap();
        let (out, _, code) = world.run(&["inspect", "--", "loop.fst"]);
        assert_eq!((code, out.trim_end()), (0, "not_regular"));
    }
}

#[test]
fn register_survives_a_store_it_cannot_rewrite() {
    let world = World::new();
    let sessions = sessions_path(&world);
    fs::create_dir_all(sessions.parent().unwrap()).unwrap();
    let locked = "{\"a\\udcff\": {\"trace\": \"/x\"}}";
    fs::write(&sessions, locked).unwrap();

    let (out, err, code) = world.run(&["register", world.store(), "--as", "dut"]);
    assert_eq!(code, 0, "{err}");
    assert!(out.starts_with("@dut -> "), "{out}");
    assert!(err.contains("cannot rewrite; left it untouched"), "{err}");
    assert_eq!(fs::read_to_string(&sessions).unwrap(), locked);

    // A structurally usable store whose header the reader panics on still registers.
    fs::write(&sessions, "{}").unwrap();
    let mut bytes = vec![0u8];
    bytes.extend(329u64.to_be_bytes());
    bytes.extend([0u8; 321]);
    bytes.push(1);
    bytes.extend(16u64.to_be_bytes());
    bytes.extend([0u8; 8]);
    fs::write(world.cwd.path().join("cut.fst"), bytes).unwrap();
    let (out, err, code) = world.run(&["register", "cut.fst", "--as", "cut"]);
    assert_eq!(code, 0, "{err}");
    assert!(out.starts_with("@cut -> "), "{out}");
    assert!(err.contains("the reader failed"), "{err}");
    assert!(fs::read_to_string(&sessions).unwrap().contains("\"cut\""));
}

#[test]
fn register_keeps_a_store_with_invalid_utf8_aside() {
    let world = World::new();
    let sessions = sessions_path(&world);
    fs::create_dir_all(sessions.parent().unwrap()).unwrap();
    fs::write(&sessions, b"{\"a\": {\"trace\": \"/x/\xff.fst\"}}").unwrap();

    let (_, err, code) = world.run(&["register", world.store(), "--as", "dut"]);
    assert_eq!(code, 0, "{err}");
    assert!(err.contains("was unreadable; kept it as"), "{err}");
    let text = fs::read_to_string(&sessions).unwrap();
    assert!(text.contains("\"dut\""), "{text}");
}

#[cfg(unix)]
#[test]
fn register_replaces_a_linked_gitignore() {
    let world = World::new();
    let root = world.cwd.path();
    fs::create_dir_all(root.join(".git")).unwrap();
    fs::write(root.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
    let build = root.join(".booley/build");
    fs::create_dir_all(&build).unwrap();
    fs::write(root.join("star"), "*\n").unwrap();
    std::os::unix::fs::symlink(root.join("star"), build.join(".gitignore")).unwrap();

    let (_, err, code) = world.run(&["register", world.store(), "--as", "dut"]);
    assert_eq!(code, 0, "{err}");
    let ignore = build.join(".gitignore");
    assert!(!fs::symlink_metadata(&ignore)
        .unwrap()
        .file_type()
        .is_symlink());
    assert_eq!(fs::read_to_string(&ignore).unwrap(), "*\n");
}

#[test]
fn register_converts_a_sim_directory_once() {
    let world = World::new();
    let sim = world.cwd.path().join("sim");
    fs::create_dir(&sim).unwrap();
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures");
    fs::copy(fixtures.join("small_clocked.vcd"), sim.join("trace.vcd")).unwrap();

    let (out, err, code) = world.run(&["register", "sim", "--as", "dut"]);
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("[bwave] post-processing VCD -> .fst"), "{out}");
    assert!(out.contains("@dut -> sim/trace.fst"), "{out}");
    let listed = world.run(&["@dut", "list"]);
    assert_eq!(listed.2, 0, "{}", listed.1);
    assert!(listed.0.contains("clk"), "{}", listed.0);

    let (out, err, code) = world.run(&["register", "sim", "--as", "dut"]);
    assert_eq!(code, 0, "{err}");
    assert!(!out.contains("post-processing"), "{out}");
    assert!(out.contains("@dut -> sim/trace.fst"), "{out}");
}

#[test]
fn markers_edit_one_alias_and_keep_the_rest() {
    let world = World::new();
    let sessions = sessions_path(&world);
    fs::create_dir_all(sessions.parent().unwrap()).unwrap();
    let old = "{\n    \"trace\": \"/x/b\\udcff.fst\",\n    \"markers\": {\n      \"big\": 18446744073709551617\n    }\n  }";
    let dut = "{\n    \"trace\": \"/x/dut.fst\",\n    \"registered_at\": \"2026-01-01T00:00:00Z\",\n    \"note\": [1, 2],\n    \"markers\": {\n      \"m\": 5\n    }\n  }";
    fs::write(
        &sessions,
        format!("{{\n  \"old\": {old},\n  \"dut\": {dut}\n}}\n"),
    )
    .unwrap();

    let (out, err, code) = world.run(&["markers", "@dut", "set", "start", "10"]);
    assert_eq!((code, out), (0, "@dut: start = 10\n".to_string()), "{err}");
    let (out, err, code) = world.run(&["markers", "@dut", "delete", "m"]);
    assert_eq!(
        (code, out),
        (0, "@dut: deleted marker 'm'\n".to_string()),
        "{err}"
    );

    let text = fs::read_to_string(&sessions).unwrap();
    assert!(text.contains(old), "{text}");
    let parsed: serde_json::Value = serde_json::from_str(&text.replace(old, "null")).unwrap();
    assert_eq!(parsed["dut"]["markers"], json!({"start": 10}));
    assert_eq!(parsed["dut"]["note"], json!([1, 2]));
    assert_eq!(parsed["dut"]["trace"], json!("/x/dut.fst"));
    assert_eq!(
        parsed["dut"]["registered_at"],
        json!("2026-01-01T00:00:00Z")
    );

    // A path named `markers` in the working directory does not turn the command into a query.
    fs::create_dir(world.cwd.path().join("markers")).unwrap();
    fs::write(&sessions, "{\"_last\": {\"trace\": \"/x/t.fst\"}}\n").unwrap();
    let (out, err, code) = world.run(&["markers", "list"]);
    assert_eq!(
        (code, out),
        (0, "@_last: no markers\n".to_string()),
        "{err}"
    );

    // An unreadable store is no store: nothing is registered and nothing is moved aside.
    fs::write(&sessions, "{ not json").unwrap();
    let (_, err, code) = world.run(&["markers", "@dut", "set", "a", "1"]);
    assert_eq!(code, 1);
    assert!(err.contains("No registered alias '@dut'"), "{err}");
    assert_eq!(fs::read_to_string(&sessions).unwrap(), "{ not json");
    let kept = fs::read_dir(sessions.parent().unwrap())
        .unwrap()
        .filter_map(|entry| entry.ok()?.file_name().into_string().ok())
        .filter(|name| name.contains(".unreadable-"))
        .count();
    assert_eq!(kept, 0);

    // Markers holding a key this bwave cannot rewrite are left untouched.
    let locked = "{\"dut\": {\"trace\": \"/x\", \"markers\": {\"a\\udcff\": 1}}}";
    fs::write(&sessions, locked).unwrap();
    let (_, err, code) = world.run(&["markers", "@dut", "set", "start", "10"]);
    assert_eq!(code, 1);
    assert!(err.contains("cannot rewrite"), "{err}");
    assert_eq!(fs::read_to_string(&sessions).unwrap(), locked);
}
