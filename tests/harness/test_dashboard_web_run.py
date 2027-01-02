"""`booley dashboard`: the Run form's choices, guards, and launch as JSON."""

from __future__ import annotations

import json
import re
import shutil
from html import escape
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from booley.harness import booley as tlr
from booley.harness.dashboard import launch, model, run_form
from booley.harness.dashboard.jobs import JobReader, JobSnapshot
from booley.harness.dashboard.review import RunFacts
from booley.harness.dashboard.specialist_form import NO_COVERAGE_RECORDS
from booley.harness.dashboard.targets import TargetsReader
from booley.harness.standalone_job import standalone_jobs_dir
from booley.runtime import job_records
from tests.builtin_source_guard import forbid_builtin_source_parsing
from tests.fusesoc_test_support import edit_while_read
from tests.harness import test_dashboard_run as run_tests
from tests.harness import test_dashboard_run_specialist as specialist_tests
from tests.harness import test_dashboard_web as web_tests
from tests.harness.test_dashboard_run import (
    ADMITTED_BY_MEMORY,
    FLOW_NAMES,
    WORK_UNIT_TIMEOUT,
    write_config,
    write_picker_project,
)
from tests.harness.test_dashboard_specialist_form import write_coverage_record
from tests.harness.test_dashboard_web import _job, _queued_world, _web
from tests.uvicorn_support import capture_serving

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

# The Project fixture of the snapshot tests, shared by assignment so a test finds it by name.
world = web_tests.world
empty_home = specialist_tests.empty_home
spawned = run_tests.spawned

TARGETS_BY_FLOW = {
    "fpga": ["fpga_fifo"],
    "lint": ["lint_fifo"],
    "mutation": ["sim_fifo", "sim_wide"],
    "sim": ["sim_fifo", "sim_wide"],
    "synth": ["synth_fifo"],
}
SIM_FIFO_RUNS = ["reset", "stress", "stress+short", "stress+soak", "slow"]

# Every Run route with the parameters that make it answer for a worktree.
POSTS = ("command", "check", "submit")
ROUTES = {
    "entries": {},
    "targets": {"flow": "sim"},
    "tests": {"target": "sim_fifo"},
    "form": {"kind": "flow", "name": "sim"},
}


def _app(world):
    return _web().create_app(world.main, world.booley, proc_root=world.proc, cgroup=world.cgroup)


def _client(world) -> TestClient:
    return TestClient(_app(world), base_url="http://127.0.0.1:8090")


ORIGIN = {"Origin": "http://127.0.0.1:8090"}
LOCALHOST = {"Host": "localhost:8090", "Origin": "http://localhost:8090"}
JSON = {"Content-Type": "application/json"}


def _post(client, route, worktree, body=None, headers=ORIGIN, **content):
    """POST *body* as JSON for `worktree` (a path, or the query parameters themselves)."""
    params = worktree if isinstance(worktree, dict) else {"worktree": str(worktree)}
    return client.post(
        f"/api/run/{route}",
        params=params,
        headers=headers,
        **({"json": body} if body is not None else content),
    )


def _run(name, **fields):
    return {"kind": "specialist" if name == "reviewer" else "flow", "name": name, **fields}


def _get(client, route, worktree, **params):
    response = client.get(f"/api/run/{route}", params={"worktree": str(worktree), **params})
    assert response.status_code == 200, response.text
    return response.json()


def test_entries_list_the_flows_and_specialists_the_worktree_enables(world, monkeypatch):
    forbid_builtin_source_parsing(monkeypatch)
    write_config(
        world.wt,
        "[flows.fpga]\nenabled = false\n[specialists.coverage_analyst]\nenabled = false\n",
    )
    write_config(world.other, "not = [valid")
    with _client(world) as client:
        wt, main, broken = (
            _get(client, "entries", w) for w in (world.wt, world.main, world.other)
        )

    assert [flow["name"] for flow in wt["flows"]] == ["lint", "mutation", "sim", "synth"]
    assert [item["name"] for item in wt["specialists"]] == ["reviewer"]
    assert all(item["blurb"] for item in (*wt["flows"], *wt["specialists"]))
    assert wt["specialists_problem"] == ""
    assert [flow["name"] for flow in main["flows"]] == FLOW_NAMES
    assert [item["name"] for item in main["specialists"]] == ["coverage_analyst", "reviewer"]
    assert broken["specialists"] == []
    assert broken["specialists_problem"].startswith("EndpointConfigError")


def test_targets_equal_booley_targets_for_and_tests_list_variants(world, capsys):
    write_picker_project(world.wt)
    with _client(world) as client:
        for flow in FLOW_NAMES:
            body = _get(client, "targets", world.wt, flow=flow)
            argv = ["targets", "--for", "sim" if flow == "mutation" else flow, "--json"]
            assert tlr._cmd_targets(tlr._build_parser().parse_args(argv), world.wt) == 0
            surface = json.loads(capsys.readouterr().out)
            cli = [t["selector"] for core in surface["cores"] for t in core["targets"]]
            assert body == {"targets": TARGETS_BY_FLOW[flow], "problem": ""}
            assert sorted(body["targets"]) == sorted(cli)
        tests = _get(client, "tests", world.wt, target="sim_fifo")

    assert tests == {"runs": SIM_FIFO_RUNS, "problem": ""}


def test_flow_form_places_every_option_with_the_extra_arguments(world, monkeypatch):
    with _client(world) as client:
        for flow in FLOW_NAMES:
            body = _get(client, "form", world.wt, kind="flow", name=flow)
            shown = {s for field in body["fields"] for s in field["spellings"]}
            listed = {s for spellings in body["extra"]["options"] for s in spellings}
            assert shown | listed == launch.form(flow).placed()
            assert body["extra"]["hint"] == launch.form(flow).extra_hint()
            assert body["extra"]["hint"].startswith("Typed as on the command line")
        sim = _get(client, "form", world.wt, kind="flow", name="sim")
        # No public entry point builds a Flow with an unplaced group.
        monkeypatch.delitem(run_form.GROUP_PLACEMENT, "Lint options")
        lint = _get(client, "form", world.wt, kind="flow", name="lint")

    assert {"dest": "target", "kind": "target"}.items() <= next(
        f for f in sim["fields"] if f["dest"] == "target"
    ).items()
    assert "'Lint options'" in lint["problem"]
    assert lint["fields"] == []
    hint = "Typed as on the command line; quote a value with spaces."
    assert lint["extra"] == {"hint": hint, "options": []}


def test_specialist_forms_follow_the_values_given(world):
    run = _job(world, "run-cov", world.wt, report={})
    invocation = run.parent / "flow-reports" / "sim" / "run-cov"
    write_coverage_record(invocation, "uart")
    with _client(world) as client:

        def form(name, **values):
            return _get(client, "form", world.wt, kind="specialist", name=name, **values)

        spec = form("reviewer", focus="spec", more="on")
        tb = form("reviewer", category="tb")
        coverage = form("coverage_analyst")

    assert [f["dest"] for f in spec["fields"]] == [
        *("category", "focus", "spec", "scope", "instruction", "more", "timeout")
    ]
    assert spec["values"]["category"] == "rtl"
    assert spec["note"]
    assert tb["values"]["focus"] == "quality"
    assert "spec" not in [f["dest"] for f in tb["fields"]]
    assert [f["dest"] for f in coverage["fields"]] == ["coverage_record", "instruction", "more"]
    (record,) = coverage["coverage_records"]
    assert record["path"].endswith("targets/uart/coverage.json")
    assert record["label"].startswith("uart")


