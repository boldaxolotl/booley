"""Test-only Project fixture for ``metrics.toml`` tests: the Targets issue #3045's example names."""

from __future__ import annotations

from pathlib import Path

_SIM_CORE = (
    "CAPI=2:\nname: {vlnv}\ntargets:\n  {target}:\n    flow: sim\n"
    "    flow_options: {{tool: verilator}}\n    toplevel: top\n"
)

# The example ``metrics.toml`` of issue #3045, without its ``[defaults.coverage]`` test bound (#7377).
EXAMPLE_METRICS = """\
[defaults.sim]
tests_failed_max = 0

[synth_core.synth]
area_kge_max = 60
"clk_i.fmax_mhz_min" = 400
"clk_i.wns_ns_min" = 0
track = ["cell_count"]
notes = { area_kge_max = "after DSP sharing" }

[synth_core.fpga]
lut_count_max = 5000
track = ["fmax_mhz"]

[sim_core.lint]
warnings_max = 0
errors_max = 0

[sim_core.sim]
"smoke.cycle_count_max" = 1000

[sim_core.coverage]
line_coverage_min = 90

[sim_fifo.sim]
off = ["tests_failed_max"]
track = ["tests_failed"]
"""


def write_metrics_project(root: Path, metrics: str | None = None) -> Path:
    """Write a Project with Targets ``synth_core``, ``sim_core``, ``sim_fifo`` and ``sim_two``.

    ``sim_core`` registers the Test ``smoke``, ``sim_two`` registers ``a`` and
    ``b``, ``sim_fifo`` and ``synth_core`` register none. ``shared`` is declared by
    two cores, so the bare name is ambiguous. Writes *metrics* as
    ``metrics.toml`` when given. Returns the Project root.
    """
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "booley.toml").write_bytes(b"[project]\n")
    (data / "config" / "tests.toml").write_bytes(
        b'[sim_core]\ntests = ["smoke"]\n[sim_two]\ntests = ["a", "b"]\n'
    )
    for name in ("synth_core", "sim_core", "sim_fifo", "sim_two"):
        text = _SIM_CORE.format(vlnv=f"::{name}:0", target=name)
        (root / f"{name}.core").write_bytes(text.encode())
    for vendor in ("a", "b"):
        text = _SIM_CORE.format(vlnv=f"vendor:{vendor}:x:1.0", target="shared")
        (root / f"shared_{vendor}.core").write_bytes(text.encode())
    if metrics is not None:
        (data / "config" / "metrics.toml").write_bytes(metrics.encode())
    return root


_YOSYS_CORE = (
    "CAPI=2:\nname: ::synth_core:0\ntargets:\n  synth_core:\n"
    "    flow_options: {tool: yosys}\n    toplevel: top\n"
)
_ICARUS_CORE = (
    "CAPI=2:\nname: ::sim_icarus:0\ntargets:\n  sim_icarus:\n    flow: sim\n"
    "    flow_options: {tool: icarus}\n    toplevel: top\n"
)

# `sim_core` registers `smoke`, `stress` (Variants `short`, the default, and `soak`) and
# `nightly`, which the default suite skips.
_LISTING_TESTS = (
    '[sim_core]\ntests = ["smoke", "stress", "nightly"]\nskip = ["nightly"]\n'
    '[sim_core.variants.stress]\ndefault = "short"\n'
    'short = ["+iters=10"]\nsoak = ["+iters=1000"]\n'
    '[sim_two]\ntests = ["a", "b"]\n'
)


def write_listing_project(root: Path) -> Path:
    """Write the metrics Project with a Yosys ``synth_core`` and an Icarus ``sim_icarus``.

    ``sim_icarus`` has no coverage Flow. ``sim_core`` registers Tests with Variants
    for the metrics listing. Returns the Project root.
    """
    write_metrics_project(root)
    (root / "synth_core.core").write_bytes(_YOSYS_CORE.encode())
    (root / "sim_icarus.core").write_bytes(_ICARUS_CORE.encode())
    (root / ".booley" / "config" / "tests.toml").write_bytes(_LISTING_TESTS.encode())
    return root


def fill_listing(listing: str, value: int = 1) -> str:
    """The listing as a ``metrics.toml``: *value* typed after every empty ``key =``."""
    return listing.replace(" =  #", f" = {value}  #") + "\n"


SYNTH = "[synth_core.synth]\n"
AREA = "area_kge_max = 60\n"

_FPGA_CORE = (
    "CAPI=2:\nname: ::fpga_two:0\ntargets:\n"
    "  fpga_hx8k:\n    flow_options: {tool: nextpnr, part: iCE40HX8K-CT256}\n    toplevel: top\n"
    "  fpga_artix:\n    flow_options: {tool: vivado, part: xc7a35tcpg236-1}\n    toplevel: top\n"
)


def write_fpga_project(root: Path, metrics: str | None = None) -> Path:
    """The metrics Project with one nextpnr Target, ``fpga_hx8k``, and one Vivado, ``fpga_artix``."""
    write_metrics_project(root, metrics)
    (root / "fpga_two.core").write_bytes(_FPGA_CORE.encode())
    return root
