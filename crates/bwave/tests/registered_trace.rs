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
