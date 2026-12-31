"""Deep Doctor's ECP5 check: a small known-answer design, built with Yosys and nextpnr."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.resources import package_data_dir

FEATURE = "fpga-nextpnr"
TARGET = "fpga_booley_ecp5"
#: The shortest deep-check budget, lint's. The build takes seconds.
TIMEOUT_S = 300
_FLIP_FLOPS = 20
_STAGE_RE = re.compile(r"^BOOLEY_STAGE: (\S+)$", re.MULTILINE)


def create_project(root: Path) -> None:
    """Make *root* a Project of the packaged design alone, so no Project setting applies."""
    for source in (package_data_dir() / "doctor_selftest" / "ecp5").iterdir():
        shutil.copyfile(source, root / source.name)
    config = booley_dir_parts.BOOLEY_TOML.under(root / BOOLEY_DIR_NAME)
    config.parent.mkdir(parents=True)
    config.write_text(f'[flows.fpga]\n\n[features]\nenable = ["{FEATURE}"]\n', encoding="utf-8")


def failure(root: Path, report_dir: Path) -> str:
    """Why the build of *root* did not give the known answer, naming its step; "" when it did."""
    from booley.flows.implementation_publication import target_report_path

    try:
        text = target_report_path("fpga", TARGET, report_dir).read_text(encoding="utf-8")
        report = json.loads(text)["implementation"]
        status = report["status"]
        if status["passed"]:
            count = report["metrics"]["ff_count"]
            return "" if count == _FLIP_FLOPS else f"gave {count} flip-flops, not {_FLIP_FLOPS}"
        log = report["artifacts"].get("log")
        steps = _STAGE_RE.findall((root / log).read_text(encoding="utf-8")) if log else []
    except (OSError, ValueError, KeyError):
        return "failed before the build: the Flow left no readable report"
    reason = status["infra_error"] or "; ".join(status["failure_reasons"])
    return f"failed in {steps[-1] if steps else 'setup'}: {reason}"
