"""A Flow start deletes the checkout's old Flow reports and Flow console transcripts (#7254)."""

from __future__ import annotations

import errno
import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import pytest

from booley.core import booley_dir_parts, file_lock, timefmt
from booley.core.booley_dir import BooleyPaths
from booley.core.build_paths import work_root_for
from booley.core.file_lock import acquire_file_lock, release_file_lock
from booley.flows.base import BuiltinFlow
from booley.flows.edam import work_root_lease
from booley.flows.lint.flow import LintFlow
from booley.flows.mutation.flow import MutationFlow
from booley.flows.sim.build_session import TargetBuildLease, simulation_build_slot
from booley.flows.sim.flow import SimulateFlow
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.runtime.endpoint_execution import EndpointOutcome, ExecutionResult
from booley.runtime.runtime_context import RuntimeLocation
from booley.targets.catalog import PreparedTargetSelection
from tests.adapter_call_support import adapter_call
from tests.conftest import symlink_or_skip
from tests.flows.invocation_doubles import replace_run
from tests.flows.sim.leased_session import pinned_generation
from tests.flows.sim.test_build_reuse import _handle
from tests.sandbox_venue_fake import place

if TYPE_CHECKING:
    from booley.flows.state_retention import HeldRun

DAY = 86_400.0
_RETENTION_LOGGER = "booley.flows.state_retention"
_BUILD_PATHS_LOGGER = "booley.core.build_paths"


def _retention() -> ModuleType:
    """The cleanup module, imported per test so each test fails on its own without it."""
    from booley.flows import state_retention

    return state_retention


def _booley_dir(root: Path, config: str = "") -> Path:
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_text(
        config, encoding="utf-8", newline="\n"
    )
    return BooleyPaths.for_checkout(root).checkout_dir


def _reports(booley_dir: Path) -> Path:
    return booley_dir_parts.FLOW_REPORTS.under(booley_dir)


def _console(booley_dir: Path) -> Path:
    return booley_dir_parts.FLOW_CONSOLE.under(booley_dir)


def _slot_at(slot: Path, days: float | None, now: float, *, pointer: bool = True) -> Path:
    """A Simulation slot with a generation, its lease file and, unless *days* is ``None``, a stamp."""
    (slot / "g" / "1").mkdir(parents=True)
    (slot / "g" / "1" / "obj.o").write_bytes(b"obj\n")
    (slot / "lease.lock").write_bytes(b"")
    if pointer:
        (slot / "current.json").write_bytes(b"{}\n")
    if days is not None:
        _stamp(slot / "last-used", days, now)
    return slot


def _slot(booley_dir: Path, ident: str, days: float | None, now: float) -> Path:
    return _slot_at(
        booley_dir_parts.EDALIZE_BUILDS.under(booley_dir) / "sim" / (ident * 20), days, now
    )


def _work_root_at(root: Path, days: float | None, now: float) -> Path:
    """Work root *root* and its ``-fusesoc`` sibling, with the lock and stamp beside them."""
    for tree in (root, root.with_name(f"{root.name}-fusesoc")):
        (tree / "g" / "1").mkdir(parents=True)
        (tree / "g" / "1" / "obj.o").write_bytes(b"obj\n")
    locks = root.parent / ".locks"
    locks.mkdir(exist_ok=True)
    (locks / f"{root.name}.lock").write_bytes(b"")
    if days is not None:
        _stamp(locks / f"{root.name}.last-used", days, now)
    return root


def _work_root(booley_dir: Path, flow: str, leaf: str, days: float | None, now: float) -> Path:
    return _work_root_at(
        booley_dir_parts.EDALIZE_BUILDS.under(booley_dir) / flow / leaf, days, now
    )


def _stamp(path: Path, days: float, now: float) -> None:
    path.write_bytes(f"{timefmt.rfc3339_from_epoch(now - days * DAY)}\n".encode("ascii"))


def _alive(tree: Path) -> bool:
    """Whether the tree still holds its generation: a retired slot keeps only its lease file."""
    return (tree / "g" / "1" / "obj.o").is_file()


def _shared_tree(
    root: Path, flow: str, leaf: str, *, variant: str = "", age: tuple[int, float] | None = None
) -> Path:
    """A shared-leased build tree, leased (so locked and stamped) as its run does."""
    from booley.core.build_paths import shared_work_root_lease

    tree = work_root_for(root, flow, leaf, variant=variant)
    with shared_work_root_lease(tree, timeout_s=5.0):
        (tree / "g" / "1").mkdir(parents=True)
        (tree / "g" / "1" / "obj.o").write_bytes(b"obj\n")
    if age is not None:
        _stamp(tree.parent / ".locks" / f"{tree.name}.last-used", age[0], age[1])
    return tree


def test_shared_lease_refuses_when_the_lock_cannot_be_taken(tmp_path: Path) -> None:
    from booley.core.build_paths import BuildTreeLeaseError, shared_work_root_lease

    tree = work_root_for(tmp_path, "lint", "busy")
    lock = tree.parent / ".locks" / "busy.lock"
    lock.parent.mkdir(parents=True)
    with (
        _locked(lock),
        pytest.raises(BuildTreeLeaseError, match="cannot lease"),
        shared_work_root_lease(tree, timeout_s=0.05),
    ):
        pytest.fail("a tree under an exclusive lock must not be leased")

    (tmp_path / "blocked").write_bytes(b"a file where the lock folder belongs\n")
    with (
        pytest.raises(BuildTreeLeaseError, match="cannot lease"),
        shared_work_root_lease(tmp_path / "blocked" / "leaf", timeout_s=0.05),
    ):
        pytest.fail("a lock folder that cannot be made must not be leased")


@contextmanager
def _locked(lock: Path, *, shared: bool = False) -> Iterator[None]:
    """Hold *lock* as a lessee does, without writing a stamp."""
    with lock.open("a+b") as handle:
        acquire_file_lock(handle, preserve_contents=True, shared=shared)
        try:
            yield
        finally:
            release_file_lock(handle)


def _back_date(path: Path, days: float, now: float) -> None:
    """Make *path* and its direct entries *days* old, without following links."""
    when = now - days * DAY
    entries = [] if path.is_symlink() or not path.is_dir() else list(path.iterdir())
    for entry in (*entries, path):
        if entry.is_symlink():
            if os.utime not in os.supports_follow_symlinks:
                continue
            os.utime(entry, (when, when), follow_symlinks=False)
        else:
            os.utime(entry, (when, when))


def _run_folder(
    flow_dir: Path, number: int, days: float, now: float, *, report: bool = True
) -> Path:
    run = flow_dir / str(number)
    run.mkdir(parents=True)
    (run / "tool.log").write_bytes(b"log\n")
    if report:
        (run / "report.json").write_bytes(b"{}\n")
    _back_date(run, days, now)
    return run


def _transcript(
    console: Path, name: str, days: float, now: float, *, active: bool = False
) -> Path:
    directory = console / name
    directory.mkdir(parents=True)
    (directory / "tool-output.log").write_bytes(b"output\n")
    if active:
        (directory / "active").write_bytes(b"")
    _back_date(directory, days, now)
    return directory


def _clean(
    root: Path,
    booley_dir: Path,
    now: float,
    *,
    flow: str = "lint",
    keeps: Callable[[HeldRun], bool] = lambda _run: False,
    clock: Callable[[], float] = time.monotonic,
    report_dir: Path | None = None,
    own: frozenset[Path] | None = None,
) -> None:
    """Run the cleanup; *own* names the starting Flow's build trees (none when left out)."""
    named = {} if own is None else {"own_build_trees": own}
    _retention().clean_flow_start_state(
        root,
        booley_dir,
        flow=flow,
        keeps=keeps,
        report_dir=report_dir,
        now=now,
        clock=clock,
        **named,
    )


