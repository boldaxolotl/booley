"""A fake of the command boundary for tools that code finds by name on the search path.

``PathToolFake.install`` writes a launcher named like the tool into a directory that comes
first on ``PATH``, so the code under test (in process or in a child it starts) runs the
fake instead of the real tool. Tests state answers with ``answer`` and read the calls the
fake received with ``calls``.

A rule matches a call when every word equals some argument; the first matching rule wins.
Answers given with the same words form a sequence: the n-th matching call gets the n-th
answer and the last one repeats. A call no rule matches exits 127 on stderr, so a stray
call fails loudly. The fake logs a call only after it wrote its whole answer (a call that
hangs logs first), so a logged call is a handshake the test can poll. A ``script``
computes the answer from ``args`` and the input ``text``, and may reassign ``stdout``,
``stderr``, ``returncode`` and ``output``.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.docker_cli_guard_plugin import allow_docker_cli
from tests.fake_docker_executable import _InProcessPopenMixin

_which = shutil.which
_IN_PROCESS_LOCK = threading.Lock()
_SAFE_STREAMS = (None, subprocess.DEVNULL, subprocess.PIPE)

_CHILD = """\
import base64, json, os, sys, time
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None


def _append_log(path, entry):
    data = (json.dumps(entry) + "\\n").encode("utf-8")
    with path.open("ab", buffering=0) as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        view = memoryview(data)
        while view:
            view = view[handle.write(view) :]


here = Path(__file__).resolve().parent
args = sys.argv[1:]
rules = json.loads((here / "NAME_rules.json").read_text(encoding="utf-8"))
log = here / "NAME_calls.jsonl"
# A line still being appended has no newline yet, so it is not a complete call yet.
done = (
    [json.loads(line) for line in log.read_text(encoding="utf-8").split("\\n")[:-1]]
    if log.exists()
    else []
)
first = next((rule for rule in rules if all(word in args for word in rule["words"])), None)
if first is None:
    sys.stderr.write("path tool fake: no answer for " + " ".join(args) + "\\n")
    raise SystemExit(127)
sequence = [rule for rule in rules if rule["words"] == first["words"]]
seen = sum(1 for entry in done if entry["words"] == first["words"])
rule = sequence[min(seen, len(sequence) - 1)]
text = sys.stdin.read() if rule["reads_input"] else None
entry = {"args": args, "words": first["words"], "input": text, "env": sorted(os.environ)}
if rule["hang_s"] is not None:
    _append_log(log, entry)
    time.sleep(rule["hang_s"])
    raise SystemExit(rule["returncode"])
output = None if rule["output"] is None else base64.b64decode(rule["output"])
answer = dict(rule, args=args, text=text, output=output)
exec(rule["script"] or "", answer)
if answer["output"] is not None:
    Path(args[args.index("-o") + 1]).write_bytes(answer["output"])
