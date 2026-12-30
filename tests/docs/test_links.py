"""Repository-local links in published Markdown resolve to files and anchors."""

from __future__ import annotations

import hashlib
import json
import posixpath
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from markdown_it import MarkdownIt
from markdown_it.token import Token
from tests.shipped_docs_support import rendered_shipped_docs
from tests.subprocess_budget import run_bounded_child

from booley.runtime.docs_links import SITE_DOCS, SITE_URL, github_anchor

REPO_ROOT = Path(__file__).resolve().parents[2]
GITHUB_REPOSITORY_PATH = "/boldaxolotl/Booley"
GITHUB_BLOB_PREFIX = "/boldaxolotl/Booley/blob/main/"
SITE = urlsplit(SITE_URL)
SITE_DOCS_PREFIX = f"{SITE.path}docs/"
SITE_DOC_PATHS = {doc.slug: doc.path for doc in SITE_DOCS}


def _frozen_upstream_documents() -> set[Path]:
    """Pinned upstream text retains upstream links; never fetch its linked RTL."""
    spec = REPO_ROOT / "qa/missions/uart/spec"
    manifest = json.loads((spec / "corpus-manifest.json").read_text(encoding="utf-8"))
    documents = set()
    for entry in manifest["files"]:
        path = _repository_target(spec / entry["path"], entry["path"])
        assert hashlib.sha256(path.read_bytes()).hexdigest() == entry["sha256"]
        if path.suffix == ".md":
            documents.add(path)
    return documents


def _markdown_files() -> list[Path]:
    """Return versioned and pending non-ignored Markdown, excluding worktrees."""
    result = run_bounded_child(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*.md"],
        cwd=REPO_ROOT,
        check=True,
    )
    frozen = _frozen_upstream_documents()
    return [
        REPO_ROOT / name
        for name in result.stdout.splitlines()
        if not name.startswith(".worktrees/")
        and (REPO_ROOT / name).is_file()
        and (REPO_ROOT / name).resolve() not in frozen
    ]


def _destinations(document: Path) -> list[str]:
    return _text_destinations(document.read_text(encoding="utf-8"))


def _text_destinations(text: str) -> list[str]:
    tokens = MarkdownIt().parse(text)
    destinations: list[str] = []
    for token in tokens:
        for child in token.children or []:
            if child.type == "link_open":
                destinations.append(child.attrGet("href") or "")
            elif child.type == "image":
                destinations.append(child.attrGet("src") or "")
    return destinations


def _code_spans(document: Path) -> list[str]:
    tokens = MarkdownIt().parse(document.read_text(encoding="utf-8"))
    return [
        child.content
        for token in tokens
        for child in token.children or []
        if child.type == "code_inline"
    ]


def _repository_target(target: Path, destination: str) -> Path:
    """Resolve one target and reject links that escape the repository."""
    resolved = target.resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        return resolved
    raise ValueError(f"destination escapes repository: {destination}")


def _site_doc_path(site_path: str) -> Path | None:
    """Map a project-site URL path under ``docs/`` to its source in the repository."""
    if not site_path.startswith(SITE_DOCS_PREFIX):
        return None  # home page, blog, and other site-only pages
    page = unquote(site_path.removeprefix(SITE_DOCS_PREFIX))
    if page.startswith("assets/"):
        return REPO_ROOT / "docs/user" / page
    slug = page.strip("/")
    if slug not in SITE_DOC_PATHS:
        raise ValueError(f"unknown site-doc slug: {slug}")
    return REPO_ROOT / SITE_DOC_PATHS[slug]


def _web_path(netloc: str, path: str) -> Path | None:
    """Map a project-site or GitHub blob URL to its repository source, if any."""
    if netloc == SITE.netloc:
        return _site_doc_path(path)
    if netloc != "github.com":
        return None
    if path.rstrip("/") == GITHUB_REPOSITORY_PATH:
        return REPO_ROOT / "README.md"
    if path.startswith(GITHUB_BLOB_PREFIX):
        return REPO_ROOT / unquote(path.removeprefix(GITHUB_BLOB_PREFIX))
    return None


