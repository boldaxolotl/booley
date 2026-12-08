"""Read the prepared work document out of a captured Simulation adapter launch."""

from __future__ import annotations

import shlex
from collections.abc import Sequence

from booley.flows.sim.adapter_contract import PreparedSimulationWork


def launched_work(command: Sequence[str] | str) -> PreparedSimulationWork:
    """Decode the document after ``-m booley.flows.sim.backends.<adapter>`` in *command*.

    *command* is an adapter argv, a shell script, or an ``sh -c <script>`` tuple.
    """
    from booley.flows.sim.adapter_contract import decode_simulation_work

    words = shlex.split(command) if isinstance(command, str) else list(command)
    if len(words) == 3 and words[1] == "-c":  # an ``sh -c <script>`` tuple
        words = shlex.split(words[2])
    for index in range(1, len(words) - 1):
        if words[index - 1] == "-m" and words[index].startswith("booley.flows.sim.backends."):
            return decode_simulation_work(words[index + 1])
    raise AssertionError(f"no adapter launch in {command!r}")


def launched_environment(command: Sequence[str]) -> dict[str, str]:
    """The variables an ``sh -c <script>`` adapter launch exports before the adapter."""
    if len(command) != 3 or command[1] != "-c":
        return {}
    words = shlex.split(command[2])
    return dict(
        words[index + 1].split("=", 1) for index, word in enumerate(words) if word == "export"
    )