sys.stdout.write(answer["stdout"])
sys.stdout.flush()
sys.stderr.write(answer["stderr"])
sys.stderr.flush()
_append_log(log, entry)
raise SystemExit(answer["returncode"])
"""


@dataclass(frozen=True)
class Call:
    args: list[str]
    input: str | None  # stdin, for answers that declare reads_input
    env: list[str]  # names of the environment variables the tool saw


class PathToolFake:
    """A command-line tool on ``PATH`` that answers from rules the test states."""

    def __init__(self, directory: Path, name: str) -> None:
        self.executable = directory / (f"{name}.cmd" if os.name == "nt" else name)
        self.rules_file = directory / f"{name}_rules.json"
        self.log_file = directory / f"{name}_calls.jsonl"
        self.rules: list[dict[str, object]] = []
        self.save()
        source = _CHILD.replace("NAME", name)
        if os.name == "nt":
            script = directory / f"{name}_fake.py"
            script.write_bytes(source.encode("utf-8"))
            launcher = f'@echo off\r\n"{sys.executable}" -I "{script}" %*\r\n'
            self.executable.write_bytes(launcher.encode("utf-8"))
        else:
            self.executable.write_bytes(f"#!{sys.executable}\n{source}".encode())
            self.executable.chmod(0o755)

    @classmethod
    def install(cls, directory: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> PathToolFake:
        """Put *name* on ``PATH``; a ``docker`` also opts the test out of the CLI guard."""
        if name == "docker":
            allow_docker_cli()
        directory.mkdir(parents=True, exist_ok=True)
        fake = cls(directory, name)
        monkeypatch.setenv("PATH", os.pathsep.join((str(directory), os.environ.get("PATH", ""))))
        if os.name != "nt":
            _install_in_process_bridge(monkeypatch, name, fake)
        return fake

    def save(self) -> None:
        self.rules_file.write_bytes(json.dumps(self.rules).encode("utf-8"))

    def answer(
        self,
        *words: str,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
        reads_input: bool = False,
        hang_s: float | None = None,
        output: bytes | None = None,  # written to the file after ``-o``
        script: str | None = None,
    ) -> None:
        self.rules.append(
            {
                "words": list(words),
                "stdout": stdout,
                "stderr": stderr,
                "returncode": returncode,
                "reads_input": reads_input,
                "hang_s": hang_s,
                "output": None if output is None else base64.b64encode(output).decode("ascii"),
                "script": script,
            }
        )
        self.save()

    def calls(self) -> list[Call]:
        if not self.log_file.exists():
            return []
        # A line still being appended has no newline yet, so it is not a call yet.
        lines = self.log_file.read_text(encoding="utf-8").split("\n")[:-1]
        entries: list[dict[str, Any]] = [json.loads(line) for line in lines]
        return [Call(entry["args"], entry["input"], entry["env"]) for entry in entries]


def _serve_tool_in_process(
    fake: PathToolFake,
    args: list[str],
    environ: Mapping[str, str] | None,
    cwd: str | os.PathLike[str] | None,
) -> tuple[int, bytes, bytes] | None:
    """Serve simple ``PathToolFake`` calls in-process; return ``None`` to use the subprocess."""
    source_env = os.environ if environ is None else environ
    with _IN_PROCESS_LOCK:
        rules: list[dict[str, Any]] = json.loads(fake.rules_file.read_text(encoding="utf-8"))
        done = (
            [
                json.loads(line)
                for line in fake.log_file.read_text(encoding="utf-8").split("\n")[:-1]
            ]
            if fake.log_file.exists()
            else []
        )
        first = next((rule for rule in rules if all(word in args for word in rule["words"])), None)
        if first is None:
            msg = f"path tool fake: no answer for {' '.join(args)}\n"
            return 127, b"", msg.encode("utf-8")
        sequence = [rule for rule in rules if rule["words"] == first["words"]]
        seen = sum(1 for entry in done if entry["words"] == first["words"])
        rule = sequence[min(seen, len(sequence) - 1)]
        if rule["hang_s"] is not None or rule["reads_input"] or rule["script"]:
            return None
        if rule["output"] is not None:
            out_path = Path(args[args.index("-o") + 1])
            if cwd is not None and not out_path.is_absolute():
                out_path = Path(cwd) / out_path
            out_path.write_bytes(base64.b64decode(rule["output"]))
        entry = {"args": args, "words": first["words"], "input": None, "env": sorted(source_env)}
        with fake.log_file.open("ab", buffering=0) as handle:
            handle.write((json.dumps(entry) + "\n").encode("utf-8"))
        return (
            int(rule["returncode"]),
            str(rule["stdout"]).encode("utf-8"),
            str(rule["stderr"]).encode("utf-8"),
        )


def _matches_tool_target(
    args: Any, kwargs: Mapping[str, Any], name: str, executable: Path
) -> bool:
    if kwargs.get("shell") or kwargs.get("executable") or not executable.exists():
        return False
    if not isinstance(args, (list, tuple)) or not args:
        return False
    if kwargs.get("stdin") not in _SAFE_STREAMS or kwargs.get("stdout") not in _SAFE_STREAMS:
        return False
    if kwargs.get("stderr") not in (*_SAFE_STREAMS, subprocess.STDOUT):
        return False
    found = os.fsdecode(args[0])
    if found == name:
        env = kwargs.get("env")
        path = (os.environ if env is None else env).get("PATH", "")
        resolved = _which(name, path=path)
        if resolved is None:
            return False
        found = resolved
    return os.path.normcase(found) == os.path.normcase(str(executable))


def _install_in_process_bridge(
    monkeypatch: pytest.MonkeyPatch, name: str, fake: PathToolFake
) -> None:
    """Serve non-hanging ``PathToolFake`` invocations in-process on POSIX."""
    real = subprocess.Popen
    base = (
        real
        if issubclass(real, _InProcessPopenMixin)
        else type("PopenBase", (_InProcessPopenMixin, real), {})
    )

    class Popen(base):  # type: ignore[valid-type, misc]
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            if not rest and _matches_tool_target(args, kwargs, name, fake.executable):
                tool_args = [os.fsdecode(word) for word in args[1:]]
                served = _serve_tool_in_process(
                    fake, tool_args, kwargs.get("env"), kwargs.get("cwd")
                )
                if served is not None:
                    self._init_in_process(args, *served, kwargs)
                    return
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Popen)  # boundary: installed PATH tool fake