def _repository_path(document: Path, destination: str) -> Path | None:
    parsed = urlsplit(destination)
    if parsed.scheme in {"http", "https"}:
        target = _web_path(parsed.netloc.casefold(), parsed.path)
        return None if target is None else _repository_target(target, destination)
    if parsed.scheme or parsed.netloc or parsed.path.startswith("/"):
        return None
    if not parsed.path:
        return document if parsed.fragment else None
    target = document.parent / unquote(parsed.path)
    return _repository_target(target, destination)


def _heading_text(token: Token) -> str:
    """Return rendered text from a Markdown heading's inline token."""
    return "".join(child.content for child in token.children or [] if child.type != "html_inline")


class _HtmlAnchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name == "id" and value:
                self.anchors.add(value)


def _html_anchors(tokens: list[Token]) -> set[str]:
    parser = _HtmlAnchors()
    for token in tokens:
        for child in (token, *(token.children or [])):
            if child.type in {"html_block", "html_inline"}:
                parser.feed(child.content)
    parser.close()
    return parser.anchors


@cache
def _markdown_anchors(document: Path) -> frozenset[str]:
    """Return HTML IDs and GitHub-style headings of a Markdown file."""
    return _text_anchors(document.read_text(encoding="utf-8"))


def _text_anchors(text: str) -> frozenset[str]:
    """Return HTML IDs and GitHub-style headings of Markdown text, with duplicate suffixes."""
    tokens = MarkdownIt().parse(text)
    anchors: set[str] = set()
    for index, token in enumerate(tokens[:-1]):
        if token.type != "heading_open":
            continue
        base = github_anchor(_heading_text(tokens[index + 1]))
        anchor = base
        suffix = 0
        while anchor in anchors:
            suffix += 1
            anchor = f"{base}-{suffix}"
        if anchor:
            anchors.add(anchor)
    return frozenset(anchors | _html_anchors(tokens))


def _destination_failure(target: Path, destination: str) -> str | None:
    if not target.exists():
        return str(target)
    fragment = unquote(urlsplit(destination).fragment)
    if (
        fragment
        and target.suffix.casefold() == ".md"
        and fragment not in _markdown_anchors(target)
    ):
        return f"{target} has no anchor #{fragment}"
    return None


@pytest.mark.parametrize(
    "destination",
    [
        "../outside.md",
        "https://github.com/boldaxolotl/Booley/blob/main/%2E%2E/outside.md",
        f"{SITE_URL}docs/assets/%2E%2E/%2E%2E/%2E%2E/%2E%2E/outside.md",
    ],
)
def test_repository_paths_cannot_escape(destination: str) -> None:
    with pytest.raises(ValueError, match="destination escapes repository"):
        _repository_path(REPO_ROOT / "README.md", destination)


@pytest.mark.parametrize(
    ("destination", "target"),
    [
        (f"{SITE_URL}docs/setup/#the-booley-setup-skill", "docs/user/SETUP.md"),
        (f"{SITE_URL}docs/assets/booley-screenshot.png", "docs/user/assets/booley-screenshot.png"),
        (f"{SITE_URL}docs/architecture/", "docs/internals/ARCHITECTURE.md"),
        (f"{SITE_URL}blog/", None),
    ],
)
def test_site_urls_resolve_to_user_doc_sources(destination: str, target: str | None) -> None:
    resolved = _repository_path(REPO_ROOT / "README.md", destination)
    assert resolved == (None if target is None else REPO_ROOT / target)


def test_unknown_site_doc_slug_fails() -> None:
    with pytest.raises(ValueError, match="unknown site-doc slug: nope"):
        _repository_path(REPO_ROOT / "README.md", f"{SITE_URL}docs/nope/")


def test_heading_anchors_follow_github_ids(tmp_path: Path) -> None:
    document = tmp_path / "headings.md"
    document.write_text(
        "# Auth & billing\n"
        "## How Booley asks for a waveform (`[flows.sim].trace_args`)\n"
        "## Repeated\n"
        "## Repeated\n",
        encoding="utf-8",
    )
    assert _markdown_anchors(document) == {
        "auth--billing",
        "how-booley-asks-for-a-waveform-flowssimtrace_args",
        "repeated",
        "repeated-1",
    }


