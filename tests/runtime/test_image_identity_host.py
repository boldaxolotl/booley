"""Cases from ``test_image_identity.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import hashlib
import os
from dataclasses import replace
from pathlib import Path

import pytest
from tests.conftest import running_as_root, symlink_or_skip
from tests.runtime.test_image_identity import _hex, _img

from booley.config.sandbox import project_image_name_for_identity


def test_schema_v1_canonical_input_hash_determinism_and_sensitivity(tmp_path: Path) -> None:
    from booley.runtime.images import image_contract as c

    ctx = tmp_path / "ctx"
    (ctx / "sub").mkdir(parents=True)
    (ctx / "Dockerfile").write_bytes(b"FROM scratch\n")
    (ctx / "sub" / "a.txt").write_bytes(b"alpha\n")
    digests = c.collect_context_digests(ctx, overrides={"gen/req.txt": b"pytest==9\n"})
    assert digests["Dockerfile"] == hashlib.sha256(b"FROM scratch\n").hexdigest()
    assert digests["gen/req.txt"] == hashlib.sha256(b"pytest==9\n").hexdigest()

    base = c.LayerInputs(
        c.ImageLayer.PROJECT_OVERLAY,
        c.SandboxFlavor.STANDARD,
        digests["Dockerfile"],
        {"sub/a.txt": digests["sub/a.txt"], "Dockerfile": digests["Dockerfile"]},
        {"B": "2", "A": "1"},
        "final",
        "linux/amd64",
        _img("1"),
        {"p2": "v2", "p1": "v1"},
        _hex("2"),
        _hex("3"),
    )
    reordered = replace(
        base,
        context_file_digests={
            "Dockerfile": digests["Dockerfile"],
            "sub/a.txt": digests["sub/a.txt"],
        },
        build_args={"A": "1", "B": "2"},
        tooling_pins={"p1": "v1", "p2": "v2"},
    )
    h0 = c.compute_input_hash(base)
    assert len(h0) == 64 and c.compute_input_hash(reordered) == h0
    raw_args = {"A": "1"}
    frozen_in = replace(base, build_args=raw_args)
    h_frozen = c.compute_input_hash(frozen_in)
    raw_args["A"] = "mutated"
    assert c.compute_input_hash(frozen_in) == h_frozen
    mutations = (
        {"dockerfile_sha256": _hex("9")},
        {"context_file_digests": {"Dockerfile": digests["Dockerfile"], "sub/a.txt": _hex("8")}},
        {"build_args": {"A": "1", "B": "3"}},
        {"target": "other"},
        {"platform": "linux/arm64"},
        {"parent_id": _img("9")},
        {"tooling_pins": {"p1": "v1", "p2": "v3"}},
        {"wheel_source_fingerprint": _hex("4")},
        {"requirements_sha256": _hex("5")},
    )
    for patch in mutations:
        assert c.compute_input_hash(replace(base, **patch)) != h0

    with pytest.raises(c.ImageContractError):
        c.collect_context_digests(tmp_path / "missing")
    with pytest.raises(c.ImageContractError, match="not a directory"):
        c.collect_context_digests(ctx / "Dockerfile")
    if os.name == "posix" and not running_as_root():
        locked = ctx / "locked"
        locked.mkdir()
        (locked / "secret.txt").write_bytes(b"hidden\n")
        locked.chmod(0o000)
        try:
            with pytest.raises(c.ImageContractError, match="I/O error"):
                c.collect_context_digests(ctx)
        finally:
            locked.chmod(0o700)
    for bad_key in (".", "..", "./Dockerfile", "sub/./file", "a//b", "/abs", r"a\b", "dir/"):
        with pytest.raises(c.ImageContractError):
            c.collect_context_digests(ctx, overrides={bad_key: b"x"})
        with pytest.raises(c.ImageContractError):
            c.compute_input_hash(replace(base, context_file_digests={bad_key: _hex("1")}))


def test_collect_context_digests_rejects_symlinks(tmp_path: Path) -> None:
    from booley.runtime.images import image_contract as c

    ctx, outside, real_dir = tmp_path / "ctx", tmp_path / "outside.txt", tmp_path / "real"
    ctx.mkdir()
    real_dir.mkdir()
    outside.write_bytes(b"secret\n")
    symlink_or_skip(ctx / "link.txt", outside)
    with pytest.raises(c.ImageContractError, match="symlink"):
        c.collect_context_digests(ctx)
    symlink_or_skip(tmp_path / "root_link", real_dir, target_is_directory=True)
    with pytest.raises(c.ImageContractError, match="symlink"):
        c.collect_context_digests(tmp_path / "root_link")


def test_schema_v1_flavors_and_build_paths() -> None:
    from booley.runtime.images import image_contract as c

    L, F = c.ImageLayer, c.SandboxFlavor
    rb = c.LayerInputs(L.RUNTIME_BASE, F.STANDARD, _hex("1"))
    assert c.LABEL_IMAGE_PARENT_ID not in c.build_contract_labels(rb)
    ss = c.LayerInputs(L.STANDARD_SUBSTRATE, F.STANDARD, _hex("2"), parent_id=_img("1"))
    ps = c.LayerInputs(
        L.PROJECT_SUBSTRATE,
        F.STANDARD,
        _hex("3"),
        parent_id=_img("2"),
        requirements_sha256=_hex("a"),
    )
    wo = c.LayerInputs(
        L.WHEEL_OVERLAY,
        F.STANDARD,
        _hex("4"),
        parent_id=_img("3"),
        wheel_source_fingerprint=_hex("b"),
    )
    po = c.LayerInputs(L.PROJECT_OVERLAY, F.STANDARD, _hex("5"), parent_id=_img("4"))
    assert all(len(c.compute_input_hash(x)) == 64 for x in (rb, ss, ps, wo, po))

    with pytest.raises(c.ImageContractError):
        c.compute_input_hash(replace(ps, wheel_source_fingerprint=_hex("b")))
    with pytest.raises(c.ImageContractError):
        c.compute_input_hash(replace(wo, requirements_sha256=_hex("a")))

    rv_pub = c.LayerInputs(
        L.RISCV_SUBSTRATE,
        F.RISCV,
        _hex("6"),
        parent_id=_img("2"),
        tooling_pins={"riscv-tooling": f"ghcr.io/boldaxolotl/booley-sandbox-base@{_img('7')}"},
    )
    rv_loc = c.LayerInputs(L.RISCV_SUBSTRATE, F.RISCV, _hex("6"), parent_id=_img("2"))
    assert c.compute_input_hash(rv_pub) != c.compute_input_hash(rv_loc)
    with pytest.raises(c.ImageContractError):
        c.compute_input_hash(
            c.LayerInputs(L.RISCV_SUBSTRATE, F.STANDARD, _hex("6"), parent_id=_img("2"))
        )

    for flv, repo in (
        (F.STANDARD, f"ghcr.io/boldaxolotl/booley-sandbox@{_img('8')}"),
        (F.RISCV, f"ghcr.io/boldaxolotl/booley-sandbox-riscv@{_img('9')}"),
    ):
        rel = c.LayerInputs(
            L.PROJECT_OVERLAY, flv, _hex("5"), parent_id=repo, requirements_sha256=_hex("a")
        )
        assert c.build_contract_labels(rel)[c.LABEL_IMAGE_PARENT_ID] == repo

    proj_id = "/work/demo"
    for name in (
        None,
        "",
        "booley-sandbox",
        "booley-sandbox-riscv",
        project_image_name_for_identity(proj_id),
    ):
        assert (
            c.classify_configured_image(name, project_identity=proj_id) is c.OwnershipKind.MANAGED
        )
    assert (
        c.classify_configured_image("ghcr.io/acme/rtl-env:2026", project_identity=proj_id)
        is c.OwnershipKind.EXTERNAL
    )


def test_read_iidfile_rejects_missing_or_malformed_ids(tmp_path: Path) -> None:
    from booley.runtime.images import image_contract as c

    iidfile = tmp_path / "staged.iid"
    with pytest.raises(c.ImageContractError):
        c.read_iidfile(iidfile)
    for bad_bytes in (b"not-an-id\n", b"\xff\xfe"):
        iidfile.write_bytes(bad_bytes)
        with pytest.raises(c.ImageContractError):
            c.read_iidfile(iidfile)
    iidfile.write_bytes(f"{_img('2')}\n".encode())
    assert c.read_iidfile(iidfile) == _img("2")


def _run_image_contract_cli(repo: Path, *extra: str) -> tuple[int, str, str]:
    import sys

    from tests.subprocess_budget import run_bounded_child

    res = run_bounded_child(
        [
            sys.executable,
            "-S",
            "-m",
            "booley.runtime.images.image_contract",
            "--repo",
            str(repo),
            *extra,
        ],
        env=dict(os.environ, PYTHONPATH=str(repo / "src")),
        check=False,
    )
    return res.returncode, res.stdout.strip(), res.stderr.strip()


def _assert_repo_symlink_rejections(tmp_path: Path) -> None:
    from booley.runtime.images import image_contract as c

    if os.name == "nt":
        return
    sym_repo = tmp_path / "sym-repo"
    (sym_repo / "src/booley/data/docker").mkdir(parents=True)
    (sym_repo / "src/booley/data/edalize").mkdir(parents=True)
    (sym_repo / "src/booley/data/edalize/verible.py").write_bytes(b"pass\n")
    target = tmp_path / "outside.dockerfile"
    target.write_bytes(b"FROM scratch\n")
    (sym_repo / "src/booley/data/docker/Dockerfile.substrate").symlink_to(target)
    with pytest.raises(c.ImageContractError):
        c.repo_layer_inputs(sym_repo, c.ImageLayer.STANDARD_SUBSTRATE, parent_id=_img("a"))
    dir_repo = tmp_path / "dir-sym-repo"
    (dir_repo / "real-docker").mkdir(parents=True)
    (dir_repo / "real-docker/Dockerfile.substrate").write_bytes(b"FROM scratch\n")
    (dir_repo / "src/booley/data").mkdir(parents=True)
    (dir_repo / "src/booley/data/docker").symlink_to(dir_repo / "real-docker")
    (dir_repo / "src/booley/data/edalize").mkdir(parents=True)
    (dir_repo / "src/booley/data/edalize/verible.py").write_bytes(b"pass\n")
    with pytest.raises(c.ImageContractError):
        c.repo_layer_inputs(dir_repo, c.ImageLayer.STANDARD_SUBSTRATE, parent_id=_img("a"))


def test_repo_layer_inputs_and_cli_contract(tmp_path: Path) -> None:
    from booley.runtime.images import docker_base_contract
    from booley.runtime.images import image_contract as c

    repo = Path(__file__).resolve().parents[2]
    base_inputs = c.repo_layer_inputs(repo, c.ImageLayer.RUNTIME_BASE)
    assert base_inputs.flavor is c.SandboxFlavor.STANDARD and base_inputs.parent_id is None
    assert base_inputs.build_args == {} and base_inputs.tooling_pins == {}
    assert "src/booley/data/docker/Dockerfile.base" not in base_inputs.context_file_digests
    expected_pyproject = hashlib.sha256(
        docker_base_contract.contract_contents(
            "pyproject.toml", (repo / "pyproject.toml").read_bytes()
        )
    ).hexdigest()
    assert base_inputs.context_file_digests["pyproject.toml"] == expected_pyproject

    std_inputs = c.repo_layer_inputs(repo, c.ImageLayer.STANDARD_SUBSTRATE, parent_id=_img("a"))
    assert "src/booley/data/edalize/verible.py" in std_inputs.context_file_digests

    pin = f"ghcr.io/boldaxolotl/booley-sandbox-base@{_img('c')}"
    riscv_local = c.repo_layer_inputs(repo, c.ImageLayer.RISCV_SUBSTRATE, parent_id=_img("b"))
    riscv_pinned = c.repo_layer_inputs(
        repo,
        c.ImageLayer.RISCV_SUBSTRATE,
        parent_id=_img("b"),
        tooling_pins={"riscv-tooling": pin},
    )
    assert riscv_local.flavor is c.SandboxFlavor.RISCV and riscv_local.context_file_digests == {}
    assert c.compute_input_hash(riscv_local) != c.compute_input_hash(riscv_pinned)

    wheel_inputs = c.repo_layer_inputs(
        repo,
        c.ImageLayer.WHEEL_OVERLAY,
        flavor=c.SandboxFlavor.RISCV,
        parent_id=_img("d"),
        wheel_source_fingerprint="f" * 64,
    )
    assert ".github/scripts/validate_installed_artifact.py" in wheel_inputs.context_file_digests
    assert "crates/bwave/Cargo.toml" in wheel_inputs.context_file_digests

    for bad_call in (
        lambda: c.repo_layer_inputs(repo, c.ImageLayer.PROJECT_SUBSTRATE, parent_id=_img("a")),
        lambda: c.repo_layer_inputs(repo, c.ImageLayer.RUNTIME_BASE, parent_id=_img("a")),
        lambda: c.repo_layer_inputs(
            repo, c.ImageLayer.STANDARD_SUBSTRATE, parent_id=_img("a"), tooling_pins={"k": pin}
        ),
        lambda: c.repo_layer_inputs(
            repo,
            c.ImageLayer.RISCV_SUBSTRATE,
            parent_id=_img("b"),
            tooling_pins={"riscv-tooling": f"docker-image://{pin}"},
        ),
        lambda: c.repo_layer_inputs(
            repo,
            c.ImageLayer.RISCV_SUBSTRATE,
            parent_id=_img("b"),
            tooling_pins={"riscv_tooling": pin},
        ),
        lambda: c.repo_layer_inputs(tmp_path / "missing-repo", c.ImageLayer.RUNTIME_BASE),
    ):
        with pytest.raises(c.ImageContractError):
            bad_call()

    _assert_repo_symlink_rejections(tmp_path)

    rc, out, err = _run_image_contract_cli(repo, "--layer", "runtime-base")
    assert rc == 0 and out == c.compute_input_hash(base_inputs), err
    rc, out, err = _run_image_contract_cli(
        repo,
        "--layer",
        "riscv-substrate",
        "--parent-id",
        _img("b"),
        "--tooling-pin",
        f"riscv-tooling={pin}",
    )
    assert rc == 0 and out == c.compute_input_hash(riscv_pinned), err
    rc, _, err = _run_image_contract_cli(
        repo,
        "--layer",
        "riscv-substrate",
        "--parent-id",
        _img("b"),
        "--tooling-pin",
        f"riscv-tooling={pin}",
        "--tooling-pin",
        f"riscv-tooling={pin}",
    )
    assert rc == 2 and err
