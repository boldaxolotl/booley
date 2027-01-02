"""Keep QA missions and skills pointing at files that exist."""

import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from tests.time_budget import hang_guard_s

from booley.core.timefmt import parse_timestamp
from booley.flows.job_estimates import ResourceEstimator
from booley.measurement.base import ProtectedPaths, amber_reasons
from booley.measurement.metrics_file import parse_metrics_as_written
from booley.runtime.admission_db import admission_db_path, open_read
from booley.runtime.paths import skills_dir
from booley.runtime.qa_skill_selection import QA_SKILL_NAMES
from booley.runtime.resource_history import (
    HistoryKey,
    append_records,
    history_revision,
    load_records,
    render_report,
    summarize,
)

QA_ROOT = Path(__file__).resolve().parents[2] / "qa"
MISSIONS = sorted(QA_ROOT.glob("missions/*/MISSION.md"))

# Backticked mission-relative paths such as `fixtures/metrics.toml` or
# `../../shared/coverage/RUNBOOK.md`; commands and globs are skipped.
ASSET_PREFIXES = ("fixtures/", "prompts/", "spec/", "evaluator/", "probes/", "../../shared/")
BACKTICKED = re.compile(r"`([^`\s]+)`")
MARKDOWN_LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")


# QA text must not start a Developer Agent through the retired `booley chat`, or through
# bare `booley`, which launched it. The Codespaces runbook was replaced by
# `shared/t3/RUNBOOK.md`.
UNSUPPORTED_AGENT_LAUNCH = re.compile(
    r"booley chat\b"
    r"|session enter -- booley`"
    r"|\bstart `booley`"
    r"|bare `booley`"
    r"|shared/codespaces/"
)
# Frozen third-party text that QA only quotes.
QA_TEXT_EXEMPT = ("missions/uart/spec/",)
AMBER_REASON_LIST = re.compile(
    r'\bamber(?:\s+with)?\s+("[^"]+"(?:(?:\s*,\s*|\s+(?:and|or)\s+|\s*,\s*(?:and|or)\s+)"[^"]+")*)'
)


def _asset_references(text: str) -> set[str]:
    """Return backticked asset paths without glob or placeholder characters."""
    return {
        token.rstrip("/")
        for token in BACKTICKED.findall(text)
        if token.startswith(ASSET_PREFIXES) and not any(ch in token for ch in "*<>{}$")
    }


def test_every_mission_is_present():
    assert {path.parent.name for path in MISSIONS} == {
        "coverage",
        "gui",
        "mutation",
        "nextpnr",
        "picorv32",
        "scheduler",
        "synth",
        "taxi",
        "uart",
    }
    for index in ("README.md", "AREAS.md"):
        listed = re.findall(
            r"\]\(missions/([\w-]+)/", (QA_ROOT / index).read_text(encoding="utf-8")
        )
        assert set(listed) == {path.parent.name for path in MISSIONS}, index


@pytest.mark.parametrize("mission", MISSIONS, ids=lambda path: path.parent.name)
def test_mission_asset_references_exist(mission: Path):
    text = mission.read_text()
    links = {link for link in MARKDOWN_LINK.findall(text) if "://" not in link}
    missing = sorted(
        ref for ref in _asset_references(text) | links if not (mission.parent / ref).exists()
    )
    assert not missing, f"{mission.relative_to(QA_ROOT)} references missing assets: {missing}"


@pytest.mark.parametrize(
    "document",
    [*sorted(QA_ROOT.glob("*/SKILL.md")), *sorted(QA_ROOT.glob("*.md"))],
    ids=lambda path: str(path.relative_to(QA_ROOT)),
)
def test_relative_links_resolve(document: Path):
    links = {link for link in MARKDOWN_LINK.findall(document.read_text()) if "://" not in link}
    missing = sorted(link for link in links if not (document.parent / link).exists())
    assert not missing, f"{document.relative_to(QA_ROOT)} links to missing files: {missing}"


