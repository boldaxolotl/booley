"""Release version selection and the readiness decision on a recorded evidence record."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.subprocess_budget import run_bounded_child

from booley.runtime.changelog import StableVersion

_SCRIPTS = Path(__file__).parents[2] / ".github" / "scripts"
_NOW = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
_BASE = "a" * 40
_EARLIER = "b" * 40
_RUNS = ("scheduled_tests", "push_tests", "confidential_content")
_SURFACES = ("tag", "github_release", "pypi_release", "sandbox_image", "sandbox_riscv_image")
_CURRENT = StableVersion(1, 2, 9)


def _load() -> Any:
    # Called inside each test, so a missing module fails the test, not collection.
    spec = importlib.util.spec_from_file_location(
        "release_readiness", _SCRIPTS / "release_readiness.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(commit: str = _BASE, **changes: Any) -> dict[str, Any]:
    run = {"conclusion": "success", "started_at": "2026-11-28T01:00:00Z", "commit": commit}
    return {**run, **changes}


def _scheduled(**changes: Any) -> dict[str, Any]:
    return _run(_EARLIER, **{"contained_in_base": True, **changes})


def _collisions(*taken: str) -> dict[str, bool]:
    return {name: name in taken for name in _SURFACES}


def _record(**changes: Any) -> dict[str, Any]:
    """Return a record that proceeds; its scheduled run is exactly 26 hours old at ``_NOW``."""
    record = {
        "version_at_base": "1.2.9",
        "selected_version": "1.2.10",
        "release_base": _BASE,
        "release_blockers": [],
        "release_pull_requests": [],
        "fragments": ["12.internal.md"],
        "scheduled_tests": _scheduled(),
        "push_tests": _run(),
        "confidential_content": _run(),
        "collisions": _collisions(),
    }
    return {**record, **changes}


def _decide(record: object, requested: str = "", event: str = "schedule") -> tuple[str, str]:
    decision = _load().decide(record, event, requested, _NOW)
    return decision.outcome, decision.reason


@pytest.mark.parametrize(
    ("event", "requested", "expected"),
    [
        ("schedule", "", "1.2.10"),
        ("workflow_dispatch", "", "1.2.10"),
        ("workflow_dispatch", "1.3.0", "1.3.0"),
    ],
)
def test_select_version_takes_the_next_patch_or_a_greater_dispatch_version(
    event: str, requested: str, expected: str
) -> None:
    assert str(_load().select_version(event, requested, _CURRENT)) == expected


@pytest.mark.parametrize("requested", ["1.2.10-rc.1", "1.2.9", "1.2.8", "1.2"])
def test_select_version_refuses_a_version_it_cannot_release(requested: str) -> None:
    module = _load()
    with pytest.raises(module.ReadinessError, match=requested.replace(".", r"\.")):
        module.select_version("workflow_dispatch", requested, _CURRENT)


def test_decide_proceeds_on_proven_green_evidence() -> None:
    assert _load().decide(_record(), "schedule", "", _NOW).lines() == [
        "outcome=proceed",
        "version=1.2.10",
        f"release_base={'a' * 40}",
        "reason=main is proven green and 1.2.10 collides with nothing",
    ]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"release_blockers": [12, 13]}, "open release-blocker issue #12, #13"),
        ({"release_pull_requests": [40]}, "open release pull request #40"),
        (
            {"release_blockers": [12], "release_pull_requests": [40]},
            "open release-blocker issue #12; open release pull request #40",
        ),
    ],
)
def test_decide_holds_on_an_open_blocker_or_release_pull_request(
    changes: dict[str, Any], reason: str
) -> None:
    assert _decide(_record(**changes)) == ("hold", reason)


def test_decide_skips_quietly_without_a_fragment() -> None:
    assert _decide(_record(fragments=[])) == (
        "quiet-skip",
        "no changelog fragment is selected for 1.2.10",
    )


_STALE = (_NOW - timedelta(hours=26, seconds=1)).isoformat()
_OTHER = "c" * 40


@pytest.mark.parametrize(
    ("changes", "reasons"),
    [
        (
            {"scheduled_tests": _scheduled(conclusion="failure")},
            "scheduled Tests run concluded failure",
        ),
        ({"scheduled_tests": _scheduled(conclusion=None)}, "scheduled Tests run has not finished"),
        (
            {"scheduled_tests": _scheduled(started_at=_STALE)},
            "scheduled Tests run started 2026-11-28T00:59:59Z, more than 26 hours ago",
        ),
        (
            {"scheduled_tests": _scheduled(contained_in_base=False)},
            "scheduled Tests run commit bbbbbbbbbbbb is not contained in release base aaaaaaaaaaaa",
        ),
        ({"scheduled_tests": None}, "no scheduled Tests run on main"),
        ({"push_tests": _run(conclusion="failure")}, "Tests push run concluded failure"),
        ({"push_tests": _run(conclusion=None)}, "Tests push run has not finished"),
        ({"push_tests": None}, "no Tests push run on main"),
        (
            {"push_tests": _run(_OTHER)},
            "Tests push run ran on cccccccccccc, not release base aaaaaaaaaaaa",
        ),
        (
            {"confidential_content": _run(conclusion="cancelled")},
            "Confidential content run concluded cancelled",
        ),
        (
            {"confidential_content": _run(conclusion=None)},
            "Confidential content run has not finished",
        ),
        ({"confidential_content": None}, "no Confidential content run on main"),
        (
            {"confidential_content": _run(_OTHER)},
            "Confidential content run ran on cccccccccccc, not release base aaaaaaaaaaaa",
        ),
        (
            {
                "scheduled_tests": _scheduled(
                    conclusion="failure", started_at=_STALE, contained_in_base=False
                ),
                "push_tests": _run(_OTHER, conclusion="failure"),
                "confidential_content": _run(_OTHER, conclusion="failure"),
            },
            "scheduled Tests run concluded failure; "
            "scheduled Tests run started 2026-11-28T00:59:59Z, more than 26 hours ago; "
            "scheduled Tests run commit bbbbbbbbbbbb is not contained in release base "
            "aaaaaaaaaaaa; "
            "Tests push run concluded failure; "
            "Tests push run ran on cccccccccccc, not release base aaaaaaaaaaaa; "
            "Confidential content run concluded failure; "
            "Confidential content run ran on cccccccccccc, not release base aaaaaaaaaaaa",
        ),
    ],
)
def test_decide_skips_for_cause_unless_main_is_proven_green(
    changes: dict[str, Any], reasons: str
) -> None:
    assert _decide(_record(**changes)) == (
        "skip-for-cause",
        f"main is not proven green: {reasons}",
    )


_TAKEN = {
    "tag": "tag v1.2.10",
    "github_release": "GitHub Release v1.2.10",
    "pypi_release": "PyPI release booley-rtl 1.2.10",
    "sandbox_image": "Sandbox Image ghcr.io/boldaxolotl/booley-sandbox:1.2.10",
    "sandbox_riscv_image": "Sandbox Image ghcr.io/boldaxolotl/booley-sandbox-riscv:1.2.10",
}


@pytest.mark.parametrize("taken", [*((name,) for name in _SURFACES), _SURFACES])
def test_decide_fails_on_each_version_collision(taken: tuple[str, ...]) -> None:
    named = ", ".join(_TAKEN[name] for name in taken)
    assert _decide(_record(collisions=_collisions(*taken))) == (
        "fail",
        f"1.2.10 already exists as {named}",
    )


def test_the_first_applying_outcome_decides() -> None:
    failed = {name: _run(conclusion="failure") for name in _RUNS}
    failed["scheduled_tests"] = _scheduled(conclusion="failure")
    every = {**failed, "fragments": [], "collisions": _collisions(*_SURFACES)}

    assert _decide(_record(**every, release_blockers=[1]))[0] == "hold"
    assert _decide(_record(**every, release_pull_requests=[2]))[0] == "hold"
    assert _decide(_record(**every))[0] == "quiet-skip"
    every["fragments"] = ["12.internal.md"]
    assert _decide(_record(**every))[0] == "skip-for-cause"
    unproven = {
        "scheduled_tests": _scheduled(started_at=_STALE, contained_in_base=False),
        "push_tests": _run(_OTHER),
        "collisions": _collisions(*_SURFACES),
    }
    assert _decide(_record(**unproven)) == (
        "skip-for-cause",
        "main is not proven green: "
        "scheduled Tests run started 2026-11-28T00:59:59Z, more than 26 hours ago; "
        "scheduled Tests run commit bbbbbbbbbbbb is not contained in release base "
        "aaaaaaaaaaaa; "
        "Tests push run ran on cccccccccccc, not release base aaaaaaaaaaaa",
    )
    assert _decide(_record(collisions=_collisions(*_SURFACES)))[0] == "fail"


def _without(record: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in record.items() if name != key}


_UNCONTAINED = _without(_scheduled(), "contained_in_base")
_FOUR_SURFACES = _without(_collisions(), "sandbox_riscv_image")
_REFUSED_RECORDS: list[tuple[object, str]] = [
    *((_without(_record(), key), f"missing field '{key}'") for key in _record()),
    (_record(selected_version="1.2.11"), "gathered for 1.2.11, but the trigger selects 1.2.10"),
    (_record(scheduled_tests=_UNCONTAINED), "missing field 'scheduled_tests.contained_in_base'"),
    (_record(collisions=_FOUR_SURFACES), "missing field 'collisions.sandbox_riscv_image'"),
    (_record(x=1), "unknown field 'x'"),
    (_record(push_tests=_run(conclusion="success\noutcome=proceed")), "push_tests.conclusion"),
    (_record(push_tests=_run(conclusion="success\n")), "push_tests.conclusion"),
    (_record(release_blockers=[True]), "release_blockers"),
    *(
        (_record(scheduled_tests=_scheduled(started_at=value)), "scheduled_tests.started_at")
        for value in ("yesterday", 5, "2026-11-28T01:00:00", "0001-01-01T00:00:00+01:00")
    ),
    (_record(version_at_base=1.2), "version_at_base"),
    (_record(selected_version="1.2"), "selected_version: unsupported version '1.2'"),
    (_record(push_tests=_run(commit=5)), "push_tests.commit"),
    (_record(push_tests=_run(commit="A" * 40)), "push_tests.commit"),
    (_without(_record(release_blockers=[1]), "collisions"), "missing field 'collisions'"),
]


def test_decide_refuses_evidence_it_cannot_trust() -> None:
    module = _load()
    with pytest.raises(module.ReadinessError, match="scheduled run takes no version"):
        module.decide(_record(), "schedule", "1.2.10", _NOW)
    with pytest.raises(module.ReadinessError, match="unsupported event 'push'"):
        module.decide(_record(), "push", "", _NOW)
    for record, cause in _REFUSED_RECORDS:
        with pytest.raises(module.ReadinessError) as refused:
            module.decide(record, "schedule", "", _NOW)
        assert cause in str(refused.value)


def test_decide_readiness_cli_exits_zero_on_any_outcome_and_two_on_error(tmp_path: Path) -> None:
    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    record = _record(collisions=_collisions(*_SURFACES), scheduled_tests=_scheduled())
    for name in _RUNS:
        record[name] = {**record[name], "started_at": started}
    text = json.dumps(record)
    evidence = tmp_path / "evidence.json"
    argv = [sys.executable, str(_SCRIPTS / "release.py"), "decide-readiness"]
    argv += ["--event", "schedule", "--evidence", str(evidence)]

    evidence.write_bytes(text.encode())
    decided = run_bounded_child(argv)
    assert (decided.returncode, decided.stderr) == (0, "")
    assert decided.stdout.splitlines()[0] == "outcome=fail"

    repeated = text.replace('"tag": true', '"tag": true, "tag": false')
    huge = text.replace('"release_blockers": []', f'"release_blockers": [{"9" * 5000}]')
    for content, error in (
        (
            json.dumps(_without(record, "push_tests")),
            "evidence record: missing field 'push_tests'",
        ),
        (repeated, f"{evidence}: repeated key 'tag'"),
        (huge, f"{evidence}: not valid JSON"),
    ):
        evidence.write_bytes(content.encode())
        refused = run_bounded_child(argv)
        assert (refused.returncode, refused.stdout) == (2, "")
        assert refused.stderr.startswith(f"error: {error}")
