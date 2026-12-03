"""The T3 Code policy of one Sandbox, narrowed to its Agent CLIs."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from booley.core.boundary import as_dict, is_str_list

# ``[agent] clis`` name to T3 Code driver name.
_CLI_DRIVERS = {"claude": "claudeAgent", "codex": "codex"}


def _lock_codex_instance(providers: dict[str, Any]) -> bool:
    """Ensure ``providers["instances"]["codex"]["locked"]`` is ``True``; return whether it changed."""
    if "instances" in providers:
        instances = as_dict(providers["instances"])
        if instances is None:
            raise ValueError("limits.providers.instances is not a JSON object")
    else:
        instances = {}
    if "codex" in instances:
        codex = as_dict(instances["codex"])
        if codex is None:
            raise ValueError("limits.providers.instances.codex is not a JSON object")
    else:
        codex = {}
    if codex.get("locked") is True:
        return False
    instances["codex"] = codex | {"locked": True}
    providers["instances"] = instances
    return True


def narrowed_policy(base: bytes, clis: Iterable[str], *, lock_codex: bool = False) -> bytes:
    """Return *base* narrowed to *clis* and optionally locking the Codex instance.

    Drivers are only removed, never added. When *lock_codex* is true,
    ``limits.providers.instances.codex.locked`` is set to ``True``. When nothing
    changes, *base* is returned byte for byte. Raises ``ValueError`` when *base*
    has no valid ``allowedDrivers`` list or, when *lock_codex* is true, malformed
    ``instances`` / ``instances.codex``.
    """
    try:
        policy: object = json.loads(base)
    except ValueError:
        policy = None
    root = as_dict(policy) or {}
    limits = as_dict(root.get("limits")) or {}  # as_dict copies: reassigned below
    providers = as_dict(limits.get("providers")) or {}
    drivers: object = providers.get("allowedDrivers")
    if not is_str_list(drivers):
        raise ValueError(
            "limits.providers.allowedDrivers is not a list of strings in a JSON object"
        )
    allowed = {_CLI_DRIVERS.get(cli) for cli in clis}
    kept = [driver for driver in drivers if driver in allowed]
    changed = kept != drivers
    if changed:
        providers["allowedDrivers"] = kept
    if lock_codex and _lock_codex_instance(providers):
        changed = True
    if not changed:
        return base
    root["limits"] = limits | {"providers": providers}
    return (json.dumps(root, indent=2) + "\n").encode("utf-8")
