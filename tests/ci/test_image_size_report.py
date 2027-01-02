from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from tests.fake_docker_executable import install_fake_docker

SCRIPT = Path(__file__).parents[2] / ".github/scripts/image_size_report.py"
BASELINE = Path(__file__).parents[2] / ".github/evidence/docker-image-baseline-0.2.10-amd64.json"
LIMITS = Path(__file__).parents[2] / ".github/contracts/image-size-limits.toml"
SPEC = importlib.util.spec_from_file_location("image_size_report", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
image_size_report = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = image_size_report
SPEC.loader.exec_module(image_size_report)


def _measurement(
    reference: str, local_size: int, registry_layers: list[tuple[str, int]] | None
) -> object:
    registry = (
        image_size_report.RegistryMeasurement(
            "sha256:manifest",
            tuple(
                image_size_report.LayerMeasurement(digest, size)
                for digest, size in registry_layers
            ),
        )
        if registry_layers is not None
        else None
    )
    return image_size_report.ImageMeasurement(
        reference=reference,
        image_id="sha256:image",
        os="linux",
        architecture="amd64",
        runtime_user="agent",
        repository_digests=(),
        docker_local_size_bytes=local_size,
        rootfs_diff_ids=("sha256:diff",),
        history_layer_bytes=(40, 60),
        merged_visible_filesystem_bytes=90,
        largest_directories=(image_size_report.DirectoryMeasurement("/usr", 50),),
        registry=registry,
    )


def _verbose(architecture: str, wrapper: str, layers: list[tuple[str, int]]) -> dict:
    """One entry of ``docker manifest inspect --verbose``."""
    platform = {"os": "linux", "architecture": architecture}
    return {
        "Descriptor": {"digest": f"sha256:{architecture}", "platform": platform},
        wrapper: {"layers": [{"digest": digest, "size": size} for digest, size in layers]},
    }


def _inspected(user: str | None) -> str:
    document = {"Id": "sha256:image", "Os": "linux", "Architecture": "amd64", "Size": _LOCAL_SIZE}
    document["Config"] = {} if user is None else {"User": user}
    document["RepoDigests"] = ["example@sha256:manifest"]
    document["RootFS"] = {"Layers": ["sha256:one", "sha256:two"]}
    return json.dumps([document])


_LOCAL_SIZE = 5_000_000_000
_SANDBOX = "ghcr.io/example/sandbox@sha256:amd64"
_INDEX = "ghcr.io/example/riscv@sha256:index"
_CHILD = "ghcr.io/example/riscv@sha256:runtime"
_PLAIN = "ghcr.io/example/plain@sha256:plain"
_AMD64 = {"os": "linux", "architecture": "amd64"}
_SERVER = {"Version": "29.1", "Components": [{"Name": "containerd", "Version": "v2.3"}]}
_ENGINE = {
    "version --format": json.dumps({"Client": {"Version": "29.0"}, "Server": _SERVER}),
    "info": json.dumps({"Driver": "overlayfs", "DriverStatus": [["driver-type", "containerd"]]}),
    "buildx version": "github.com/docker/buildx v0.36 deadbeef\n",
    "buildx inspect": "Nodes:\nBuildKit version: v0.32.2\n",
}


_SANDBOX_LAYERS = [("sha256:base", 10), ("sha256:base", 10), ("sha256:app", 20)]
# Registry answers: a verbose list, an OCI index with a bare child manifest, a wrapped entry.
_MANIFESTS = {
    _SANDBOX: [
        _verbose("arm64", "OCIManifest", [("sha256:arm", 30)]),
        _verbose("amd64", "OCIManifest", _SANDBOX_LAYERS),
    ],
    _INDEX: {"manifests": [{"digest": "sha256:runtime", "platform": _AMD64}]},
    _CHILD: {"layers": [{"digest": "sha256:riscv", "size": 42}]},
    _PLAIN: _verbose("amd64", "SchemaV2Manifest", [("sha256:plain", 7)]),
}


def _engine_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    replies = {words: (0, text) for words, text in _ENGINE.items()}
    replies |= {
        f"manifest inspect {reference}": (0, json.dumps(document))
        for reference, document in _MANIFESTS.items()
    }
    replies |= {
        "image inspect": (0, _inspected("agent")),
        "image inspect root-empty": (0, _inspected("")),
        "image inspect root-unset": (0, _inspected(None)),
        "history --no-trunc --human=false --format {{json .}}": (
            0,
            '{"Size":"100"}\n{"Size":"23"}',
        ),
        "run --entrypoint sh": (0, "25\t/usr/bin\n100\t/\n60\t/usr\n30\t/opt"),
    }
    install_fake_docker(tmp_path / "bin", monkeypatch, replies)


def test_main_reports_measured_registry_runtime_and_local_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _engine_docker(tmp_path, monkeypatch)
    report_path, summary = tmp_path / "report.json", tmp_path / "summary.md"
    arguments = ["--registry-image", f"sandbox={_SANDBOX}", "--registry-image", f"riscv={_INDEX}"]
    arguments += ["--registry-image", f"plain={_PLAIN}"]
    arguments += ["--runtime-image", "proxy=proxy-image", "--limits", str(LIMITS)]
    arguments += ["--local-image", "root-empty=root-empty"]
    arguments += ["--local-image", "root-unset=root-unset"]
    arguments += ["--json", str(report_path), "--markdown", str(summary)]
    monkeypatch.setattr(sys, "argv", ["image_size_report.py", *arguments])

    assert image_size_report.main() == 0

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    rows = payload["images"]
    registry = rows["sandbox"]["registry"]
    assert [layer["digest"] for layer in registry["layers"]] == [
        "sha256:base",
        "sha256:base",
        "sha256:app",
    ]
    assert registry["platform_manifest_digest"] == "sha256:amd64"
    assert (registry["compressed_layer_count"], registry["unique_compressed_blob_count"]) == (3, 2)
    assert rows["riscv"]["registry"]["platform_manifest_digest"] == "sha256:runtime"
    assert rows["riscv"]["registry"]["layers"] == [{"digest": "sha256:riscv", "bytes": 42}]
    assert rows["plain"]["registry"]["layers"] == [{"digest": "sha256:plain", "bytes": 7}]
    sandbox = rows["sandbox"]
    assert sandbox["docker_local_size_bytes"] == _LOCAL_SIZE
    assert sandbox["history_layer_bytes"] == [100, 23]
    assert sandbox["rootfs_diff_ids"] == ["sha256:one", "sha256:two"]
    assert sandbox["repository_digests"] == ["example@sha256:manifest"]
    assert sandbox["merged_visible_filesystem_bytes"] == 100
    assert [(row["path"], row["bytes"]) for row in sandbox["largest_directories"]] == [
        ("/usr", 60),
        ("/opt", 30),
        ("/usr/bin", 25),
    ]
    for name in ("root-empty", "root-unset"):
        local = rows[name]
        assert (local["runtime_user"], local["registry"]) == ("", None)
        assert local["merged_visible_filesystem_bytes"] is None
    assert payload["environment"] == {
        "docker_client_version": "29.0",
        "docker_server_version": "29.1",
        "containerd_version": "v2.3",
        "buildx_version": "github.com/docker/buildx v0.36 deadbeef",
        "buildkit_versions": ["v0.32.2"],
        "storage_driver": "overlayfs",
        "storage_driver_status": [["driver-type", "containerd"]],
    }
    assert payload["size_limits"]["passed"] is True
    row = "| sandbox | 0.00 GB / 0.00 GiB | 5.00 GB / 4.66 GiB |"
    assert row in summary.read_text(encoding="utf-8")


def test_report_rejects_conflicting_layer_sizes() -> None:
    layers = [("sha256:same", 10), ("sha256:same", 11)]

    with pytest.raises(ValueError, match="conflicting sizes"):
        image_size_report.report({"sandbox": _measurement("base", 100, layers)})


def test_report_keeps_metrics_distinct_and_deduplicates_registry_layers() -> None:
    shared = ("sha256:shared", 10)
    payload = image_size_report.report(
        {
            "sandbox": _measurement("base", 100, [shared, shared, ("sha256:base", 20)]),
            "riscv": _measurement("riscv", 180, [shared, ("sha256:riscv", 30)]),
            "proxy": _measurement("proxy", 5, None),
        },
        environment={"storage_driver": "overlayfs"},
        measured_at="2026-09-02T00:00:00Z",
    )

    assert payload["registry_set"] == {
        "unique_compressed_layer_bytes": 60,
        "unique_compressed_layer_count": 3,
        "riscv_incremental_compressed_layer_bytes": 30,
    }
    registry = payload["images"]["sandbox"]["registry"]
    assert (registry["compressed_layer_bytes"], registry["compressed_layer_count"]) == (40, 3)
    assert registry["unique_compressed_blob_bytes"] == 30
    assert registry["unique_compressed_blob_count"] == 2
    assert len(registry["layers"]) == 3
    assert payload["images"]["proxy"]["registry"] is None
    assert payload["images"]["sandbox"]["docker_local_size_bytes"] == 100
    assert payload["images"]["sandbox"]["unpacked_layer_history_bytes"] == 100
    assert payload["images"]["sandbox"]["merged_visible_filesystem_bytes"] == 90
    rendered = image_size_report.markdown(payload)
    assert "Registry layers" in rendered
    assert "must not be added" in rendered


def test_size_limits_cover_local_and_registry_storage_views() -> None:
    payload = image_size_report.report(
        {
            "sandbox": _measurement("base", 100, [("sha256:base", 20)]),
            "riscv": _measurement("riscv", 180, [("sha256:riscv", 30)]),
        }
    )
    limits = {
        "sandbox": {
            "unpacked_layer_history_bytes": 100,
            "merged_visible_filesystem_bytes": 90,
            "registry_compressed_layer_bytes": 20,
        },
        "riscv": {
            "unpacked_layer_history_bytes": 80,
            "merged_visible_filesystem_bytes": 70,
            "registry_compressed_layer_bytes": 10,
        },
    }

    errors = image_size_report.apply_size_limits(payload, limits)

    assert errors == [
        "riscv unpacked_layer_history_bytes is 20 bytes over its 80-byte ceiling",
        "riscv merged_visible_filesystem_bytes is 20 bytes over its 70-byte ceiling",
        "riscv registry_compressed_layer_bytes is 20 bytes over its 10-byte ceiling",
    ]
    assert payload["size_limits"]["passed"] is False
    assert payload["size_limits"]["images"]["sandbox"]["merged_visible_filesystem_bytes"] == {
        "actual_bytes": 90,
        "max_bytes": 90,
        "passed": True,
    }
    with pytest.raises(ValueError, match="unsupported size metric"):
        image_size_report.apply_size_limits(payload, {"sandbox": {"docker_local_size_bytes": 100}})


def test_size_limits_fail_closed_when_a_named_image_is_not_measured() -> None:
    payload = image_size_report.report({"sandbox": _measurement("base", 100, None)})

    errors = image_size_report.apply_size_limits(
        payload, {"riscv": {"unpacked_layer_history_bytes": 200}}
    )

    assert errors == ["size-limited image was not measured: riscv"]


def test_runtime_measurement_skips_registry_only_limit() -> None:
    payload = image_size_report.report({"sandbox": _measurement("base", 100, None)})

    errors = image_size_report.apply_size_limits(
        payload,
        {"sandbox": {"unpacked_layer_history_bytes": 100, "registry_compressed_layer_bytes": 1}},
    )

    assert errors == []
    assert (
        payload["size_limits"]["images"]["sandbox"]["registry_compressed_layer_bytes"]["status"]
        == "not-measured"
    )


def test_committed_size_limits_bound_both_runtime_images_below_baseline() -> None:
    # `_load_size_limits`: `main` reaches the committed values only in a report on measured images
    limits = image_size_report._load_size_limits(LIMITS)
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))

    assert set(limits) == {"sandbox", "riscv"}
    for name, image_limits in limits.items():
        assert set(image_limits) == {
            "registry_compressed_layer_bytes",
            "unpacked_layer_history_bytes",
            "merged_visible_filesystem_bytes",
        }
        baseline_image = baseline["images"][name]
        assert (
            image_limits["registry_compressed_layer_bytes"]
            < baseline_image["registry"]["compressed_layer_bytes"]
        )
        for metric in ("unpacked_layer_history_bytes", "merged_visible_filesystem_bytes"):
            assert image_limits[metric] < baseline_image[metric]


