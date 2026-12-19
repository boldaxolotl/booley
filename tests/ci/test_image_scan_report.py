"""Contracts for ``.github/scripts/image_scan_report.py`` on synthetic reports (#7052)."""

from __future__ import annotations

import functools
import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / ".github/scripts"))

_IMAGE = "registry.invalid/sandbox@sha256:" + "0" * 64


@functools.cache
def _script() -> Any:
    """Load the script on first use so a missing script fails the test body."""
    return importlib.import_module("image_scan_report")


def _run(tmp_path: Path, report: dict[str, Any]) -> int:
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return _script().main(["--flavor", "standard", str(path)])


def _report(*findings: tuple[str, str]) -> dict[str, Any]:
    vulnerabilities = [
        {"VulnerabilityID": f"SYNTH-{number}", "Severity": severity, "Status": status}
        for number, (severity, status) in enumerate(findings)
    ]
    result = {"Packages": [{"Name": "synthetic"}], "Vulnerabilities": vulnerabilities}
    return {"ArtifactName": _IMAGE, "Results": [result]}


def test_summary_counts_findings_by_severity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = _report(
        ("CRITICAL", "affected"),
        ("CRITICAL", "affected"),
        ("HIGH", "will_not_fix"),
        ("MEDIUM", "fixed"),
        ("LOW", "affected"),
    )

    assert _run(tmp_path, report) == 0

    summary = capsys.readouterr().out
    assert "standard" in summary
    assert _IMAGE in summary
    assert "SYNTH" not in summary
    for row in ("CRITICAL | 2 | 0", "HIGH | 1 | 0", "MEDIUM | 1 | 1", "LOW | 1 | 0"):
        assert f"| {row} |" in summary
    assert "| UNKNOWN | 0 | 0 |" in summary


@pytest.mark.parametrize(
    ("severity", "status", "code"),
    [
        ("HIGH", "fixed", 1),
        ("CRITICAL", "fixed", 1),
        ("CRITICAL", "affected", 0),
        ("HIGH", "will_not_fix", 0),
        ("MEDIUM", "fixed", 0),
    ],
)
def test_verdict_fails_only_on_high_or_critical_with_a_fix(
    severity: str, status: str, code: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, _report((severity, status))) == code

    error = capsys.readouterr().err
    assert ("standard: 1 High/Critical findings have a fix" in error) == bool(code)


@pytest.mark.parametrize(
    ("report", "code", "message"),
    [
        pytest.param(
            {"ArtifactName": _IMAGE, "Results": [{"Target": "empty"}]},
            1,
            f"{_IMAGE} scanned no packages",
            id="no-packages",
        ),
        pytest.param({"ArtifactName": _IMAGE}, 2, "standard: unusable report", id="no-results"),
        pytest.param(
            _report(("SEVERE", "fixed")), 2, "standard: unusable report", id="unknown-severity"
        ),
        pytest.param(
            {"ArtifactName": _IMAGE, "Results": [{"Packages": True}]},
            2,
            "standard: unusable report",
            id="packages-not-a-list",
        ),
    ],
)
def test_unusable_report_fails_and_names_the_image(
    report: dict[str, Any],
    code: int,
    message: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(tmp_path, report) == code

    assert message in capsys.readouterr().err
