"""Candidate image identity and Project registration evidence from a fake interpreter."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from tests.path_tool_fake import PathToolFake

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from release_validation import demo_surface

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="validates a POSIX release container with uid/gid"
)


def _python(tmp_path: Path, *, version: str = "1.2.3", registration: int = 0) -> PathToolFake:
    """The image's interpreter: it answers the version query and the registration module."""
    (tmp_path / "bin").mkdir()
    fake = PathToolFake(tmp_path / "bin", "python")
    fake.answer("-c", stdout=f"{version}\n")
    fake.answer("booley.harness.incontainer_register", returncode=registration)
    return fake


def test_demo_surface_main_records_candidate_version_and_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``--python`` the running interpreter is checked, not a fixed path."""
    fake = _python(tmp_path)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_IN_SANDBOX", raising=False)
    monkeypatch.setattr(sys, "executable", str(fake.executable))
    evidence = tmp_path / "result.json"
    arguments = {
        "--project": tmp_path,
        "--project-state": tmp_path,
        "--expected-version": "1.2.3",
        "--candidate-sha": "candidate",
        "--image-digest": "sha256:image",
        "--evidence": evidence,
    }
    argv = ["demo_surface.py", *(str(word) for pair in arguments.items() for word in pair)]
    monkeypatch.setattr(sys, "argv", argv)

    assert demo_surface.main() == 0

    document = json.loads(evidence.read_text(encoding="utf-8"))
    assert document["candidate"] == {"sha": "candidate", "image_digest": "sha256:image"}
    assert document["identity"] == {"uid": os.getuid(), "gid": os.getgid()}
    assert document["checks"] == [
        {"id": "demo.version", "status": "pass"},
        {"id": "demo.registration", "status": "pass"},
    ]
    version, registration = fake.calls()
    assert version.args == ["-I", "-c", "import booley; print(booley.__version__)"]
    assert registration.args == ["-I", "-m", "booley.harness.incontainer_register"]
    assert "BOOLEY_IN_SANDBOX" not in version.env
    assert {"BOOLEY_DIR", "BOOLEY_IN_SANDBOX"} <= set(registration.env)


@pytest.mark.parametrize(
    ("version", "registration", "message", "calls"),
    [
        pytest.param("wrong", 0, "image version differs", 1, id="wrong-version"),
        pytest.param("1.2.3", 1, "command failed", 2, id="registration-fails"),
    ],
)
def test_demo_surface_refuses_a_failing_image(
    tmp_path: Path, version: str, registration: int, message: str, calls: int
) -> None:
    fake = _python(tmp_path, version=version, registration=registration)

    with pytest.raises(RuntimeError, match=message):
        demo_surface.validate(
            project=tmp_path,
            project_state=tmp_path / "state",
            expected_version="1.2.3",
            python=fake.executable,
            candidate_sha="candidate",
            image_digest="sha256:image",
        )
    assert len(fake.calls()) == calls