@pytest.mark.parametrize("skill", sorted(QA_ROOT.glob("*/SKILL.md")), ids=lambda p: p.parent.name)
def test_installable_skill_markdown_links_do_not_escape_skill_directory(skill: Path):
    links = {link for link in MARKDOWN_LINK.findall(skill.read_text()) if "://" not in link}
    escaping = sorted(link for link in links if ".." in Path(link).parts)
    assert not escaping, f"{skill.relative_to(QA_ROOT)} has escaping links: {escaping}"


def test_uart_review_contract_contains_frozen_spec_text() -> None:
    spec = QA_ROOT / "missions/uart/spec"
    contract = (spec / "contract.md").read_text(encoding="utf-8")
    assert (spec / "corpus/hw/ip/uart/doc/registers.md").read_text(encoding="utf-8") in contract
    assert (spec / "mmio-addendum.md").read_text(encoding="utf-8") in contract
    assert len(contract) <= 30_000


def test_taxi_setup_prompt_carries_the_sdc_fixture() -> None:
    """The verbatim setup prompt hands the Setup agent the fixture's exact SDC text."""
    taxi = QA_ROOT / "missions/taxi"
    prompt = (taxi / "prompts/setup.md").read_text(encoding="utf-8")
    sdc = (taxi / "fixtures/taxi_mac_10g.sdc").read_text(encoding="utf-8")
    assert f"```tcl\n{sdc}```\n" in prompt


def test_capability_map_links_resolve_to_mission_areas() -> None:
    document = QA_ROOT / "AREAS.md"
    table_text = "\n".join(
        line for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("|")
    )
    links = re.findall(r"\[([^]]+)\]\(([^)]+)\)( \(optional\))?", table_text)
    assert links
    for label, link, marker in links:
        assert "#" not in link, link
        mission = document.parent / link
        assert mission.is_file(), link
        headings = dict(
            re.findall(
                r"^### \d+\. ([\w-]+) —(.*)$", mission.read_text(encoding="utf-8"), re.MULTILINE
            )
        )
        area = label.split("/", 1)[1]
        assert area in headings, label
        # The map marks exactly the areas the mission schedules outside its primary timebox.
        assert bool(marker) == ("optional follow-up" in headings[area]), label


def test_qa_skill_names_do_not_overlap_packaged_product_skills() -> None:
    assert all((QA_ROOT / name / "SKILL.md").is_file() for name in QA_SKILL_NAMES)
    assert QA_SKILL_NAMES.isdisjoint(path.name for path in skills_dir().iterdir())


SCHEDULER_HISTORY_HELPER = QA_ROOT / "missions" / "scheduler" / "fixtures" / "history_edit.py"
MEM_HOG = HistoryKey("sim_ecc", "mem_hog", (), "")


def _history_record(
    phase: str, job: str, finished_at: str, target: str = "sim_ecc"
) -> dict[str, Any]:
    """A measured record as Booley writes it, plus a field the fixture does not know."""
    return {
        "key": {"target": target, "phase": phase, "flags": [], "test_run": ""},
        "job": job,
        "finished_at": finished_at,
        "outcome": "ok",
        "peak_memory_mb": 300.0,
        "peak_swap_mb": 10.0,
        "peak_memory_with_swap_mb": 310.0,
        "container_peak_delta_mb": None,
        "wall_s": 9.0,
        "solo": False,
        "unknown_field": {"kept": True},
    }


def _run_history_helper(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCHEDULER_HISTORY_HELPER), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
        timeout=hang_guard_s(),
    )


def _edited_rows(db: Path, phase: str) -> list[tuple[Any, ...]]:
    with open_read(db) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        return conn.execute(
            "SELECT peak_memory_mb, peak_swap_mb, finished_at, finished_epoch, record_json "
            "FROM resource_history WHERE phase = ? ORDER BY id",
            (phase,),
        ).fetchall()