def test_run_routes_refuse_an_unaccepted_worktree_like_the_snapshot(world, tmp_path, spawned):
    outside = tmp_path / "outside"
    outside.mkdir()
    cases = [
        ({}, 400),
        ({"worktree": "wt"}, 400),
        ({"worktree": str(tmp_path / "nowhere")}, 404),
        ({"worktree": str(outside)}, 404),
    ]
    with _client(world) as client:
        for params, status in cases:
            expected = client.get("/api/snapshot", params=params)
            assert expected.status_code == status
            for route, extra in ROUTES.items():
                # The worktree is refused before the route's own parameters are read.
                for given in (extra, {}):
                    answer = client.get(f"/api/run/{route}", params={**params, **given})
                    assert (answer.status_code, answer.json()) == (status, expected.json())
            for route in POSTS:
                answer = _post(client, route, params, _run("lint"))
                assert answer.status_code == status
                assert answer.json() == expected.json()
    assert spawned == []


@pytest.mark.parametrize("booley_toml", ["no-features", "unparsable"])
def test_served_app_serves_run_routes_without_feature_flags(world, monkeypatch, booley_toml):
    content = b'[project]\nname = "demo"\n' if booley_toml == "no-features" else b"not = [valid"
    (world.booley / "config").mkdir(parents=True, exist_ok=True)
    (world.booley / "config" / "booley.toml").write_bytes(content)
    _job(world, "serve-1", world.wt, session=None)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    served = capture_serving(monkeypatch)
    assert _web().serve(world.main, 0) == 0

    app = served[0][0]
    assert isinstance(app, Starlette)
    with TestClient(app, base_url="http://127.0.0.1:8090") as client:
        snap = client.get("/api/snapshot", params={"worktree": str(world.wt)})
        assert snap.status_code == 200
        assert any(j["run_id"] == "serve-1" for j in snap.json()["results"]["jobs"])
        for route, params in ROUTES.items():
            query = {"worktree": str(world.wt), **params}
            assert client.get(f"/api/run/{route}", params=query).status_code == 200
        for route in POSTS:
            # A body that is no JSON object is refused before anything is read or started.
            assert _post(client, route, world.wt, []).status_code == 400


@pytest.mark.parametrize(
    ("route", "params", "status"),
    [
        ("targets", {}, 400),
        ("targets", {"flow": "nope"}, 404),
        ("tests", {}, 400),
        ("form", {"name": "sim"}, 400),
        ("form", {"kind": "flow"}, 400),
        ("form", {"kind": "flow", "name": "nope"}, 404),
        ("form", {"kind": "specialist", "name": "custom"}, 404),
        ("form", {"kind": "other", "name": "sim"}, 404),
    ],
)
def test_run_routes_refuse_unknown_entries_and_missing_parameters(world, route, params, status):
    with _client(world) as client:
        answer = client.get(f"/api/run/{route}", params={"worktree": str(world.wt), **params})

    assert answer.status_code == status
    assert list(answer.json()) == ["error"]


def test_a_read_that_fails_is_the_problem_not_a_server_error(world, monkeypatch):
    with _client(world) as client:
        none_fit = _get(client, "targets", world.wt, flow="sim")
        # Both readers raise StaleTargetCatalogError.
        (world.wt / "a.core").write_bytes(b"CAPI=2:\nname: acme:ip:edited:1.0\n")
        edit_while_read(monkeypatch, world.wt / "a.core")
        listing = _get(client, "targets", world.wt, flow="sim")
        tests = _get(client, "tests", world.wt, target="sim_fifo")
        monkeypatch.setattr(launch.Launcher, "form", _crash)
        built = _get(client, "form", world.wt, kind="specialist", name="reviewer")

    no_fit = "No Target here can be driven by this Flow; type Targets in the extra arguments."
    assert none_fit == {"targets": [], "problem": no_fit}
    assert listing["targets"] == [] and listing["problem"].startswith("Targets unavailable: ")
    assert listing["problem"].endswith(". Type Targets in the extra arguments.")
    assert tests["runs"] == [] and tests["problem"].startswith("Tests unavailable: ")
    assert tests["problem"].endswith(". Type Test Runs in the extra arguments.")
    assert built == {"kind": "specialist", "problem": "RuntimeError: cannot build"}


def _crash(*_args):
    raise RuntimeError("cannot build")


def test_a_coverage_records_read_that_fails_lists_none(world, monkeypatch):
    from booley.harness.dashboard import web_run  # a module the base lacks: import in the test

    def crash(*_args):
        raise OSError("unreadable")

    with _client(world) as client:
        none_finished = _get(client, "form", world.wt, kind="specialist", name="coverage_analyst")
        monkeypatch.setattr(web_run, "finished_coverage_records", crash)
        coverage = _get(client, "form", world.wt, kind="specialist", name="coverage_analyst")

    for answered in (none_finished, coverage):
        assert answered["coverage_records"] == []
        field = answered["fields"][0]
        assert (field["dest"], field["hint"]) == ("coverage_record", NO_COVERAGE_RECORDS)


REVIEWER = _run("reviewer", values={"focus": "bugs", "scope": "fifo.v"})
REVIEWER_ARGV = ["--category", "rtl", "--focus", "bugs", "--scope", "fifo.v"]


@pytest.mark.parametrize(
    ("body", "status", "expected"),
    [
        pytest.param(
            _run("sim", values={"target": "sim_fifo", "test": ["a", "b"]}, extra="--seed 3"),
            200,
            "booley flow sim --target sim_fifo --test a --test b --seed 3",
            id="flow",
        ),
        pytest.param(_run("sim", extra="'x"), 422, "unbalanced quotes: No closing", id="quotes"),
        pytest.param(
            _run("reviewer", values={"focus": "bugs"}),
            422,
            "Scope is empty: name the files to review",
            id="specialist-incomplete",
        ),
        pytest.param(
            REVIEWER, 200, "booley specialist reviewer " + " ".join(REVIEWER_ARGV), id="specialist"
        ),
    ],
)
def test_command_route_quotes_the_form_or_returns_its_error(
    world, empty_home, body, status, expected
):
    with _client(world) as client:
        answer = _post(client, "command", world.wt, body)

    assert answer.status_code == status
    reply = answer.json()
    if status == 200:
        assert reply["command"].partition(" && ")[2] == expected
    else:
        assert expected in reply["error"]


@pytest.mark.parametrize("route", ["check", "submit"])
def test_a_parser_rejection_is_returned_and_starts_no_job(world, spawned, route):
    with _client(world) as client:
        answer = _post(client, route, world.wt, _run("lint", extra="--no-such-option"))

    assert answer.status_code == 422
    assert "unrecognized arguments: --no-such-option" in answer.json()["error"]
    assert spawned == []
    assert not list(standalone_jobs_dir(world.booley).glob("*"))


