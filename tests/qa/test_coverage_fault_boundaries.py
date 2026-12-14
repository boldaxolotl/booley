"""Exercise the real Linux IO shim against disposable ordinary processes."""

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

ROOT = Path(__file__).resolve().parents[2] / "qa/shared/coverage/faults"
SPEC = importlib.util.spec_from_file_location("qa_filesystem", ROOT / "filesystem.py")
controller = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(controller)


@pytest.fixture(scope="module")
def library(tmp_path_factory):
    if sys.platform != "linux":
        pytest.skip("Linux preload fixture; Windows QA uses the issued Linux Sandbox")
    target = tmp_path_factory.mktemp("coverage-shim") / "boundary.so"
    result = run_bounded_child(
        [
            "gcc",
            "-shared",
            "-fPIC",
            "-O2",
            "-Wall",
            "-Wextra",
            "-o",
            str(target),
            str(ROOT / "boundary.c"),
            "-ldl",
        ]
    )
    assert result.returncode == 0, result.stderr
    return target


def test_link_failure_is_one_shot_and_preserves_other_paths(tmp_path, library):
    source = tmp_path / "source"
    source.write_text("unchanged")
    script = """import os,sys
from pathlib import Path
p=Path(sys.argv[1])
os.link(p/'source',p/'unrelated')
try: os.link(p/'source',p/'coverage.json')
except OSError as e: assert e.errno==5
else: raise AssertionError('expected injected failure')
assert not (p/'coverage.json').exists()
os.link(p/'source',p/'coverage.json')
"""
    code = controller.run(
        [sys.executable, "-c", script, str(tmp_path)],
        tmp_path,
        tmp_path / "control",
        library,
        "link",
        "/coverage.json",
        "any",
        hang_guard_s(),
    )
    assert code == 0
    assert (tmp_path / "coverage.json").read_text() == "unchanged"
    assert (tmp_path / "unrelated").read_text() == "unchanged"


def test_progress_gate_ignores_nonterminal_writes(tmp_path, library):
    script = """import json,os,sys
from pathlib import Path
p=Path(sys.argv[1])
for complete in [False,True]:
 (p/'temp').write_text(json.dumps({'complete':complete}))
 try: os.replace(p/'temp',p/'progress.json')
 except OSError as e: assert complete and e.errno==5
 else: assert not complete
"""
    assert (
        controller.run(
            [sys.executable, "-c", script, str(tmp_path)],
            tmp_path,
            tmp_path / "control",
            library,
            "rename",
            "/progress.json",
            "complete",
            hang_guard_s(),
        )
        == 0
    )
    assert json.loads((tmp_path / "progress.json").read_text()) == {"complete": False}


def test_progress_gate_reply_is_never_observed_partially_written(tmp_path, library, monkeypatch):
    """A slow controller write must not expose an empty reply that the shim reads as F."""
    original_write_text = Path.write_text

    def slow_write_text(self, data, *args, **kwargs):
        self.touch()
        time.sleep(0.1)
        return original_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", slow_write_text)
    test_progress_gate_ignores_nonterminal_writes(tmp_path, library)


def test_progress_gate_uses_source_bytes_from_event_time(tmp_path, library, monkeypatch):
    script = """import json,os,sys
from pathlib import Path
p=Path(sys.argv[1])
for complete in [False,True]:
 (p/'temp').write_text(json.dumps({'complete':complete}))
 try: os.replace(p/'temp',p/'progress.json')
 except OSError as e: assert complete and e.errno==5
 else: assert not complete
"""
    original_service = controller.service
    mutated = False

    def mutate_original_after_event(*args, **kwargs):
        nonlocal mutated
        control = args[0]
        published = any(
            "." not in event.name and event.read_text().endswith("\n")
            for event in control.glob("event-*")
        )
        if not mutated and published:
            # Replace atomically: a truncate-then-write would let the shim read an empty file.
            staging = tmp_path / "temp.staging"
            staging.write_text(json.dumps({"complete": True}))
            staging.replace(tmp_path / "temp")
            mutated = True
        return original_service(*args, **kwargs)

    monkeypatch.setattr(controller, "service", mutate_original_after_event)

    assert (
        controller.run(
            [sys.executable, "-c", script, str(tmp_path)],
            tmp_path,
            tmp_path / "control",
            library,
            "rename",
            "/progress.json",
            "complete",
            hang_guard_s(),
        )
        == 0
    )


def test_should_fail_waits_out_a_source_that_is_still_being_written(tmp_path):
    """The live-file fallback can be read mid-write; an empty read is not a verdict."""
    source = tmp_path / "temp"
    source.write_text("")

    def finish_write() -> None:
        time.sleep(0.1)
        source.write_text(json.dumps({"complete": True}))

    writer = threading.Thread(target=finish_write)
    writer.start()
    try:
        assert controller.should_fail(source, "complete") is True
    finally:
        writer.join()


def test_no_reply_until_the_event_is_published_after_snapshot_creation(tmp_path):
    """Snapshot sidecars and partial records get no reply; a published event is judged on its snapshot."""
    control = tmp_path / "control"
    control.mkdir()
    original = json.dumps({"complete": False})
    event = control / "event-123-0"
    snapshot = event.with_suffix(".snapshot")
    snapshot.touch()  # The shim creates this before copying source bytes.
    seen = set()
    controller.service(control, "complete", seen, os.getpid())
    assert not event.with_suffix(".reply").exists()
    snapshot.write_text(original, encoding="utf-8")
    event.touch()  # Event publication can itself be observed before the newline.
    controller.service(control, "complete", seen, os.getpid())
    assert not event.with_suffix(".reply").exists()
    event.write_text(f"rename\t{snapshot}\t{tmp_path / 'progress.json'}\n", encoding="utf-8")
    controller.service(control, "complete", seen, os.getpid())
    # The snapshot holds the bytes from event time (not complete), so the write may pass.
    assert snapshot.read_text(encoding="utf-8") == original
    assert event.with_suffix(".reply").read_text(encoding="utf-8") == "P"


