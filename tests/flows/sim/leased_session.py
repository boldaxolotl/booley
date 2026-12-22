"""Test doubles for Simulation runs that go through a leased build session.

Production always holds a ``SimulationBuildSession``. Tests that fake the
process boundary keep that session real and replace only the parts that need
a real EDAM or image: input capture, reuse keys and image authorization. The
build and launch run as two separate commands, so one-call canned invokers
are split into those two phases here.
"""

import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import patch

from booley.flows.base import SubprocessResult
from booley.flows.sim.build import PreparedSimulationBuild
from booley.flows.sim.build_session import SimulationBuildSession
from booley.targets.domain import TargetHandle

_MARKER = re.compile(r"BOOLEY_BUILD_STAGE token=(\S+) rc=(\d+)")
_TOKEN = re.compile(r"token=(\S+)")

_MANIFEST = ".booley-build-manifest.json"
UNKEYED_MANIFEST = b'{"reusable": false}'
# SHA-256 of UNKEYED_MANIFEST: the build identity key of an unreusable build.
UNKEYED_KEY = "7459166c5cd126a1bf9856d1d526da1b55fece28b9d5510fff26ddf24b002266"

#: What a fake group's ``pin_generation`` reports.
FAKE_GENERATION = {"generation": "0123456789abcdef", "build_identity_key": "ab" * 32}

Invoker = Callable[..., SubprocessResult]


@contextmanager
def canned_build_session(
    *, artifacts: tuple[str, ...] = (), reusable_key: str | None = None
) -> Iterator[None]:
    """Keep the leased session real; stub capture, reuse key and authorization.

    Authorization writes an unkeyed build manifest and returns *artifacts*,
    named under each prepared build root.
    """

    def authorize(_self: Any, prepared: PreparedSimulationBuild, *_a: Any) -> tuple[Path, ...]:
        prepared.build_root.mkdir(parents=True, exist_ok=True)
        (prepared.build_root / _MANIFEST).write_bytes(UNKEYED_MANIFEST)
        return tuple(prepared.build_root / name for name in artifacts)

    with (
        patch.object(SimulationBuildSession, "capture_inputs", return_value={}),
        patch.object(SimulationBuildSession, "reusable_key", return_value=reusable_key),
        patch.object(SimulationBuildSession, "authorize_fresh_image", authorize),
    ):
        yield


def pinned_generation(
    handle: TargetHandle, holder: Path, *, input_key: str | None = None
) -> tuple[Path, dict[str, str]]:
    """Build a generation under a lease, pin it to *holder* and release the lease.

    A keyed generation (*input_key* given) is reusable; the other one is not. Returns
    the generation folder and the identity the pin reported.
    """
    manifest = UNKEYED_MANIFEST
    if input_key is not None:
        manifest = json.dumps({"input_key": input_key, "reusable": True}).encode("ascii")
    with SimulationBuildSession(handle, wait_s=60) as session:
        root = session.new_generation()
        build_root = root / "build"
        build_root.mkdir()
        (build_root / _MANIFEST).write_bytes(manifest)
        prepared: Any = SimpleNamespace(work_root=root, build_root=build_root)
        identity = session.pin_generation(prepared, holder)
    return root, identity


def assert_read_only(path: Path) -> None:
    """Assert the pin sealed *path* against writes; Windows has no POSIX permission bits."""
    if os.name != "nt":
        assert not path.stat().st_mode & 0o222


def without_build_record(process: SubprocessResult) -> SubprocessResult:
    """Drop build-stage records; the engine classifies build and launch separately."""
    return replace(
        process,
        stdout="".join(
            line
            for line in process.stdout.splitlines(keepends=True)
            if "BOOLEY_BUILD_STAGE" not in line
        ),
    )


def split_invoker(
    invoke: Invoker, *, canned_at: Literal["launch", "build", "raw"] = "launch"
) -> Invoker:
    """Turn a one-call canned invoker into separate build and launch calls.

    ``canned_at="launch"`` runs the canned invoker at launch and answers the
    build with a passing record. ``canned_at="build"`` runs it at the build,
    for fakes that model a failed build; a passing canned process is replayed
    at launch. ``canned_at="raw"`` returns the invoker unchanged, so a test
    can assert that neither a build nor a launch was attempted.
    """
    if canned_at == "raw":
        return invoke
    stash: list[SubprocessResult] = []

    def wrapped(command: list[str], *, timeout: float) -> SubprocessResult:
        if "BOOLEY_BUILD_STAGE" not in command[-1]:
            if canned_at == "build":
                return without_build_record(stash.pop())
            launched = invoke(command, timeout=timeout)
            record = _MARKER.search(launched.stdout)
            assert record is None or record.group(2) == "0", (
                "launch-mode fake modelled a failed build"
            )
            return without_build_record(launched)
        token = _TOKEN.search(command[-1])
        assert token is not None
        built = SubprocessResult(
            returncode=0, stdout=f"BOOLEY_BUILD_STAGE token={token.group(1)} rc=0\n"
        )
        if canned_at == "launch":
            return built
        canned = invoke(command, timeout=timeout)
        record = _MARKER.search(canned.stdout)
        if canned.timed_out or record is None or record.group(2) != "0":
            return canned
        stash.append(canned)
        return built

    return wrapped
