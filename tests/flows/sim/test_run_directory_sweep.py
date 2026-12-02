"""The run-directory sweep's entry checks, which run on a Windows host too."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.flows.sim.record import run_directory_sweep as sweep_module


def _invocation(root: Path, reports: Path) -> Path:
    invocation = reports / "sim/2"
    invocation.mkdir(parents=True)
    return invocation


def test_sweep_logs_when_the_checkout_data_cannot_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    invocation = _invocation(tmp_path, tmp_path / ".booley/flow-reports")

    def fail(*_args: object, **_kwargs: object) -> Path:
        raise OSError("unreadable")

    monkeypatch.setattr(sweep_module, "resolve_checkout_booley_dir", fail)  # boundary: disk read
    with caplog.at_level("WARNING"):
        sweep_module.sweep_dead_run_directories(invocation, tmp_path)

    assert "unreadable" in caplog.text


def test_sweep_ignores_a_custom_report_root(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    invocation = _invocation(tmp_path, tmp_path / "reports")
    (invocation.parent / "1/targets").mkdir(parents=True)

    with caplog.at_level("WARNING"):
        sweep_module.sweep_dead_run_directories(invocation, tmp_path)

    assert not caplog.text
