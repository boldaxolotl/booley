"""End-to-end Verilator Simulation build reuse through the prepared ordinary group path.

Real Verilator is not required: each test installs a fake Verilator root
(wrapper, ``verilator_bin``, ``include/verilated.mk``) plus a fake C++ driver
that answers every identity probe, so the production
:func:`booley.flows.sim.build_reuse.verilator_identity` runs unpatched. The
fake ``verilator`` honours the stock Edalize recipe FuseSoC really writes: it
reads the ``.vc`` file, writes ``V<top>.mk`` and a ``V<top>__ver.d`` naming every
HDL file it read, and the ``.mk`` produces objects with ``-MMD``-style ``.d``
files plus an executable ``V<top>`` image. The image prints the marker word of
the source it was built from (``OLD``/``NEW``), so a stale launch is visible.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from booley.flows.base import SubprocessResult
from booley.flows.memory_admission import JOB_THREADS_ENV
from booley.flows.sim import build_reuse
from booley.flows.sim.build_session import simulation_build_slot
from booley.flows.sim.execution import (
    SimulationExecution,
    SimulationOptions,
    SimulationTargetOutcome,
)
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle
from tests.flows.sim.launched_work import launched_work
from tests.flows.sim.prepared_group import run_prepared_group
from tests.time_budget import hang_guard_s

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="Verilator build reuse is proven in the POSIX Sandbox"
)

_ADAPTER_MODULE = "booley.flows.sim.backends.verilator"

# The fake ``verilator``: answers ``--getenv VERILATOR_ROOT`` and otherwise
# Verilates the ``.vc`` recipe in its working directory (``--Mdir .``).
_FAKE_VERILATOR = r"""#!/usr/bin/env python3
import hashlib, pathlib, re, shlex, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
args = sys.argv[1:]
if args == ["--getenv", "VERILATOR_ROOT"]:
    print(ROOT)
    sys.exit(0)
if args == ["--version"]:
    print("Verilator 5.028")
    sys.exit(0)


def expand(tokens):
    out = []
    index = 0
    while index < len(tokens):
        if tokens[index] == "-f":
            text = pathlib.Path(tokens[index + 1]).read_text()
            out += expand(shlex.split(text, comments=True))
            index += 2
            continue
        out.append(tokens[index])
        index += 1
    return out


tokens = expand(args)
sources, cpp, incdirs, flags = [], [], [], []
top = None
index = 0
while index < len(tokens):
    token = tokens[index]
    if token == "--top-module":
        top = tokens[index + 1]
        index += 1
    elif token in ("-CFLAGS", "-LDFLAGS", "--Mdir", "--prefix", "-o", "--trace-depth"):
        flags.append(token + " " + tokens[index + 1])
        index += 1
    elif token.startswith("+incdir+"):
        incdirs += [item for item in token[len("+incdir+"):].split("+") if item]
    elif token.startswith(("-", "+")):
        flags.append(token)
    elif token.endswith((".cpp", ".cc", ".c")):
        cpp.append(token)
    else:
        sources.append(token)
    index += 1
prefix = "V" + top
read = []
text = ""
for source in sources:
    body = pathlib.Path(source).read_text()
    read.append(source)
    text += body
    for name in re.findall(r'`include\s+"([^"]+)"', body):
        found = next(
            str(pathlib.Path(d) / name) for d in incdirs if (pathlib.Path(d) / name).is_file()
        )
        read.append(found)
        text += pathlib.Path(found).read_text()
if "BAD" in text:
    sys.exit("%Error: BAD source")
marker = "NEW" if "NEW" in text else "OLD"
digest = hashlib.sha256(" ".join(flags).encode()).hexdigest()[:12]
pathlib.Path(prefix + ".cpp").write_text(f"// MARKER={marker} FLAGS={digest}\n{text}")
pathlib.Path(prefix + ".h").write_text("// header\n")
verilator_bin = ROOT / "bin" / "verilator_bin"
pathlib.Path(prefix + "__ver.d").write_text(
    f"{prefix}.cpp {prefix}.h : {verilator_bin} " + " ".join(read) + "\n"
)
skip_depfile = "NODEP" in text
cxx = ROOT / "bin" / "fake_compile"
objects = [prefix + ".o"]
rules = [f"{prefix}.o: {prefix}.cpp {prefix}.h\n\t{cxx} {prefix}.cpp {prefix}.o\n"]
for item in cpp:
    obj = pathlib.Path(item).stem + ".o"
    objects.append(obj)
    flag = " NODEP" if skip_depfile else ""
    rules.append(f"{obj}: {item}\n\t{cxx} {item} {obj}{flag}\n")
