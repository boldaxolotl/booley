"""Reusable Result card link builder and per-Flow link contributor registry."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from booley.harness.dashboard.git_worktrees import Registration
from booley.harness.dashboard.jobs import JobView, bounded_text
from booley.harness.dashboard.web_files import (
    ViewableFile,
    card_key,
    file_view_url,
    job_artifacts_url,
    transcript_dir_url,
    trusted_side_artifacts,
)

MAX_VISIBLE_ARTIFACTS = 3
ARTIFACT_LABEL_LIMIT = 40


@dataclass(frozen=True)
class CardLink:
    """One clickable link rendered on a Dashboard Result card."""

    label: str
    url: str
    kind: str

    def to_dict(self) -> dict[str, str]:
        return {"label": self.label, "url": self.url, "kind": self.kind}


@dataclass(frozen=True)
class CardLinkContext:
    """Inputs available to a per-Flow card-link contributor."""

    job: JobView
    worktree: Path
    booley_dir: Path
    registrations: tuple[Registration, ...] = ()
    features: frozenset[str] = frozenset()


FlowLinkContributor = Callable[[CardLinkContext], Sequence[CardLink]]
_CONTRIBUTORS: dict[str, list[FlowLinkContributor]] = {}


def register_flow_link_contributor(endpoint: str, contributor: FlowLinkContributor) -> None:
    """Register *contributor* to append extra Result card links for *endpoint*."""
    _CONTRIBUTORS.setdefault(endpoint, []).append(contributor)


def _middle_elide(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if "/" in text:
        parent, name = text.rsplit("/", 1)
        if len(name) + 2 < limit:
            avail = limit - len(name) - 2
            head = avail // 2
            tail = avail - head
            return f"{parent[:head]}…{parent[len(parent) - tail :]}/{name}"
    head = (limit - 1) // 2
    tail = limit - 1 - head
    return f"{text[:head]}…{text[len(text) - tail :]}"


def _disambiguate_shortened(full: list[str], short: list[str], indices: list[int]) -> None:
    sample = full[indices[0]]
    if all(full[i] == sample for i in indices):
        return
    first_diff = 0
    while all(
        first_diff < len(full[i]) and full[i][first_diff] == sample[first_diff] for i in indices
    ):
        first_diff += 1
    for i in indices:
        text = full[i]
        start = max(0, first_diff - 4)
        prefix = "…" if start > 0 else ""
        window = text[start : start + ARTIFACT_LABEL_LIMIT - len(prefix) - 1]
        suffix = "…" if start + len(window) < len(text) else ""
        short[i] = f"{prefix}{window}{suffix}"[:ARTIFACT_LABEL_LIMIT]


def _ensure_unique_labels(labels: list[str]) -> list[str]:
    used: set[str] = set()
    out: list[str] = []
    for base in labels:
        candidate = base
        if candidate in used:
            n = 2
            while True:
                tag = f" ({n})"
                candidate = f"{base[: ARTIFACT_LABEL_LIMIT - len(tag)]}{tag}"
                if candidate not in used:
                    break
                n += 1
        used.add(candidate)
        out.append(candidate)
    return out


def artifact_labels(artifacts: Sequence[ViewableFile]) -> list[str]:
    """Build concise, unique, length-bounded labels for *artifacts*."""
    parts_list = [
        [bounded_text(p, limit=256) or "artifact" for p in Path(a.display_path).parts[-6:]]
        for a in artifacts
    ]
    depths = [1] * len(parts_list)
    for _ in range(6):
        groups: dict[str, list[int]] = {}
        for i, parts in enumerate(parts_list):
            lbl = "/".join(parts[-depths[i] :]) or "artifact"
            groups.setdefault(lbl, []).append(i)
        changed = False
        for idxs in groups.values():
            if len(idxs) > 1:
                for i in idxs:
                    if depths[i] < len(parts_list[i]):
                        depths[i] += 1
                        changed = True
        if not changed:
            break
    full = ["/".join(parts[-depths[i] :]) or "artifact" for i, parts in enumerate(parts_list)]
    short = [_middle_elide(lbl, ARTIFACT_LABEL_LIMIT) for lbl in full]
    by_short: dict[str, list[int]] = {}
    for i, lbl in enumerate(short):
        by_short.setdefault(lbl, []).append(i)
    for idxs in by_short.values():
        if len(idxs) > 1:
            _disambiguate_shortened(full, short, idxs)
    return _ensure_unique_labels(short)


def build_job_card_links(
    context: CardLinkContext,
    *,
    contributors: Mapping[str, Sequence[FlowLinkContributor]] | None = None,
) -> list[dict[str, str]]:
    """Build the ordered list of Result card links for *context.job*."""
    job, wt = context.job, context.worktree
    links: list[CardLink] = []
    if job.log_path:
        links.append(CardLink("Log", file_view_url(wt, job.log_path), "log"))
    artifacts = trusted_side_artifacts(job, wt, context.registrations, context.booley_dir)
    labels = artifact_labels(artifacts)
    for art, label in zip(artifacts[:MAX_VISIBLE_ARTIFACTS], labels, strict=False):
        links.append(CardLink(label, file_view_url(wt, art.display_path), "artifact"))
    if len(artifacts) > MAX_VISIBLE_ARTIFACTS:
        extra = len(artifacts) - MAX_VISIBLE_ARTIFACTS
        links.append(CardLink(f"+{extra} more", job_artifacts_url(wt, card_key(job)), "artifacts"))
    if job.transcript_dir:
        links.append(
            CardLink("Transcripts", transcript_dir_url(wt, job.transcript_dir), "transcripts")
        )
    seen_urls = {item.url for item in links}
    reg = _CONTRIBUTORS if contributors is None else contributors
    for contributor in reg.get(job.record.endpoint, ()):
        for item in contributor(context):
            lbl = bounded_text(item.label, limit=ARTIFACT_LABEL_LIMIT)
            if lbl and item.url and item.url not in seen_urls:
                seen_urls.add(item.url)
                links.append(CardLink(lbl, item.url, item.kind))
    return [item.to_dict() for item in links]