def test_unlinkat_directory_fd_is_intercepted(tmp_path, library):
    (tmp_path / "payload").write_text("retained")
    script = """import os,sys
fd=os.open(sys.argv[1],os.O_RDONLY)
try:
 try: os.unlink('payload',dir_fd=fd)
 except OSError as e: assert e.errno==5
 else: raise AssertionError('missing injection')
finally: os.close(fd)
"""
    assert (
        controller.run(
            [sys.executable, "-c", script, str(tmp_path)],
            tmp_path,
            tmp_path / "control",
            library,
            "unlink",
            "/payload",
            "any",
            hang_guard_s(),
        )
        == 0
    )
    assert (tmp_path / "payload").read_text() == "retained"
    # Restoration is a new ordinary operation without any injected environment.
    run_bounded_child(
        [sys.executable, "-c", "import os,sys;os.unlink(sys.argv[1])", str(tmp_path / "payload")],
        check=True,
    )
    assert not (tmp_path / "payload").exists()


def test_missing_interception_cannot_report_fault_success(tmp_path, library):
    before = dict(os.environ)
    with pytest.raises(ValueError, match="not injected"):
        controller.run(
            [sys.executable, "-c", "pass"],
            tmp_path,
            tmp_path / "control",
            library,
            "link",
            "/coverage.json",
            "any",
            hang_guard_s(),
        )
    # The controller injects its shim through the child's environment only.
    assert dict(os.environ) == before


def test_interrupt_reaps_producer_before_publication(tmp_path, library):
    (tmp_path / "source").write_text('{"complete":true}')
    script = "import os,sys;os.link(sys.argv[1]+'/source',sys.argv[1]+'/coverage.json')"
    code = controller.run(
        [sys.executable, "-c", script, str(tmp_path)],
        tmp_path,
        tmp_path / "control",
        library,
        "link",
        "/coverage.json",
        "interrupt",
        hang_guard_s(),
    )
    assert code == -15
    assert not (tmp_path / "coverage.json").exists()
    assert (tmp_path / "control/interrupted").is_file()
    assert not (tmp_path / "control/consumed").exists()
    assert list((tmp_path / "control").glob("*.source.json"))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process-group controller")
def test_shutdown_kills_descendant_after_group_leader_exits(tmp_path):
    marker = tmp_path / "ready"
    grandchild = f"import signal,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);Path({str(marker)!r}).write_text('ready');time.sleep(60)"
    leader_script = "import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',sys.argv[1]]);time.sleep(60)"
    leader = subprocess.Popen(
        [sys.executable, "-c", leader_script, grandchild], start_new_session=True
    )
    try:
        deadline = time.monotonic() + hang_guard_s()
        while not marker.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        controller.shutdown(leader, grace=0.1)
        assert leader.poll() is not None
        assert not controller.group_exists(leader.pid)
    finally:
        controller.shutdown(leader, grace=0.1)


def test_any_gate_preserves_attempted_publication_bytes(tmp_path, library):
    (tmp_path / "source").write_text('{"complete":true}')
    script = "import os,sys;from pathlib import Path;p=Path(sys.argv[1]);\ntry:os.link(p/'source',p/'coverage.json')\nexcept OSError:pass\n(p/'source').unlink()"
    assert (
        controller.run(
            [sys.executable, "-c", script, str(tmp_path)],
            tmp_path,
            tmp_path / "control",
            library,
            "link",
            "/coverage.json",
            "any",
            hang_guard_s(),
        )
        == 0
    )
    captures = list((tmp_path / "control").glob("*.source.json"))
    assert len(captures) == 1
    assert json.loads(captures[0].read_text()) == {"complete": True}


def test_after_completed_interrupt_waits_for_checkpoint_threshold(tmp_path, library):
    script = """import json,os,sys
from pathlib import Path
p=Path(sys.argv[1])
for count in (0, 1, 2):
 states=[{'state':'complete'} for _ in range(count)]+[{'state':'running'}]
 (p/'temp').write_text(json.dumps({'checkpoint':{'work_item_states':states}}))
 os.replace(p/'temp',p/'simulation.json')
"""
    code = controller.run(
        [sys.executable, "-c", script, str(tmp_path)],
        tmp_path,
        tmp_path / "control",
        library,
        "rename",
        "/simulation.json",
        "interrupt",
        hang_guard_s(),
        after_completed=2,
    )
    assert code == -15
    on_disk = json.loads((tmp_path / "simulation.json").read_text())
    assert sum(s["state"] == "complete" for s in on_disk["checkpoint"]["work_item_states"]) == 1
    assert (tmp_path / "control/interrupted").is_file()
    captures = list((tmp_path / "control").glob("*.source.json"))
    assert len(captures) == 1
    captured = json.loads(captures[0].read_text())
    assert sum(s["state"] == "complete" for s in captured["checkpoint"]["work_item_states"]) == 2
    for operation, threshold in [("rename", -1), ("rename", True), ("unlink", 1)]:
        with pytest.raises(ValueError, match="after_completed"):
            controller.run(
                [sys.executable, "-c", "pass"],
                tmp_path,
                tmp_path / f"control-bad-{operation}-{threshold}",
                library,
                operation,
                "/simulation.json",
                "interrupt",
                hang_guard_s(),
                after_completed=threshold,
            )
    non_dict = tmp_path / "non-dict.json"
    non_dict.write_text("[1, 2]", encoding="utf-8")
    assert controller._completed_work_items(non_dict) == 0
