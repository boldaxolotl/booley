"""Where each Test Run's log and waveform are on disk (issue #2758).

A Simulation Record keeps a Test Run's evidence under its work item's accepted attempt:
``work-items/<NNNN>-<digest>/attempts/<NNNN>-<attempt id>/``. The names there
say nothing about the Test Run, so reports and tools ask this module instead
of searching. The accepted attempt is the one the outcome consumed:
each entry in ``consumed_results`` carries the accepted attempt's identity,
evidence references, and diagnostics from the ``simulation.json`` checkpoint.

Every lookup is read-only presentation: a record that is missing, unreadable or
malformed yields no files rather than an error, so a report never fails a run.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from booley.flows.run_log import RUN_LOG_NAME
from booley.flows.sim.record_layout import RECORD_DIRECTORY

from .codec import SimulationRecordIntegrityError, validate_relative_path
from .observation import SimulationRecordObservation
from .record_paths import attempt_directory_name, work_item_directory_name

__all__ = ["TestRunFiles", "simulation_record_test_run_files"]

#: Evidence kind of a Simulation Record work item's simulator log. A Simulation Record's
#: execution has no artifact root, so it records only the live log, never a
#: ``run_log`` archive.
LOG_KIND = "live_run_log"

#: Evidence kind of the waveform a ``--trace`` run captured.
TRACE_KIND = "trace"

#: Diagnostic code of a ``bwave build`` warning from converting that waveform.
TRACE_WARNING_CODE = "trace_conversion"

#: Diagnostic code of a reported trace artifact rejected by validation.
TRACE_VALIDATION_CODE = "trace_validation"


@dataclass(frozen=True, slots=True)
class TestRunFiles:
    """One Test Run's evidence files; ``None`` where the file does not exist."""

    # Not a pytest class, although its name starts with ``Test``.
    __test__ = False

    log: Path | None
    trace: Path | None
    trace_warnings: tuple[str, ...] = ()

    def relative_to(self, base: Path) -> dict[str, str | None]:
        """The ``log`` and ``trace`` keys of a report row: POSIX paths from *base*, or ``None``."""
        return {"log": _relative(self.log, base), "trace": _relative(self.trace, base)}


_NO_FILES = TestRunFiles(None, None)


def simulation_record_test_run_files(
    target_root: Path,
    observations: Sequence[SimulationRecordObservation],
    consumed_results: Sequence[Mapping[str, object]],
) -> tuple[TestRunFiles, ...]:
    """The files of each of *observations*, in their order.

    The Test Runs of one Cocotb batch share its work item, so they share its
    log and waveform. A work item without a consumed result (it never ran, or
    the record was interrupted) has no files.
    """
    by_work_item: dict[str, TestRunFiles] = {}
    for item in consumed_results:
        if isinstance(wid := item.get("work_item_id"), str):
            by_work_item[wid] = _work_item_files(target_root, item)
    return tuple(by_work_item.get(item.work_item_id, _NO_FILES) for item in observations)


def _relative(path: Path | None, base: Path) -> str | None:
    """*path* as POSIX text relative to the directory *base*, so a copied run keeps it valid."""
    return None if path is None else Path(os.path.relpath(path, base)).as_posix()


def _work_item_files(target_root: Path, item: Mapping[str, object]) -> TestRunFiles:
    """The log, waveform, and trace warnings for one consumed result."""
    try:
        attempt = (
            target_root
            / RECORD_DIRECTORY
            / "work-items"
            / work_item_directory_name(cast(str, item["work_item_id"]))
            / "attempts"
            / attempt_directory_name(
                cast(int, item["attempt_ordinal"]), cast(str, item["attempt_id"])
            )
        )
        evidence = item["evidence"]
        diagnostics = item["diagnostics"]
        if (
            not isinstance(evidence, Sequence)
            or isinstance(evidence, str | bytes)
            or not isinstance(diagnostics, Sequence)
            or isinstance(diagnostics, str | bytes)
        ):
            return _NO_FILES
        warnings = _trace_warnings(diagnostics)
        return TestRunFiles(
            _evidence_file(attempt, evidence, LOG_KIND) or _coverage_run_log(attempt, evidence),
            _evidence_file(attempt, evidence, TRACE_KIND),
            warnings,
        )
    except (OSError, KeyError, TypeError, ValueError, SimulationRecordIntegrityError):
        return _NO_FILES


def _trace_warnings(diagnostics: Sequence[object]) -> tuple[str, ...]:
    warnings: list[str] = []
    for entry in diagnostics:
        if not isinstance(entry, Mapping):
            raise TypeError("diagnostic entry must be a mapping")
        if entry.get("code") in (TRACE_WARNING_CODE, TRACE_VALIDATION_CODE):
            message = entry["message"]
            if not isinstance(message, str):
                raise TypeError("trace warning message must be a string")
            warnings.append(message)
    return tuple(warnings)


def _evidence_file(attempt: Path, evidence: Sequence[object], kind: str) -> Path | None:
    """The existing file of the first *evidence* reference of *kind*, else ``None``."""
    for reference in evidence:
        if not isinstance(reference, Mapping):
            raise TypeError("evidence reference must be a mapping")
        if reference["kind"] == kind:
            path = attempt / validate_relative_path(reference["path"])
            return path if path.is_file() else None
    return None


def _coverage_run_log(attempt: Path, evidence: Sequence[object]) -> Path | None:
    """The run log a coverage launch left in *attempt*; its row holds no reference to it."""
    if not any(cast(Mapping[str, object], row)["kind"] == "coverage_test_run" for row in evidence):
        return None
    path = attempt / "execution-evidence" / RUN_LOG_NAME
    return path if path.is_file() else None