def test_scheduler_history_helper_edits_and_restores_the_store(tmp_path: Path) -> None:
    """`history_edit.py` edits the rows `booley resources` and admission read, then restores them."""
    now = datetime.now(UTC).isoformat()
    original = [
        _history_record("mem_hog", "j1", now),
        _history_record("mem_hog", "j2", now),
        _history_record("sim_build", "j1", now),
    ]
    append_records(tmp_path, original)
    db = admission_db_path(tmp_path)
    revision = history_revision(tmp_path)
    edited = datetime.now(UTC).replace(microsecond=0) - timedelta(days=3)
    edited_at = edited.strftime("%Y-%m-%dT%H:%M:%SZ")

    # An offset time is stored in Booley's UTC `...Z` form.
    edit = (
        "--memory-mb",
        "40",
        "--finished-at",
        edited.astimezone(timezone(timedelta(hours=2))).isoformat(),
    )
    result = _run_history_helper("set", db, "--phase", "mem_hog", *edit)
    assert result.returncode == 0, result.stderr
    assert history_revision(tmp_path) == revision + 1
    records = load_records(tmp_path)
    assert [(r["key"]["phase"], r["peak_memory_mb"], r["finished_at"]) for r in records] == [
        ("mem_hog", 40.0, edited_at),
        ("mem_hog", 40.0, edited_at),
        ("sim_build", 300.0, now),
    ]
    assert all(r["unknown_field"] == {"kept": True} for r in records)
    assert "sim_ecc mem_hog: 2 runs; peak memory 40 MiB / 40 MiB / 40 MiB" in render_report(
        summarize(records)
    )
    estimate = ResourceEstimator(records, memory_margin=1.0).estimate_keys([MEM_HOG])
    assert estimate.reservation_mb == 40.0
    epoch = parse_timestamp(edited_at).timestamp()
    for *columns, record_json in _edited_rows(db, "mem_hog"):
        assert columns == [40.0, 0.0, edited_at, epoch]
        stored = json.loads(record_json)
        assert (stored["peak_memory_with_swap_mb"], stored["peak_swap_mb"]) == (40.0, 0.0)

    missing = _run_history_helper("set", db, "--phase", "missing", "--memory-mb", "1")
    assert missing.returncode == 1
    assert "no record matches phase=missing" in missing.stderr
    assert history_revision(tmp_path) == revision + 1
    shown = _run_history_helper("show", db)
    assert shown.returncode == 0, shown.stderr
    assert f"sim_ecc\tmem_hog\tflags=\ttests=\tmem=40.0 MiB\tok\t{edited_at}" in shown.stdout

    restored = _run_history_helper("restore", db)
    assert restored.returncode == 0, restored.stderr
    assert load_records(tmp_path) == original
    assert history_revision(tmp_path) == revision + 2
    assert not db.with_name(db.name + ".qa-bak").exists()


def test_scheduler_history_helper_set_filters_by_target(tmp_path: Path) -> None:
    """`--target` edits only that Target's rows and leaves unrecorded swap peaks empty."""
    now = datetime.now(UTC).isoformat()
    unswapped = _history_record("sim_build", "j2", now, target="other")
    unswapped.update(peak_swap_mb=None, peak_memory_with_swap_mb=None)
    append_records(tmp_path, [_history_record("sim_build", "j1", now), unswapped])
    db = admission_db_path(tmp_path)

    retarget = ("--target", "other", "--memory-mb", "50")
    assert _run_history_helper("set", db, "--phase", "sim_build", *retarget).returncode == 0
    (*kept, _), (*retargeted, retargeted_json) = _edited_rows(db, "sim_build")
    assert (kept[:2], retargeted[:2]) == ([300.0, 10.0], [50.0, None])
    assert json.loads(retargeted_json)["peak_memory_with_swap_mb"] is None


def test_scheduler_history_helper_aged_key_expires_on_next_record(tmp_path: Path) -> None:
    """An edited finish time past the expiry window drops that key on the next recording Job."""
    now = datetime.now(UTC).isoformat()
    append_records(tmp_path, [_history_record("mem_hog", "j1", now)])
    append_records(tmp_path, [_history_record("sim_build", "j1", now)])
    db = admission_db_path(tmp_path)

    aged = ("--finished-at", "2000-01-01T00:00:00Z")
    result = _run_history_helper("set", db, "--phase", "mem_hog", *aged)
    assert result.returncode == 0, result.stderr
    assert [r["key"]["phase"] for r in load_records(tmp_path)] == ["mem_hog", "sim_build"]
    append_records(tmp_path, [_history_record("sim_build", "j2", now)])
    assert [r["key"]["phase"] for r in load_records(tmp_path)] == ["sim_build", "sim_build"]


