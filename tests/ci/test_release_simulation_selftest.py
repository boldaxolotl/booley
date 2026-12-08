from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from tests.git_support import git, repository
from tests.path_tool_fake import PathToolFake

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from release_validation import simulation_selftest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="release container validation requires POSIX executables"
)

_GOOD = "[OK] sim self-test good case 'smoke' passes"
_BAD = "[OK] sim self-test bad case 'smoke + bad overlay' correctly graded a failure"
_FALSE_PASS = "[XX] sim self-test bad case 'smoke + bad overlay' FALSE-PASSED"
_CLEAN = "  ✗ failed     0"
_PROOF = f"{_GOOD}\n{_BAD}\n{_CLEAN}\n"


def _booley(root: Path, output: str, returncode: int = 0) -> PathToolFake:
    (root / "bin").mkdir()
    fake = PathToolFake(root / "bin", "booley")
    words = ("doctor", "--deep", "--skip-agent-checks")
    fake.answer(*words, stdout=output, returncode=returncode)
    return fake


def test_main_guards_every_worktree_repository_and_records_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Doctor's prune guard also checks a standalone nested Booley Directory's repository (#915)."""
    project = repository(tmp_path / "project")
    booley_dir = repository(project / ".booley")
    fake = _booley(tmp_path, _PROOF)
    evidence = tmp_path / "out" / "result.json"
    arguments = {
        "--project": project,
        "--booley": fake.executable,
        "--candidate-sha": "candidate-sha",
        "--image-digest": "sha256:image",
        "--evidence": evidence,
    }
    argv = ["simulation_selftest.py", *(str(word) for pair in arguments.items() for word in pair)]
    monkeypatch.setattr(sys, "argv", argv)

    assert simulation_selftest.main() == 0

    document = json.loads(evidence.read_text(encoding="utf-8"))
    assert document["candidate"] == {"sha": "candidate-sha", "image_digest": "sha256:image"}
    assert document["checks"] == [
        {"id": "simulation-selftest.good", "status": "pass"},
        {"id": "simulation-selftest.bad-overlay", "status": "pass"},
        {"id": "doctor.summary", "status": "pass"},
    ]
    assert [call.args for call in fake.calls()] == [["doctor", "--deep", "--skip-agent-checks"]]
    for guarded in (project, booley_dir):
        value = git(guarded, "config", "--local", "--get", "gc.worktreePruneExpire")
        assert value == "never", guarded


@pytest.mark.parametrize(
    ("output", "returncode", "message"),
    [
        pytest.param(
            f"{_GOOD}\n{_FALSE_PASS}\n  ✗ failed     1\n",
            0,
            "bad runtime overlay",
            id="bad-overlay-false-passed",
        ),
        pytest.param(f"{_BAD}\n{_CLEAN}\n", 0, "good Simulation self-test", id="no-good-case"),
        pytest.param(
            f"{_GOOD}\n{_BAD}\n  ✗ failed     1\n",
            0,
            "summary contains failures",
            id="failed-count",
        ),
        pytest.param(_PROOF, 1, "deep Doctor failed", id="doctor-exits-nonzero"),
    ],
)
def test_validate_refuses_doctor_output_without_proof(
    tmp_path: Path, output: str, returncode: int, message: str
) -> None:
    fake = _booley(tmp_path, output, returncode)

    with pytest.raises(RuntimeError, match=message):
        simulation_selftest.validate(
            project=tmp_path,
            booley=fake.executable,
            candidate_sha="candidate-sha",
            image_digest="sha256:image",
        )
