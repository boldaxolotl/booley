"""Run one public command with a recorded, one-shot filesystem failure."""

import argparse
import json
import os
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path


def _read_source_document(source: Path, attempts: int = 100) -> dict:
    """Read the gate source, retrying while a live-file fallback is still mid-write."""
    for attempt in range(attempts):
        try:
            return json.loads(source.read_text())
        except json.JSONDecodeError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.01)
    raise AssertionError("unreachable")


def _completed_work_items(source: Path) -> int:
    document = _read_source_document(source)
    if not isinstance(document, dict):
        return 0
    checkpoint = document.get("checkpoint")
    states = checkpoint.get("work_item_states") if isinstance(checkpoint, dict) else None
    if not isinstance(states, list):
        return 0
    return sum(isinstance(item, dict) and item.get("state") == "complete" for item in states)


def should_fail(source: Path, gate: str) -> bool:
    if gate == "any":
        return True
    document = _read_source_document(source)
    return document.get("complete") is True


def publish_reply(event: Path, answer: str) -> None:
    """Publish the reply atomically; the shim treats an empty read as a failure."""
    staging = event.with_suffix(".reply-staging")
    staging.write_text(answer)
    staging.replace(event.with_suffix(".reply"))


def service(
    control: Path, gate: str, seen: set[Path], producer: int, after_completed: int = 0
) -> None:
    for event in sorted(control.glob("event-*")):
        if event in seen or "." in event.name:
            continue
        # The hook fsyncs before waiting. Ignore a partially observed line.
        text = event.read_text()
        if not text.endswith("\n"):
            continue
        _, source, _ = text.rstrip("\n").split("\t")
        if after_completed > 0 and _completed_work_items(Path(source)) < after_completed:
            publish_reply(event, "P")
            seen.add(event)
            continue
        if gate == "interrupt":
            if source and Path(source).is_file():
                event.with_suffix(".source.json").write_bytes(Path(source).read_bytes())
            (control / "interrupted").write_text(
                json.dumps({"producer_group": producer, "event": event.name})
            )
            seen.add(event)
            os.killpg(producer, signal.SIGTERM)
            return
        answer = "F" if should_fail(Path(source), gate) else "P"
        if source and Path(source).is_file():
            # Preserve the publication predicate before product cleanup removes temp JSON.
            event.with_suffix(".source.json").write_bytes(Path(source).read_bytes())
        publish_reply(event, answer)
        seen.add(event)


def group_exists(group: int) -> bool:
    """Linux-only runtime: zombies have no executing code or live authority."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(") ", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if int(fields[2]) == group and fields[0] != "Z":
            return True
    return False


def shutdown(child: subprocess.Popen, grace: float = 5) -> None:
    """Escalate for surviving descendants even when the group leader has exited."""
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        child.poll()
        if not group_exists(child.pid):
            break
        time.sleep(0.01)
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)
    child.wait(timeout=5)
    deadline = time.monotonic() + 5
    while group_exists(child.pid):
        if time.monotonic() >= deadline:
            raise TimeoutError("owned process group survived SIGKILL")
        time.sleep(0.01)


def run(
    command: list[str],
    owned: Path,
    control: Path,
    library: Path,
    operation: str,
    suffix: str,
    gate: str,
    timeout: int,
    *,
    after_completed: int = 0,
) -> int:
    """Bound the child process group and preserve handshake evidence on every exit."""
    owned = owned.resolve(strict=True)
    if type(after_completed) is not int or after_completed < 0:
        raise ValueError("after_completed must be a non-negative int")
    if after_completed > 0 and operation == "unlink":
        raise ValueError("after_completed is not supported with unlink")
    if not command or not suffix or any(c in str(owned) + suffix for c in "\n\t"):
        raise ValueError("command, safe owned root and nonempty exact suffix required")
    control.mkdir(mode=0o700, parents=False, exist_ok=False)
    env = {
        **os.environ,
        "LD_PRELOAD": str(library.resolve(strict=True)),
        "QA_FAULT_OWNED": str(owned),
        "QA_FAULT_CONTROL": str(control.resolve()),
        "QA_FAULT_OPERATION": operation,
        "QA_FAULT_SUFFIX": suffix,
    }
    seen: set[Path] = set()
    child = subprocess.Popen(command, env=env, start_new_session=True)
    try:
        deadline = time.monotonic() + timeout
        while child.poll() is None and time.monotonic() < deadline:
            service(control, gate, seen, child.pid, after_completed)
            time.sleep(0.01)
        if child.poll() is None:
            raise TimeoutError("owned fault command exceeded operational ceiling")
        service(control, gate, seen, child.pid, after_completed)
        if not (control / ("interrupted" if gate == "interrupt" else "consumed")).exists():
            raise ValueError("fault not injected: intended publication boundary was not reached")
        return child.returncode
    finally:
        shutdown(child)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owned", type=Path, required=True)
    parser.add_argument("--control", type=Path, required=True)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--operation", choices=["link", "rename", "unlink"], required=True)
    parser.add_argument("--suffix", required=True)
    parser.add_argument("--gate", choices=["any", "complete", "interrupt"], default="any")
    parser.add_argument("--after-completed", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    raise SystemExit(
        run(
            command,
            args.owned,
            args.control,
            args.library,
            args.operation,
            args.suffix,
            args.gate,
            args.timeout,
            after_completed=args.after_completed,
        )
    )


if __name__ == "__main__":
    main()