def _start(
    flow: BuiltinFlow, root: Path, monkeypatch: pytest.MonkeyPatch, target: str, *extra: str
) -> ExecutionResult:
    """Start *flow* in *root* with an ordinary run that reports success; it resolves its Targets."""
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    replace_run(monkeypatch, flow, lambda: EndpointOutcome(report_text="ok"), select_targets=True)
    return adapter_call(flow).execute_cli(["--target", target, "--work-dir", str(root), *extra])


_LINT_CORE = (
    "CAPI=2:\nname: ::demo:0\ntargets:\n"
    "  demo: {flow: lint, flow_options: {tool: verilator}, toplevel: top}\n"
)


def _start_lint(root: Path, monkeypatch: pytest.MonkeyPatch, *extra: str) -> ExecutionResult:
    """Start ``booley flow lint`` in *root* with an ordinary run that reports success."""
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    (root / "demo.core").write_bytes(_LINT_CORE.encode("utf-8"))
    flow = LintFlow()
    replace_run(
        monkeypatch, flow, lambda: EndpointOutcome(report_text="lint ok"), select_targets=True
    )
    return adapter_call(flow).execute_cli(["--target", "demo", "--work-dir", str(root), *extra])


def _files(tree: Path) -> dict[str, bytes]:
    return {
        path.relative_to(tree).as_posix(): path.read_bytes()
        for path in sorted(tree.rglob("*"))
        if path.is_file()
    }


def test_flow_start_deletes_old_report_runs_and_transcripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    old_run = _run_folder(lint, 1, 40, now)
    new_run = _run_folder(lint, 2, 1, now)
    (_reports(booley_dir) / "lint.json").write_bytes(b"{}\n")
    _back_date(_reports(booley_dir) / "lint.json", 40, now)
    old_transcript = _transcript(_console(booley_dir), "invocation-old", 40, now)
    new_transcript = _transcript(_console(booley_dir), "invocation-new", 1, now)
    old_slot, new_slot = _slot(booley_dir, "a", 40, now), _slot(booley_dir, "b", 1, now)

    result = _start_lint(tmp_path, monkeypatch)

    assert result.exit_code == 0, result.outcome.report_text
    assert not old_run.exists()
    assert not old_transcript.exists()
    assert not _alive(old_slot), "a 40-day-old build tree was kept"
    assert _alive(new_slot)
    assert (new_run / "report.json").is_file()
    assert (new_transcript / "tool-output.log").is_file()
    assert (_reports(booley_dir) / "lint.json").is_file()
    assert (lint / "3" / "report.json").is_file()


@pytest.mark.parametrize("kind", ["sim-slot", "work-root"])
def test_lease_refreshes_the_stamp(tmp_path: Path, kind: str) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    if kind == "sim-slot":
        leased, other = _slot(booley_dir, "a", 20, now), _slot(booley_dir, "b", 20, now)
        lease = TargetBuildLease(leased, wait_s=5.0)
    else:
        leased = _work_root(booley_dir, "synth", "alpha", 20, now)
        other = _work_root(booley_dir, "synth", "beta", 20, now)
        lease = work_root_lease(leased, timeout_s=5.0)
    with lease:
        pass

    _clean(tmp_path, booley_dir, now)

    assert _alive(leased), "a leased build tree was deleted"
    assert not _alive(other), "a 20-day-old build tree was kept"


@pytest.mark.parametrize("kind", ["sim-slot", "work-root"])
def test_tree_refreshed_between_the_stamp_read_and_the_lock_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    if kind == "sim-slot":
        tree = _slot(booley_dir, "a", 20, now)
        stamp = tree / "last-used"
    else:
        tree = _work_root(booley_dir, "synth", "alpha", 20, now)
        stamp = tree.parent / ".locks" / "alpha.last-used"
    module = _retention()
    real = module._taken

    @contextmanager
    def lessee_refreshed_first(directory: object, lock: str, *, required: bool) -> Iterator[bool]:
        with real(directory, lock, required=required) as taken:
            _stamp(stamp, 0, now)  # a lessee leased and released after the first read
            yield taken

    monkeypatch.setattr(module, "_taken", lessee_refreshed_first)  # boundary: a racing lessee

    _clean(tmp_path, booley_dir, now)

    assert _alive(tree), "a tree a lessee refreshed before the lock was taken was deleted"


def test_an_unrepresentably_large_age_keeps_everything_and_never_raises(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path, f"[retention]\nbuild_trees_days = 1{'0' * 400}\n")
    slot = _slot(booley_dir, "a", 400, now)

    _clean(tmp_path, booley_dir, now, own=frozenset())

    assert _alive(slot), "a 400-day-old tree was deleted under an age of 10**400 days"


@pytest.mark.parametrize(
    ("days", "pointer", "deleted"),
    [(13, True, False), (15, True, True), (15, False, True)],
    ids=["13-days-kept", "15-days-deleted", "no-pointer-deleted"],
)
def test_build_tree_age_cut_off(tmp_path: Path, days: int, pointer: bool, deleted: bool) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    slot = _slot(booley_dir, "b", days, now)
    if not pointer:
        (slot / "current.json").unlink()
    control = _slot(booley_dir, "c", 400, now)

    _clean(tmp_path, booley_dir, now)

    assert not _alive(control), "a 400-day-old build tree was kept"
    assert _alive(slot) is not deleted
    if deleted:
        assert sorted(path.name for path in slot.iterdir()) == ["lease.lock"]
        _clean(tmp_path, booley_dir, now)  # a retired slot is skipped, not stamped again
        assert sorted(path.name for path in slot.iterdir()) == ["lease.lock"]
        assert sorted(path.name for path in slot.parent.iterdir()) == sorted(
            [slot.name, control.name]
        )