def test_size_limits_can_select_one_image_variant() -> None:
    limits = {
        "sandbox": {"merged_visible_filesystem_bytes": 10},
        "riscv": {"merged_visible_filesystem_bytes": 20},
    }

    assert image_size_report.select_limits(limits, ["sandbox"]) == {
        "sandbox": {"merged_visible_filesystem_bytes": 10}
    }

    with pytest.raises(ValueError, match="unknown size-limit image"):
        image_size_report.select_limits(limits, ["missing"])


def test_committed_baseline_preserves_exact_bytes_and_environment() -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    sandbox = baseline["images"]["sandbox"]
    riscv = baseline["images"]["riscv"]

    assert baseline["schema"] == 1
    assert baseline["measured_at"].endswith("Z")
    assert baseline["environment"]["containerd_version"]
    assert baseline["environment"]["buildkit_versions"]
    assert baseline["environment"]["storage_driver_status"]
    assert sandbox["registry"]["compressed_layer_bytes"] == 4_327_757_023
    assert sandbox["registry"]["unique_compressed_blob_bytes"] == 4_327_756_927
    assert sandbox["docker_local_size_bytes"] == 4_327_809_677
    assert sandbox["unpacked_layer_history_bytes"] == 10_344_845_312
    assert sandbox["merged_visible_filesystem_bytes"] == 9_663_725_568
    assert riscv["registry"]["compressed_layer_bytes"] == 5_533_441_890
    assert riscv["registry"]["unique_compressed_blob_bytes"] == 5_533_441_730
    assert riscv["merged_visible_filesystem_bytes"] == 13_169_491_968
