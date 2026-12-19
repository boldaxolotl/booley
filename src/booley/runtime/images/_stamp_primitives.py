"""Stdlib-only fingerprint and build-stamp literal parsers shared by image contracts."""

from __future__ import annotations

import ast
import hashlib
from collections.abc import Collection, Iterable
from pathlib import Path


def files_fingerprint(booley_root: Path, files: Iterable[Path]) -> str:
    """Return the path-and-content SHA-256 of *files*, hashed in the order given.

    Each file contributes ``<posix path relative to booley_root>\\0<bytes>\\0``.
    The digest is persisted in image labels and stamps, so its layout is a
    compatibility contract.
    """
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.relative_to(booley_root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def stamp_constants(source: str, names: Collection[str]) -> dict[str, object]:
    """Return the literal values of top-level assignments to *names* in a stamp module.

    Only single-name assignments count and the first assignment to each name
    wins; names never assigned are absent from the result. The source is parsed,
    never executed. Raises ``ValueError`` when the source does not parse or a
    requested value is not a Python literal.
    """
    try:
        module = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"build stamp is not valid Python: {exc}") from exc
    values: dict[str, object] = {}
    for statement in module.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            continue
        target = statement.targets[0]
        if not isinstance(target, ast.Name) or target.id not in names or target.id in values:
            continue
        try:
            values[target.id] = ast.literal_eval(statement.value)
        except (ValueError, TypeError, SyntaxError) as exc:
            raise ValueError(f"build stamp constant {target.id} is not a literal") from exc
    return values
