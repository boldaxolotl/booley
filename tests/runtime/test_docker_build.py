"""Behavior tests for host-side Docker build progress."""

from __future__ import annotations

import json
import runpy
import subprocess
import sys
import threading
import time
from collections import namedtuple
from pathlib import Path
from queue import Queue

import pytest
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.time_budget import hang_guard_s, scaled

from booley.runtime.images import _capacity, docker_build, docker_capacity
from booley.runtime.images.docker_build import DockerBuildResult, run_docker_build

_GUIDANCE = (
    "Docker storage filled during the build; free unused cache with "
    "`docker builder prune` only if appropriate; pruning may evict layers "
    "the retry would otherwise reuse."
)


class _RecordingOutput:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._captured = ""

    def write(self, text: str) -> int:
        with self._condition:
            self._captured += text
            self._condition.notify_all()
        return len(text)

    def flush(self) -> None:
        pass

    def wait_for(self, text: str, timeout: float = hang_guard_s()) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: text in self._captured, timeout=timeout)

    @property
    def text(self) -> str:
        with self._condition:
            return self._captured


class _BrokenOutput:
    def __init__(self) -> None:
        self.attempts = 0

    def write(self, _text: str) -> int:
        self.attempts += 1
        raise OSError("redirect closed")

    def flush(self) -> None:
        raise AssertionError("flush should not follow a failed write")


class _FailedCapture:
    def __iter__(self):
        return self

    def __next__(self):
        raise OSError("capture pipe failed")

    def close(self) -> None:
        pass


class _ExitedProcess:
    def __init__(self, stdout=None) -> None:
        self.stdout = stdout
        self.returncode = 0

    def poll(self) -> int:
        return self.returncode

    def wait(self, timeout=None) -> int:
        return self.returncode


def _info(root: str, os_name: str = "", context: str = "") -> str:
    data: dict[str, object] = {"DockerRootDir": root}
    if os_name:
        data["OperatingSystem"] = os_name
    if context:
        data["ClientInfo"] = {"Context": context}
    return json.dumps(data)


def _docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **replies: tuple[int, str]
) -> FakeDocker:
    """The fake Docker CLI answering the storage-root probe; *replies* override its table."""
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    return install_fake_docker(
        tmp_path, monkeypatch, {"info": (0, _info(str(tmp_path)))} | replies
    )


def _build(docker: FakeDocker | str, image: str = "booley-sandbox", **kwargs) -> DockerBuildResult:
    name = docker if isinstance(docker, str) else docker.name
    return run_docker_build(
        [name, "build", "-t", image, "."],
        image=image,
        verbose=False,
        timeout=hang_guard_s(),
        output=_RecordingOutput(),
        **kwargs,
    )


def _set_free_space(monkeypatch: pytest.MonkeyPatch, gib: int) -> None:
    disk_usage = namedtuple("usage", "total used free")
    monkeypatch.setattr("shutil.disk_usage", lambda _path: disk_usage(100, 88, gib * 2**30))