def test_unstamped_tree_ages_from_first_sight(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    slot = _slot(booley_dir, "a", None, now)
    work_root = _work_root(booley_dir, "synth", "alpha", None, now)

    _clean(tmp_path, booley_dir, now)

    assert _alive(slot) and _alive(work_root)
    stamp = slot / "last-used"
    assert stamp.is_file(), "a build tree first seen was not stamped"
    assert abs(timefmt.parse_timestamp(stamp.read_text("ascii").strip()).timestamp() - now) < 2
    _clean(tmp_path, booley_dir, now + 13 * DAY)
    assert _alive(slot) and _alive(work_root)
    _clean(tmp_path, booley_dir, now + 15 * DAY)
    assert not _alive(slot), "a tree first seen 15 days ago was kept"
    assert not _alive(work_root)


_BUILD_TREE_CORE = (
    "CAPI=2:\nname: ::demo:0\ntargets:\n"
    "  sim: {flow: sim, flow_options: {tool: verilator}, toplevel: tb}\n"
    "  other_sim: {flow: sim, flow_options: {tool: verilator}, toplevel: tb}\n"
    "  synth: {flow: generic, flow_options: {tool: yosys, arch: xilinx}, toplevel: top}\n"
    "  other_synth: {flow: generic, flow_options: {tool: yosys, arch: xilinx}, toplevel: top}\n"
    "  lint: {flow: lint, flow_options: {tool: verilator}, toplevel: top}\n"
    "  other_lint: {flow: lint, flow_options: {tool: verilator}, toplevel: top}\n"
)


@pytest.mark.parametrize(
    ("flow_name", "selects"),
    [
        ("sim", "sim"),
        ("sim-standalone", "sim"),
        ("mutation", "sim"),
        ("synth", "synth"),
        ("lint", "lint"),
    ],
    ids=["sim", "sim-standalone", "mutation", "synth", "lint"],
)
def test_flow_start_keeps_its_own_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flow_name: str, selects: str
) -> None:
    now = time.time()
    (tmp_path / "demo.core").write_bytes(_BUILD_TREE_CORE.encode("utf-8"))
    _booley_dir(tmp_path)
    (own,) = PreparedTargetSelection.resolve(tmp_path, selects, for_flow=selects).handles
    (other,) = PreparedTargetSelection.resolve(
        tmp_path, f"other_{selects}", for_flow=selects
    ).handles
    extra: tuple[str, ...] = ()
    if selects == "sim":
        flow: BuiltinFlow = SimulateFlow() if flow_name.startswith("sim") else MutationFlow()
        kept = [
            _slot_at(simulation_build_slot(own, variant), 400, now)
            for variant in ("", "trace", "coverage", "trace-coverage")
        ]
        stale = [_slot_at(simulation_build_slot(other, ""), 400, now)]
        if flow_name == "sim-standalone":
            extra = ("--mode", "elab-only-standalone")
            kept.append(
                _shared_tree(tmp_path, "sim", "standalone", variant="sweep", age=(400, now))
            )
            stale.append(
                _shared_tree(tmp_path, "sim", other.selector, variant="elab-only", age=(400, now))
            )
    else:
        flow = LintFlow() if flow_name == "lint" else AsicSynthesizeFlow()
        root = _work_root_at(work_root_for(tmp_path, selects, own.selector), 400, now)
        kept = [root, root.with_name(f"{root.name}-fusesoc")]
        stale = [_work_root_at(work_root_for(tmp_path, selects, other.selector), 400, now)]

    result = _start(flow, tmp_path, monkeypatch, selects, *extra)

    assert result.exit_code == 0, result.outcome.report_text
    assert all(_alive(tree) for tree in kept), "a Flow's own build tree was deleted"
    assert all(not _alive(tree) for tree in stale), "a build tree of another Target was kept"


class _Unresolvable(type(Path())):
    """A path whose resolution fails, as a symbolic link loop does on older Pythons."""

    def resolve(self, strict: bool = False) -> Path:
        raise RuntimeError(f"Symlink loop from {self}")


def test_own_tree_that_cannot_be_resolved_never_fails_the_start(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    run = _run_folder(_reports(booley_dir) / "lint", 1, 400, now)
    slot = _slot(booley_dir, "a", 400, now)

    with caplog.at_level(logging.WARNING, logger=_RETENTION_LOGGER):
        _clean(tmp_path, booley_dir, now, own=frozenset({_Unresolvable(tmp_path / "loop")}))

    assert not run.exists(), "the report kind stopped with the build tree kind"
    assert _alive(slot), "a build tree was retired without knowing the Flow's own trees"
    assert "Symlink loop" in caplog.text


@pytest.mark.parametrize(
    ("days", "deleted"), [(29, False), (31, True)], ids=["29-days-kept", "31-days-deleted"]
)
def test_age_cut_off(tmp_path: Path, days: int, deleted: bool) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path, "[retention]\nflow_reports_days = 30\n")
    run = _run_folder(_reports(booley_dir) / "lint", 1, days, now)
    _run_folder(_reports(booley_dir) / "lint", 2, 0, now)
    transcript = _transcript(_console(booley_dir), "invocation-a", days, now)

    _clean(tmp_path, booley_dir, now)

    assert run.exists() is not deleted
    assert transcript.exists() is not deleted


def _check_sim_shared_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    now, booley_dir = time.time(), _booley_dir(tmp_path)
    if case == "sim-standalone-sweep":
        sweep = _shared_tree(tmp_path, "sim", "standalone", variant="sweep", age=(20, now))
        bare = _shared_tree(tmp_path, "sim", "standalone", age=(20, now))
        recent = _shared_tree(tmp_path, "sim", "recent", variant="sweep", age=(13, now))
        unstamped = _shared_tree(tmp_path, "sim", "x")
        locks = sweep.parent / ".locks"
        (locks / "x.last-used").write_bytes(b"not a time\n")
        aged_slot, held_slot = _slot(booley_dir, "a", 20, now), _slot(booley_dir, "b", 20, now)
        (locks / f"{held_slot.name}.lock").write_bytes(b"")
        _stamp(locks / f"{held_slot.name}.last-used", 20, now)
        with _locked(held_slot / "lease.lock"):
            with _locked(locks / "standalone-sweep.lock", shared=True):
                _clean(tmp_path, booley_dir, now)
            assert not _alive(bare) and not _alive(aged_slot)
            assert all(_alive(t) for t in (sweep, held_slot, recent, unstamped))
            _clean(tmp_path, booley_dir, now)
        assert not _alive(sweep) and all(_alive(t) for t in (held_slot, recent, unstamped))
        assert (locks / "standalone-sweep.lock").is_file() and (
            locks / "standalone.lock"
        ).is_file()
        assert (held_slot / "lease.lock").is_file()
    elif case == "sim-elab-fallback":
        idle, sweep_fb, held = (
            _shared_tree(tmp_path, "sim", n, variant="elab-only", age=(20, now))
            for n in ("idle", "standalone-sweep", "held")
        )
        locks = idle.parent / ".locks"
        with _locked(locks / f"{held.name}.lock", shared=True):
            _clean(tmp_path, booley_dir, now)
        assert not _alive(idle) and not _alive(sweep_fb) and _alive(held)
        assert all((locks / f"{t.name}.lock").is_file() for t in (idle, sweep_fb))
    else:
        sweep = _shared_tree(tmp_path, "sim", "standalone", variant="sweep", age=(20, now))
        idle = _shared_tree(tmp_path, "sim", "idle", variant="elab-only", age=(20, now))
        slot = _slot(booley_dir, "c", 20, now)
        monkeypatch.setattr(file_lock, "shared_locks_supported", bool)  # boundary: platform
        _clean(tmp_path, booley_dir, now)
        assert _alive(sweep) and _alive(idle) and not _alive(slot)


@pytest.mark.parametrize(
    "case",
    [
        "lint",
        "targets",
        "lint-no-shared-lock",
        "sim-standalone-sweep",
        "sim-elab-fallback",
        "sim-no-shared-lock",
    ],
)
def test_idle_shared_lease_trees_age_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case.startswith("sim-"):
        _check_sim_shared_retention(tmp_path, monkeypatch, case)
        return
    from booley.core.build_paths import shared_work_root_lease

    flow, now = case.split("-", maxsplit=1)[0], time.time()
    booley_dir = _booley_dir(tmp_path)
    idle, recent, unstamped = (
        _shared_tree(tmp_path, flow, leaf) for leaf in ("idle", "recent", "x")
    )
    locks = idle.parent / ".locks"
    _stamp(locks / "idle.last-used", 20, now)
    _stamp(locks / "recent.last-used", 13, now)
    (locks / "x.last-used").write_bytes(b"not a time\n")
    if case.endswith("no-shared-lock"):
        monkeypatch.setattr(
            file_lock, "shared_locks_supported", lambda: False
        )  # boundary: platform

    fds = Path("/proc/self/fd")
    descriptors = len(list(fds.iterdir())) if fds.is_dir() else None
    with shared_work_root_lease(work_root_for(tmp_path, flow, "fresh"), timeout_s=5.0):
        _clean(tmp_path, booley_dir, now)

    if descriptors is not None and case.endswith("no-shared-lock"):
        assert len(list(fds.iterdir())) <= descriptors  # the skipped folder stays closed
    assert _alive(recent) and _alive(unstamped)
    assert _alive(idle) is case.endswith("no-shared-lock")
    assert (locks / "idle.lock").is_file()
    assert (locks / "fresh.lock").exists() is not case.endswith("no-shared-lock")


