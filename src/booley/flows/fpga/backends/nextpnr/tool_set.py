"""The Yosys and nextpnr implementation of :class:`~booley.flows.fpga.tool_set.FpgaToolSet`."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NoReturn

from booley.core.boundary import BoundaryError
from booley.flows.implementation_profiles import DEFAULT_PPA_PROFILE
from booley.fusesoc import target_setup

from ...recipe import requested_ppa_profile, require_part

# LFE5UM-45F-7BG381C: device, speed grade, package, temperature grade.
_PART_RE = re.compile(
    r"LFE5(?:U-12|UM?-(?:25|45|85)|UM5G-(?:25|45|85)(?=F-8))F-[678](?P<package>[A-Z]{2}\d{3})[CI]"
)
# The packages nextpnr-ecp5 0.11.1 accepts per device size, as the part number spells them.
_PACKAGES = {
    "12": ("BG256", "BG381", "MG285", "TG144"),
    "25": ("BG256", "BG381", "MG285", "TG144"),
    "45": ("BG256", "BG381", "BG554", "MG285", "TG144"),
    "85": ("BG381", "BG554", "BG756", "MG285"),
}
_PLACER_SEED = 1


def _check_part(part: str) -> None:
    """Refuse a part number nextpnr-ecp5 has no device for."""
    match = _PART_RE.fullmatch(part.upper())
    size = part.partition("-")[2][:2]
    if match is None or match["package"] not in _PACKAGES[size]:
        raise ValueError(
            f"fpga: part {part!r} is not a device nextpnr supports; supported families: Lattice "
            "ECP5 (LFE5U, LFE5UM, LFE5UM5G), written in full, such as LFE5U-25F-6BG381C"
        )


@dataclass(frozen=True)
class NextpnrProfile:
    """The tools' defaults with a fixed placer seed."""

    name: str

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "adapter": "nextpnr", "mapping": {"placer_seed": _PLACER_SEED}}


class NextpnrToolSet:
    """Yosys synthesis, then nextpnr place and route, for Lattice ECP5."""

    name = "nextpnr"
    display_name = "Yosys and nextpnr"
    licensed_tools: tuple[str, ...] = ()
    reuse_tools: frozenset[str] = frozenset()
    supports_baseline = False
    setup_options: Mapping[str, str] = {"arch": "ecp5"}  # Edalize requires it
    top_comb_loop_note = ""

    def device_inputs(
        self, resolved: target_setup.ResolvedTarget, *, target: str
    ) -> tuple[str, tuple[target_setup.ResolvedFile, ...]]:
        """Check the part, the build mode, then the mandatory LPF fileset."""
        part = require_part(resolved.flow_options)
        _check_part(part)
        if resolved.flow_options.get("out_of_context") is True:
            raise ValueError(
                f"fpga: Target {target!r}: out_of_context is not available for nextpnr"
            )
        if lpf_files := tuple(f for f in resolved.rtl_files if f.file_type.upper() == "LPF"):
            return part, lpf_files
        raise ValueError(
            f"fpga: Target {target!r} has no FPGA constraints. Add a `file_type: LPF` fileset "
            "(FREQUENCY / LOCATE COMP / IOBUF) to the Target."
        )

    def resolve_profile(
        self, flow_options: Mapping[str, Any], *, override: Any, target: str
    ) -> NextpnrProfile:
        name = requested_ppa_profile(flow_options, override=override, target=target)
        if name != DEFAULT_PPA_PROFILE:
            raise BoundaryError(
                f"fpga: Target {target!r}: ppa_profile {name!r} is not yet characterized for "
                f"nextpnr; use {DEFAULT_PPA_PROFILE!r}"
            )
        return NextpnrProfile(name)

    def planned_command(self, work_root: str) -> tuple[str, ...]:  # noqa: ARG002 -- FpgaToolSet parameter
        return ("nextpnr-ecp5", "--seed", str(_PLACER_SEED))

    def prepare(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Refuse the build: this tool set only checks and plans a Target (#8553)."""
        raise ValueError("building with nextpnr is not available yet")

    # The Flow calls these only with what ``prepare`` returned.
    run = read_run = read_findings = load_stored = store = prepare


NEXTPNR = NextpnrToolSet()