def _set_capacity_platform(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    """Make only ``_capacity`` see *platform* so real subprocess helpers stay native."""
    from booley.runtime.images import _capacity

    class _PlatformSys:
        def __getattr__(self, name: str) -> object:
            return platform if name == "platform" else getattr(sys, name)

    monkeypatch.setattr(  # boundary: host OS platform for _capacity; subprocess helpers stay native
        _capacity, "sys", _PlatformSys(), raising=False
    )


@pytest.mark.parametrize(
    ("announce", "chatter"), [(True, ""), (True, "compiler chatter"), (False, "")]
)
def test_live_build_shows_progress_and_heartbeat_before_it_ends(
    tmp_path: Path, monkeypatch, announce: bool, chatter: str
) -> None:
    release = tmp_path / "release"
    child = (
        "import pathlib, sys, time; "
        "gate = pathlib.Path(sys.argv[1])\n"
        "if sys.argv[3]: print('>>> Building Yosys from source', flush=True)\n"
        "while not gate.exists():\n"
        "    if sys.argv[2]: print(sys.argv[2], flush=True)\n"
        "    time.sleep(0.01)"
    )
    output = _RecordingOutput()
    results = []
    monkeypatch.setattr(docker_build, "HEARTBEAT_INTERVAL_S", 0.05)
    worker = threading.Thread(
        target=lambda: results.append(
            run_docker_build(
                [sys.executable, "-c", child, str(release), chatter, "1" if announce else ""],
                image="booley-sandbox",
                verbose=False,
                timeout=2 * hang_guard_s(),
                output=output,
            )
        )
    )

    worker.start()
    try:
        if announce:
            assert output.wait_for(">>> Building Yosys from source")
        assert output.wait_for("[booley-sandbox build] elapsed:")
        assert worker.is_alive()
        assert "compiler chatter" not in output.text
    finally:
        release.touch()
        worker.join(timeout=hang_guard_s())

    assert not worker.is_alive()
    assert results[0].returncode == 0


def test_fake_build_inherits_the_layers_of_a_base_given_by_id(tmp_path: Path, monkeypatch) -> None:
    docker = install_fake_docker(tmp_path / "bin", monkeypatch, {}, images={"base:v1": "sha256:a"})
    recipe = tmp_path / "Dockerfile"
    recipe.write_bytes(b"FROM base:v1\n")

    subprocess.run(["docker", "build", "-f", str(recipe), "-t", "out:v1", "."], check=True)

    assert docker.images["out:v1"]["Layers"] == ["sha256:a"]


@pytest.mark.parametrize(
    ("platform", "env", "root", "os_name", "context", "extra_replies"),
    [
        ("linux", {}, "/var/lib/docker", "Ubuntu 26.04.1 LTS", "default", {}),
        ("linux", {}, "/mnt/docker\tdata", "Ubuntu 26.04.1 LTS", "", {}),
        ("win32", {}, "C:\\ProgramData\\Docker", "Windows 11", "", {}),
        (
            "linux",
            {},
            "/var/lib/docker",
            "Ubuntu 26.04.1 LTS",
            "rootless",
            {"context inspect rootless": (0, '"unix:///run/user/1000/docker.sock"')},
        ),
        (
            "linux",
            {"DOCKER_HOST": "unix:///var/run/docker.sock", "DOCKER_CONTEXT": "remote-ssh"},
            "/var/lib/docker",
            "Ubuntu 26.04.1 LTS",
            "remote-ssh",
            {},
        ),
    ],
    ids=[
        "local-linux",
        "local-linux-tab",
        "local-windows",
        "local-rootless-context",
        "docker-host-overrides-remote-context",
    ],
)
def test_docker_build_refuses_low_capacity_before_starting(
    tmp_path: Path,
    monkeypatch,
    platform: str,
    env: dict[str, str],
    root: str,
    os_name: str,
    context: str,
    extra_replies: dict[str, tuple[int, str]],
) -> None:
    docker = _docker(
        tmp_path, monkeypatch, info=(0, _info(root, os_name, context)), **extra_replies
    )
    _set_capacity_platform(monkeypatch, platform)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    _set_free_space(monkeypatch, 12)

    with pytest.raises(OSError) as raised:
        _build(docker)

    message = str(raised.value)
    assert f"at {root}," in message
    assert "12.0 GiB available" in message
    assert "35.0 GiB required" in message
    assert "docker builder prune" in message
    assert "BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT=1" in message
    assert not docker.built


_SSH_CTX = {"context inspect remote-ssh": (0, '"ssh://builder@remote"')}


def _skip(
    case: str, platform: str | None, root: str, expected: str, os_name: str = "", **kw: object
) -> object:
    info = _info(root, os_name) if root else ""
    return pytest.param(
        case, platform, kw.get("env", {}), info, kw.get("replies", {}), expected, id=case
    )


@pytest.mark.parametrize(
    ("case", "platform", "env", "info", "replies", "expected"),
    [
        _skip("windows-posix-root", "win32", "/var/lib/docker", "/var/lib/docker"),
        _skip(
            "windows-docker-desktop",
            "win32",
            "C:\\ProgramData\\Docker",
            "Docker Desktop",
            "Docker Desktop",
        ),
        _skip(
            "linux-docker-desktop", "linux", "/var/lib/docker", "Docker Desktop", "Docker Desktop"
        ),
        _skip(
            "linux-remote-docker-host",
            "linux",
            "/var/lib/docker",
            "remote Docker daemon",
            env={"DOCKER_HOST": "ssh://u:secret@h"},
        ),
        _skip("linux-remote-context", "linux", "", "remote Docker daemon", replies=_SSH_CTX),
        _skip(
            "linux-remote-docker-context-env",
            "linux",
            "/var/lib/docker",
            "remote Docker daemon",
            "Ubuntu 26.04.1 LTS",
            env={"DOCKER_CONTEXT": "remote-ssh"},
            replies=_SSH_CTX,
        ),
        _skip("linux-windows-root", "linux", "C:\\ProgramData\\Docker", "C:\\ProgramData\\Docker"),
        _skip("missing-local-root", None, "", "missing-docker-root"),
    ],
)
def test_non_local_docker_storage_skips_preflight_with_one_line_notice(
    tmp_path: Path, monkeypatch, capsys, case, platform, env, info, replies, expected
) -> None:
    if case == "linux-remote-context":
        root = str(tmp_path) if tmp_path.as_posix().startswith("/") else "/var/lib/docker"
        info = _info(root, "Ubuntu 26.04.1 LTS", "remote-ssh")
    elif case == "missing-local-root":
        info = _info(str(tmp_path / "missing-docker-root"))
    docker = _docker(tmp_path, monkeypatch, info=(0, info), **replies)
    if platform is not None:
        _set_capacity_platform(monkeypatch, platform)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    if case != "missing-local-root":
        _set_free_space(monkeypatch, 1)

    assert _build(docker).returncode == 0
    assert docker.built
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("Skipping image disk preflight for booley-sandbox:")
    assert expected in lines[0]
    assert "secret" not in lines[0]


def test_removed_capacity_planning_symbols_and_df_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime import images as runtime_images
    from booley.runtime.images import _capacity

    removed = (
        "DockerBuildPlan",
        "DockerBuildRequest",
        "DockerCacheEvidence",
        "BuildEstimateClass",
        "plan_from_file",
        "required_sequence_headroom",
        "COLD_BUILD_HEADROOM",
        "CACHED_BUILD_HEADROOM",
        "THIN_BUILD_HEADROOM",
        "HEAVY_RETAINED_GROWTH",
        "THIN_RETAINED_GROWTH",
        "SAFETY_RESERVE",
        "host_capacity_requests",
    )
    for module in (docker_capacity, _capacity, runtime_images):
        for symbol in removed:
            assert not hasattr(module, symbol), f"{module.__name__} still exports {symbol}"

    docker = _docker(tmp_path, monkeypatch)
    _set_free_space(monkeypatch, 10)
    docker_capacity.ensure_docker_build_capacity(
        docker_capacity.THIN_OVERLAY_REQUIRED_GIB,
        command=(docker.name, "build", "."),
        image="booley-sandbox",
    )
    assert docker.calls == [["info", "--format", "{{json .}}"]]


@pytest.mark.parametrize(
    ("floor_name", "expected_gib"),
    [
        ("THIN_OVERLAY_REQUIRED_GIB", 10),
        ("HEAVY_BUILD_REQUIRED_GIB", 35),
        ("STANDARD_BUILD_REQUIRED_GIB", 43),
        ("RISCV_BUILD_REQUIRED_GIB", 47),
    ],
)
def test_docker_build_enforces_explicit_capacity_floors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, floor_name: str, expected_gib: int
) -> None:
    floor = getattr(docker_capacity, floor_name)
    assert floor == expected_gib
    docker = _docker(tmp_path, monkeypatch)
    _set_free_space(monkeypatch, expected_gib - 1)
    with pytest.raises(
        docker_capacity.DockerCapacityError, match=rf"{expected_gib}\.0 GiB required"
    ):
        _build(docker, required_gib=floor)
    assert not docker.built

    _set_free_space(monkeypatch, expected_gib)
    assert _build(docker, required_gib=floor).returncode == 0
    assert docker.built


