"""Harness composition of Feedback's optional Doctor observation."""

from argparse import ArgumentParser

import pytest

from booley.feedback import cli as feedback_cli
from booley.feedback.findings import Finding, append
from booley.harness import booley, feedback_environment
from booley.runtime import booley_dir as booley_dir_mod
from booley.runtime import doctor_stamp
from tests.sharing_error_support import hold_opens


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"deep": true}', True),
        ('{"deep": false}', False),
        ('{"deep": 1}', None),
        ('{"deep": "yes"}', None),
        ("{}", None),
        ("not json", None),
        (None, None),
    ],
)
def test_resolve_feedback_environment_validates_deep(tmp_path, content, expected):
    path = doctor_stamp.stamp_path(tmp_path)
    path.parent.mkdir(parents=True)
    if content is not None:
        path.write_text(content, encoding="utf-8")

    env = feedback_environment.resolve_feedback_environment(tmp_path)

    assert env.doctor_deep_clean is expected


@pytest.mark.parametrize(
    "argv,renders",
    [(["report"], True), (["export", "--all"], True), (["list"], False)],
    ids=["report", "export", "list"],
)
def test_only_rendering_commands_read_the_doctor_stamp(tmp_path, monkeypatch, argv, renders):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    project = tmp_path / "project"
    booley_dir = project / ".booley"
    booley_dir.mkdir(parents=True)
    (booley_dir / "booley.toml").write_text('[project]\nname = "project"\n', encoding="utf-8")
    append(Finding(title="project note", bucket="project"), booley_dir)
    assert doctor_stamp.record_clean_run(booley_dir, project, deep=True) is not None
    parser = ArgumentParser()
    feedback_cli.add_subparser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["feedback", *argv])
    stamp = doctor_stamp.stamp_path(booley_dir)
    opens = hold_opens(monkeypatch, {stamp: 0})  # nothing held: only counts the stamp's opens

    booley_dir_mod.reset_cache()
    try:
        # private: ``main()`` reaches it only after the host-install and proxy gates, which a
        # test would have to replace.
        assert booley._cmd_feedback(args, project) == 0
    finally:
        booley_dir_mod.reset_cache()

    assert bool(opens[stamp]) is renders
    if argv == ["report"]:
        report = (booley_dir / "SETUP-REPORT.md").read_text(encoding="utf-8")
        assert "| doctor --deep clean | yes |" in report


@pytest.mark.parametrize("held,expected", [(1, True), (1000, None)], ids=["transient", "lasting"])
def test_feedback_environment_is_fail_soft_for_a_held_stamp(tmp_path, monkeypatch, held, expected):
    booley_dir = tmp_path / ".booley"
    doctor_stamp.record_clean_run(booley_dir, tmp_path, deep=True)
    path = doctor_stamp.stamp_path(booley_dir)
    attempts = hold_opens(monkeypatch, {path: held})

    assert (
        feedback_environment.resolve_feedback_environment(booley_dir).doctor_deep_clean is expected
    )
    if held == 1:
        assert attempts[path] == 2
    else:
        assert attempts[path] > 1
