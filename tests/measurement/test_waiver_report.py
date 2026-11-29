"""Coverage waivers vs Base in the Measurement Report (ADR 0097, #5985)."""

from __future__ import annotations

from collections.abc import Mapping
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

from booley.measurement.report import markdown_report, terminal_report
from booley.measurement.run_store import MeasurementStore, StoredRun
from booley.measurement.run_view import run_view
from booley.runtime.pinned_history import FileCommitError
from tests.flows.sim.test_coverage_record import _BRANCH_POINT_ID, _POINT_ID
from tests.flows.sim.test_coverage_waiver_entries import _document, _entry
from tests.measurement.test_base_run import build_run
from tests.measurement.test_report import section
from tests.measurement.test_run_store import (
    key_of,
    no_ambient_booley_dir,  # noqa: F401  autouse: no ambient Booley Directory in these tests
)
from tests.runtime.test_commit_export import (
    add_gitlink,
    add_index_entry,
    commit_all,
    git,
    make_versioned_booley_directory,
    new_repository,
    write,
)

_FILE = "rtl/counter.sv.toml"
_PATH = f"waivers/{_FILE}"
_TITLE = "Coverage waivers vs Base"
_RTL_CONFIG = '[coverage.waivers]\nanchor = "rtl_repository"\ndirectory = "waivers"\n'
_DATA_CONFIG = _RTL_CONFIG.replace("rtl_repository", "project_data_repository")
_TARGET = "acme:demo:counter:1.0#sim"
_WHY = "Reserved behavior is intentionally excluded."
_ONE = _entry(_POINT_ID, b"x")
_TWO = _entry(_BRANCH_POINT_ID, b"y")
_NESTED = "x = " + "[" * 2000 + "0" + "]" * 2000  # too deep for the TOML parser


def _line(verb: str, point: str, scope: str = "all Targets", why: str = _WHY) -> str:
    return f"{verb} `{_FILE}` {point} ({scope}): excluded — {why}"


def _records(*approvals: Mapping[str, str]) -> str:
    """An approval-record (v1) waiver file; an entry's missing field stays missing."""
    text = 'schema = "booley.coverage-waivers/v1"\n'
    for approval in approvals:
        fields = {key: value for key, value in approval.items() if key != "source_lines_sha256"}
        fields |= {"id": "a", "target": _TARGET, "approved_by": "o", "approved_at": "t"}
        fields["approval_ref"] = "r"
        text += "\n[[approval]]\n" + "".join(f'{k} = "{v}"\n' for k, v in fields.items())
    return text


def _repository(root: Path, config: str, files: Mapping[str, str]) -> Path:
    """An in-tree Project on ``feature``, whose ``main`` holds *config* and *files*."""
    repo = new_repository(root)
    write(repo / ".booley" / "booley.toml", config)
    for path, text in files.items():
        write(repo / path, text)
    commit_all(repo, "base")
    git(repo, "checkout", "-q", "-b", "feature")
    return repo


def _stored(repo: Path, head: str) -> tuple[MeasurementStore, StoredRun]:
    store = MeasurementStore(repo / ".booley")
    return store, store.write(build_run(key_of(repo, head), "r1", ()), [])


def _view(repo: Path, head: str, *, flag: bool = True) -> dict[str, Any]:
    store, stored = _stored(repo, head)
    return run_view(repo, store, stored, head, base=None, waiver_entries=flag)


def _shown(view: dict[str, Any]) -> list[str]:
    body = section(markdown_report(view), _TITLE)
    return [line.removeprefix("- ") for line in body.splitlines() if line]