def test_ensure_docker_build_capacity_validates_floor_and_skips_non_builds() -> None:
    for bad in (0, True, "40"):
        with pytest.raises(ValueError, match="required_gib"):
            docker_capacity.ensure_docker_build_capacity(bad)

    docker_capacity.ensure_docker_build_capacity(
        docker_capacity.THIN_OVERLAY_REQUIRED_GIB, command=("echo", "not-a-build")
    )


@pytest.mark.parametrize(
    ("value", "fault", "builds"),
    [
        ("1", "low-space", True),
        ("1", "unobservable", True),
        ("true", "low-space", False),
        ("true", "unobservable", False),
    ],
)
def test_disk_preflight_override_accepts_only_one(
    tmp_path: Path, monkeypatch, value: str, fault: str, builds: bool
) -> None:
    replies = {"info": (1, "daemon down")} if fault == "unobservable" else {}
    docker = _docker(tmp_path, monkeypatch, **replies)
    _set_free_space(monkeypatch, 1)
    monkeypatch.setenv("BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT", value)
    floor = docker_capacity.STANDARD_BUILD_REQUIRED_GIB

    if builds:
        assert _build(docker, required_gib=floor).returncode == 0
    else:
        expected = (
            "could not query Docker storage root"
            if fault == "unobservable"
            else "Insufficient disk capacity"
        )
        with pytest.raises(docker_capacity.DockerCapacityError, match=expected):
            _build(docker, required_gib=floor)

    assert docker.built is builds