@pytest.mark.parametrize(
    ("body", "status"),
    [
        pytest.param({"kind": 1, "name": "lint"}, 400, id="kind-not-text"),
        pytest.param(_run("lint", values={"target": 1}), 400, id="value-not-text"),
        pytest.param(_run("lint", values={"target": ["a"]}), 400, id="list-for-a-text-field"),
        pytest.param(_run("reviewer", values={"scope": ["a"]}), 400, id="list-for-specialist"),
        pytest.param(_run("reviewer", extra="--x"), 400, id="specialist-extra"),
        pytest.param(_run("nope"), 404, id="unknown-flow"),
        pytest.param({"kind": "other", "name": "lint"}, 404, id="unknown-kind"),
    ],
)
def test_a_malformed_or_unknown_run_is_refused_before_any_check(world, spawned, body, status):
    with _client(world) as client:
        answers = [_post(client, route, world.wt, body) for route in POSTS]

    assert [answer.status_code for answer in answers] == [status] * 3
    assert all(list(answer.json()) == ["error"] for answer in answers)
    assert spawned == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            _run("lint"),
            [
                ADMITTED_BY_MEMORY,
                "Warning: 2 unfinished Jobs in this worktree (run-r, run-q)",
                "Warning: 1 uncommitted change in this worktree",
            ],
            id="warnings",
        ),
        pytest.param(_run("synth"), [ADMITTED_BY_MEMORY, WORK_UNIT_TIMEOUT], id="timeout"),
        pytest.param(
            REVIEWER,
            [
                ADMITTED_BY_MEMORY,
                "Model: <the Specialist's model> on the claude Agent CLI",
                "Uses model tokens on the claude Agent CLI's credential (auth = api_key)",
                "Timeout: 30m 00s per model call",
            ],
            id="specialist",
        ),
    ],
)
def test_check_returns_the_review_screen_lines(world, empty_home, monkeypatch, body, expected):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    write_config(world.wt, '[agent]\nauth = "api_key"\n')
    if body["name"] == "lint":
        _queued_world(world)
        (world.wt / "notes.txt").write_bytes(b"draft\n")
    with _client(world) as client:
        answer = _post(client, "check", world.wt, body)
        quoted = _post(client, "command", world.wt, body)

    assert (answer.status_code, quoted.status_code) == (200, 200)
    reply = answer.json()
    # The model is the settings' default, which a release changes: the line's shape is the contract.
    shown = [re.sub(r"^Model: \S+", "Model: <the Specialist's model>", t) for t in reply["lines"]]
    assert shown == expected
    assert reply["command"] == quoted.json()["command"]
    assert reply["refusal"] == ""


@pytest.mark.parametrize("reverse", [False, True])
def test_unfinished_jobs_are_named_oldest_first_whatever_the_listing_order(world, reverse):
    _queued_world(world)
    _job(world, "run-legacy", None, status="running", pid=7003)
    jobs = JobReader(world.booley, main=world.main, proc_root=world.proc).read().jobs
    listed = tuple(sorted(jobs, key=lambda job: job.record.run_id, reverse=reverse))
    occupants = model.worktree_occupants(JobSnapshot(listed), world.wt)
    in_main = model.worktree_occupants(JobSnapshot(listed), world.main)

    assert occupants.unfinished_jobs == ("run-r", "run-q")
    assert in_main.unfinished_jobs == ("run-legacy",)


