"""Cases from ``test_upgrade_review.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from booley.harness import upgrade_review
from tests.harness.test_upgrade_review import _NOW, _payload, _project
from tests.time_budget import hang_guard_s


def test_cross_process_observers_preserve_highest_target(tmp_path: Path) -> None:
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="1.0.0", now=_NOW)
    script = (
        "from pathlib import Path; "
        "from booley.harness.upgrade_review import observe; "
        "import sys; observe(Path(sys.argv[1]), current_version=sys.argv[2])"
    )
    source_root = Path(__file__).resolve().parents[2] / "src"
    python_path = os.pathsep.join(
        part for part in (str(source_root), os.environ.get("PYTHONPATH", "")) if part
    )
    env = os.environ | {"PYTHONPATH": python_path}
    processes = [
        subprocess.Popen([sys.executable, "-c", script, str(booley_dir), version], env=env)
        for version in ["1.1.0", "1.5.0", "1.2.0", "1.4.0"]
    ]

    # Kept on subprocess.Popen: four children must run concurrently
    assert [process.wait(timeout=hang_guard_s()) for process in processes] == [0, 0, 0, 0]
    assert _payload(booley_dir)["pending_target"] == "1.5.0"