def test_sim_shared_tree_cleanup_stays_inside_checkout_build_state(tmp_path: Path) -> None:
    now, checkout, other, outside = time.time(), tmp_path / "c", tmp_path / "o", tmp_path / "ext"
    for directory in (checkout, other, outside):
        directory.mkdir()
    keep = outside / "keep.txt"
    keep.write_bytes(b"keep\n")
    booley_dir = _booley_dir(checkout)
    sweep = _shared_tree(checkout, "sim", "standalone", variant="sweep", age=(20, now))
    elab = _shared_tree(checkout, "sim", "sim_dut", variant="elab-only", age=(20, now))
    relocated, locks = sweep.parent / "relocated-elab-only", sweep.parent / ".locks"
    for link in (sweep / "link", elab / "elab-only-link", relocated):
        symlink_or_skip(link, outside, target_is_directory=True)
    (locks / "relocated-elab-only.lock").write_bytes(b"")
    _stamp(locks / f"{relocated.name}.last-used", 20, now)
    _booley_dir(other)
    other_sweep = _shared_tree(other, "sim", "standalone", variant="sweep", age=(20, now))
    _clean(checkout, booley_dir, now)
    assert not _alive(sweep) and not _alive(elab) and relocated.is_symlink()
    assert _alive(other_sweep) and keep.read_bytes() == b"keep\n"
    assert (booley_dir / "config" / "booley.toml").is_file()


