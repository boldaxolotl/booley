"""The seam between the ``fpga`` Flow and the EDA tool that builds a Target."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from booley.flows.implementation_profiles import DEFAULT_PPA_PROFILE
from booley.fusesoc import target_setup
from booley.targets.domain import TargetHandle

from .. import synth_waivers
from ..base import SubprocessResult
from ..source_paths import ProjectSourcePaths
from .metrics import FpgaMetrics
from .recipe import PpaProfile, ResolvedFpgaRecipe


@dataclass(frozen=True)
class FpgaBuild:
    """One generated project, ready to run."""

    work_dir: Path
    work_root: Path
    command: tuple[str, ...]
    fingerprint: str = ""  # "" turns build reuse off
    profile: str = DEFAULT_PPA_PROFILE
    out_of_context: bool = False
    console_logs: tuple[Path, ...] = ()
    kill_logs: tuple[Path, ...] = ()  # logs that alone name a killed step
    rtl_frontend: str | None = None  # how Yosys named the RTL's modules; None when unknown


class FpgaToolSet(Protocol):
    """Everything about an FPGA build that differs per EDA tool."""

    name: str  # plan, report and reuse identity
    display_name: str  # progress text
    licensed_tools: tuple[str, ...]  # seats one Job counts
    reuse_tools: frozenset[str]  # versions gate reuse, besides the key's own
    top_comb_loop_note: str
    unreported_metrics: Mapping[str, str]  # declared metrics the tool never gives, and why

    def setup_options(self, handle: TargetHandle) -> Mapping[str, str]:
        """The ``flow_options`` Booley sets for the Target's FuseSoC setup."""
        ...

    def device_inputs(
        self, resolved: target_setup.ResolvedTarget, *, target: str
    ) -> tuple[str, tuple[target_setup.ResolvedFile, ...]]:
        """Validate the recipe; return the device part and the constraint files."""
        ...

    def resolve_profile(
        self, flow_options: Mapping[str, Any], *, override: Any, target: str
    ) -> PpaProfile:
        """Map ``ppa_profile`` onto this tool."""
        ...

    def planned_command(self, work_root: str) -> tuple[str, ...]:
        """The command a dry run shows."""
        ...

    def prepare(
        self,
        recipe: ResolvedFpgaRecipe,
        *,
        work_dir: Path,
        work_root: Path,
        synth_waiver_modules: tuple[str, ...],
    ) -> FpgaBuild:
        """Generate the project and its build-reuse key."""
        ...

    def run(
        self, build: FpgaBuild, execute: Callable[[list[str]], SubprocessResult]
    ) -> SubprocessResult:
        """Run the tools through *execute*."""
        ...

    def read_run(
        self, build: FpgaBuild, result: SubprocessResult, project_paths: ProjectSourcePaths
    ) -> tuple[FpgaMetrics, str]:
        """Collect evidence, parse metrics and classify a failure; also return the log text."""
        ...

    def read_findings(
        self, build: FpgaBuild, *, min_mtime: float | None
    ) -> tuple[synth_waivers.StructuralFinding, ...] | None:
        """This run's structural findings; None when it left no trace."""
        ...

    def load_stored(self, build: FpgaBuild) -> FpgaMetrics | None:
        """Metrics of a verified stored build with the same key."""
        ...

    def store(
        self, build: FpgaBuild, *, min_mtime: float | None, producer_evidence: dict[str, Any]
    ) -> None:
        """Keep this run's build for reuse."""
        ...
