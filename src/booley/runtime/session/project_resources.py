"""Docker resources Booley creates for one Project, found by its canonical root.

Every name derives from the stored root string, so a deleted or replaced
directory still maps to the resources it created. Image ownership is limited to
the Project's live managed tags; unattributable dangling images are left to
``docker image prune``.
"""

from __future__ import annotations

import json
from typing import NamedTuple

from booley.core import docker_cli
from booley.core.boundary import require_dict, require_int, require_list, require_str
from booley.core.project_identity import accepted_project_labels, project_name_id
from booley.projects.image_keepers import Leftover, LeftoverKind, LeftoverReason, PurgeResult
from booley.runtime import host_docker, sandbox_spec
from booley.runtime.images import ImageInventoryEntry, is_project_managed_tag, plan_project_purge

# Docker prints a missing repository or tag as this placeholder.
_UNTAGGED = "<none>"


class _ImageRow(NamedTuple):
    image: str
    reference: str
    size: str


def _lines(args: list[str], *, timeout: int = 30) -> list[str]:
    output = host_docker.strict_docker(
        args, context=f"docker {' '.join(args[:2])}", timeout=timeout
    )
    return [line for line in output.splitlines() if line]


def _is_tag(reference: str) -> bool:
    repository, _, tag = reference.rpartition(":")
    return _UNTAGGED not in (repository, tag)


def _image_rows() -> list[_ImageRow]:
    rows = []
    for line in _lines(
        [
            "image",
            "ls",
            "--all",
            "--no-trunc",
            "--format",
            "{{.ID}}\t{{.Repository}}:{{.Tag}}\t{{.Size}}",
        ]
    ):
        image, reference, size = line.split("\t")
        rows.append(_ImageRow(host_docker.validated_image_id(image), reference, size))
    return rows


def _image_reason(
    identity: str, image: str, refs: tuple[str, ...], in_use: frozenset[str]
) -> LeftoverReason:
    if image in in_use:
        return "in-use"
    if any(not is_project_managed_tag(identity, ref) for ref in refs):
        return "shared"
    return "unused"


def _images(identity: str) -> tuple[Leftover, ...]:
    """Images currently named by the Project's live managed tags."""
    tags: dict[str, list[str]] = {}
    sizes: dict[str, str] = {}
    mine: set[str] = set()
    for row in _image_rows():
        sizes[row.image] = row.size
        if _is_tag(row.reference):
            tags.setdefault(row.image, []).append(row.reference)
        if is_project_managed_tag(identity, row.reference):
            mine.add(row.image)
    in_use = host_docker.container_image_ids_strict() if mine else frozenset()
    result = []
    for image in sorted(mine & sizes.keys()):
        refs = tuple(sorted(tags.get(image, ())))
        reason = _image_reason(identity, image, refs, in_use)
        result.append(Leftover("image", image, reason, sizes[image], refs))
    return tuple(result)


def _volume_sizes() -> dict[str, str]:
    """Docker computes volume sizes only in its slow disk-usage report; sizes are optional."""
    args = ["system", "df", "--verbose", "--format", "{{json .}}"]
    try:
        report = require_dict(json.loads("".join(_lines(args, timeout=60))))
        rows = require_list(report.get("Volumes") or [], field="Volumes")
        sizes = {
            require_str(row, "Name"): require_str(row, "Size") for row in map(require_dict, rows)
        }
    except (RuntimeError, ValueError):  # BoundaryError is a ValueError
        return {}
    return {name: size for name, size in sizes.items() if size != "N/A"}


def _volume_in_use(name: str) -> bool:
    return bool(_lines(["container", "ls", "--all", "--quiet", "--filter", f"volume={name}"]))


def _present_volumes(identity: str) -> list[str]:
    names = sandbox_spec.state_volume_names(project_name_id(identity))
    return sorted(names & set(_lines(["volume", "ls", "--format", "{{.Name}}"])))


def _volumes(identity: str) -> tuple[Leftover, ...]:
    present = _present_volumes(identity)
    sizes = _volume_sizes() if present else {}
    return tuple(
        Leftover("volume", name, "in-use" if _volume_in_use(name) else "unused", sizes.get(name))
        for name in present
    )


def _labelled(identity: str) -> tuple[Leftover, ...]:
    """Containers and networks (including license topology) still labelled for the Project."""
    result: list[Leftover] = []
    kinds: tuple[tuple[LeftoverKind, list[str], str], ...] = (
        ("container", ["container", "ls", "--all"], "{{.Names}}"),
        ("network", ["network", "ls"], "{{.Name}}"),
    )
    for kind, args, name_field in kinds:
        names = {
            name
            for label in accepted_project_labels(identity)
            for name in _lines(
                [
                    *args,
                    "--filter",
                    f"label={docker_cli.PROJECT_ID_LABEL}={label}",
                    "--format",
                    name_field,
                ]
            )
        }
        result.extend(Leftover(kind, name, "labelled") for name in sorted(names))
    return tuple(result)


def leftovers(identity: str) -> tuple[Leftover, ...]:
    """List every Booley-owned Docker resource that still carries this root's identity."""
    return (*_images(identity), *_volumes(identity), *_labelled(identity))


def _layer_count(image: str) -> int:
    return host_docker.strict_inspect(
        "image", image, "{{len .RootFS.Layers}}", require_int, context="docker image inspect"
    )


def purge(identity: str) -> PurgeResult:
    """Remove the root's unused managed image tags and unused state volumes.

    Every removal is non-force. Untagged dangling images, labelled containers
    and networks, and anything a container uses stay untouched.
    """
    removed: list[str] = []
    try:
        rows = _image_rows()
        in_use = host_docker.container_image_ids_strict()
        volumes = _present_volumes(identity)
        volume_usage = {volume: _volume_in_use(volume) for volume in volumes}
        layer_counts = {
            row.image: _layer_count(row.image)
            for row in rows
            if is_project_managed_tag(identity, row.reference) and row.image not in in_use
        }
        inventory = tuple(
            ImageInventoryEntry(row.image, row.reference, layer_counts.get(row.image, 0))
            for row in rows
        )
        plan = plan_project_purge(
            identity,
            inventory,
            in_use_image_ids=in_use,
            owned_state_volumes=frozenset(volumes),
            state_volumes=volume_usage,
        )
        tag_to_image = {row.reference: row.image for row in rows}
        untagged: set[str] = set()
        for ref in plan.removable_tags:
            # Non-force, no-prune: other tags keep the bytes, untagged parents stay.
            _lines(["image", "rm", "--no-prune", ref])
            removed.append(ref)
            untagged.add(tag_to_image[ref])
        kept: list[str] = []
        if untagged:
            present = {row.image for row in _image_rows()}
            kept.extend(
                f"{image}: bytes kept (another image or tag still needs them)"
                for image in sorted(untagged & present)
            )
        for volume in plan.removable_volumes:
            _lines(["volume", "rm", volume])
            removed.append(volume)
    except (RuntimeError, ValueError) as exc:  # ValueError: malformed Docker output
        done = ", ".join(removed) or "nothing"
        raise RuntimeError(f"{exc}; already removed: {done}; run the purge again") from exc
    return PurgeResult(tuple(removed), tuple(kept))