@pytest.mark.parametrize(
    ("markup", "resolves"),
    [
        ('<details id="reproduce" markdown="1">\n<summary>Reproduce</summary>\n</details>', True),
        ('Text <a id="reproduce"></a>.', True),
        ('```html\n<a id="reproduce"></a>\n```', False),
        ('`<a id="reproduce"></a>`', False),
    ],
)
def test_html_anchor_links_ignore_code_examples(
    tmp_path: Path, markup: str, resolves: bool
) -> None:
    document = tmp_path / "anchors.md"
    document.write_text(markup + "\n", encoding="utf-8")

    failure = _destination_failure(document, "#reproduce")

    assert failure == (None if resolves else f"{document} has no anchor #reproduce")


def test_repository_local_markdown_links_resolve() -> None:
    failures: list[str] = []
    for document in _markdown_files():
        source = document.relative_to(REPO_ROOT)
        for destination in _destinations(document):
            try:
                target = _repository_path(document, destination)
            except ValueError as exc:
                failures.append(f"{source}: {destination} -> {exc}")
                continue
            if target is not None and (reason := _destination_failure(target, destination)):
                failures.append(f"{source}: {destination} -> {reason}")
    assert not failures, "broken repository-local links:\n" + "\n".join(failures)


def test_only_frozen_upstream_markdown_is_excluded() -> None:
    documents = set(_markdown_files())
    assert not documents.intersection(_frozen_upstream_documents())
    assert REPO_ROOT / "qa/missions/uart/evaluator/CONTRACT.md" in documents
    assert REPO_ROOT / "qa/missions/uart/spec/timing-addendum.md" in documents
    assert len(_frozen_upstream_documents()) == 5


def test_agent_instruction_document_paths_resolve() -> None:
    agents = REPO_ROOT / "AGENTS.md"
    doc_paths = [
        REPO_ROOT / span
        for span in _code_spans(agents)
        if span.startswith("docs/") and span.endswith(".md")
    ]
    missing = [path.relative_to(REPO_ROOT) for path in doc_paths if not path.is_file()]
    assert not missing, f"missing documents referenced by AGENTS.md: {missing}"


# Markdown files the skills name in the user's Project or in Booley's package
# data, not in the skill itself.
_PROJECT_FILES = {
    "AGENTS.md",
    "CLAUDE.md",
    "README.md",
    "README.booley.md",
    "SETUP-PLAN.md",
    "SETUP-REPORT.md",
    "PARITY-REPORT.md",
    "INDEX.md",
    "GLOSSARY-MAP.md",
    "docs/GLOSSARY.md",
    "common/SETUP-PLAN.md",
    "refs/cocotb_tb_style_guide.md",
    "tb_style_guide.md",
}


def test_setup_skill_routes_every_conditional_ref() -> None:
    """The setup skill's ``refs/`` holds exactly the five conditional guides, and
    ``SKILL.md`` names each one so an agent can find when to load it."""
    skill = REPO_ROOT / "src/booley/data/skills/booley-setup"
    names = {"cocotb.md", "synth.md", "commercial-eda.md", "firmware-builds.md", "reporting.md"}
    assert {path.name for path in (skill / "refs").glob("*.md")} == names
    routing = (skill / "SKILL.md").read_text(encoding="utf-8")
    assert [name for name in sorted(names) if f"`refs/{name}`" not in routing] == []


def test_skill_local_markdown_references_resolve() -> None:
    """A skill's ``*.md`` code spans resolve from the citing file or the skill root."""
    missing: list[str] = []
    skills = REPO_ROOT / "src/booley/data/skills"
    for document in sorted(skills.rglob("*.md")):
        skill = skills / document.relative_to(skills).parts[0]
        for span in _code_spans(document):
            if (
                not span.endswith(".md")
                or any(char in span for char in " *{<")
                or span.startswith(("/", "$", ".booley/"))
                or span in _PROJECT_FILES
            ):
                continue
            candidates = [(base / span).resolve() for base in (document.parent, skill)]
            if not any(
                path.is_file() and path.is_relative_to(skill.resolve()) for path in candidates
            ):
                missing.append(f"{document.relative_to(skills).as_posix()}: {span}")
    assert not missing, f"unresolved skill-local references: {missing}"


