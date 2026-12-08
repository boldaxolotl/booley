from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from tests.fake_docker_executable import install_fake_docker

SCRIPT = Path(__file__).parents[2] / ".github/scripts/image_runtime_resources.py"
SPEC = importlib.util.spec_from_file_location("image_runtime_resources", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
image_runtime_resources = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = image_runtime_resources
SPEC.loader.exec_module(image_runtime_resources)


def test_parse_max_rss_kib_reads_gnu_time_output() -> None:
    output = """
Command being timed: "python3"
Maximum resident set size (kbytes): 12345
Exit status: 0
"""

    assert image_runtime_resources.parse_max_rss_kib(output) == 12_345


def test_parse_max_rss_kib_rejects_missing_or_ambiguous_output() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        image_runtime_resources.parse_max_rss_kib("no measurement")
    with pytest.raises(ValueError, match="exactly one"):
        image_runtime_resources.parse_max_rss_kib(
            "Maximum resident set size (kbytes): 1\nMaximum resident set size (kbytes): 2\n"
        )


def test_summarize_startup_keeps_every_sample_and_median() -> None:
    assert image_runtime_resources.summarize_startup([30.0, 10.0, 20.0]) == {
        "samples_ms": [30.0, 10.0, 20.0],
        "first_ms": 30.0,
        "median_ms": 20.0,
        "max_ms": 30.0,
    }


def test_main_records_startup_and_peak_rss_per_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = {"image inspect": (0, "sha256:local-image")}
    docker = install_fake_docker(tmp_path / "bin", monkeypatch, replies)
    rss = "Maximum resident set size (kbytes): 2048\n"
    docker.answer("--entrypoint /usr/bin/time", stderr=rss)
    report_path, summary = tmp_path / "report.json", tmp_path / "summary.md"
    arguments = ["--image", "sandbox=sandbox:ref", "--image", "riscv=riscv:ref", "--runs", "2"]
    arguments += ["--candidate-sha", "c", "--json", str(report_path), "--markdown", str(summary)]
    monkeypatch.setattr(sys, "argv", ["image_runtime_resources.py", *arguments])

    assert image_runtime_resources.main() == 0

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["candidate_sha"] == "c"
    assert payload["checks"] == [
        {"id": "runtime-resources.sandbox", "status": "pass"},
        {"id": "runtime-resources.riscv", "status": "pass"},
    ]
    for name, image in payload["images"].items():
        assert image["image_id"] == "sha256:local-image"
        assert len(image["cold_container_start"]["samples_ms"]) == 2
        assert ("spike_diagnostics" in image["peak_rss_kib"]) is (name == "riscv")
        assert image["max_representative_peak_rss_kib"] == 2048
    assert "2.00 MiB" in summary.read_text(encoding="utf-8")

    # A repeated name must fail before it measures anything twice under one key.
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--image", "sandbox=second"])
    with pytest.raises(ValueError, match="duplicate image name: sandbox"):
        image_runtime_resources.main()