link = (
    f"{prefix}: {' '.join(objects)}\n"
    f"\t{cxx} --link {prefix} {' '.join(objects)}\n"
)
pathlib.Path(prefix + ".mk").write_text("".join([link, *rules]))
"""

# The object compiler/linker the fake ``.mk`` runs. Every object gets a
# Make-syntax ``.d`` unless the build asks for ``NODEP``.
_FAKE_COMPILE = r"""#!/usr/bin/env python3
import pathlib, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
args = sys.argv[1:]
if args[0] == "--link":
    image = pathlib.Path(args[1])
    text = "".join(pathlib.Path(obj).read_text() for obj in args[2:])
    marker = "NEW" if "MARKER=NEW" in text else "OLD"
    lines = [line for line in text.splitlines() if line.startswith("// ")]
    image.write_text(
        "#!/bin/sh\n"
        "echo '[SIM_RESULT] PASSED'\n"
        f"echo 'IMAGE={marker}'\n"
        + "".join(f"echo '{line[3:]}'\n" for line in lines)
    )
    image.chmod(0o755)
    sys.exit(0)
source, obj = pathlib.Path(args[0]), pathlib.Path(args[1])
obj.write_text(source.read_text())
prerequisites = [str(source)]
header = source.with_suffix(".h")
if header.is_file():
    prerequisites += [str(header), str(ROOT / "include" / "verilated.h")]
if "NODEP" not in args:
    obj.with_suffix(".d").write_text(f"{obj}: " + " \\\n ".join(prerequisites) + "\n")
"""

# A minimal C++ driver that answers only ``--version``.
_FAKE_CXX = """#!/bin/sh
if [ "$1" = "--version" ] && [ "$#" -eq 1 ]; then
  echo 'fakecxx 1.0'
  exit 0