def test_pump_deadline_bounds_an_exited_process_without_eof() -> None:
    # Private seam on purpose: through run_docker_build a build whose parent exits while a
    # descendant holds the output pipe returns only when that descendant ends, because
    # _close_capture closes the pipe the reader thread is blocked on, so no public call
    # reaches the deadline path alone. Follow-up bug: run_docker_build outlives its timeout.
    records: Queue[object] = Queue()
    output = _RecordingOutput()
    now = time.monotonic()
    state = docker_build._ProgressState(  # private: see the comment above
        "booley-sandbox", False, output, now - 1, now - 0.5, now - 1
    )
    results = []
    worker = threading.Thread(
        target=lambda: results.append(
            docker_build._pump(_ExitedProcess(), records, state)  # private: see above
        )
    )

    worker.start()
    worker.join(timeout=scaled(0.1))
    try:
        assert not worker.is_alive()
    finally:
        records.put(docker_build._EOF)  # private: see above
        worker.join(timeout=hang_guard_s())

    assert results == [False]


def test_output_capture_failure_is_reported_with_build_context(monkeypatch) -> None:
    process = _ExitedProcess(_FailedCapture())
    monkeypatch.setattr(docker_build.subprocess, "Popen", lambda *_args, **_kwargs: process)

    with pytest.raises(OSError, match="booley-sandbox Docker build output capture failed"):
        run_docker_build(
            [sys.executable, "-c", "pass"],
            image="booley-sandbox",
            verbose=False,
            timeout=10,
            output=_RecordingOutput(),
        )


