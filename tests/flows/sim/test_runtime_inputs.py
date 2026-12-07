"""Runtime-input materialization at the Simulation adapter seam."""

import importlib.util
import shutil
from pathlib import Path

import pytest

from booley.flows.sim.runtime_inputs import RuntimeInputError, materialize_runtime_inputs
from tests.conftest import symlink_or_skip


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    """The simulation build and run directories, both existing."""
    build, run = tmp_path / "build", tmp_path / "run"
    build.mkdir()
    run.mkdir()
    return build, run


@pytest.fixture
def firmware(roots: tuple[Path, Path]) -> tuple[Path, Path]:
    """*roots* with ``firmware.hex`` (``01``) in the build directory."""
    (roots[0] / "firmware.hex").write_text("01\n", encoding="utf-8")
    return roots


def test_materialized_input_exists_only_during_the_run(roots: tuple[Path, Path]) -> None:
    build, run = roots
    source = build / "vectors" / "input.hex"
    source.parent.mkdir(parents=True)
    source.write_text("01\n", encoding="utf-8")

    with materialize_runtime_inputs(build, run, ("vectors/input.hex",)):
        staged = run / "vectors" / "input.hex"
        assert staged.is_file() and not staged.is_symlink()
        assert staged.read_text(encoding="utf-8") == "01\n"
        assert not (build / ".booley-runtime-inputs").exists()

    assert not (run / "vectors").exists()
    assert source.read_text(encoding="utf-8") == "01\n"
    assert importlib.util.find_spec("booley.flows.sim.staged_input_ledger") is None


def test_nested_input_does_not_expose_undeclared_build_files(roots: tuple[Path, Path]) -> None:
    build, run = roots
    vectors = build / "vectors"
    vectors.mkdir(parents=True)
    (vectors / "declared.hex").write_text("01\n", encoding="utf-8")
    (vectors / "private.hex").write_text("ff\n", encoding="utf-8")

    with materialize_runtime_inputs(build, run, ("vectors/declared.hex",)):
        assert (run / "vectors" / "declared.hex").read_text(encoding="utf-8") == "01\n"
        assert not (run / "vectors" / "private.hex").exists()

    assert not (run / "vectors").exists()


def test_matching_project_input_is_preserved(firmware: tuple[Path, Path]) -> None:
    build, run = firmware
    existing = run / "firmware.hex"
    existing.write_text("01\n", encoding="utf-8")

    with materialize_runtime_inputs(build, run, ("firmware.hex",)):
        assert existing.is_symlink() is False

    assert existing.read_text(encoding="utf-8") == "01\n"


def test_matching_project_symlink_is_preserved(firmware: tuple[Path, Path]) -> None:
    build, run = firmware
    source = build / "firmware.hex"
    existing = run / "firmware.hex"
    symlink_or_skip(existing, source)

    with materialize_runtime_inputs(build, run, ("firmware.hex",)):
        assert existing.read_text(encoding="utf-8") == "01\n"

    assert existing.is_symlink()
    assert existing.resolve() == source


def test_intermediate_project_symlink_cannot_redirect_staging(roots: tuple[Path, Path]) -> None:
    build, run = roots
    outside = build.parent / "outside"
    source = build / "vectors" / "input.hex"
    source.parent.mkdir(parents=True)
    source.write_text("01\n", encoding="utf-8")
    outside.mkdir()
    symlink_or_skip(run / "vectors", outside, target_is_directory=True)

    with (
        pytest.raises(RuntimeInputError, match="contains a symlink"),
        materialize_runtime_inputs(build, run, ("vectors/input.hex",)),
    ):
        pass

    assert not (outside / "input.hex").exists()


def test_cleanup_failure_is_typed(
    firmware: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build, run = firmware
    staged = run / "firmware.hex"
    original_unlink = Path.unlink

    def fail_staged_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path == staged:
            raise OSError("read-only run directory")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_staged_unlink)
    with (
        pytest.raises(RuntimeInputError, match="could not clean simulation runtime inputs"),
        materialize_runtime_inputs(build, run, ("firmware.hex",)),
    ):
        assert staged.is_file() and not staged.is_symlink()


def test_conflicting_project_input_is_not_overwritten(roots: tuple[Path, Path]) -> None:
    build, run = roots
    (build / "firmware.hex").write_text("target\n", encoding="utf-8")
    existing = run / "firmware.hex"
    existing.write_text("project\n", encoding="utf-8")

    with (
        pytest.raises(RuntimeInputError, match="conflicts with an existing path"),
        materialize_runtime_inputs(build, run, ("firmware.hex",)),
    ):
        pass

    assert existing.read_text(encoding="utf-8") == "project\n"


@pytest.mark.parametrize(
    ("missing", "message"),
    (
        ("build", "simulation build directory does not exist"),
        ("run", "simulation run directory does not exist"),
    ),
)
def test_missing_runtime_input_directory_is_rejected(
    tmp_path: Path, missing: str, message: str
) -> None:
    build = tmp_path / "build"
    run = tmp_path / "run"
    if missing != "build":
        build.mkdir()
    if missing != "run":
        run.mkdir()

    with (
        pytest.raises(RuntimeInputError, match=message),
        materialize_runtime_inputs(build, run, ("firmware.hex",)),
    ):
        pass


@pytest.mark.parametrize("relative", ("../outside.hex", "/outside.hex"))
def test_runtime_input_cannot_escape_its_roots(roots: tuple[Path, Path], relative: str) -> None:
    build, run = roots

    with (
        pytest.raises(RuntimeInputError, match="invalid runtime input path"),
        materialize_runtime_inputs(build, run, (relative,)),
    ):
        pass


def test_partial_copy_failure_cleans_up_destination_and_created_parents(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build, run = roots
    source = build / "vectors" / "input.hex"
    source.parent.mkdir(parents=True)
    source.write_text("01\n", encoding="utf-8")

    def fail_mid_copy(_src: Path, dst: Path, *, follow_symlinks: bool = True) -> None:
        del follow_symlinks
        Path(dst).write_bytes(b"partial")
        raise OSError("No space left on device")

    monkeypatch.setattr(shutil, "copyfile", fail_mid_copy)
    with (
        pytest.raises(RuntimeInputError, match="could not expose runtime input"),
        materialize_runtime_inputs(build, run, ("vectors/input.hex",)),
    ):
        pass

    assert not (run / "vectors" / "input.hex").exists()
    assert not (run / "vectors").exists()