fi
exit 1
"""


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _write_fake_verilator(root: Path) -> Path:
    """Install a fake Verilator root and C++ driver; return the PATH entry."""
    vroot = root / "vroot"
    (vroot / "bin").mkdir(parents=True)
    (vroot / "include").mkdir()
    _write_executable(vroot / "bin" / "verilator", _FAKE_VERILATOR)
    _write_executable(vroot / "bin" / "verilator_bin", "#!/bin/sh\nexit 0\n")
    _write_executable(vroot / "bin" / "fake_compile", _FAKE_COMPILE)
    (vroot / "include" / "verilated.h").write_text("// verilated\n", encoding="utf-8")
    (vroot / "include" / "verilated.mk").write_text(
        "CXX = fakecxx\nLINK = fakecxx\n", encoding="utf-8"
    )
    tools = root / "toolbin"
    tools.mkdir()
    _write_executable(tools / "fakecxx", _FAKE_CXX)
    return vroot / "bin"


def _write_project(root: Path, *, options: str = "--timing") -> Path:
    """A Verilator Target with an include, an include dir, and a DPI source."""
    from tests.booley_checkouts_support import init_repo

    project = root / "project"
    (project / ".booley").mkdir(parents=True)
    init_repo(project)
    (project / ".booley" / "booley.toml").write_text("", encoding="utf-8")
    for name, text in (
        ("rtl/tb.sv", '`include "defs.svh"\nmodule tb; // OLD\nendmodule\n'),
        ("inc/defs.svh", "// DEFS v1\n"),
        ("dpi/helper.cpp", "// HELPER v1\n"),
    ):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text, encoding="utf-8")
    _write_core(project, options=options)
    return project


def _write_core(project: Path, *, options: str, make_options: str = "") -> None:
    """Declare the Target through the Edalize flow API, as Booley setup does."""
    (project / "demo.core").write_text(
        "CAPI=2:\n"
        "name: acme:lib:demo:1\n"
        "filesets:\n"
        "  tb:\n"
        "    files:\n"
        "      - rtl/tb.sv: {file_type: systemVerilogSource}\n"
        "      - inc/defs.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
        "      - dpi/helper.cpp: {file_type: cppSource}\n"
        "targets:\n"
        "  sim:\n"
        "    flow: sim\n"
        "    flow_options:\n"
        "      tool: verilator\n"
        f"      verilator_options: [{options}]\n"
        + (f"      make_options: [{make_options}]\n" if make_options else "")
        + "    filesets: [tb]\n"
        "    toplevel: tb\n",
        encoding="utf-8",
    )


def _isolate_native_cores(project: Path, core: str = "demo.core") -> None:
    """Move the Project's *core* into the Stealth core root and isolate native cores.

    A native core FuseSoC rejects stays at the Project Root, so every test
    that builds the Project shows the core is never loaded.
    """
    booley = project / ".booley"
    (project / "broken.core").write_text("CAPI=2:\nname: [broken\n", encoding="utf-8")
    (booley / "booley.toml").write_text(
        "[stealth]\nenabled = true\nignore_native_cores = true\n", encoding="utf-8"
    )
    (booley / "FUSESOC_IGNORE").write_text("", encoding="utf-8")
    (booley / "cores").mkdir()
    (project / core).rename(booley / "cores" / core)


def _edit_keeping_mtime(path: Path, text: str) -> None:
    """Change bytes without moving mtime, so only content hashing can notice."""
    old = path.stat()
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))


class _Recorder:
    """Run each command for real and record build stages and launched images."""

    def __init__(self, project: Path) -> None:
        source_root = Path(__file__).resolve().parents[3] / "src"
        self._cwd = project
        self._python_path = os.pathsep.join(
            part for part in (str(source_root), os.environ.get("PYTHONPATH", "")) if part
        )
        self.builds = 0
        self.launches: list[str] = []
        self.launch_commands: list[str] = []

    def __call__(
        self, command: list[str], *, timeout: int, cwd: Path | None = None
    ) -> SubprocessResult:
        started = time.monotonic()
        result = subprocess.run(
            command,
            cwd=cwd or self._cwd,
            env={**os.environ, "PYTHONPATH": self._python_path},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        self.builds += "BOOLEY_BUILD_STAGE" in command[-1]
        if _ADAPTER_MODULE in command[-1]:
            self.launches.append(result.stdout)
            self.launch_commands.append(command[-1])
        return SubprocessResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            duration_s=time.monotonic() - started,
        )


_AMBIENT_TOOLCHAIN_ENV = (
    "VERILATOR_ROOT",
    "MAKEFLAGS",
    "MFLAGS",
    "EDALIZE_LAUNCHER",
    "CPATH",
    "C_INCLUDE_PATH",
    "CPLUS_INCLUDE_PATH",
    "LIBRARY_PATH",
    "LD_LIBRARY_PATH",
    "COMPILER_PATH",
    "GCC_EXEC_PREFIX",
)


def _clear_ambient_toolchain_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip host toolchain/make variables so runner env cannot disable reuse."""
    for name in _AMBIENT_TOOLCHAIN_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def verilator_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the fake toolchain on PATH and return the Project Root."""
    pytest.importorskip("fusesoc")
    pytest.importorskip("edalize")
    verilator_bin = _write_fake_verilator(tmp_path)
    path = os.pathsep.join((str(verilator_bin), str(tmp_path / "toolbin"), os.environ["PATH"]))
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("BOOLEY_SANDBOX_IMAGE_ID", "sha256:test-sandbox-image")
    _clear_ambient_toolchain_env(monkeypatch)
    # The fake installation is written moments before the first build; the
    # production race guard would (correctly) refuse to trust its files.
    monkeypatch.setattr(build_reuse, "RACE_MARGIN_NS", 0)
    return _write_project(tmp_path)


def _run(
    project: Path,
    recorder: _Recorder,
    *,
    test: str = "smoke",
    options: SimulationOptions | None = None,
) -> SimulationTargetOutcome:
    """Launch one test through the prepared ordinary group path."""
    handle = _select(project)
    execution = SimulationExecution(
        invoke=recorder, options=options or SimulationOptions(timeout_ms=hang_guard_s() * 1000)
    )
    return run_prepared_group(execution, handle, (test,))


def _select(project: Path) -> TargetHandle:
    return TargetCatalog.build(project).select("sim", for_flow="sim")


def _assert_passed(outcome: SimulationTargetOutcome) -> None:
    assert outcome.passed, (outcome.builds, outcome.tests, outcome.infrastructure_failure)


def _current_manifest(project: Path) -> dict[str, object]:
    slot = simulation_build_slot(_select(project))
    pointer = json.loads((slot / "current.json").read_text(encoding="utf-8"))
    build_root = slot / "g" / pointer["generation"] / pointer["build_root"]
    return json.loads((build_root / ".booley-build-manifest.json").read_text(encoding="utf-8"))


def _slot_build_root(project: Path, variant: str = "") -> Path:
    slot = simulation_build_slot(_select(project), variant)
    pointer = json.loads((slot / "current.json").read_text(encoding="utf-8"))
    return slot / "g" / pointer["generation"] / pointer["build_root"]


def _edam_core_file(project: Path, variant: str = "") -> Path:
    """Where the *variant* slot's EDAM places ``acme:lib:demo:1``'s core file."""
    (edam,) = _slot_build_root(project, variant).rglob("*.eda.yml")
    core = yaml.safe_load(edam.read_bytes())["cores"]["acme:lib:demo:1"]["core_file"]
    return (edam.parent / core).resolve()


def _flags_line(stdout: str) -> str:
    return next(line for line in stdout.splitlines() if "FLAGS=" in line)


@pytest.mark.parametrize("layout", ["native", "stealth"])
@pytest.mark.parametrize("authored", ["", "-j2"], ids=["booley-jobs", "authored-jobs"])
def test_unchanged_verilator_target_reuses_verified_image(
    verilator_env: Path, monkeypatch: pytest.MonkeyPatch, authored: str, layout: str
) -> None:
    _write_core(verilator_env, options="--timing", make_options=authored)
    if layout == "stealth":
        (verilator_env / ".booley" / "booley.toml").write_text(
            "[stealth]\nenabled = true\n", encoding="utf-8"
        )
        (verilator_env / ".booley" / "cores").mkdir()
        (verilator_env / "demo.core").rename(verilator_env / ".booley" / "cores" / "demo.core")
    recorder = _Recorder(verilator_env)
    # The Job's core share differs between runs; it must not change the reuse key.
    monkeypatch.setenv(JOB_THREADS_ENV, "24")
    first = _run(verilator_env, recorder, test="first")
    monkeypatch.setenv(JOB_THREADS_ENV, "8")
    second = _run(verilator_env, recorder, test="second")
    _assert_passed(first)
    _assert_passed(second)
    assert recorder.builds == 1
    assert first.builds[0].ran is True
    assert second.builds[0].ran is False
    assert second.builds[0].cache_decision.startswith("hit;")
    assert all("IMAGE=OLD" in stdout for stdout in recorder.launches)
    manifest = _current_manifest(verilator_env)
    assert manifest["reusable"] is True
    closure = manifest["read_closure"]
    assert isinstance(closure, dict)
    assert any(key.endswith("rtl/tb.sv") for key in closure)
    assert any(key.endswith("inc/defs.svh") for key in closure)
    assert any(key.endswith("dpi/helper.cpp") for key in closure)
    if layout == "stealth":
        assert (
            _edam_core_file(verilator_env)
            == (verilator_env / ".booley" / "cores" / "demo.core").resolve()
        )


def test_failed_rebuild_after_edit_never_launches_prior_image(verilator_env: Path) -> None:
    recorder = _Recorder(verilator_env)
    _assert_passed(_run(verilator_env, recorder))
    _edit_keeping_mtime(
        verilator_env / "rtl" / "tb.sv", '`include "defs.svh"\nmodule tb; // BAD\nendmodule\n'
    )
    outcome = _run(verilator_env, recorder)
    assert not outcome.passed
    assert recorder.builds == 2
    assert len(recorder.launches) == 1


@pytest.mark.parametrize(
    ("name", "text", "marker"),
    [
        ("project/rtl/tb.sv", '`include "defs.svh"\nmodule tb; // NEW\nendmodule\n', "IMAGE=NEW"),
        ("project/dpi/helper.cpp", "// HELPER v2\n", "HELPER v2"),
        ("project/inc/defs.svh", "// DEFS v2\n", "DEFS v2"),
        ("vroot/bin/verilator_bin", "#!/bin/sh\nexit 1\n", None),
    ],
    ids=["rtl", "dpi-source", "included-header", "toolchain-identity"],
)
def test_edit_rebuilds_and_never_launches_the_old_image(
    verilator_env: Path, tmp_path: Path, name: str, text: str, marker: str | None
) -> None:
    recorder = _Recorder(verilator_env)
    _assert_passed(_run(verilator_env, recorder))
    _edit_keeping_mtime(tmp_path / name, text)
    second = _run(verilator_env, recorder)
    _assert_passed(second)
    assert recorder.builds == 2
    assert second.builds[0].ran is True
    assert "IMAGE=OLD" in recorder.launches[0]
    if marker is not None:
        assert marker in recorder.launches[1]
    if marker == "IMAGE=NEW":
        assert "IMAGE=OLD" not in recorder.launches[1]


@pytest.mark.parametrize(
    ("tamper", "decision"),
    [
        ("image", "changed artifact;"),
        ("input", "changed source;"),
        ("read-closure", "changed source;"),
    ],
)
def test_corrupt_retained_generation_forces_fresh_build(
    verilator_env: Path, tamper: str, decision: str
) -> None:
    recorder = _Recorder(verilator_env)
    _assert_passed(_run(verilator_env, recorder))
    slot = simulation_build_slot(_select(verilator_env))
    pointer = json.loads((slot / "current.json").read_text(encoding="utf-8"))
    build_root = slot / "g" / pointer["generation"] / pointer["build_root"]
    if tamper == "image":
        _write_executable(
            build_root / "Vtb", "#!/bin/sh\necho '[SIM_RESULT] PASSED'\necho STALE\n"
        )
    elif tamper == "input":
        # A manifest input no depfile names: only the input check can see it.
        (build_root / "Makefile").write_text("# tampered recipe\n", encoding="utf-8")
    else:
        (build_root / "Vtb.h").write_text("// tampered generated header\n", encoding="utf-8")
    second = _run(verilator_env, recorder)
    _assert_passed(second)
    assert recorder.builds == 2
    assert second.builds[0].cache_decision.startswith(decision)
    assert "STALE" not in recorder.launches[1]


@pytest.mark.parametrize("record", ["pointer", "manifest", "escaping-pointer"])
def test_unreadable_retained_record_is_missing_provenance_and_rebuilds(
    verilator_env: Path, record: str
) -> None:
    recorder = _Recorder(verilator_env)
    _assert_passed(_run(verilator_env, recorder))
    slot = simulation_build_slot(_select(verilator_env))
    pointer_path = slot / "current.json"
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    build_root = slot / "g" / pointer["generation"] / pointer["build_root"]
    if record == "pointer":
        pointer_path.write_text("{not json", encoding="utf-8")
    elif record == "manifest":
        (build_root / ".booley-build-manifest.json").write_text("{not json", encoding="utf-8")
    else:
        pointer["build_root"] = "../outside"
        pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
    second = _run(verilator_env, recorder)
    _assert_passed(second)
    assert recorder.builds == 2
    assert second.builds[0].ran is True
    assert second.builds[0].cache_decision.startswith("missing provenance;")


def test_object_without_dependency_record_is_never_reused(
    verilator_env: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _edit_keeping_mtime(
        verilator_env / "rtl" / "tb.sv",
        '`include "defs.svh"\nmodule tb; // OLD NODEP\nendmodule\n',
    )
    recorder = _Recorder(verilator_env)
    with caplog.at_level(logging.INFO, logger="booley.flows.sim.build_session"):
        _assert_passed(_run(verilator_env, recorder))
    slot = simulation_build_slot(_select(verilator_env))
    assert not (slot / "current.json").exists()
    # The manifest is deleted with the unreusable generation; the log keeps the reason.
    assert list((slot / "g").iterdir()) == []
    assert "helper.d" in caplog.text
    second = _run(verilator_env, recorder)
    _assert_passed(second)
    assert recorder.builds == 2


def test_trace_and_plain_each_reuse_their_own_generation(verilator_env: Path) -> None:
    """The traced build is its own slot; neither variant evicts the other.

    No native B-Wave binary is needed to prove reuse: the traced runs launch
    their image (and then report the missing waveform), which is enough to see
    which generation each call selected.
    """
    recorder = _Recorder(verilator_env)
    outcomes = [
        _run(
            verilator_env,
            recorder,
            options=SimulationOptions(timeout_ms=hang_guard_s() * 1000, trace=trace),
        )
        for trace in (False, True, False, True)
    ]
    plain_first, trace_first, plain_again, trace_again = outcomes
    _assert_passed(plain_first)
    _assert_passed(plain_again)
    assert recorder.builds == 2
    assert plain_first.builds[0].ran and trace_first.builds[0].ran
    for outcome in (plain_again, trace_again):
        assert outcome.builds[0].ran is False
        assert outcome.builds[0].cache_decision.startswith("hit;")
    assert len(recorder.launches) == 4
    plain_launches, trace_launches = recorder.launches[0::2], recorder.launches[1::2]
    # The traced build resolves the authored core and carries the options in its build files.
    assert _edam_core_file(verilator_env, "trace") == (verilator_env / "demo.core").resolve()
    (vc,) = _slot_build_root(verilator_env, "trace").rglob("*.vc")
    assert {"--trace", "--trace-depth", "99"} <= set(vc.read_text(encoding="utf-8").split())
    assert all("+trace" not in stdout for stdout in plain_launches)
    assert all("+trace" in stdout for stdout in trace_launches)
    assert _flags_line(plain_launches[0]) == _flags_line(plain_launches[1])
    assert _flags_line(trace_launches[0]) == _flags_line(trace_launches[1])
    assert _flags_line(trace_launches[0]) != _flags_line(plain_launches[0])


def test_race_downgraded_build_costs_only_one_rebuild(
    verilator_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build the race guard distrusts is not retained; the next one is."""
    recorder = _Recorder(verilator_env)
    monkeypatch.setattr(build_reuse, "RACE_MARGIN_NS", 10**18)
    _assert_passed(_run(verilator_env, recorder))
    assert not (simulation_build_slot(_select(verilator_env)) / "current.json").exists()

    monkeypatch.setattr(build_reuse, "RACE_MARGIN_NS", 0)
    second = _run(verilator_env, recorder)
    third = _run(verilator_env, recorder)
    _assert_passed(second)
    _assert_passed(third)
    assert recorder.builds == 2
    assert second.builds[0].ran is True
    assert third.builds[0].cache_decision.startswith("hit;")