def test_failure_retains_early_error_despite_noisy_cleanup() -> None:
    child = (
        "print('ERROR: package checksum mismatch', flush=True); "
        "[print(f'cleanup line {i}') for i in range(150)]; "
        "raise SystemExit(1)"
    )

    result = run_docker_build(
        [sys.executable, "-c", child],
        image="booley-sandbox",
        verbose=False,
        timeout=hang_guard_s(),
        output=_RecordingOutput(),
    )

    assert result.returncode == 1
    assert "ERROR: package checksum mismatch" in result.diagnostics
    assert len(result.diagnostics) <= 120


@pytest.mark.parametrize("verbose", [False, True])
def test_capacity_exhaustion_after_preflight_has_cleanup_guidance(verbose: bool) -> None:
    result = run_docker_build(
        [sys.executable, "-c", "print('ERROR: no space left on device'); raise SystemExit(1)"],
        image="booley-sandbox",
        verbose=verbose,
        timeout=hang_guard_s(),
        output=_RecordingOutput(),
    )

    assert result.returncode == 1
    expected = (_GUIDANCE,) if verbose else ("ERROR: no space left on device", _GUIDANCE)
    assert result.diagnostics == expected


@pytest.mark.parametrize(
    ("replies", "fault", "message"),
    [
        ({"info": (1, "Docker daemon unavailable")}, "", "could not query Docker storage root"),
        ({"info": (0, "not-json")}, "", "could not parse Docker info output"),
        ({"info": (0, _info("relative"))}, "", "invalid storage root"),
        ({"info": (0, _info("   "))}, "", "invalid storage root"),
        ({"info": (0, _info("/var/lib/docker\nextra"))}, "", "invalid storage root"),
        ({}, "context", "could not inspect Docker context remote-ssh"),
        ({}, "blocked", "could not run Docker capacity probe"),
        ({}, "usage", "could not inspect Docker storage"),
    ],
)
def test_capacity_probe_failure_stops_build_before_starting(
    tmp_path: Path, monkeypatch, replies, fault: str, message: str
) -> None:
    if fault == "context":
        replies = {
            "info": (0, _info(str(tmp_path), context="remote-ssh")),
            "context inspect remote-ssh": (1, "no such context"),
        }
    docker = _docker(tmp_path, monkeypatch, **replies)
    program = docker.name
    if fault == "blocked":
        # A directory cannot be started: an OSError other than FileNotFoundError.
        program = str(tmp_path / "blocked" / "docker")
        Path(program).mkdir(parents=True)
    if fault == "usage":

        def unavailable(_path):
            raise OSError("usage unavailable")

        monkeypatch.setattr("shutil.disk_usage", unavailable)

    with pytest.raises(docker_capacity.DockerCapacityError, match=message) as raised:
        _build(program)

    assert "BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT=1" in str(raised.value)
    assert not docker.built


@pytest.mark.parametrize("query", ["info --format", "context inspect"])
@pytest.mark.parametrize("times", [1, 2])
def test_capacity_query_timeout_is_retried_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str, times: int
) -> None:
    docker = _docker(
        tmp_path, monkeypatch, info=(0, _info("/var/lib/docker", context="remote-ssh")), **_SSH_CTX
    )
    _set_capacity_platform(monkeypatch, "linux")
    docker.route_run_docker(monkeypatch, _capacity)
    docker.time_out(query, times=times)

    if times == 1:
        assert _build(docker).returncode == 0
        assert docker.built
        return
    with pytest.raises(docker_capacity.DockerCapacityError) as raised:
        _build(docker)
    message = str(raised.value)
    assert f"could not run Docker capacity probe {query}" in message
    assert "timed out after 60 seconds" in message
    assert "BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT=1" in message
    assert not docker.built