def test_added_and_removed_waivers_show_in_both_reports(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo", _RTL_CONFIG, {_PATH: _document(_ONE, _TWO)})
    scoped = (_entry(_POINT_ID, b"x", target=_TARGET), _entry(_BRANCH_POINT_ID, b"y", target="T"))
    write(repo / _PATH, _document(_TWO, *scoped))
    head = commit_all(repo, "waive")
    store, stored = _stored(repo, head)

    view = run_view(repo, store, stored, head, base=None, waiver_entries=True)

    expected = [
        "2 added, 1 removed",
        _line("added", _POINT_ID, f"Target `{_TARGET}`"),
        _line("added", _BRANCH_POINT_ID, "Target `T`"),
        _line("removed", _POINT_ID),
    ]
    assert _shown(view) == expected
    assert "\n".join(f"  {line}" for line in expected) in terminal_report(view, width=100)
    markdown = markdown_report(view)
    assert markdown.splitlines()[2] == "**Amber: needs review (coverage waivers added)**"
    assert "Run r1: coverage waivers added" in markdown
    assert "coverage waivers added" in section(markdown, "Warnings")

    off = run_view(repo, store, stored, head, base=None)
    assert "waiver_diff" not in off["view"]
    assert off["view"]["amber"] == []
    assert section(markdown_report(off), _TITLE) == ""
    assert _TITLE not in terminal_report(off, width=100)


_CHANGED = _entry(_POINT_ID, b"x", justification="Tied off.")
_INCOMPLETE = {k: v for k, v in _TWO.items() if k != "justification"}
_REMOVED = _line("removed", _POINT_ID)
_BOTH = ["1 added, 1 removed", _line("added", _POINT_ID), _REMOVED]
_REWORDED = ["1 added, 1 removed", _line("added", _POINT_ID, why="Tied off."), _REMOVED]
# Base file, measured file (None: only another file changes), amber, section lines.
_CASES = {
    "removed-only": (
        _document(_ONE, _TWO),
        _document(_TWO),
        False,
        ["0 added, 1 removed", _REMOVED],
    ),
    "justification-changed": (_document(_ONE), _document(_CHANGED), True, _REWORDED),
    "digest-changed": (_document(_ONE), _document(_entry(_POINT_ID, b"z")), True, _BOTH),
    "converted": (
        _records(_ONE, _TWO),
        _document(_entry(_POINT_ID, b"x", target=_TARGET)),
        False,
        ["0 added, 1 removed", _line("removed", _BRANCH_POINT_ID, f"Target `{_TARGET}`")],
    ),
    "unchanged": (_document(_ONE), None, False, []),
}


@pytest.mark.parametrize("case", [*_CASES, "measured-unreadable", "base-unreadable", "nested"])
def test_waivers_are_compared_by_entry_identity(tmp_path: Path, case: str) -> None:
    unreadable = {
        "measured-unreadable": (_document(_ONE), "not toml [", "measured commit: "),
        "nested": (_document(_ONE), _NESTED, "measured commit: maximum recursion depth"),
        "base-unreadable": (
            _records(_ONE, _INCOMPLETE),
            _document(_entry(_POINT_ID, b"x", target=_TARGET)),
            "base commit: approval records are incomplete",
        ),
    }
    base, head_text = (unreadable[case] if case in unreadable else _CASES[case])[:2]
    repo = _repository(tmp_path / "repo", _RTL_CONFIG, {_PATH: base})
    write(repo / _PATH, head_text) if head_text else write(repo / "waivers" / "note.txt", "n")
    view = _view(repo, commit_all(repo, "edit"))

    shown = _shown(view)
    if case in unreadable:
        assert shown[0] == "1 added, 0 removed"
        assert shown[1].startswith(f"added `{_FILE}`: unknown content, {unreadable[case][2]}")
        assert len(shown) == 2
        amber = True
    else:
        amber = _CASES[case][2]
        assert shown == _CASES[case][3]
    assert view["view"]["amber"] == (["coverage waivers added"] if amber else [])


def test_no_section_without_a_waiver_configuration_or_a_base(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "none", "[project]\n", {})
    write(repo / _PATH, _document(_ONE))
    assert _view(repo, commit_all(repo))["view"]["waiver_diff"] is None

    lone = _repository(tmp_path / "lone", _RTL_CONFIG, {_PATH: _document(_ONE)})
    git(lone, "checkout", "-q", "main")
    assert _view(lone, git(lone, "rev-parse", "HEAD"))["view"]["waiver_diff"] is None


@pytest.mark.parametrize(
    "case", ["config", "nested-config", "file-as-directory", "symlink", "booley-dir"]
)
def test_waiver_inputs_that_cannot_be_read_turn_the_header_amber(
    tmp_path: Path, case: str
) -> None:
    invalid = _RTL_CONFIG.replace("rtl_repository", "nowhere")
    outside = {"booley.toml": '[project]\ndir = "../out"\n'} if case == "booley-dir" else {}
    configs = {"config": invalid, "nested-config": _NESTED}
    repo = _repository(tmp_path / "repo", configs.get(case, _RTL_CONFIG), outside)
    (repo / "booley.toml").unlink(missing_ok=True)
    write(repo / ".booley" / "booley.toml", _RTL_CONFIG)
    if case == "file-as-directory":
        write(repo / "waivers", "not a directory")
    elif case == "symlink":
        write(repo / "waivers" / "other.txt", "n")
        git(repo, "add", "-A")
        add_index_entry(repo, "120000", _PATH, "elsewhere")
    commit_all(repo, "edit", staged_only=case == "symlink")
    view = _view(repo, git(repo, "rev-parse", "HEAD"))

    named, why = {
        "config": (".booley/booley.toml", "base commit: coverage.waivers anchor is invalid"),
        "file-as-directory": ("waivers", "measured commit: not a directory"),
        "symlink": (_FILE, "measured commit: not a regular file"),
        "booley-dir": ("booley.toml", "base commit: Booley Directory"),
        "nested-config": (".booley/booley.toml", "base commit: maximum recursion depth"),
    }[case]
    assert view["view"]["waiver_diff"]["unreadable"][0]["file"] == named
    assert view["view"]["waiver_diff"]["unreadable"][0]["problem"].startswith(why)
    assert "coverage waivers added" in view["view"]["amber"]


@pytest.mark.parametrize("mode", ["100644", "120000"], ids=["file", "symlink"])
def test_a_replaced_parent_of_the_waiver_directory_is_unreadable(
    tmp_path: Path, mode: str
) -> None:
    config = _RTL_CONFIG.replace('"waivers"', '"cfg/waivers"')
    repo = _repository(tmp_path / "repo", config, {f"cfg/{_PATH}": _document(_ONE)})
    git(repo, "rm", "-q", "-r", "cfg")
    add_index_entry(repo, mode, "cfg", "elsewhere")

    view = _view(repo, commit_all(repo, "replace", staged_only=True))

    assert _shown(view) == [
        "1 added, 0 removed",
        "added `cfg/waivers`: unknown content, measured commit: not a directory",
    ]
    assert view["view"]["amber"] == ["coverage waivers added"]


@pytest.mark.parametrize("reading", ["raw_git", "tree_rows"])
def test_a_waiver_directory_git_cannot_list_is_unreadable_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reading: str
) -> None:
    repo = _repository(tmp_path / "repo", _RTL_CONFIG, {_PATH: _document(_ONE)})
    write(repo / _PATH, _document(_ONE, _TWO))
    head = commit_all(repo, "waive")
    module = import_module("booley.measurement.waiver_diff")
    original = getattr(module, reading)

    def failing(repository: Path, *args: str) -> Any:
        if any(head in arg for arg in args):
            raise FileCommitError("git timed out")
        return original(repository, *args)

    monkeypatch.setattr(module, reading, failing)

    view = _view(repo, head)

    assert _shown(view) == [
        "1 added, 0 removed",
        "added `waivers`: unknown content, measured commit: git timed out",
    ]