# The site moved from GitHub's project-site host to its own domain. GitHub
# redirects the old URLs, but new text must name SITE_URL so that links do not
# depend on that redirect. The Codespaces demo and the site's page listing demos
# are removed (#4776), so no file links them; the hosted demo's page is
# booley.dev/demo/. These files keep retired links on purpose.
_RETIRED_SITE_LINKS = (
    r"boldaxolotl\.github\.io|codespaces\.new|booley\.dev/demos|demos\.md|\.\./demos/"
)
_RETIRED_LINKS_ALLOWED = {
    "CHANGELOG.md",  # release history
    ".github/workflows/pages.yml",  # documents the redirect setting
    "tests/docs/test_links.py",  # this guard
}


def test_tracked_files_link_no_retired_site_location() -> None:
    """Old-host and Codespaces demo links pass the link check above (another host), so catch them here."""
    # Exit 1 means no match, checked below.
    result = run_bounded_child(["git", "grep", "-l", "-E", _RETIRED_SITE_LINKS], cwd=REPO_ROOT)
    assert result.returncode in (0, 1), result.stderr
    stale = sorted(
        path
        for path in set(result.stdout.splitlines()) - _RETIRED_LINKS_ALLOWED
        if not path.startswith("changelog.d/")  # entries become CHANGELOG.md text
    )
    assert not stale, (
        f"retired site links (use {SITE_URL} for the old host; drop Codespaces demo links) in: {stale}"
    )


@pytest.fixture(scope="module")
def rendered_packaged_docs() -> dict[str, str]:
    """Return every shipped doc as the build renders it, keyed by flat file name (#3658).

    The packaged directory is Git-ignored build output, so these checks render the
    sources through the production renderer instead of reading it.
    """
    return {
        posixpath.basename(source): text
        for source, text in rendered_shipped_docs(REPO_ROOT).items()
    }


def test_packaged_doc_links_resolve_to_sibling_files(
    rendered_packaged_docs: dict[str, str],
) -> None:
    """A shipped doc's link to a shipped doc is a bare sibling file name with a live anchor."""
    failures: list[str] = []
    for name, text in rendered_packaged_docs.items():
        for destination in _text_destinations(text):
            parts = urlsplit(destination)
            if parts.scheme or parts.netloc or not parts.path:
                continue  # external URL or in-page anchor
            if (
                parts.path != posixpath.basename(parts.path)
                or parts.path not in rendered_packaged_docs
            ):
                failures.append(f"{name}: {destination} is not a sibling packaged doc")
                continue
            fragment = unquote(parts.fragment)
            if fragment and fragment not in _text_anchors(rendered_packaged_docs[parts.path]):
                failures.append(f"{name}: {destination} -> {parts.path} has no anchor #{fragment}")
    assert not failures, "\n".join(failures)


def test_packaged_docs_link_no_unshipped_doc(rendered_packaged_docs: dict[str, str]) -> None:
    """No packaged link on the docs site or GitHub points back at an unshipped repo doc.

    A site or blob link to a shipped doc is rewritten to a sibling, so any that remains
    names a doc that is not shipped and must be plain text.
    """
    failures: list[str] = []
    for name, text in rendered_packaged_docs.items():
        for destination in _text_destinations(text):
            parts = urlsplit(destination)
            if parts.scheme not in {"http", "https"}:
                continue  # sibling links are checked above
            target = _web_path(parts.netloc.casefold(), parts.path)
            if target is not None:
                failures.append(f"{name}: {destination} -> {target.relative_to(REPO_ROOT)}")
    assert not failures, "links to docs that are not shipped must be plain text:\n" + "\n".join(
        failures
    )