def test_zero_days_keeps_everything(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(
        tmp_path, "[retention]\nflow_reports_days = 0\nbuild_trees_days = 0\n"
    )
    run = _run_folder(_reports(booley_dir) / "lint", 1, 400, now)
    transcript = _transcript(_console(booley_dir), "invocation-a", 400, now)
    slot = _slot(booley_dir, "a", 400, now)
    lint_tree = _shared_tree(tmp_path, "lint", "alpha")
    _stamp(lint_tree.parent / ".locks" / "alpha.last-used", 400, now)

    _clean(tmp_path, booley_dir, now)

    assert (run / "report.json").is_file()
    assert (transcript / "tool-output.log").is_file()
    assert _alive(slot) and _alive(lint_tree)
    _booley_dir(tmp_path, "[retention]\nbuild_trees_days = 0\n")  # each age is its own switch
    _clean(tmp_path, booley_dir, now)
    assert not run.exists(), "the report age was turned off with the build tree age"
    assert not transcript.exists()
    assert _alive(slot) and _alive(lint_tree)
    _booley_dir(tmp_path, "[retention]\nflow_reports_days = 0\n")
    _clean(tmp_path, booley_dir, now)
    assert not _alive(slot), "the build tree age was turned off with the report age"
    assert not _alive(lint_tree)


@contextmanager
def _held(run: Path) -> Iterator[None]:
    handle = _retention().hold_report_run(run)
    assert handle is not None
    try:
        yield
    finally:
        _retention().release_report_run(handle)


def _top_level_copies(reports: Path, now: float) -> list[Path]:
    copies = [reports / name for name in ("lint.json", "synth_t.json", "lint_report.json")]
    (reports / "lint").mkdir(parents=True)
    for copy in copies:
        copy.write_bytes(b"{}\n")
        _back_date(copy, 400, now)
    errors = reports / ".endpoint-errors"
    errors.mkdir()
    (errors / "e.json").write_bytes(b"{}\n")
    _back_date(errors, 400, now)
    return [*copies, errors]


def _linked_run(lint: Path, outside: Path, now: float) -> list[Path]:
    lint.mkdir(parents=True)
    symlink_or_skip(lint / "1", outside, target_is_directory=True)
    _back_date(lint / "1", 400, now)
    return [lint / "1", outside]


def _linked_flow_dir(lint: Path, outside: Path, now: float) -> list[Path]:
    (outside / "1").mkdir()
    (outside / "1" / "report.json").write_bytes(b"{}\n")
    _back_date(outside / "1", 400, now)
    lint.parent.mkdir(parents=True)
    symlink_or_skip(lint, outside, target_is_directory=True)
    return [lint, outside]


def _linked_transcript(console: Path, outside: Path) -> list[Path]:
    console.mkdir(parents=True)
    symlink_or_skip(console / "invocation-link", outside, target_is_directory=True)
    return [console / "invocation-link", outside]


def _linked_lock_file(lint: Path, outside: Path, now: float) -> list[Path]:
    run = _run_folder(lint, 1, 400, now)
    symlink_or_skip(_retention().invocation_lock_path(run), outside / "report.json")
    return [run, outside]


def _linked_work_root(synth: Path, outside: Path, now: float) -> list[Path]:
    """A relocated work root: the lease follows the link, so the stamp and lock named by its name are stale."""
    locks = synth / ".locks"
    locks.mkdir(parents=True)
    (locks / "alpha.lock").write_bytes(b"")
    _stamp(locks / "alpha.last-used", 400, now)
    symlink_or_skip(synth / "alpha", outside, target_is_directory=True)
    return [synth / "alpha", outside, locks]


def _linked_shared_sibling(root: Path, outside: Path, now: float) -> list[Path]:
    """An aged Target inspection tree whose ``-out`` sibling links outside the build tree."""
    tree = _shared_tree(root, "targets", "alpha")
    _stamp(tree.parent / ".locks" / "alpha.last-used", 400, now)
    symlink_or_skip(tree.with_name("alpha-out"), outside, target_is_directory=True)
    return [outside]


def _subject(case: str, tmp_path: Path, booley_dir: Path, now: float) -> list[Path]:
    """Build the 400-day-old item *case* names; return the paths that must survive unchanged."""
    lint, console = _reports(booley_dir) / "lint", _console(booley_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "report.json").write_bytes(b"outside\n")
    builders: dict[str, Callable[[], list[Path]]] = {
        "locked-run": lambda: [_run_folder(lint, 1, 400, now)],
        "kept-by-flow": lambda: [_run_folder(lint, 1, 400, now)],
        "no-report-no-lock-file": lambda: [_run_folder(lint, 1, 400, now, report=False)],
        "active-transcript": lambda: [
            _transcript(console, "invocation-live", 400, now, active=True)
        ],
        "top-level-copies": lambda: _top_level_copies(_reports(booley_dir), now),
        "linked-run": lambda: _linked_run(lint, outside, now),
        "linked-flow-dir": lambda: _linked_flow_dir(lint, outside, now),
        "linked-transcript": lambda: _linked_transcript(console, outside),
        "linked-lock-file": lambda: _linked_lock_file(lint, outside, now),
        "held-slot-lease": lambda: [_slot(booley_dir, "a", 400, now)],
        "held-work-root-lease": lambda: [
            _work_root(booley_dir, "synth", "alpha", 400, now),
            booley_dir_parts.EDALIZE_BUILDS.under(booley_dir) / "synth" / ".locks",
        ],
        "held-shared-lease": lambda: [
            _work_root(booley_dir, "lint", "alpha", 400, now),
            booley_dir_parts.EDALIZE_BUILDS.under(booley_dir) / "lint" / ".locks",
        ],
        "linked-shared-lease-sibling": lambda: _linked_shared_sibling(tmp_path, outside, now),
        "linked-work-root": lambda: _linked_work_root(
            booley_dir_parts.EDALIZE_BUILDS.under(booley_dir) / "synth", outside, now
        ),
        "own-build-tree": lambda: [_slot(booley_dir, "a", 400, now)],
        "unstamped-build-tree": lambda: [_slot(booley_dir, "a", None, now)],
    }
    return builders[case]()


@contextmanager
def _holding(case: str, kept: list[Path]) -> Iterator[None]:
    """Hold what makes *case*'s item live: its run lock, or its lease lock (no stamp written)."""
    locks = {
        "locked-run": lambda: _held(kept[0]),
        "held-slot-lease": lambda: _locked(kept[0] / "lease.lock"),
        "held-work-root-lease": lambda: _locked(kept[1] / "alpha.lock"),
        "held-shared-lease": lambda: _locked(kept[1] / "alpha.lock", shared=True),
    }
    with locks.get(case, nullcontext)():
        yield


@pytest.mark.parametrize(
    "case",
    [
        "locked-run",
        "no-report-no-lock-file",
        "active-transcript",
        "top-level-copies",
        "kept-by-flow",
        "linked-run",
        "linked-flow-dir",
        "linked-transcript",
        "linked-lock-file",
        "held-slot-lease",
        "held-work-root-lease",
        "held-shared-lease",
        "linked-shared-lease-sibling",
        "linked-work-root",
        "own-build-tree",
        "unstamped-build-tree",
    ],
)
def test_never_deletes(tmp_path: Path, case: str) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    kept = _subject(case, tmp_path, booley_dir, now)
    snapshots = {path: _files(path) if path.is_dir() else path.read_bytes() for path in kept}
    control = _transcript(_console(booley_dir), "invocation-done", 400, now)
    control_slot = _slot(booley_dir, "c", 400, now)
    control_run = (
        None
        if case == "linked-flow-dir"
        else _run_folder(_reports(booley_dir) / "lint", 5, 400, now)
    )

    with _holding(case, kept):
        _clean(
            tmp_path,
            booley_dir,
            now,
            keeps=lambda run: case == "kept-by-flow" and run.path.name == "1",
            own=frozenset(kept[:1]) if case == "own-build-tree" else None,
        )

    assert not _alive(control_slot), "a 400-day-old build tree was kept"
    if case == "linked-shared-lease-sibling":
        assert not _alive(work_root_for(tmp_path, "targets", "alpha")), "the aged tree was kept"
    for path in kept:
        assert os.path.lexists(path), path
        after = _files(path) if path.is_dir() else path.read_bytes()
        if case == "unstamped-build-tree":  # first sight stamps the tree and keeps it
            assert isinstance(after, dict) and after.pop("last-used")
        assert after == snapshots[path]
    assert not control.exists()
    assert control_run is None or not control_run.exists()


def test_dead_run_without_report_is_deleted(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    run = _run_folder(lint, 1, 400, now, report=False)
    _retention().release_report_run(_retention().hold_report_run(run))
    lock = _retention().invocation_lock_path(run)
    assert lock.is_file()
    _run_folder(lint, 2, 0, now)

    _clean(tmp_path, booley_dir, now)

    assert not run.exists()
    assert not (lint / ".pruned-1").exists()
    assert not lock.exists()


def _partial_removal_keeps_the_number(root: Path) -> None:
    """A removal that runs out of budget leaves the highest tombstone for the next start."""
    now = time.time()
    booley_dir = _booley_dir(root)
    lint = _reports(booley_dir) / "lint"
    _run_folder(lint, 1, 400, now)
    run = _run_folder(lint, 2, 400, now)
    (run / "more.log").write_bytes(b"more\n")
    _back_date(run, 400, now)
    tombstone = lint / ".pruned-2"

    def clock() -> float:
        # The budget runs out once the first file of the second run is removed.
        started = tombstone.exists() and len(list(tombstone.iterdir())) < 3
        return 100.0 if started else 0.0

    _clean(root, booley_dir, now, clock=clock)

    assert not (lint / "1").exists()
    assert len(list(tombstone.iterdir())) == 2
    _clean(root, booley_dir, now)
    assert sorted(path.name for path in lint.iterdir()) == [".pruned-2"]
    assert list(tombstone.iterdir()) == []


def test_highest_number_stays_reserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    _run_folder(lint, 1, 400, now)
    _run_folder(lint, 2, 400, now)

    _clean(tmp_path, booley_dir, now)

    assert sorted(path.name for path in lint.iterdir()) == [".pruned-2"]
    assert list((lint / ".pruned-2").iterdir()) == []
    _start_lint(tmp_path, monkeypatch)
    assert (lint / "3" / "report.json").is_file()
    partial = tmp_path / "partial"
    partial.mkdir()
    _partial_removal_keeps_the_number(partial)


def test_custom_report_dir_is_never_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    custom = tmp_path / "custom"
    custom_run = _run_folder(custom / "lint", 1, 400, now)
    _run_folder(custom / "lint", 2, 400, now)
    default_run = _run_folder(_reports(booley_dir) / "lint", 1, 400, now)
    _run_folder(_reports(booley_dir) / "lint", 2, 0, now)

    result = _start_lint(tmp_path, monkeypatch, "--report-dir", str(custom))

    assert result.exit_code == 0, result.outcome.report_text
    assert (custom_run / "report.json").is_file()
    assert (custom / "lint" / "2" / "report.json").is_file()
    assert (custom / "lint" / "3" / "report.json").is_file()
    assert not default_run.exists()


def test_report_dir_inside_the_cleaned_root_is_never_cleaned(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    run = _run_folder(_reports(booley_dir) / "lint", 1, 400, now)
    _run_folder(_reports(booley_dir) / "lint", 2, 0, now)

    _clean(tmp_path, booley_dir, now, report_dir=run / "custom")

    assert (run / "report.json").is_file()
    _clean(tmp_path, booley_dir, now, report_dir=_reports(booley_dir))
    assert not run.exists()


def test_disabled_flow_start_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path, "[flows.lint]\nenabled = false\n")
    run = _run_folder(_reports(booley_dir) / "lint", 1, 400, now)
    transcript = _transcript(_console(booley_dir), "invocation-a", 400, now)

    _start_lint(tmp_path, monkeypatch)

    assert (run / "report.json").is_file()
    assert (transcript / "tool-output.log").is_file()
    _booley_dir(tmp_path, "[flows.lint]\nenabled = true\n")
    _start_lint(tmp_path, monkeypatch)
    assert not run.exists()
    assert not transcript.exists()


def test_deletion_error_never_changes_the_flow_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    _run_folder(lint, 1, 400, now)
    slot = _slot(booley_dir, "a", 400, now)
    real_unlink = os.unlink
    not_in_tombstone = (".invocation-", "current.json", "last-used")

    def failing_unlink(path: str | os.PathLike[str], *args: object, **kwargs: object) -> None:
        name = os.fspath(path)
        # By path the tombstone is in the name; by descriptor only the entry's own name is.
        in_tombstone = ".pruned-" in name or (
            kwargs.get("dir_fd") is not None and not name.startswith(not_in_tombstone)
        )
        if in_tombstone:
            raise PermissionError(13, "denied", name)
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    with caplog.at_level(logging.WARNING, logger=_RETENTION_LOGGER):
        monkeypatch.setattr(os, "unlink", failing_unlink)  # boundary: the filesystem refuses
        result = _start_lint(tmp_path, monkeypatch)
        monkeypatch.setattr(os, "unlink", real_unlink)

    assert result.exit_code == 0, result.outcome.report_text
    assert (lint / "2" / "report.json").is_file()
    assert (lint / ".pruned-1" / "report.json").is_file()
    assert "cannot delete" in caplog.text and ".pruned-1" in caplog.text
    tombstones = list(slot.parent.glob(".pruned-*"))
    assert len(tombstones) == 1, "the old build tree left no tombstone"
    assert (tombstones[0] / "1" / "obj.o").is_file()
    _clean(tmp_path, booley_dir, time.time())
    assert not (lint / ".pruned-1").exists()
    assert not list(slot.parent.glob(".pruned-*"))


def test_a_stamp_that_cannot_be_written_never_fails_the_lease(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    slot = tmp_path / "slot"
    (slot / "last-used").mkdir(parents=True)  # a directory where the stamp goes

    with (
        caplog.at_level(logging.WARNING, logger=_BUILD_PATHS_LOGGER),
        TargetBuildLease(slot, wait_s=5.0),
    ):
        pass

    assert "cannot record the last use" in caplog.text


def test_run_lock_is_released_when_publication_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _booley_dir(tmp_path)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    flow = LintFlow()
    reserved: list[Path] = []

    def run() -> EndpointOutcome:
        folder = flow.reserve_invocation_dir()
        assert folder is not None
        assert _retention().hold_report_run(folder) is None  # the live run holds it
        reserved.append(folder)
        (folder / "report.json").mkdir()  # both report.json publication attempts fail
        return EndpointOutcome()

    replace_run(monkeypatch, flow, run)
    result = adapter_call(flow).execute_cli(["--target", "demo", "--work-dir", str(tmp_path)])

    assert "publish report.json" in result.outcome.report_text
    [folder] = reserved
    assert _retention().invocation_lock_path(folder).is_file()
    handle = _retention().hold_report_run(folder)
    assert handle is not None
    _retention().release_report_run(handle)


@pytest.mark.parametrize(
    ("config", "logged"),
    [
        ("[retention]\nflow_reports_days = -1\n", "flow_reports_days"),
        ("[retention]\nflow_reports_days = 0\n[broken\n", "cannot read"),
    ],
    ids=["negative", "unparsable-file"],
)
def test_invalid_age_skips_cleanup_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, config: str, logged: str
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path, config)
    run = _run_folder(_reports(booley_dir) / "lint", 1, 400, now)
    transcript = _transcript(_console(booley_dir), "invocation-a", 400, now)

    with caplog.at_level(logging.WARNING, logger=_RETENTION_LOGGER):
        _clean(tmp_path, booley_dir, now)

    assert (run / "report.json").is_file()
    assert (transcript / "tool-output.log").is_file()
    assert logged in caplog.text


def test_budget_leaves_the_rest_for_the_next_start(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    first = _run_folder(lint, 1, 400, now)
    second = _run_folder(lint, 2, 400, now)
    _run_folder(lint, 3, 0, now)

    def clock() -> float:
        # The budget runs out once one run folder is gone.
        return 100.0 if not os.path.lexists(lint / ".pruned-1") and not first.exists() else 0.0

    _clean(tmp_path, booley_dir, now, clock=clock)

    assert not first.exists()
    assert (second / "report.json").is_file()
    _clean(tmp_path, booley_dir, now)
    assert not second.exists()
    assert not (lint / ".pruned-2").exists()


def test_read_only_file_gets_write_permission_and_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    run = _run_folder(lint, 1, 400, now)
    (run / "tool.log").chmod(0o444)
    _back_date(run, 400, now)
    _run_folder(lint, 2, 0, now)
    real_unlink = os.unlink

    def windows_unlink(path: str | os.PathLike[str], *args: object, **kwargs: object) -> None:
        if not os.lstat(path).st_mode & 0o200:  # Windows refuses to delete a read-only file
            raise PermissionError(13, "read-only", os.fspath(path))
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    _as_windows(monkeypatch, booley_dir)
    monkeypatch.setattr(os, "unlink", windows_unlink)  # boundary: the platform's delete rule
    _clean(tmp_path, booley_dir, now)
    monkeypatch.setattr(os, "unlink", real_unlink)

    assert not run.exists()
    assert not (lint / ".pruned-1").exists()


def test_directory_replaced_by_a_link_during_removal_is_not_followed(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    run = _run_folder(lint, 1, 400, now)
    (run / "sub").mkdir()
    (run / "sub" / "a.log").write_bytes(b"a\n")
    _back_date(run, 400, now)
    _run_folder(lint, 2, 0, now)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep\n")
    sub = lint / ".pruned-1" / "sub"
    calls: list[None] = []

    def clock() -> float:
        if sub.parent.exists():
            calls.append(None)
            if len(calls) == 2:  # the tombstone is listed; its "sub" is not entered yet
                (sub / "a.log").unlink()
                sub.rmdir()
                symlink_or_skip(sub, outside, target_is_directory=True)
        return 0.0

    _clean(tmp_path, booley_dir, now, clock=clock)

    assert len(calls) >= 2
    assert (outside / "keep.txt").read_bytes() == b"keep\n"
    assert not os.path.lexists(lint / ".pruned-1")


@pytest.mark.parametrize(
    "swapped", [("build",), ("build", "flow-reports"), ("build", "flow-reports", "lint")]
)
def test_ancestor_replaced_by_a_link_during_the_cleanup_is_not_followed(
    tmp_path: Path, swapped: tuple[str, ...]
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    _run_folder(lint, 1, 400, now)
    ancestor = booley_dir.joinpath(*swapped)
    outside = tmp_path / "outside"
    elsewhere = outside / lint.relative_to(ancestor) / "1"
    elsewhere.mkdir(parents=True)
    (elsewhere / "keep.txt").write_bytes(b"keep\n")
    (elsewhere / "report.json").write_bytes(b"{}\n")
    _back_date(elsewhere, 400, now)
    moved: list[Path] = []

    def keeps(_run: HeldRun) -> bool:  # the run is claimed; the path above it is swapped now
        moved.append(ancestor.with_name(f"{ancestor.name}-moved"))
        ancestor.rename(moved[0])
        symlink_or_skip(ancestor, outside, target_is_directory=True)
        return False

    _clean(tmp_path, booley_dir, now, keeps=keeps)

    assert (elsewhere / "keep.txt").read_bytes() == b"keep\n"
    assert not os.path.lexists(elsewhere.parent / ".pruned-1")
    assert not (moved[0] / lint.relative_to(ancestor) / "1").exists()


def test_console_replaced_by_a_link_after_listing_is_not_followed(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    console = _console(booley_dir)
    _transcript(console, "invocation-a", 400, now)
    outside = tmp_path / "outside"
    elsewhere = _transcript(outside, "invocation-a", 400, now)
    calls: list[None] = []

    def clock() -> float:
        calls.append(None)
        if len(calls) == 2:  # the console is listed; its first transcript is not entered yet
            console.rename(console.with_name("flow-console-moved"))
            symlink_or_skip(console, outside, target_is_directory=True)
        return 0.0

    _clean(tmp_path, booley_dir, now, clock=clock)

    assert len(calls) >= 2
    assert (elsewhere / "tool-output.log").read_bytes() == b"output\n"
    assert not (console.with_name("flow-console-moved") / "invocation-a").exists()


def _opens_a_link_itself(path: Path, *, follow: bool = False) -> int:
    """The Windows pin on a host without it: open a link as itself, as ``FILE_FLAG_OPEN_REPARSE_POINT`` does."""
    return os.open(path, os.O_PATH | (0 if follow else os.O_NOFOLLOW))


@pytest.mark.parametrize("pin", ["directories", "links-as-themselves"])
def test_path_walk_without_descriptors_deletes_what_the_descriptor_walk_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str
) -> None:
    if pin == "links-as-themselves" and not hasattr(os, "O_PATH"):
        pytest.skip("this host cannot open a link as itself")
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    run = _run_folder(lint, 1, 400, now)
    (run / "sub" / "deeper").mkdir(parents=True)
    (run / "sub" / "deeper" / "a.log").write_bytes(b"a\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep\n")
    symlink_or_skip(run / "sub" / "link", outside, target_is_directory=True)
    _back_date(run, 400, now)
    transcript = _transcript(_console(booley_dir), "invocation-a", 400, now)
    _run_folder(lint, 2, 0, now)
    slot = _slot(booley_dir, "a", 400, now)
    work_root = _work_root(booley_dir, "synth", "alpha", 400, now)
    _as_windows(monkeypatch, booley_dir)
    if pin == "links-as-themselves":
        monkeypatch.setattr(
            _retention(), "_pin", _opens_a_link_itself
        )  # boundary: the Windows handle open

    _clean(tmp_path, booley_dir, now)

    assert not run.exists()
    assert not (lint / ".pruned-1").exists()
    assert not transcript.exists()
    assert not _alive(slot) and not _alive(work_root)
    assert not list(slot.parent.glob(".pruned-*")) and not list(work_root.parent.glob(".pruned-*"))
    assert (outside / "keep.txt").read_bytes() == b"keep\n"
    assert (lint / "2" / "report.json").is_file()


def test_cleanup_that_cannot_open_the_booley_directory_warns_and_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    run = _run_folder(_reports(booley_dir) / "lint", 1, 400, now)

    def refuse(path: Path, *, follow: bool = False) -> int:
        raise PermissionError(13, "denied", str(path))

    monkeypatch.setattr(_retention(), "_pin", refuse)  # boundary: the filesystem refuses the open
    with caplog.at_level(logging.WARNING, logger=_RETENTION_LOGGER):
        _clean(tmp_path, booley_dir, now)

    assert (run / "report.json").is_file()
    assert "old Flow output was not deleted" in caplog.text


def test_missing_booley_directory_is_nothing_to_clean(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=_RETENTION_LOGGER):
        _clean(tmp_path, tmp_path / ".booley", time.time())

    assert caplog.text == ""


def test_directory_that_cannot_be_opened_is_logged_and_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    run = _run_folder(_reports(booley_dir) / "lint", 1, 400, now)
    real_open = os.open

    def refuse_run(path: str | os.PathLike[str], *args: object, **kwargs: object) -> int:
        if os.fspath(path) == "1" and kwargs.get("dir_fd") is not None:
            raise PermissionError(13, "denied", "1")
        return real_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", refuse_run)  # boundary: the filesystem refuses
    with caplog.at_level(logging.WARNING, logger=_RETENTION_LOGGER):
        _clean(tmp_path, booley_dir, now)
    monkeypatch.setattr(os, "open", real_open)

    assert (run / "report.json").is_file()
    assert "cannot delete" in caplog.text


def _as_windows(monkeypatch: pytest.MonkeyPatch, final: Path) -> None:
    """Make the walk work by path, as on Windows, where the held root's final path is *final*."""
    monkeypatch.setattr(
        _retention(), "_BY_DESCRIPTOR", False
    )  # boundary: Windows has no directory descriptors
    monkeypatch.setattr(
        _retention(), "windows_directory_path", lambda _fd: final.resolve()
    )  # boundary: the handle's final path


@pytest.mark.parametrize("linked", ["root", "upper"])
@pytest.mark.parametrize("mode", ["descriptors", "paths"])
def test_cleanup_stays_on_the_directory_it_pinned_when_a_link_above_it_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str, mode: str
) -> None:
    now = time.time()
    project = tmp_path / "project"
    project.mkdir()
    _booley_dir(project)
    lints: list[Path] = []
    for base in (tmp_path / "first", tmp_path / "second"):
        (base / "data").mkdir(parents=True)
        lint = _reports(base / "data") / "lint"
        _run_folder(lint, 1, 400, now)
        _run_folder(lint, 2, 0, now)
        lints.append(lint)
    link = tmp_path / "link"

    def point_at(base: Path) -> None:
        symlink_or_skip(
            link, base / "data" if linked == "root" else base, target_is_directory=True
        )

    point_at(tmp_path / "first")
    if mode == "paths":
        _as_windows(monkeypatch, tmp_path / "first" / "data")

    def keeps(_run: HeldRun) -> bool:  # the run is claimed; the link above it moves now
        link.unlink()
        point_at(tmp_path / "second")
        return False

    _clean(project, link if linked == "root" else link / "data", now, keeps=keeps)

    assert not (lints[0] / "1").exists()
    assert (lints[1] / "1" / "report.json").is_file()


def _resumed_pair(tmp_path: Path, now: float) -> tuple[Path, list[Path]]:
    """Two trees ``first`` and ``second``, each with an old run 1; only ``first``'s was resumed."""
    from booley.flows.sim.record.run_directory_sweep import mark_resumed

    project = tmp_path / "project"
    project.mkdir()
    _booley_dir(project)
    resumed: list[Path] = []
    for base in (tmp_path / "first", tmp_path / "second"):
        (base / "data").mkdir(parents=True)
        lint = _reports(base / "data") / "lint"
        old = _run_folder(lint, 1, 400, now)
        if base.name == "first":
            mark_resumed(old)  # only the pinned tree holds the run a resume continued
            _back_date(old, 400, now)
        resumed.append(old)
        _run_folder(lint, 2, 0, now)
    return project, resumed


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="swaps a directory above a held one")
@pytest.mark.parametrize("linked", ["root", "upper"])
@pytest.mark.parametrize("when", ["before", "during"])
def test_keep_rule_reads_the_tree_it_pinned_when_a_link_above_it_moves(
    tmp_path: Path, linked: str, when: str
) -> None:
    from booley.flows.sim.record.run_directory_sweep import simulation_run_kept

    now = time.time()
    project, resumed = _resumed_pair(tmp_path, now)
    link = tmp_path / "link"

    def point_at(base: Path) -> None:
        symlink_or_skip(
            link, base / "data" if linked == "root" else base, target_is_directory=True
        )

    def retarget() -> None:
        link.unlink()
        point_at(tmp_path / "second")

    point_at(tmp_path / "first")
    calls = 0

    def clock() -> float:  # the start (1) and the first check after the root is held (2)
        nonlocal calls
        calls += 1
        if calls == 2 and when == "before":
            retarget()
        return 0.0

    def keeps(run: HeldRun) -> bool:
        if when == "during":  # the keep rule is about to read the held run
            retarget()
        return simulation_run_kept(run)

    _clean(project, link if linked == "root" else link / "data", now, keeps=keeps, clock=clock)

    assert calls > 1
    assert (resumed[0] / "tool.log").is_file()
    assert (resumed[1] / "tool.log").is_file()  # the other tree was never the cleanup's


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="swaps a directory above a held one")
def test_keep_rule_reads_the_run_it_holds_when_a_real_ancestor_is_swapped(tmp_path: Path) -> None:
    from booley.flows.sim.record.run_directory_sweep import simulation_run_kept

    now = time.time()
    project, resumed = _resumed_pair(tmp_path, now)
    pinned, decoy = tmp_path / "first" / "data", tmp_path / "second" / "data"

    def keeps(run: HeldRun) -> bool:  # the real directory above the run is renamed away
        pinned.rename(tmp_path / "moved")
        decoy.rename(pinned)
        return simulation_run_kept(run)

    _clean(project, pinned, now, keeps=keeps)

    assert (tmp_path / "moved" / resumed[0].relative_to(pinned) / "tool.log").is_file()
    assert (pinned / resumed[1].relative_to(decoy) / "tool.log").is_file()


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="checks a descriptor's directory entry")
def test_run_replaced_while_its_keep_rule_reads_is_kept(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    run = _run_folder(lint, 1, 400, now)
    _run_folder(lint, 2, 0, now)

    def keeps(_run: HeldRun) -> bool:  # another folder takes the name the rename would move
        run.rename(lint / "elsewhere")
        _run_folder(lint, 1, 400, now)
        return False

    _clean(tmp_path, booley_dir, now, keeps=keeps)

    assert (lint / "elsewhere" / "report.json").is_file()
    assert (lint / "1" / "report.json").is_file()
    assert not (lint / ".pruned-1").exists()


def test_run_is_kept_when_it_goes_before_its_keep_rule_opens_it(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    lint = _reports(booley_dir) / "lint"
    _run_folder(lint, 1, 400, now)
    _run_folder(lint, 2, 0, now)
    real_child = _retention()._Directory.child
    openings = 0

    def child(self: object, name: str) -> object:  # the run's second opening finds it gone
        nonlocal openings
        if name == "1":
            openings += 1
            if openings == 2:
                raise FileNotFoundError(errno.ENOENT, "gone", name)
        return real_child(self, name)  # type: ignore[arg-type]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_retention()._Directory, "child", child)  # boundary: a concurrent removal
        _clean(tmp_path, booley_dir, now)

    assert (lint / "1" / "report.json").is_file()
    assert not (lint / ".pruned-1").exists()


@pytest.mark.parametrize("name", ["link", "fifo", "directory", "large"])
def test_read_file_refuses_what_is_not_a_small_regular_file(tmp_path: Path, name: str) -> None:
    (tmp_path / "plain").write_bytes(b"abcd")
    if name == "link":
        symlink_or_skip(tmp_path / name, tmp_path / "plain")
    elif name == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("no FIFOs")
        os.mkfifo(tmp_path / name)
    elif name == "directory":
        (tmp_path / name).mkdir()
    else:
        (tmp_path / name).write_bytes(b"abcde")

    with _retention()._Directory.open_root(tmp_path) as held:
        assert held.read_file("plain", 4) == b"abcd"
        with pytest.raises(OSError):
            held.read_file(name, 4)


def _track_descriptors(patch: pytest.MonkeyPatch) -> tuple[list[int], list[int]]:
    """Record every descriptor ``os.open`` returns and every one ``os.close`` closes."""
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def tracking_open(path: str | os.PathLike[str], *args: object, **kwargs: object) -> int:
        opened.append(real_open(path, *args, **kwargs))  # type: ignore[arg-type]
        return opened[-1]

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    patch.setattr(os, "open", tracking_open)
    patch.setattr(os, "close", tracking_close)
    return opened, closed


def test_child_descriptor_is_closed_when_it_cannot_be_inspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    booley_dir = _booley_dir(tmp_path)
    (booley_dir / "build").mkdir(parents=True)

    def unreadable(_fd: int) -> os.stat_result:
        raise OSError(errno.EIO, "unreadable")

    with _retention()._Directory.open_root(booley_dir) as root, monkeypatch.context() as patch:
        opened, closed = _track_descriptors(patch)
        patch.setattr(os, "fstat", unreadable)  # boundary: the filesystem refuses
        with pytest.raises(OSError, match="unreadable"):
            root.child("build")

    assert opened
    assert set(opened) <= set(closed)


def test_root_descriptor_is_closed_when_its_final_path_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    booley_dir = _booley_dir(tmp_path)

    def unreadable(_fd: int) -> Path:
        raise OSError(errno.EIO, "unreadable")

    monkeypatch.setattr(
        _retention(), "_BY_DESCRIPTOR", False
    )  # boundary: Windows has no directory descriptors
    monkeypatch.setattr(
        _retention(), "windows_directory_path", unreadable
    )  # boundary: the handle's final path
    with monkeypatch.context() as patch:
        opened, closed = _track_descriptors(patch)
        with pytest.raises(OSError, match="unreadable"):
            _retention()._Directory.open_root(booley_dir)

    assert opened
    assert set(opened) <= set(closed)


def _read_only_file_in_a_windows_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """A read-only file the platform refuses to delete, and the walk's root directory."""
    booley_dir = _booley_dir(tmp_path)
    victim = booley_dir / "victim.log"
    victim.write_bytes(b"log\n")
    victim.chmod(0o444)
    real_unlink = os.unlink

    def windows_unlink(path: str | os.PathLike[str], *args: object, **kwargs: object) -> None:
        if not os.lstat(path).st_mode & 0o200:  # Windows refuses to delete a read-only file
            raise PermissionError(13, "read-only", os.fspath(path))
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    _as_windows(monkeypatch, booley_dir)
    monkeypatch.setattr(os, "unlink", windows_unlink)  # boundary: the platform's delete rule
    return booley_dir, victim


def test_read_only_retry_never_changes_what_a_swapped_in_link_points_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    booley_dir, victim = _read_only_file_in_a_windows_walk(tmp_path, monkeypatch)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep\n")
    outside.chmod(0o444)
    real_chmod = os.chmod

    def swapping_chmod(path: str | os.PathLike[str], *args: object, **kwargs: object) -> None:
        victim.rename(
            tmp_path / "moved.log"
        )  # the entry becomes a link between the check and the write
        symlink_or_skip(victim, outside)
        real_chmod(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "chmod", swapping_chmod)  # boundary: the swap races the call
    with _retention()._Directory.open_root(booley_dir) as root, suppress(OSError):
        root.unlink("victim.log")

    assert outside.stat().st_mode & 0o777 == 0o444
    assert outside.read_bytes() == b"keep\n"


def test_read_only_file_stays_where_chmod_cannot_spare_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    booley_dir, victim = _read_only_file_in_a_windows_walk(tmp_path, monkeypatch)

    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise NotImplementedError("chmod: follow_symlinks unavailable")  # Python before 3.13

    monkeypatch.setattr(os, "chmod", unavailable)  # boundary: the platform's chmod
    with _retention()._Directory.open_root(booley_dir) as root, pytest.raises(PermissionError):
        root.unlink("victim.log")

    assert victim.read_bytes() == b"log\n"


@pytest.mark.parametrize(
    ("record_days", "readable"),
    [(1, True), (400, True), (1, False)],
    ids=["live-record-keeps", "deleted-record-releases", "unreadable-pins"],
)
def test_a_pinned_slot_stays_while_its_record_exists(
    tmp_path: Path, record_days: int, readable: bool
) -> None:
    now = time.time()
    booley_dir = _booley_dir(tmp_path)
    handle = _handle(tmp_path)
    run = _reports(booley_dir) / "lint" / "1"
    run.mkdir(parents=True)
    generation, _identity = pinned_generation(handle, run)
    if os.name != "nt":  # the pin made it read-only: retention still removes it
        assert not generation.stat().st_mode & 0o222
    run.rmdir()
    _run_folder(run.parent, 1, record_days, now)
    slot = simulation_build_slot(handle)
    _stamp(slot / "last-used", 400, now)

    try:
        if not readable:
            (slot / "pins").chmod(0o000)
            if os.access(slot / "pins", os.R_OK):  # root, and Windows
                pytest.skip("this host does not enforce permission bits")
        _clean(tmp_path, booley_dir, now)
    finally:
        if not readable:
            (slot / "pins").chmod(0o700)

    released = record_days == 400
    assert run.exists() is not released
    assert generation.is_dir() is not released
    if released:
        assert [path.name for path in slot.iterdir()] == ["lease.lock"]
