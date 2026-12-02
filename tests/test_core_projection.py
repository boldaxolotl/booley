"""Stealth core projection lifecycle tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from booley.fusesoc import core_projection
from booley.fusesoc.core_projection import (
    CoreProjectionError,
    isolated_registry_root,
    native_cores_ignored,
    projected_core_path,
    projection_enabled,
    projection_issues,
    reconcile_core_library,
    reconcile_isolated_registry,
    reconcile_projected_cores,
    registry_issues,
    render_private_mirror,
)
from booley.fusesoc.fusesoc_registry import read_core
from tests.conftest import symlink_or_skip
from tests.fusesoc_test_support import INHERITED_CORE_TEXT, symlinked_booley_dir

_CORE = "CAPI=2:\nname: booley::demo:0\nfilesets: {}\ntargets: {}\n"
_ISOLATED = "[stealth]\nenabled = true\nignore_native_cores = true\n"


_OWNED = (
    b"CAPI=2:\n# Booley stealth core projection: .booley/cores/demo.core\nname: booley::demo:0\n"
)


def _project(
    tmp_path: Path, *, stealth: str = "true", toml: str | None = None, core: str = _CORE
) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    cores = root / ".booley" / "cores"
    cores.mkdir(parents=True)
    (root / ".booley" / "booley.toml").write_text(
        f"[stealth]\nenabled = {stealth}\n" if toml is None else toml, encoding="utf-8"
    )
    core_path = cores / "demo.core"
    core_path.write_text(core, encoding="utf-8")
    return root, core_path


@pytest.mark.parametrize(
    ("toml", "projection", "native_ignored"),
    [
        ("[stealth]\nenabled = false\n", False, False),
        ("[stealth]\n", False, False),
        ("[stealth]\nenabled = true\n", True, False),
        (_ISOLATED, True, True),
        ("[stealth]\nenabled = false\nignore_native_cores = true\n", False, False),
    ],
    ids=["disabled", "no-enabled", "enabled", "enabled-with-ignore", "disabled-with-ignore"],
)
def test_stealth_toggles_require_explicit_true(
    tmp_path: Path, toml: str, projection: bool, native_ignored: bool
) -> None:
    root, _core = _project(tmp_path, toml=toml)

    assert projection_enabled(root) is projection
    assert native_cores_ignored(root) is native_ignored


@pytest.mark.parametrize("stealth", ["true", "false"], ids=["enabled", "disabled"])
def test_reconcile_removes_only_owned_root_copies(tmp_path: Path, stealth: str) -> None:
    root, core = _project(tmp_path, stealth=stealth)
    owned = projected_core_path(root, core)
    owned.write_bytes(_OWNED)
    foreign = root / ".booley-projected-foreign.core"
    foreign.write_bytes(b"user data\n")
    assert [str(issue) for issue in projection_issues(root)] == [f"orphaned {owned.name}"]

    result = reconcile_projected_cores(root)

    assert (result.written, result.removed) == ((), (owned,))
    assert sorted(path.name for path in root.iterdir()) == [".booley", foreign.name]
    assert projection_issues(root) == ()


def test_core_library_reconcile_leaves_copies_alone_with_stealth_off(tmp_path: Path) -> None:
    root, core = _project(tmp_path, stealth="false")
    owned = projected_core_path(root, core)
    owned.write_bytes(_OWNED)

    reconcile_core_library(root)

    assert owned.exists()


def test_reconcile_sweeps_the_temporary_of_a_killed_older_publication(tmp_path: Path) -> None:
    root, core = _project(tmp_path)
    leftover = root / f".{projected_core_path(root, core).name}.0123456789abcdef"
    leftover.write_text("partial", encoding="utf-8")
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    (state / "pending.json").write_text(
        json.dumps({"temporary": str(leftover), "content": "partial content", "created": None}),
        encoding="utf-8",
    )

    reconcile_projected_cores(root)

    assert not leftover.exists()


def test_isolated_registry_rebases_files_and_excludes_native_cores(tmp_path: Path) -> None:
    root, core = _project(
        tmp_path,
        toml=_ISOLATED,
        core=(
            "CAPI=2:\n"
            "name: booley::demo:0\n"
            "filesets:\n"
            "  rtl:\n"
            "    files:\n"
            "      - rtl/demo.sv: {file_type: systemVerilogSource, include_path: rtl}\n"
            "targets: {}\n"
        ),
    )
    native = root / "native.core"
    native.write_text("not valid FuseSoC\n", encoding="utf-8")

    result = reconcile_isolated_registry(root)

    assert len(result.written) == 1
    generated = result.written[0]
    assert generated.parent == isolated_registry_root(root)
    text = generated.read_text(encoding="utf-8")
    assert any(
        path in text
        for path in (str(root / "rtl" / "demo.sv"), (root / "rtl" / "demo.sv").as_posix())
    )
    assert any(path in text for path in (str(root / "rtl"), (root / "rtl").as_posix()))
    assert "native.core" not in text
    assert core.read_text(encoding="utf-8").startswith("CAPI=2:\nname: booley::demo:0")


def test_isolated_registry_keeps_inherited_flow_options(tmp_path: Path) -> None:
    root, _core = _project(tmp_path, toml=_ISOLATED, core=INHERITED_CORE_TEXT)  # #5077

    generated = reconcile_isolated_registry(root).written[0]

    options = read_core(generated)["targets"]["synth_child"]["flow_options"]
    assert options.get("frontend") == "slang"


def test_isolated_registry_resolves_fileset_symlink_but_preserves_file_parameter(
    tmp_path: Path,
) -> None:
    root, _core = _project(
        tmp_path,
        toml=_ISOLATED,
        core=(
            "CAPI=2:\n"
            "name: booley::demo:0\n"
            "filesets:\n"
            "  constraints:\n"
            "    files:\n"
            "      - constraints/timing.sdc: {file_type: SDC}\n"
            "parameters:\n"
            "  CONFIG: {datatype: file, paramtype: plusarg, default: config/authored.cfg}\n"
            "targets: {}\n"
        ),
    )
    (root / "constraints").mkdir()
    physical = root / "constraints" / "physical.sdc"
    physical.write_text("create_clock -period 10 clk\n", encoding="utf-8")
    symlink_or_skip(root / "constraints" / "timing.sdc", physical)

    generated = reconcile_isolated_registry(root).written[0]
    text = generated.read_text(encoding="utf-8")

    assert physical.resolve().as_posix() in text
    assert "default: config/authored.cfg" in text
    assert str(root / "config" / "authored.cfg") not in text


def test_isolated_registry_rejects_nonliteral_fileset_path(tmp_path: Path) -> None:
    root, _core = _project(
        tmp_path,
        toml=_ISOLATED,
        core=(
            "CAPI=2:\n"
            "name: booley::demo:0\n"
            "filesets:\n"
            "  rtl:\n"
            "    files: ['tool_verilator? (rtl/demo.sv)']\n"
            "targets: {}\n"
        ),
    )

    with pytest.raises(CoreProjectionError, match="literal fileset paths"):
        reconcile_isolated_registry(root)


def test_isolated_registry_keeps_files_below_symlinked_booley_dir_lexical(tmp_path: Path) -> None:
    """A fileset path under a linked ``.booley`` renders through the entry, not its target.

    Only the entry itself is followed: a link below it that points outside the
    Project, or a ``..`` route to the entry's target, still renders as its
    physical path, so later checks refuse it.
    """
    root = tmp_path / "repo"
    root.mkdir()
    external = symlinked_booley_dir(root, tmp_path / "external-booley")
    (external / "booley.toml").write_text(
        "[stealth]\nenabled = true\nignore_native_cores = true\n", encoding="utf-8"
    )
    (external / "sim").mkdir()
    (external / "sim" / "main.cc").write_text("int main() {}\n", encoding="utf-8")
    outside = tmp_path / "outside.cc"
    outside.write_text("// outside\n", encoding="utf-8")
    symlink_or_skip(external / "sim" / "escape.cc", outside)
    (external / "cores" / "demo.core").write_text(
        "CAPI=2:\n"
        "name: booley::demo:0\n"
        "filesets:\n"
        "  tb:\n"
        "    files:\n"
        "      - .booley/sim/main.cc: {file_type: cppSource}\n"
        "      - .booley/sim/escape.cc: {file_type: cppSource}\n"
        "      - ../external-booley/sim/main.cc: {file_type: cppSource}\n"
        "targets: {}\n",
        encoding="utf-8",
    )

    text = reconcile_isolated_registry(root).written[0].read_text(encoding="utf-8")

    assert (root.resolve() / ".booley" / "sim" / "main.cc").as_posix() in text
    # The ``..`` route into the target is not the entry: it keeps its physical path.
    assert text.count((external.resolve() / "sim" / "main.cc").as_posix()) == 1
    assert outside.resolve().as_posix() in text


def test_private_mirror_names_in_checkout_files_relatively(tmp_path: Path) -> None:
    outside = tmp_path / "outside.sv"
    root, core = _project(
        tmp_path,
        toml=_ISOLATED,
        core=(
            "CAPI=2:\n"
            "name: booley::demo:0\n"
            "filesets:\n"
            "  rtl:\n"
            "    files:\n"
            "      - rtl/demo.sv\n"
            "      - rtl/inc/defs.svh: {is_include_file: true, include_path: rtl/inc}\n"
            "      - rtl/ext.sv\n"
            f"      - {outside.as_posix()}\n"
            "      - rtl/missing.sv\n"
            "targets: {}\n"
        ),
    )
    (root / "rtl" / "inc").mkdir(parents=True)
    (root / "rtl" / "demo.sv").write_text("module demo; endmodule\n", encoding="utf-8")
    (root / "rtl" / "inc" / "defs.svh").write_text("`define X 1\n", encoding="utf-8")
    outside.write_text("module outside; endmodule\n", encoding="utf-8")
    symlink_or_skip(root / "rtl" / "ext.sv", outside)
    reconcile_isolated_registry(root)
    shared = {p: p.read_bytes() for p in isolated_registry_root(root).glob("*.core")}
    mirror_root = tmp_path / "mirror"

    mirrored = render_private_mirror(root, mirror_root)

    (mirror_core,) = mirrored.values()
    assert mirrored == {core.resolve(): mirror_core}
    text = mirror_core.read_text(encoding="utf-8")
    assert "- rtl/demo.sv\n" in text
    assert "include_path: rtl/inc" in text
    assert root.resolve().as_posix() not in text
    # In-checkout files are copied; the link out of the checkout stays absolute and uncopied.
    assert (mirror_root / "rtl" / "demo.sv").read_text(encoding="utf-8").startswith("module demo")
    assert (mirror_root / "rtl" / "inc" / "defs.svh").is_file()
    assert not (mirror_root / "rtl" / "ext.sv").exists()
    assert not (mirror_root / "rtl" / "missing.sv").exists()
    # Both the link and the literal absolute name keep pointing outside.
    assert text.count(outside.resolve().as_posix()) == 2
    # The shared registry is left exactly as it was.
    assert {p: p.read_bytes() for p in isolated_registry_root(root).glob("*.core")} == shared


def test_private_mirror_refuses_an_existing_mirror_root(tmp_path: Path) -> None:
    root, _core = _project(tmp_path)
    (tmp_path / "mirror").mkdir()
    with pytest.raises(FileExistsError):
        render_private_mirror(root, tmp_path / "mirror")


def test_registry_issues_describe_what_reconcile_would_write_without_writing(
    tmp_path: Path,
) -> None:
    root, core = _project(tmp_path)
    assert registry_issues(root) == ()  # Native cores are not ignored: no private registry.
    (root / ".booley" / "booley.toml").write_text(
        "[stealth]\nenabled = true\nignore_native_cores = true\n", encoding="utf-8"
    )
    registry = isolated_registry_root(root)
    assert registry_issues(root) == ("missing private registry",)
    assert not registry.exists()

    reconcile_isolated_registry(root)
    assert registry_issues(root) == ()

    core.write_text(_CORE.replace("demo:0", "demo:1"), encoding="utf-8")
    owned = next(registry.glob("*.core"))
    (registry / "booley-isolated-old.core").write_text(
        owned.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (registry / "foreign.core").write_text("user data\n", encoding="utf-8")
    (registry / "FUSESOC_IGNORE").write_text("", encoding="utf-8")
    assert registry_issues(root) == (
        "FUSESOC_IGNORE blocks the private registry",
        "foreign foreign.core",
        f"stale {owned.name}",
        "stale booley-isolated-old.core",
    )
    owned.unlink()
    assert f"missing {owned.name}" in registry_issues(root)
    owned.write_text("user data\n", encoding="utf-8")
    assert f"foreign file blocks {owned.name}" in registry_issues(root)


def test_unrecorded_file_named_like_a_temporary_is_kept(tmp_path: Path) -> None:
    root, core = _project(tmp_path)
    destination = projected_core_path(root, core)
    user = root / f".{destination.name}.0123456789abcdef"
    user.write_bytes(_OWNED)

    core_projection.sweep_cancelled_publication(root / ".booley")

    assert user.read_bytes() == _OWNED


def test_unremovable_temporary_keeps_its_claim_until_it_can_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _core = _project(tmp_path)
    leftover = root / f".{projected_core_path(root, _core).name}.0123456789abcdef"
    leftover.write_text("partial", encoding="utf-8")
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    (state / "pending.json").write_text(
        json.dumps({"temporary": str(leftover), "content": "partial content", "created": None}),
        encoding="utf-8",
    )
    real_unlink = Path.unlink

    def busy(self: Path, missing_ok: bool = False) -> None:
        if self == leftover:
            raise PermissionError("sharing violation")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        core_projection.sweep_cancelled_publication(root / ".booley")
        assert leftover.exists()
        assert (state / "pending.json").exists()

    core_projection.sweep_cancelled_publication(root / ".booley")

    assert not leftover.exists()
    assert not (state / "pending.json").exists()


def test_unreadable_record_is_dropped_without_deleting_anything(tmp_path: Path) -> None:
    root, _core = _project(tmp_path)
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    (state / "pending.json").write_text("not json", encoding="utf-8")

    core_projection.sweep_cancelled_publication(root / ".booley")

    assert not (state / "pending.json").exists()
