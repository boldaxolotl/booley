"""Load simplesat's constraint parser without capturing groups (#7146).

Python 3.15's ``re.Scanner`` rejects lexicon phrases with capturing groups.
simplesat 0.9.2, the latest release, builds two scanners with them when
``simplesat.constraints.parser`` is imported, and FuseSoC's ``CoreManager``
imports simplesat, so every FuseSoC path fails on 3.15. The upstream fix,
https://github.com/enthought/sat-solver/pull/305, makes both groups
non-capturing but is unreleased. Nothing reads the groups, so the change keeps
the parser's behavior on every Python version.

Until simplesat releases that fix, ``install`` makes the import system compile
that module from its installed source with the same two edits. This is a
maintainer-approved exception to coding principle 3 (no monkey-patching).
Once a simplesat release carries the fix, the edits match nothing; delete this
module and every line that cites #7146: the installs in ``booley.fusesoc`` and
the launcher, the test helpers, the architecture-test entry, and ADR 0099.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import sys
from collections.abc import Sequence
from types import CodeType, ModuleType

_PARSER_MODULE = "simplesat.constraints.parser"
_UPSTREAM_EDITS = (
    ('_DISTRIBUTION_R = "({})"', '_DISTRIBUTION_R = "(?:{})"'),
    ('_VERSION_R = r"((?=', '_VERSION_R = r"(?:(?='),
)


class _ParserLoader(importlib.machinery.SourceFileLoader):
    # Compile from source every time: a bytecode cache written at install time
    # holds the unedited parser.
    def get_code(self, fullname: str) -> CodeType:
        source = self.get_source(fullname)
        assert source is not None, "a SourceFileLoader reads its file or raises"
        for old, new in _UPSTREAM_EDITS:
            source = source.replace(old, new)
        return compile(source, self.path, "exec", dont_inherit=True)


class _ParserFinder(importlib.abc.MetaPathFinder):
    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != _PARSER_MODULE:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        # FuseSoC depends on simplesat, a pure-Python wheel: its parser is a source file.
        assert spec is not None and isinstance(spec.loader, importlib.machinery.SourceFileLoader)
        spec.loader = _ParserLoader(fullname, spec.loader.path)
        return spec


def install() -> None:
    """Route imports of simplesat's constraint parser through the edited source."""
    sys.meta_path.insert(0, _ParserFinder())