def test_native_fst_trace_mode_survives_a_reuse_hit(verilator_env: Path) -> None:
    """A hit launches the retained image with the trace recipe it was built from.

    The authored ``--trace-fst`` recipe resolves to native FST; rebinding the
    retained image must not fall back to the VCD FIFO launch mode.
    """
    _write_core(
        verilator_env, options="--timing, --trace, --trace-fst, -CFLAGS, -DVM_TRACE_FMT_FST"
    )
    recorder = _Recorder(verilator_env)
    options = SimulationOptions(timeout_ms=hang_guard_s() * 1000, trace=True)
    first = _run(verilator_env, recorder, options=options)
    second = _run(verilator_env, recorder, options=options)
    assert recorder.builds == 1
    assert first.builds[0].ran is True
    assert second.builds[0].ran is False
    assert second.builds[0].cache_decision.startswith("hit;")
    assert len(recorder.launch_commands) == 2
    assert all(
        launched_work(command).trace_mode == "native_fst" for command in recorder.launch_commands
    )


def test_sandbox_image_id_controls_verilator_build_reuse(
    verilator_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _Recorder(verilator_env)
    first = _run(verilator_env, recorder)
    second = _run(verilator_env, recorder)
    _assert_passed(first)
    _assert_passed(second)
    assert recorder.builds == 1
    assert second.builds[0].ran is False
    assert second.builds[0].cache_decision.startswith("hit;")

    slot = simulation_build_slot(_select(verilator_env))
    pointer_before = (slot / "current.json").read_text(encoding="utf-8")

    monkeypatch.setenv("BOOLEY_SANDBOX_IMAGE_ID", "sha256:test-sandbox-image-v2")
    rebuilt = _run(verilator_env, recorder)
    _assert_passed(rebuilt)
    assert recorder.builds == 2
    assert rebuilt.builds[0].ran is True
    assert rebuilt.builds[0].cache_decision.startswith("changed source, recipe, or tool;")
    pointer_after = (slot / "current.json").read_text(encoding="utf-8")
    assert pointer_after != pointer_before

    for missing in (None, ""):
        if missing is None:
            monkeypatch.delenv("BOOLEY_SANDBOX_IMAGE_ID", raising=False)
        else:
            monkeypatch.setenv("BOOLEY_SANDBOX_IMAGE_ID", missing)
        declined = _run(verilator_env, recorder)
        _assert_passed(declined)
        assert declined.builds[0].ran is True
        assert declined.builds[0].cache_decision.startswith("reuse unsupported;")
        assert (slot / "current.json").read_text(encoding="utf-8") == pointer_after
    assert recorder.builds == 4
