"""Cases from ``test_host_diagnostics.py`` that exercise real OS behavior on a Windows host."""

import hashlib
from pathlib import Path

import pytest

from booley.audit.diagnostic_results import Severity
from booley.harness import host_diagnostics
from booley.runtime.session import session_issuance
from tests.conftest import symlink_or_skip
from tests.harness.test_host_diagnostics import offline_host  # noqa: F401  (fixture)


@pytest.mark.parametrize("broken", ["content", "symlink"])
def test_host_doctor_fails_for_this_projects_unusable_stamp_only(
    tmp_path: Path,
    offline_host,  # noqa: F811 -- shared fixture keeps its required name
    broken,
):
    """A broken stamp is one Project's problem: a NOTE for another Project, FAIL for this one."""
    own_root = tmp_path / "own"
    own_root.mkdir()
    stamps = session_issuance.stamp_store()
    stamps.private.ensure_directory()
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    own_name = stamps.filename(str(own_root.resolve()))
    other_name = hashlib.sha256(b"unrelated").hexdigest() + ".json"

    def break_stamp(name: str) -> None:
        if broken == "content":
            stamps.private.atomic_write_text(name, "not json")
        else:
            symlink_or_skip(stamps.private.root / name, target, target_is_directory=False)

    break_stamp(other_name)
    findings = host_diagnostics.inspect_host(own_root, sandbox_root=own_root).report.findings
    assert not [f for f in findings if f.severity is Severity.FAIL]
    notes = [f for f in findings if f.severity is Severity.NOTE]
    assert len(notes) == 1 and other_name in notes[0].message

    break_stamp(own_name)
    findings = host_diagnostics.inspect_host(own_root, sandbox_root=own_root).report.findings
    failures = [f for f in findings if f.severity is Severity.FAIL]
    notes = [f for f in findings if f.severity is Severity.NOTE]
    assert len(failures) == 1 and own_name in failures[0].message
    assert len(notes) == 1 and other_name in notes[0].message