def test_scheduler_history_helper_refuses_a_missing_store_or_backup(tmp_path: Path) -> None:
    """A wrong path or a restore without a backup fails without creating anything."""
    missing_db = tmp_path / "admission.db"
    shown = _run_history_helper("show", missing_db)
    assert shown.returncode == 1
    assert "unable to open database" in shown.stderr
    assert not missing_db.exists()

    append_records(tmp_path, [_history_record("mem_hog", "j1", datetime.now(UTC).isoformat())])
    db = admission_db_path(tmp_path)
    restored = _run_history_helper("restore", db)
    assert restored.returncode == 1
    assert "no backup at" in restored.stderr
    bad_time = _run_history_helper("set", db, "--phase", "mem_hog", "--finished-at", "soon")
    assert bad_time.returncode == 2
    assert "--finished-at" in bad_time.stderr


def test_metrics_fixtures_load_with_the_product_parser() -> None:
    fixtures = sorted(QA_ROOT.rglob("*metrics.toml"))
    assert fixtures, "QA ships no metrics.toml fixture"
    for fixture in fixtures:
        parse_metrics_as_written(fixture.read_bytes())


def _qa_text_files() -> list[Path]:
    """Every Markdown and YAML file under qa/ except frozen third-party text."""
    files = [*QA_ROOT.rglob("*.md"), *QA_ROOT.rglob("*.yaml")]
    return sorted(
        path
        for path in files
        if not path.relative_to(QA_ROOT).as_posix().startswith(QA_TEXT_EXEMPT)
    )


def test_unsupported_agent_launch_pattern_matches_launch_forms_only() -> None:
    launches = [
        "booley session enter -- booley chat --cli codex",
        "Launch it with `booley session enter -- booley`, or",
        "In one terminal start `booley` and send",
        "bare `booley` starts the configured provider",
        "../../shared/codespaces/RUNBOOK.md",
    ]
    allowed = [
        "`booley auth --cli codex`",
        "run `booley session enter -- codex` (or `claude`)",
        "A bare `claude` or `codex` session is not a supported workflow",
        "`codex` and `claude` each get Booley's MCP tools",
        "with `git worktree add` and run `booley worktree prepare` in it",
        "../../shared/t3/RUNBOOK.md",
    ]
    assert all(UNSUPPORTED_AGENT_LAUNCH.search(text) for text in launches)
    assert not any(UNSUPPORTED_AGENT_LAUNCH.search(text) for text in allowed)


def test_qa_text_never_starts_developer_agents_through_retired_launchers() -> None:
    offenders = [
        f"{path.relative_to(QA_ROOT)}:{number}: {line.strip()}"
        for path in _qa_text_files()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if UNSUPPORTED_AGENT_LAUNCH.search(line)
    ]
    assert not offenders, "QA text starts an agent through a retired launcher:\n" + "\n".join(
        offenders
    )


def test_qa_amber_header_assertions_match_measurement_reasons() -> None:
    current = set(
        amber_reasons(
            (".booley/metrics.toml", ".booley/tests.toml", ".booley/waivers/w.toml"),
            ProtectedPaths(),
        )
    )
    assert current
    stale: list[str] = []
    seen: set[str] = set()
    for path in _qa_text_files():
        collapsed = " ".join(path.read_text(encoding="utf-8").split())
        for match in AMBER_REASON_LIST.finditer(collapsed):
            for phrase in re.findall(r'"([^"]+)"', match.group(1)):
                seen.add(phrase)
                if phrase not in current:
                    stale.append(f"{path.relative_to(QA_ROOT)}: {phrase!r}")
    assert not stale, f"QA amber header assertions do not match amber_reasons(): {stale}"
    missing = sorted(current - seen)
    assert not missing, f"Current amber_reasons() strings missing from QA text: {missing}"