def test_waivers_of_an_in_tree_booley_directory_anchor(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo", _DATA_CONFIG, {})
    write(repo / ".booley" / _PATH, _document(_ONE))

    view = _view(repo, commit_all(repo, "waive"))

    assert _shown(view) == ["1 added, 0 removed", _line("added", _POINT_ID)]


@pytest.mark.parametrize("layout", ["paired", "rtl-anchor-paired-on-main"])
def test_waivers_of_a_versioned_booley_directory_come_from_the_paired_commits(
    tmp_path: Path, layout: str
) -> None:
    checkout, booley = make_versioned_booley_directory(tmp_path, "standalone")
    paired = layout == "paired"
    write(booley / "booley.toml", _DATA_CONFIG if paired else _RTL_CONFIG)
    write(booley / _PATH, _document(_ONE))
    git(booley, "add", "booley.toml", _PATH)
    commit_all(booley, "configure", staged_only=True)
    git(checkout, "checkout", "-q", "-b", "feature")
    # In the paired case this RTL file is a decoy at the same relative path.
    write(checkout / _PATH, _document(_TWO))
    git(checkout, "add", _PATH)
    head = commit_all(checkout, "rtl waiver", staged_only=True)
    if paired:
        git(booley, "checkout", "-q", "-b", "feature")
        write(booley / _PATH, _document(_ONE, _entry(_POINT_ID, b"x", target="T")))
        git(booley, "add", _PATH)
        commit_all(booley, "paired waiver", staged_only=True)

    view = _view(checkout, head)

    added = _line("added", _POINT_ID, "Target `T`") if paired else _line("added", _BRANCH_POINT_ID)
    assert _shown(view) == ["1 added, 0 removed", added]
    assert view["view"]["amber"] == ["coverage waivers added"]


@pytest.mark.parametrize("objects", ["present", "missing", "unmoved"])
def test_waivers_inside_a_submodule_follow_its_pin(tmp_path: Path, objects: str) -> None:
    repo = new_repository(tmp_path / "repo")
    config = _RTL_CONFIG.replace('"waivers"', '"ip/waivers"')
    write(repo / ".booley" / "booley.toml", config)
    ip = new_repository(repo / "ip")
    write(ip / _PATH, _document(_ONE))
    first = commit_all(ip)
    write(ip / _PATH, _document(_ONE, _TWO))
    second = commit_all(ip)
    pins = {"present": (first, second), "missing": (first, "1" * 40), "unmoved": ("1" * 40,) * 2}
    git(repo, "add", ".booley")
    add_gitlink(repo, "ip", pins[objects][0])
    commit_all(repo, "base", staged_only=True)
    git(repo, "checkout", "-q", "-b", "feature")
    add_gitlink(repo, "ip", pins[objects][1])
    view = _view(repo, commit_all(repo, "bump", staged_only=True))

    if objects == "unmoved":
        assert view["view"]["waiver_diff"] is None
        return
    assert view["view"]["amber"] == ["coverage waivers added"]
    if objects == "present":
        assert _shown(view) == ["1 added, 0 removed", _line("added", _BRANCH_POINT_ID)]
    else:
        assert _shown(view)[1].startswith("added `ip/waivers`: unknown content, measured commit")


def test_a_submodule_pin_moving_inside_the_waiver_directory_is_unreadable(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo", _RTL_CONFIG, {})
    add_gitlink(repo, "waivers/shared", "1" * 40)

    view = _view(repo, commit_all(repo, "pin", staged_only=True))

    assert _shown(view) == [
        "1 added, 0 removed",
        "added `shared`: unknown content, measured commit: not a regular file",
    ]