@pytest.mark.parametrize(
    ("case", "free_gib", "status"), [("ok", 40, 0), ("low", 39, 1), ("non-local", 1, 0)]
)
def test_capacity_cli_handles_success_and_failure(
    tmp_path: Path, monkeypatch, capsys, case: str, free_gib: int, status: int
) -> None:
    replies = {"info": (0, _info(str(tmp_path), "Docker Desktop"))} if case == "non-local" else {}
    _docker(tmp_path, monkeypatch, **replies)
    _set_free_space(monkeypatch, free_gib)

    result = docker_capacity.main(["--required-gib", "40", "--image", "booley-sandbox"])

    assert result == status
    stderr = capsys.readouterr().err
    if case == "non-local":
        lines = stderr.splitlines()
        assert len(lines) == 1 and "Docker Desktop" in lines[0]
        assert lines[0].startswith("Skipping image disk preflight for booley-sandbox:")
    else:
        assert (
            "Docker image-build preflight failed: Insufficient disk capacity" in stderr
        ) is bool(status)


@pytest.mark.parametrize(
    ("argv", "expected_stderr"),
    [
        ([], "the following arguments are required: --required-gib"),
        (["--required-gib", "0"], "must be a positive integer"),
        (["--required-gib", "-5"], "must be a positive integer"),
        (["--required-gib", "abc"], "must be a positive integer"),
        (
            [
                "--image",
                "x",
                "--plan-file",
                "p.json",
                "--current-index",
                "0",
                "--required-gib",
                "40",
                "--",
                "docker",
                "build",
            ],
            "unrecognized arguments: --plan-file",
        ),
    ],
)
def test_capacity_cli_rejects_invalid_arguments(
    capsys: pytest.CaptureFixture[str], argv: list[str], expected_stderr: str
) -> None:
    try:
        docker_capacity.main(argv)
    except SystemExit as caught:
        code = caught.code
    else:
        code = None

    assert code == 2
    assert expected_stderr in capsys.readouterr().err


def test_capacity_module_entrypoint_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(docker_capacity.SKIP_PREFLIGHT_ENV, "1")
    monkeypatch.setattr(sys, "argv", ["docker_capacity.py", "--required-gib", "10"])
    with pytest.raises(SystemExit) as caught:
        runpy.run_path(docker_capacity.__file__, run_name="__main__")
    assert caught.value.code == 0


def test_closed_progress_sink_does_not_fail_a_healthy_build_or_retry_a_failed_write() -> None:
    header, resolved = _PARALLEL_PROGRESS_RECORDS[0].rstrip("\n"), _PARALLEL_PROGRESS_RECORDS[2]
    child = f"for _ in range(3): print({header!r}); print({resolved.rstrip()!r})"
    output = _BrokenOutput()

    result = run_docker_build(
        [sys.executable, "-c", child],
        image="booley-sandbox",
        verbose=False,
        timeout=hang_guard_s(),
        output=output,
    )

    assert result.returncode == 0
    assert output.attempts == 1


@pytest.mark.parametrize(
    ("child", "verbose"),
    [
        ("import os, time; os.close(1); os.close(2); time.sleep(10)", False),
        ("import time; time.sleep(10)", True),
    ],
)
def test_timeout_uses_one_result_contract(child: str, verbose: bool) -> None:
    result = run_docker_build(
        [sys.executable, "-c", child],
        image="booley-sandbox",
        verbose=verbose,
        timeout=scaled(0.1),
        output=_RecordingOutput(),
    )

    assert result.timed_out
    assert result.returncode is None


def test_failure_diagnostics_do_not_repeat_visible_progress() -> None:
    child = "print('>>> compiling', flush=True); print('ERROR: compile failed'); exit(1)"
    output = _RecordingOutput()

    result = run_docker_build(
        [sys.executable, "-c", child],
        image="booley-sandbox",
        verbose=False,
        timeout=hang_guard_s(),
        output=output,
    )

    assert output.text.splitlines() == [">>> compiling"]
    assert result.diagnostics == ("ERROR: compile failed",)