@pytest.mark.parametrize(
    ("body", "argv", "handles"),
    [
        pytest.param(_run("lint"), ["booley", "flow", "lint"], "stored", id="busy-queue"),
        pytest.param(
            REVIEWER,
            ["booley", "specialist", "reviewer", *REVIEWER_ARGV],
            "stored",
            id="specialist",
        ),
        pytest.param(_run("lint"), ["booley", "flow", "lint"], "malformed", id="no-handle"),
    ],
)
def test_submit_starts_a_standalone_job_listed_under_now_as_yours(
    world, empty_home, spawned, monkeypatch, body, argv, handles
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    write_config(world.wt, '[agent]\nauth = "api_key"\n')
    _queued_world(world)  # the memory class is busy and one Job waits: nothing refuses a launch
    if handles == "malformed":
        (world.booley / "common" / "runtime" / "job-handles").mkdir(parents=True)
        (world.booley / "common" / "runtime" / "job-handles" / "map.json").write_bytes(b"not json")
    with _client(world) as client:
        answer = _post(client, "submit", world.wt, body)
        listed = client.get("/api/snapshot", params={"worktree": str(world.wt)}).json()["now"]

    assert answer.status_code == 200
    run_id, handle = answer.json()["run_id"], answer.json()["handle"]
    record = job_records.read_record(run_id, standalone_jobs_dir(world.booley))
    assert record is not None
    assert (record.work_dir, record.client, record.argv) == (str(world.wt.resolve()), None, argv)
    assert handle.startswith("J-")
    assert handle.endswith("?") == (handles == "malformed")
    assert len(spawned) == 1
    assert [row["owner"] for row in listed if row["handle"] == handle] == ["you"]


def test_a_refused_auth_check_is_returned_and_not_submitted(world, empty_home, spawned):
    write_config(world.wt, '[agent]\nauth = "api_key"\n')
    refusal = (
        "Refused: [agent] auth = 'api_key' but ANTHROPIC_API_KEY is not set"
        " \u2014 export it, or switch auth to 'subscription'. Copy command still works."
    )
    with _client(world) as client:
        checked = _post(client, "check", world.wt, REVIEWER)
        submitted = _post(client, "submit", world.wt, REVIEWER)

    assert (checked.status_code, submitted.status_code) == (200, 422)
    assert checked.json()["refusal"] == refusal
    assert submitted.json() == {"error": refusal}
    assert spawned == []


def _pass_argument_check(monkeypatch):
    """Accept every run without the check's child process, which an overloaded host can time out."""
    passed = launch.CheckResult(facts=RunFacts("memory", dry_run=False))
    monkeypatch.setattr(launch.Launcher, "check", lambda *_args: passed)  # boundary: child process


NUL_EXTRA = "--target 'a\x00b'"  # the argument check itself raises on a NUL byte
CHECK_FAILED = "Argument check failed: embedded null"  # CPython's next word differs by platform


@pytest.mark.parametrize(
    ("route", "extra", "reason"),
    [
        pytest.param("submit", "", "Could not start the Job: ", id="record"),
        pytest.param("check", NUL_EXTRA, CHECK_FAILED, id="check"),
        pytest.param("submit", NUL_EXTRA, CHECK_FAILED, id="check-on-submit"),
    ],
)
def test_a_run_that_cannot_start_is_a_server_error_with_its_reason(
    world, spawned, monkeypatch, route, extra, reason
):
    if not extra:
        _pass_argument_check(monkeypatch)
        standalone_jobs_dir(world.booley).parent.mkdir(parents=True)
        standalone_jobs_dir(world.booley).write_bytes(b"")  # a file where the records belong
    with _client(world) as client:
        answer = _post(client, route, world.wt, _run("lint", extra=extra))

    assert answer.status_code == 500
    assert answer.json()["error"].startswith(reason)
    assert spawned == []


@pytest.mark.parametrize("route", POSTS)
@pytest.mark.parametrize(
    ("headers", "content", "status"),
    [
        pytest.param({"Origin": "http://evil.example"}, {"json": _run("lint")}, 403, id="foreign"),
        pytest.param({}, {"json": _run("lint")}, 403, id="no-origin"),
        pytest.param(
            {"Origin": "http://evil.example", "Host": "evil.example"},
            {"json": _run("lint")},
            403,
            id="rebound-name",
        ),
        pytest.param(
            {**ORIGIN, "Host": "localhost:8090"},
            {"json": _run("lint")},
            403,
            id="localhost-host-ip-origin",
        ),
        pytest.param(
            {"Origin": LOCALHOST["Origin"]},
            {"json": _run("lint")},
            403,
            id="ip-host-localhost-origin",
        ),
        pytest.param(
            {"Origin": "https://127.0.0.1:8090"}, {"json": _run("lint")}, 403, id="https"
        ),
        pytest.param(ORIGIN, {"data": {"kind": "flow", "name": "lint"}}, 415, id="form-encoded"),
        pytest.param(ORIGIN, {"content": b"{", "headers": JSON}, 400, id="not-json"),
        pytest.param(ORIGIN, {"json": [_run("lint")]}, 400, id="not-an-object"),
    ],
)
def test_a_launch_from_another_origin_or_without_json_starts_nothing(
    world, spawned, route, headers, content, status
):
    with _client(world) as client:
        answer = client.post(
            f"/api/run/{route}",
            params={"worktree": str(world.wt)},
            **{**content, "headers": {**headers, **content.get("headers", {})}},
        )

    assert answer.status_code == status
    assert list(answer.json()) == ["error"]
    assert spawned == []
    assert not list(standalone_jobs_dir(world.booley).glob("*"))


def test_a_launch_from_the_page_named_localhost_passes_the_guard(world):
    with _client(world) as client:
        answer = _post(client, "command", world.wt, _run("lint"), headers=LOCALHOST)

    assert answer.status_code == 200, answer.text
    assert answer.json()["command"].partition(" && ")[2] == "booley flow lint"


@pytest.mark.parametrize("kind", ["flow", "specialist"])
def test_a_form_that_cannot_be_built_launches_a_flow_from_its_extra_arguments(
    world, spawned, monkeypatch, kind
):
    if kind == "flow":
        # No public entry point builds a Flow with an unplaced group.
        monkeypatch.delitem(run_form.GROUP_PLACEMENT, "Lint options")
        run = _run("lint", extra="--dry-run")
    else:
        # No public entry point makes a Specialist's form fail to build.
        monkeypatch.setattr(launch.Launcher, "form", _crash)
        run = _run("reviewer")
    with _client(world) as client:
        answers = [_post(client, route, world.wt, run) for route in POSTS]

    statuses = [answer.status_code for answer in answers]
    if kind == "specialist":
        assert statuses == [422] * 3
        assert [a.json() for a in answers] == [{"error": "RuntimeError: cannot build"}] * 3
        assert spawned == []
        return
    assert statuses == [200] * 3
    command, _checked, submitted = (answer.json() for answer in answers)
    assert command["command"].endswith("booley flow lint --dry-run")
    record = job_records.read_record(submitted["run_id"], standalone_jobs_dir(world.booley))
    assert record is not None and record.argv == ["booley", "flow", "lint", "--dry-run"]
    assert len(spawned) == 1


def _probe(
    client, wt, tmp_path, calls, steps, *, responses=None, reject=None, held=(), copy_fails=False
):
    """Run the served page for *wt* through *steps*, answered as *client* answers *calls*.

    A call is ``(route, query, body)``: a GET of the Run route, or a POST of *body*. The page must
    send exactly those requests in that order. Returns the probe's output and the real answers.
    """
    page = client.get("/", params={"worktree": str(wt)})
    refs = web_tests._References()
    refs.feed(page.text)
    scripts = [client.get(url).text for url in refs.urls if url.endswith(".js")]
    routes: dict = {}
    answers = []
    for index, (route, query, body) in enumerate(calls):
        params = {"worktree": str(wt), **query}
        reply = (
            client.get(f"/api/run/{route}", params=params)
            if body is None
            else _post(client, route, wt, body)
        )
        is_json = reply.headers["content-type"].startswith("application/json")
        answers.append(
            {
                "status": reply.status_code,
                **({"body": reply.json()} if is_json else {"text": reply.text}),
            }
        )
        sent = {"reject": "refused"} if index == reject else answers[-1]
        sent = {**sent, "held": index in held}
        routes.setdefault(f"/api/run/{route}", []).append(sent)
    scenario = {
        "search": web_tests._search(wt),
        "hidden": refs.hidden,
        "responses": [r or web_tests._reply(client, wt) for r in responses or [None]],
        "routes": routes,
        "steps": steps,
        "copyFails": copy_fails,
    }
    probe = web_tests._run_page(";\n".join(scripts), scenario, tmp_path)
    asked = [
        (
            f.get("method") or "GET",
            urlparse(f["url"]).path,
            {key: value for key, [value] in parse_qs(urlparse(f["url"]).query).items()},
            f.get("body"),
        )
        for f in probe["fetches"]
        if "/api/run/" in f["url"]
    ]
    expected = [
        (
            "GET" if body is None else "POST",
            f"/api/run/{route}",
            {"worktree": str(wt), **query},
            body,
        )
        for route, query, body in calls
    ]
    assert asked == expected
    return probe, answers


def _edit(dest, value, kind="text", **target):
    event = "input" if kind == "text" else "change"
    target = {"dataset": {"dest": dest}, "type": kind, "value": value, **target}
    return {event: "run-fields", "target": target}


def _choose(entry):
    return {"pick": entry}


def _key(key, **modifiers):
    return {"key": key, "on": "run-entry", **modifiers}


def _entry_values(markup):
    return re.findall(r'<div role="option"[^>]*data-value="([^"]*)"', markup)


def _active_entry(view):
    """The value of the open picker's active option, the one its control points at."""
    listbox = view["run-entry-list"]
    assert listbox["hidden"] is False
    assert view["run-entry"]["attributes"]["aria-expanded"] == "true"
    assert listbox["html"].count("is-active") == 1
    active = view["run-entry"]["attributes"]["aria-activedescendant"]
    option = f'id="{active}" class="run-entry-option is-active" data-value="([^"]*)"'
    return re.search(option, listbox["html"])[1]


def _assert_closed(view):
    assert view["run-entry-list"]["hidden"] is True
    assert view["run-entry"]["attributes"]["aria-expanded"] == "false"
    assert "aria-activedescendant" not in view["run-entry"]["attributes"]


def _assert_open_keys_on_the_chosen_entry(views):
    """Up opens on the chosen entry; Alt+Up chooses it again (nothing to read); Alt+Down and Space open."""
    up, alt_up, alt_down, escape, space, escape_open, escape_closed = views
    assert _active_entry(up) == "flow:lint"
    _assert_closed(alt_up)
    assert alt_up["run-entry"]["html"] == "lint"
    assert _active_entry(alt_down) == "flow:lint"
    _assert_closed(escape)
    assert _active_entry(space) == "flow:lint"
    _assert_closed(escape_open)
    assert escape_open["run"]["hidden"] is False
    assert escape_closed["run"]["hidden"] is True


def _option_values(markup, dest=None):
    if dest:
        markup = re.search(rf'<select data-dest="{dest}">(.*?)</select>', markup)[1]
    return re.findall(r'<option value="([^"]*)"', markup)


ENTRIES = ("entries", {}, None)
RUN = {"click": "run-button"}
REVIEW = {"click": "run-check"}
SUBMIT = {"click": "run-submit"}


@pytest.mark.parametrize("case", ["ready", "refused", "unanswered"])
def test_run_button_is_always_visible_in_the_top_bar_without_probing(world, tmp_path, case):
    wt = tmp_path / "nowhere" if case == "refused" else world.wt
    with _client(world) as client:
        page = client.get("/", params={"worktree": str(world.wt)}).text
        css = client.get("/assets/dashboard.css").text
        probe, answers = _probe(
            client, wt, tmp_path, [ENTRIES], [RUN], reject=0 if case == "unanswered" else None
        )

    refs = web_tests._References()
    refs.feed(page)
    top_bar = (
        r'<header id="topbar" class="topbar">.*?'
        r'id="worktree-header".*?'
        r'id="worktree-switch"[^>]*href="/"[^>]*hidden.*?'
        r'<button id="run-button" class="primary"'
        r' type="button"\s+aria-expanded="false" aria-controls="run">Run</button>.*?'
        r'id="worktree-stats"[^>]*hidden.*?'
        r"</header>"
    )
    assert re.search(top_bar + r'\s*<section id="run".*?<main>', page, re.S)
    assert "topbar" not in refs.hidden and "run-button" not in refs.hidden
    assert "<dialog" not in page
    assert re.search(r"\.topbar\s*\{[^}]*position:\s*sticky", css)
    assert re.search(r"button\.primary \{[^}]*var\(--primary\)", css)
    assert re.search(r"button\.primary:disabled \{[^}]*opacity", css)  # Submit looks disabled
    loaded, opened = probe["views"]
    assert loaded["run-button"]["hidden"] is False
    assert opened["run"]["hidden"] is False
    assert opened["run-button"]["attributes"]["aria-expanded"] == "true"
    body = answers[0].get("body", {})
    expected_problem = "refused" if case == "unanswered" else body.get("error", "")
    assert opened["run-problem"]["text"] == expected_problem
    assert "run-entry-list" in opened, "the page has no entry picker listbox"
    listbox = opened["run-entry-list"]["html"]
    assert _entry_values(listbox) == (
        [
            *(f"flow:{flow['name']}" for flow in body["flows"]),
            *(f"specialist:{item['name']}" for item in body["specialists"]),
        ]
        if case == "ready"
        else []
    )
    combobox = re.search(r'<div id="run-entry"[^>]*>', page)[0]
    for attribute in (
        'role="combobox"',
        'tabindex="0"',
        'aria-haspopup="listbox"',
        'aria-controls="run-entry-list"',
        'aria-labelledby="run-entry-label"',
        'aria-describedby="run-entry-blurb"',
    ):
        assert attribute in combobox
    assert re.search(r'<div id="run-entry-list"[^>]*role="listbox"', page)
    assert '<select id="run-entry"' not in page
    if case == "ready":
        groups = re.findall(
            r'<div role="group" aria-labelledby="([^"]+)"><div id="\1"[^>]*>([^<]+)</div>', listbox
        )
        assert [label for _id, label in groups] == ["Booley Flows", "Specialists"]
        for item in (*body["flows"], *body["specialists"]):
            assert (
                f'<span class="run-entry-name">{item["name"]}</span>'
                f'<span class="run-entry-desc">{escape(item["blurb"])}</span>'
            ) in listbox.replace("&#39;", "&#x27;")
    rules = re.findall(r"^(\.run-entry[^{]*)\{([^}]*)\}", css, re.M)
    assert not re.search(r"#[0-9a-fA-F]{3}|rgba?\(", "".join(rule for _selector, rule in rules))
    styles = {name.strip(): rule for selector, rule in rules for name in selector.split(",")}
    assert "background: var(--card)" in styles[".run-entry-list"]
    assert "font-weight: 600" in styles[".run-entry-name"]
    for name in (".run-entry-desc", ".run-entry-blurb"):
        assert "color: var(--muted-foreground)" in styles[name]
        assert "white-space: normal" in styles[name]


def test_entry_picker_works_from_the_keyboard_and_closes_without_choosing(world, tmp_path):
    write_picker_project(world.wt)
    calls = [ENTRIES]
    for name in ("lint", "synth", "lint"):
        calls += [
            ("form", {"kind": "flow", "name": name}, None),
            ("targets", {"flow": name}, None),
            ("command", {}, _run(name, values={}, extra="")),
        ]
    steps = [
        RUN,
        _key("ArrowDown"),
        _key("End"),
        _key("Home"),
        _key("ArrowDown"),
        _key("Escape"),
        _key("s"),
        _key("y"),
        _key("Tab"),
        _key("Enter"),
        _key("l"),
        _key(" "),
        {"wait": 600},
        _key(" "),
        _key("ArrowDown"),
        _key("s"),
        _key("s"),
        _key("Enter"),
        _key("ArrowDown"),
        {"blur": "run-entry"},
        _choose("flow:lint"),
        _key("ArrowUp"),
        _key("ArrowUp", altKey=True),
        _key("ArrowDown", altKey=True),
        _key("Escape"),
        _key(" "),
        _key("Escape"),
        _key("Escape"),
    ]
    with _client(world) as client:
        probe, answers = _probe(client, world.wt, tmp_path, calls, steps)

    views = probe["views"]
    blurbs = {flow["name"]: flow["blurb"] for flow in answers[0]["body"]["flows"]}
    _assert_closed(views[1])
    assert _active_entry(views[2]) == "flow:fpga"
    assert 'aria-selected="true"' not in views[2]["run-entry-list"]["html"]
    assert [_active_entry(views[i]) for i in (3, 4, 5)] == [
        "specialist:reviewer",
        "flow:fpga",
        "flow:lint",
    ]
    # Escape closes the list only: the form stays open and nothing is chosen.
    _assert_closed(views[6])
    assert views[6]["run"]["hidden"] is False
    assert "Choose a Flow or Specialist" in views[6]["run-entry"]["html"]
    assert [_active_entry(views[i]) for i in (7, 8)] == ["flow:sim", "flow:synth"]
    _assert_closed(views[9])
    assert [_active_entry(views[i]) for i in (10, 11, 12)] == [
        "flow:fpga",
        "flow:lint",
        "flow:lint",
    ]
    assert "Choose a Flow or Specialist" in views[12]["run-entry"]["html"]
    _assert_closed(views[14])
    assert views[14]["run-entry"]["html"] == "lint"
    assert views[14]["run-entry-blurb"]["hidden"] is False
    assert views[14]["run-entry-blurb"]["text"] == blurbs["lint"]
    assert _active_entry(views[15]) == "flow:lint"
    assert 'data-value="flow:lint" aria-selected="true"' in views[15]["run-entry-list"]["html"]
    assert [_active_entry(views[i]) for i in (16, 17)] == ["flow:sim", "flow:synth"]
    _assert_closed(views[18])
    assert views[18]["run-entry"]["html"] == "synth"
    assert views[18]["run-entry-blurb"]["text"] == blurbs["synth"]
    assert _active_entry(views[19]) == "flow:synth"
    _assert_closed(views[20])
    assert views[20]["run-entry"]["html"] == "synth"
    assert views[21]["run-entry"]["html"] == "lint"
    _assert_open_keys_on_the_chosen_entry(views[22:])
    keys = probe["keys"]
    assert keys[4] == {"key": "Escape", "prevented": True, "stopped": True}
    assert keys[7] == {"key": "Tab", "prevented": False, "stopped": False}
    assert keys[-1] == {"key": "Escape", "prevented": False, "stopped": False}
    assert all(key["prevented"] for key in keys[:7])


@pytest.mark.parametrize("reviewed", [False, True], ids=["form", "reviewed"])
@pytest.mark.parametrize(
    "close", [{"key": "Escape"}, {"click": "run-cancel"}], ids=["escape", "cancel"]
)
def test_run_form_opens_in_place_survives_polls_and_closes_without_side_effects(
    world, tmp_path, close, reviewed
):
    write_picker_project(world.wt)
    lint = _run("lint", values={}, extra="")
    typed = {**lint, "extra": "--dry-run"}
    calls = [
        ENTRIES,
        ("form", {"kind": "flow", "name": "lint"}, None),
        ("targets", {"flow": "lint"}, None),
        ("command", {}, lint),
        ("command", {}, typed),
        *[("check", {}, typed)] * reviewed,
        ENTRIES,
    ]
    steps = [
        RUN,
        _choose("flow:lint"),
        _edit("extra", "--dry-run"),
        {"poll": True},
        *[REVIEW] * reviewed,
        close,
        RUN,
    ]
    with _client(world) as client:
        first = web_tests._reply(client, world.wt)
        _job(world, "run-new", world.wt, target="t_new", ended="2026-10-08T10:00:10Z")
        responses = [first, web_tests._reply(client, world.wt)]
        probe, _answers = _probe(client, world.wt, tmp_path, calls, steps, responses=responses)

    _loaded, _opened, _chosen, typing, polled, *shown, closed, reopened = probe["views"]
    assert [view["run-review"]["hidden"] for view in shown] == [False] * reviewed
    assert "t_new" not in typing["results"]["html"]
    assert "t_new" in polled["results"]["html"]
    for id_ in ("run-entry", "run-entry-list", "run-entry-blurb", "run-fields"):
        assert polled[id_] == typing[id_]
    assert not any(view["live"]["hidden"] for view in probe["views"])
    assert closed["run"]["hidden"] is True
    assert closed["run-button"]["attributes"]["aria-expanded"] == "false"
    assert closed["run-fields"]["html"] == closed["run-entry"]["html"] == ""
    assert closed["run-entry-list"]["html"] == ""
    assert closed["run-entry-blurb"]["hidden"] is True
    assert (closed["run-review"]["html"], closed["run-review"]["hidden"]) == ("", True)
    assert closed["run-submit"]["disabled"] is True
    assert probe["focused"][-2:] == ["run-button", "run-entry"]
    assert "Choose a Flow or Specialist" in reopened["run-entry"]["html"]
    assert reopened["run-fields"]["html"] == ""


def test_flow_form_offers_the_api_choices_and_quotes_the_command(world, tmp_path):
    write_picker_project(world.wt)
    sim = _run("sim", values={}, extra="")
    picked = {**sim, "values": {"target": "sim_fifo"}}
    ticked = {**picked, "values": {"target": "sim_fifo", "test": ["stress+short"]}}
    seeded = {**ticked, "extra": "--seed 3"}
    commands = [("command", {}, body) for body in (sim, picked, ticked, seeded)]
    calls = [
        ENTRIES,
        ("form", {"kind": "flow", "name": "sim"}, None),
        ("targets", {"flow": "sim"}, None),
        commands[0],
        ("tests", {"target": "sim_fifo"}, None),
        *commands[1:],
    ]
    steps = [
        RUN,
        _choose("flow:sim"),
        _edit("target", "sim_fifo", "select-one"),
        _edit("test", "stress+short", "checkbox", checked=True),
        _edit("extra", "--seed 3"),
        {"release": "/api/run/command"},
        {"click": "run-copy"},
    ]
    with _client(world) as client:
        probe, answers = _probe(client, world.wt, tmp_path, calls, steps, held={7})

    _loaded, _opened, chosen, targeted, ticking, waiting, seeding, _copied = probe["views"]
    fields = chosen["run-fields"]["html"]
    assert _option_values(fields, "target") == ["", *TARGETS_BY_FLOW["sim"]]
    assert (
        re.findall(r'data-dest="test" value="([^"]*)"', targeted["run-fields"]["html"])
        == SIM_FIFO_RUNS
    )
    dests = set(re.findall(r'data-dest="(\w+)"', targeted["run-fields"]["html"]))
    assert dests == {f["dest"] for f in answers[1]["body"]["fields"]} | {"extra"}
    assert "worktree" not in dests
    shown = [view["run-command"]["text"] for view in (chosen, targeted, ticking, seeding)]
    assert shown == [answers[i]["body"]["command"] for i in (3, 5, 6, 7)]
    assert shown[-1].endswith("booley flow sim --target sim_fifo --test stress+short --seed 3")
    # Until the command for an edit arrives, Copy offers no command of the older inputs.
    assert (ticking["run-copy"]["disabled"], waiting["run-copy"]["disabled"]) == (False, True)
    assert seeding["run-copy"]["disabled"] is False
    assert probe["clipboard"] == [shown[-1]]


def test_review_shows_the_checks_facts_and_submit_starts_the_job_listed_as_yours(
    world, spawned, monkeypatch, tmp_path
):
    _queued_world(world)
    (world.wt / "notes.txt").write_bytes(b"draft\n")
    synth = _run("synth", values={}, extra="")
    wrong = {**synth, "extra": "--no-such-option"}
    calls = [
        ENTRIES,
        ("form", {"kind": "flow", "name": "synth"}, None),
        ("targets", {"flow": "synth"}, None),
        ("command", {}, synth),
        ("command", {}, wrong),
        ("check", {}, wrong),
        ("command", {}, synth),
        ("check", {}, synth),
        ("submit", {}, synth),
    ]
    steps = [
        RUN,
        _choose("flow:synth"),
        _edit("extra", "--no-such-option"),
        REVIEW,
        SUBMIT,
        _edit("extra", ""),
        REVIEW,
        {"click": "run-copy"},
        SUBMIT,
        REVIEW,
        SUBMIT,
        {"release": "/api/run/submit"},
        {"poll": True},
    ]
    with _client(world) as client:
        first = web_tests._reply(client, world.wt)
        responses = [first, None]
        probe, answers = _probe(
            client, world.wt, tmp_path, calls, steps, responses=responses, held={8}
        )

    _loaded, _opened, _chosen, _typed, invalid, _unsent, _cleared, reviewed, copied, pending = (
        probe["views"][:10]
    )
    released, polled = probe["views"][-2:]
    assert "unrecognized arguments: --no-such-option" in invalid["run-error"]["text"]
    assert (invalid["run-review"]["hidden"], invalid["run-submit"]["disabled"]) == (True, True)
    lines = answers[7]["body"]["lines"]
    assert lines == [
        ADMITTED_BY_MEMORY,
        WORK_UNIT_TIMEOUT,
        "Warning: 2 unfinished Jobs in this worktree (run-r, run-q)",
        "Warning: 1 uncommitted change in this worktree",
    ]
    assert reviewed["run-review"]["html"] == "".join(
        [
            f"<li>{escape(ADMITTED_BY_MEMORY)}</li>",
            f"<li>{escape(WORK_UNIT_TIMEOUT)}</li>",
            '<li class="review-warn">Warning: 2 unfinished Jobs in this worktree (run-r, run-q)</li>',
            '<li class="review-warn">Warning: 1 uncommitted change in this worktree</li>',
        ]
    )
    assert reviewed["run-review"]["hidden"] is False
    command = answers[7]["body"]["command"]
    assert (reviewed["run-command"]["text"], copied["run-copy"]["disabled"]) == (command, False)
    assert probe["clipboard"] == [command]
    assert (pending["run-submit"]["disabled"], pending["run-check"]["disabled"]) == (True, True)
    handle = answers[8]["body"]["handle"]
    assert (released["run"]["hidden"], handle in released["live"]["html"]) == (True, False)
    assert re.search(
        rf'<h2>Now</h2>((?!<h2>).)*?{handle}</span>.*?<span class="owner">you</span>',
        polled["live"]["html"],
        re.S,
    )


@pytest.mark.parametrize("case", ["refused", "lost"])
def test_a_failed_submit_shows_on_the_form_and_needs_a_new_review(
    world, spawned, monkeypatch, tmp_path, case
):
    _pass_argument_check(monkeypatch)
    if case == "refused":
        standalone_jobs_dir(world.booley).parent.mkdir(parents=True)
        standalone_jobs_dir(world.booley).write_bytes(b"")  # a file where the records belong
    synth = _run("synth", values={}, extra="")
    calls = [
        ENTRIES,
        ("form", {"kind": "flow", "name": "synth"}, None),
        ("targets", {"flow": "synth"}, None),
        ("command", {}, synth),
        ("check", {}, synth),
        ("submit", {}, synth),
        ("check", {}, synth),
    ]
    steps = [RUN, _choose("flow:synth"), REVIEW, SUBMIT, SUBMIT, REVIEW]
    with _client(world) as client:
        probe, answers = _probe(
            client, world.wt, tmp_path, calls, steps, reject=5 if case == "lost" else None
        )

    *_before, reviewed, failed, again, renewed = probe["views"]
    assert reviewed["run-submit"]["disabled"] is False
    error = "refused" if case == "lost" else answers[5]["body"]["error"]
    assert case == "lost" or error.startswith("Could not start the Job: ")
    for view in (failed, again):
        assert (view["run"]["hidden"], view["run-error"]["text"]) == (False, error)
        assert (view["run-review"]["hidden"], view["run-submit"]["disabled"]) == (True, True)
        assert view["run-check"]["disabled"] is False
    assert (renewed["run-review"]["hidden"], renewed["run-submit"]["disabled"]) == (False, False)
    assert renewed["run-error"]["hidden"] is True
    assert len(spawned) == (case == "lost")  # the lost answer still started its Job


def _reviewer_calls(*more_calls):
    """The reads and commands of choosing the reviewer, scoping it and focusing it on bugs."""
    reviewer = {"kind": "specialist", "name": "reviewer", "extra": ""}
    base = {"category": "rtl"}
    scoped = {**base, "scope": "fifo.v"}
    bugs = {**scoped, "focus": "bugs"}

    def form(**values):
        return ("form", {"kind": "specialist", "name": "reviewer", **values}, None)

    def command(values):
        return ("command", {}, {**reviewer, "values": values})

    steps = [
        RUN,
        _choose("specialist:reviewer"),
        _edit("scope", "fifo.v"),
        _edit("focus", "bugs", "select-one"),
    ]
    calls = [ENTRIES, form(), command(base), command(scoped), form(**bugs)]
    return [*calls, command(bugs), command(bugs)], steps, (reviewer, bugs, form, command)


def test_a_reloaded_specialist_form_clears_the_review_made_while_it_was_loading(
    world, empty_home, monkeypatch, tmp_path
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    write_config(world.wt, '[agent]\nauth = "api_key"\n')
    calls, steps, (reviewer, bugs, form, command) = _reviewer_calls()
    more = {**bugs, "more": "on"}
    calls += [
        form(**more),
        command(more),
        ("check", {}, {**reviewer, "values": more}),
        command(more),
    ]
    steps += [_edit("more", "", "checkbox", checked=True), REVIEW, {"release": "/api/run/form"}]
    with _client(world) as client:
        probe, answers = _probe(client, world.wt, tmp_path, calls, steps, held={7})

    reviewed, released = probe["views"][-2:]
    assert (answers[9]["body"]["refusal"], reviewed["run-submit"]["disabled"]) == ("", False)
    assert (reviewed["run-review"]["hidden"], released["run-review"]["hidden"]) == (False, True)
    assert (released["run-review"]["html"], released["run-submit"]["disabled"]) == ("", True)
    assert released["run-command"]["text"] == answers[10]["body"]["command"]


def test_a_failed_copy_keeps_the_refusal_it_follows(world, empty_home, tmp_path):
    write_config(world.wt, '[agent]\nauth = "api_key"\n')
    calls, steps, (reviewer, bugs, _form, _command) = _reviewer_calls()
    calls.append(("check", {}, {**reviewer, "values": bugs}))
    steps += [REVIEW, {"click": "run-copy"}]
    with _client(world) as client:
        probe, answers = _probe(client, world.wt, tmp_path, calls, steps, copy_fails=True)

    refusal = answers[7]["body"]["refusal"]
    assert refusal.startswith("Refused:")
    assert probe["views"][-1]["run-error"]["text"] == f"{refusal} Copy failed: select the command"
    assert probe["clipboard"] == []


def test_specialist_form_keeps_timeout_under_more_and_shows_its_error(world, empty_home, tmp_path):
    write_config(world.wt, '[agent]\nauth = "api_key"\n')
    run = _job(world, "run-cov", world.wt, report={})
    write_coverage_record(run.parent / "flow-reports" / "sim" / "run-cov", "uart")
    reviewer = {"kind": "specialist", "name": "reviewer", "extra": ""}
    analyst = {"kind": "specialist", "name": "coverage_analyst", "extra": "", "values": {}}
    base = {"category": "rtl"}
    more = {**base, "more": "on"}
    scoped = {**more, "scope": "fifo.v"}
    bugs = {**scoped, "focus": "bugs"}

    def form(name, **values):
        return ("form", {"kind": "specialist", "name": name, **values}, None)

    def command(values):
        return ("command", {}, {**reviewer, "values": values})

    calls = [
        ENTRIES,
        form("reviewer"),
        command(base),
        form("reviewer", **more),
        command(more),
        command(scoped),
        command(scoped),
        form("reviewer", **bugs),
        command(bugs),
        command(bugs),
        ("check", {}, {**reviewer, "values": bugs}),
        form("coverage_analyst"),
        ("command", {}, analyst),
    ]
    steps = [
        RUN,
        _choose("specialist:reviewer"),
        _edit("more", "", "checkbox", checked=True),
        _edit("scope", "fifo.v"),
        {"focus": "scope", "at": 6},
        {"release": "/api/run/form"},
        _edit("focus", "bugs", "select-one"),
        REVIEW,
        {"release": "/api/run/command"},
        SUBMIT,
        _choose("specialist:coverage_analyst"),
    ]
    with _client(world) as client:
        probe, answers = _probe(client, world.wt, tmp_path, calls, steps, held={3, 9})

    _loaded, _opened, chosen, opening, _typing, _focus, released, focused, *_review = probe[
        "views"
    ]
    _checked, refused, _submitted, analysing = _review
    for view in (chosen, opening):
        assert re.search(
            r'<select data-dest="focus"><option value="" selected disabled>',
            view["run-fields"]["html"],
        )
        assert "max_turns" not in view["run-fields"]["html"]
        assert view["run-error"]["text"] == answers[2]["body"]["error"] == "Choose a focus"
    assert 'data-dest="scope" value="fifo.v"' in released["run-fields"]["html"]
    assert 'data-dest="timeout"' in released["run-fields"]["html"]
    assert "max_turns" not in released["run-fields"]["html"]
    # The rebuilt form puts the caret back where the user was typing.
    assert "field:scope" in probe["focused"]
    assert probe["selections"][0] == ["scope", 6, 6]
    assert focused["run-error"]["hidden"] is True
    assert focused["run-command"]["text"].endswith(
        "booley specialist reviewer --category rtl --focus bugs --scope fifo.v"
    )
    for fact in ("Model: ", "Uses model tokens on the claude Agent CLI"):
        assert fact in refused["run-review"]["html"]
    assert refused["run-error"]["text"] == answers[10]["body"]["refusal"]
    assert refused["run-error"]["text"].startswith("Refused:")
    assert (refused["run-submit"]["disabled"], analysing["run-review"]["hidden"]) == (True, True)
    (record,) = answers[-2]["body"]["coverage_records"]
    assert (
        f'<datalist id="run-records"><option value="{escape(record["path"])}"'
        in analysing["run-fields"]["html"]
    )


def test_a_failed_read_for_an_older_target_is_not_shown_beside_the_newer_tests(world, tmp_path):
    write_picker_project(world.wt)
    sim = _run("sim", values={}, extra="")
    wide = {**sim, "values": {"target": "sim_wide"}}
    fifo = {**sim, "values": {"target": "sim_fifo"}}
    calls = [
        ENTRIES,
        ("form", {"kind": "flow", "name": "sim"}, None),
        ("targets", {"flow": "sim"}, None),
        ("command", {}, sim),
        ("tests", {"target": "sim_wide"}, None),
        ("command", {}, wide),
        ("tests", {"target": "sim_fifo"}, None),
        ("command", {}, fifo),
    ]
    steps = [
        RUN,
        _choose("flow:sim"),
        _edit("target", "sim_wide", "select-one"),
        _edit("target", "sim_fifo", "select-one"),
        {"release": "/api/run/tests"},
    ]
    with _client(world) as client:
        probe, _answers = _probe(client, world.wt, tmp_path, calls, steps, reject=4, held={4})

    *_before, newer, released = probe["views"]
    assert (
        re.findall(r'data-dest="test" value="([^"]*)"', newer["run-fields"]["html"])
        == SIM_FIFO_RUNS
    )
    assert released["run-problem"]["hidden"] is True
    assert released["run-fields"]["html"] == newer["run-fields"]["html"]


def test_only_a_form_with_a_test_runs_field_reads_them(world, tmp_path):
    write_picker_project(world.wt)
    calls = [ENTRIES]
    for flow in ("sim", "lint"):
        run = _run(flow, values={}, extra="")
        calls += [("form", {"kind": "flow", "name": flow}, None)]
        calls += [("targets", {"flow": flow}, None), ("command", {}, run)]
        calls += [("tests", {"target": "lint_fifo"}, None)] if flow == "sim" else []
        calls += [("command", {}, {**run, "values": {"target": "lint_fifo"}})]
    # The sim form does not list lint_fifo: its pick is a synthetic select event.
    pick = _edit("target", "lint_fifo", "select-one")
    steps = [RUN, _choose("flow:sim"), pick, _choose("flow:lint"), pick]
    with _client(world) as client:
        probe, _answers = _probe(client, world.wt, tmp_path, calls, steps)
    refused, switched, linted = (view["run-problem"] for view in probe["views"][-3:])
    assert refused["text"].startswith("Tests unavailable: Target 'lint_fifo' cannot be driven")
    assert ".." not in refused["text"]
    assert refused["text"].endswith(". Type Test Runs in the extra arguments.")
    assert switched["hidden"] is linted["hidden"] is True


def test_a_flow_whose_form_cannot_be_built_launches_from_the_page(world, tmp_path, monkeypatch):
    # No public entry point builds a Flow with an unplaced group.
    monkeypatch.delitem(run_form.GROUP_PLACEMENT, "Lint options")
    lint = _run("lint", values={}, extra="")
    typed = {**lint, "extra": NUL_EXTRA}
    calls = [
        ENTRIES,
        ("form", {"kind": "flow", "name": "lint"}, None),
        ("targets", {"flow": "lint"}, None),
        ("command", {}, lint),
        ("command", {}, typed),
        ("check", {}, typed),
    ]
    steps = [RUN, _choose("flow:lint"), _edit("extra", NUL_EXTRA), REVIEW]
    with _client(world) as client:
        probe, answers = _probe(client, world.wt, tmp_path, calls, steps)

    *_before, chosen, typing, reviewed = probe["views"]
    problem = f"The form cannot be built: {answers[1]['body']['problem']}"
    assert chosen["run-problem"]["text"] == problem
    assert re.findall(r'data-dest="(\w+)"', chosen["run-fields"]["html"]) == ["extra"]
    assert typing["run-command"]["text"] == answers[4]["body"]["command"]
    assert "booley flow lint --target " in typing["run-command"]["text"]
    assert reviewed["run-error"]["text"] == answers[5]["body"]["error"]
    assert reviewed["run-error"]["text"].startswith(CHECK_FAILED)


def test_a_failed_target_listing_advises_and_its_reread_keeps_the_typed_values(
    world, tmp_path, monkeypatch
):
    write_picker_project(world.wt)
    read_listing, failures = TargetsReader.listing, [RuntimeError("listing boom.")] * 2

    def listing(reader, worktree):
        if failures:
            raise failures.pop()
        return read_listing(reader, worktree)

    # No public entry point makes one listing fail and the next succeed within a probe's answers.
    monkeypatch.setattr(TargetsReader, "listing", listing)
    sim = _run("sim", values={}, extra="")
    seeded = {**sim, "values": {"seed": "3"}}
    other = [
        ("form", {"kind": "specialist", "name": "reviewer"}, None),
        ("command", {}, _run("reviewer", values={"category": "rtl"}, extra="")),
    ]
    targets = ("targets", {"flow": "sim"}, None)
    opened = [("form", {"kind": "flow", "name": "sim"}, None), targets, ("command", {}, sim)]
    calls = [
        ENTRIES,
        *opened,
        *other,
        *opened,
        ("command", {}, seeded),
        ("command", {}, {**seeded, "extra": "--no-kill"}),
        targets,
    ]
    steps = [
        RUN,
        _choose("flow:sim"),
        _choose("specialist:reviewer"),
        _choose("flow:sim"),
        _edit("seed", "3"),
        _edit("extra", "--no-kill"),
        {"click": "run-reread"},
    ]
    with _client(world) as client:
        probe, _answers = _probe(client, world.wt, tmp_path, calls, steps)

    _loaded, _opened, failed, unchosen, *_typed, reread = probe["views"]
    assert unchosen["run-reread"]["hidden"] is True
    assert failed["run-problem"]["text"] == (
        "Targets unavailable: RuntimeError: listing boom. Type Targets in the extra arguments."
    )
    assert failed["run-reread"]["hidden"] is False
    no_target = "Choose a Target first; or type Test Runs in the extra arguments."
    assert no_target in failed["run-fields"]["html"]
    fields = reread["run-fields"]["html"]
    assert _option_values(fields, "target") == ["", *TARGETS_BY_FLOW["sim"]]
    assert 'data-dest="seed" value="3"' in fields
    assert 'data-dest="extra" value="--no-kill"' in fields
    assert reread["run-problem"]["hidden"] is reread["run-reread"]["hidden"] is True
