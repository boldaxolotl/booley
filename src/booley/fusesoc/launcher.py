"""Run FuseSoC with Stealth core filesets rooted at the Project Root (ADR 0099).

FuseSoC resolves a local core's fileset paths against the directory of its ``.core``
file. A Stealth core lives in the Booley Directory but names files of the Project, so
this launcher gives every local core under the Stealth core root the Project Root as
its fileset root and leaves its core root alone. Booley runs it by path as
``python -P launcher.py --stealth-core-root=R --project-root=P <fusesoc arguments>``;
see ``launcher_command``. The ``=`` form makes a plain FuseSoC reject the options as
unrecognized arguments instead of reading their values as a subcommand.

The launcher imports only FuseSoC and the standard library: it runs where ``booley``
cannot be imported (a Measured Commit's environment, a checkout-run preflight).
"""

from __future__ import annotations

import argparse
import functools
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import fusesoc.coremanager
from fusesoc.coremanager import CoreDB

LAUNCHER = Path(__file__).resolve()

_OPTION_ARGS = 2  # the two leading ``--option=value`` arguments


def launcher_options(*, stealth_core_root: Path, project_root: Path) -> list[str]:
    """Return the two root options in the ``--option=value`` form the launcher parses."""
    return [f"--stealth-core-root={stealth_core_root}", f"--project-root={project_root}"]


def launcher_command(*, stealth_core_root: Path, project_root: Path) -> list[str]:
    """Return the command that runs FuseSoC through this launcher; append FuseSoC's arguments."""
    return [
        sys.executable,
        "-P",
        str(LAUNCHER),
        *launcher_options(stealth_core_root=stealth_core_root, project_root=project_root),
    ]


class StealthCoreDB(CoreDB):
    """A core database that roots local Stealth cores' filesets at the Project Root."""

    def __init__(self, *, stealth_core_root: Path, project_root: Path) -> None:
        super().__init__()
        self._stealth_stat = Path(stealth_core_root).stat()
        self._project_root = os.path.realpath(project_root)
        self._stealth_names: set[str] = set()

    def add(self, core: Any, library: Any) -> None:
        stealth = core.provider is None and self._under_stealth_core_root(core.core_file)
        if stealth:
            core.files_root = self._project_root
            self._stealth_names.add(str(core.name))
        elif str(core.name) in self._stealth_names:
            return  # a Stealth core is never replaced by a core of the same name elsewhere
        super().add(core, library)

    def _under_stealth_core_root(self, core_file: str | Path) -> bool:
        # Directory identity, not spelling: a case-insensitive file system names one
        # directory several ways, and a symlink names another.
        # The core file's real path: a symlink under the root that leaves it is outside.
        for parent in Path(os.path.realpath(core_file)).parents:
            if os.path.samestat(parent.stat(), self._stealth_stat):
                return True
        return False


def main(argv: Sequence[str]) -> None:
    """Run FuseSoC's command line, *argv* being the two root options and then FuseSoC's."""
    parser = argparse.ArgumentParser(prog="fusesoc", allow_abbrev=False, add_help=False)
    parser.add_argument("--stealth-core-root", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, required=True)
    options = parser.parse_args(list(argv[:_OPTION_ARGS]))
    for flag, root in (
        ("--stealth-core-root", options.stealth_core_root),
        ("--project-root", options.project_root),
    ):
        if not root.is_dir():
            parser.error(f"{flag} is not a directory: {root}")
    fusesoc.coremanager.CoreDB = functools.partial(
        StealthCoreDB,
        stealth_core_root=options.stealth_core_root,
        project_root=options.project_root,
    )
    sys.argv = ["fusesoc", *argv[_OPTION_ARGS:]]
    from fusesoc.main import main as run_fusesoc  # late: importing it takes over SIGINT

    run_fusesoc()


if __name__ == "__main__":
    main(sys.argv[1:])