def test_redirected_verbose_failure_streams_complete_output_once() -> None:
    child = (
        "import sys; print('build detail', flush=True); "
        "print('ERROR: compile failed', file=sys.stderr, flush=True); exit(1)"
    )
    output = _RecordingOutput()

    result = run_docker_build(
        [sys.executable, "-c", child],
        image="booley-sandbox",
        verbose=True,
        timeout=hang_guard_s(),
        output=output,
    )

    assert result.returncode == 1
    assert output.text.splitlines() == ["build detail", "ERROR: compile failed"]
    assert result.diagnostics == ()


_PARALLEL_PROGRESS_RECORDS = (
    '#7 [yosys 1/1] RUN echo ">>> Building Yosys vX.Y..." \\\n',
    '#11 [runtime 1/1] RUN echo ">>> Installing runtime..." \\\n',
    "#7 0.1 >>> Building Yosys vX.Y...\n",
    "#11 0.1 >>> Installing runtime...\n",
)


@pytest.mark.parametrize("verbose", [False, True])
def test_parallel_stage_announcements_are_deduplicated_per_build(
    tmp_path: Path, verbose: bool
) -> None:
    records = (
        *_PARALLEL_PROGRESS_RECORDS,
        *_PARALLEL_PROGRESS_RECORDS[:2],
        "hidden compiler chatter\n",
        ">>> third\n",
        *_PARALLEL_PROGRESS_RECORDS,
        ">>> fourth\n",
        # Unresolved shell headers remain distinct from resolved announcements.
        '#7 RUN echo ">>> Building Yosys ${YOSYS_VERSION}..." \\\n',
        '#7 RUN echo ">>> Building Yosys ${YOSYS_VERSION}..." \\\n',
    )
    path = tmp_path / "records.txt"
    path.write_bytes("".join(records).encode("utf-8"))
    child = "import pathlib, sys; sys.stdout.write(pathlib.Path(sys.argv[1]).read_text('utf-8'))"
    first_seen = [
        ">>> Building Yosys vX.Y...",
        ">>> Installing runtime...",
        ">>> third",
        ">>> fourth",
        ">>> Building Yosys ${YOSYS_VERSION}...",
    ]

    # A second build with a fresh sink shows the same announcements again.
    for _ in range(1 if verbose else 2):
        output = _RecordingOutput()
        result = run_docker_build(
            [sys.executable, "-c", child, str(path)],
            image="booley-sandbox",
            verbose=verbose,
            timeout=hang_guard_s(),
            output=output,
        )
        assert result.returncode == 0
        if verbose:
            assert output.text == "".join(records)
        else:
            assert output.text.splitlines() == first_seen


def test_duplicate_announcements_do_not_postpone_heartbeat(monkeypatch) -> None:
    # Private seam on purpose: the heartbeat's minute boundary (59 s against 60 s) and its
    # "1m 00s" / "2m 40s" text need a clock controlled over minutes, which a live build
    # read through run_docker_build cannot provide.
    now = 0.0
    monkeypatch.setattr(docker_build, "monotonic", lambda: now)
    output = _RecordingOutput()
    state = docker_build._ProgressState("image", False, output, 0.0, 1000.0, 0.0)  # private: above
    for record in _PARALLEL_PROGRESS_RECORDS:
        state.accept(record)
    announcements = output.text
    for duplicate_time in (30.0, 59.0):
        now = duplicate_time
        for record in _PARALLEL_PROGRESS_RECORDS[:2]:
            state.accept(record)
    state.heartbeat(59.0)
    assert output.text == announcements
    state.heartbeat(60.0)
    assert output.text == announcements + "  * [image build] elapsed: 1m 00s\n"
    now = 100.0
    state.accept(">>> third\n")
    visible = output.text
    state.heartbeat(159.0)
    assert output.text == visible
    state.heartbeat(160.0)
    assert output.text == visible + "  * [image build] elapsed: 2m 40s\n"
