"""Where each Test Run's log and waveform are on disk (issue #2758).

A Simulation Record keeps a Test Run's evidence under its work item's accepted attempt:
``work-items/<NNNN>-<digest>/attempts/<NNNN>-<attempt id>/``. The names there
say nothing about the Test Run, so reports and tools ask this module instead
of searching. The accepted attempt is the one the acceptance facts consumed:
each entry in ``consumed_results`` carries the accepted attempt's identity,
evidence references, diagnostics, and optional kept run directory from the
``simulation.json`` checkpoint.

Every lookup is read-only presentation: a record that is missing, unreadable or
malformed yields no files rather than an error, so a report never fails a run.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from booley.flows.sim.record_layout import RECORD_DIRECTORY

from .codec import SimulationRecordIntegrityError, validate_relative_path
from .record_paths import attempt_directory_name, work_item_directory_name
from .run_directory import stored_run_path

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
    # The attempt's own run directory, when the run kept it (#6425) and it still exists.
    run_directory: Path | None = None

    def relative_to(self, base: Path) -> dict[str, str | None]:
        """The ``log`` and ``trace`` keys of a report row: POSIX paths from *base*, or ``None``."""
        return {"log": _relative(self.log, base), "trace": _relative(self.trace, base)}


_NO_FILES = TestRunFiles(None, None)


class _Facts(Protocol):
    @property
    def document(self) -> Mapping[str, object]: ...


class _Outcome(Protocol):
    @property
    def target_root(self) -> Path | None: ...

    @property
    def observations(self) -> tuple[Mapping[str, object], ...]: ...

    @property
    def acceptance_facts(self) -> _Facts: ...


def simulation_record_test_run_files(outcome: _Outcome) -> tuple[TestRunFiles, ...]:
    """The files of each observation of *outcome*, aligned with ``outcome.observations``.

    The Test Runs of one Cocotb batch share its work item, so they share its
    log and waveform. A work item without a consumed result (it never ran, or
    the record was interrupted) has no files.
    """
    target_root = getattr(outcome, "target_root", None)
    if not isinstance(target_root, Path):
        return (_NO_FILES,) * len(outcome.observations)
    facts = getattr(getattr(outcome, "acceptance_facts", None), "document", None)
    raw_consumed = facts.get("consumed_results", ()) if isinstance(facts, Mapping) else ()
    consumed: Sequence[object] = (
        raw_consumed
        if isinstance(raw_consumed, Sequence) and not isinstance(raw_consumed, str | bytes)
        else ()
    )
    by_work_item: dict[str, TestRunFiles] = {}
    for item in consumed:
        if isinstance(item, Mapping) and isinstance(wid := item.get("work_item_id"), str):
            by_work_item[wid] = _work_item_files(target_root, cast(Mapping[str, object], item))
    return tuple(
        by_work_item.get(wid, _NO_FILES)
        if isinstance(wid := observation.get("work_item_id"), str)
        else _NO_FILES
        for observation in outcome.observations
    )


def _relative(path: Path | None, base: Path) -> str | None:
    """*path* as POSIX text relative to the directory *base*, so a copied run keeps it valid."""
    return None if path is None else Path(os.path.relpath(path, base)).as_posix()


def _work_item_files(target_root: Path, item: Mapping[str, object]) -> TestRunFiles:
    """The log, waveform, trace warnings, and kept run directory for one consumed result."""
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
            _evidence_file(attempt, evidence, LOG_KIND),
            _evidence_file(attempt, evidence, TRACE_KIND),
            warnings,
            _kept_run_directory(item),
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


def _kept_run_directory(result: Mapping[str, object]) -> Path | None:
    """The run directory *result* names, unless it was removed since."""
    kept = result.get("kept_run_directory")
    if not isinstance(kept, str):
        return None
    path = stored_run_path({"resolved": kept})
    return path if path.is_dir() else None


def _evidence_file(attempt: Path, evidence: Sequence[object], kind: str) -> Path | None:
    """The existing file of the first *evidence* reference of *kind*, else ``None``."""
    for reference in evidence:
        if not isinstance(reference, Mapping):
            raise TypeError("evidence reference must be a mapping")
        if reference["kind"] == kind:
            path = attempt / validate_relative_path(reference["path"])
            return path if path.is_file() else None
    return None
