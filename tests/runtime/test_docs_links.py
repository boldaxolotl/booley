"""User-doc links Booley prints point at published site pages (ADR 0081)."""

from __future__ import annotations

import ast
import re
from itertools import pairwise
from pathlib import Path

import pytest
from tests.docs.test_links import _markdown_anchors

from booley.runtime.docs_links import CONTRIBUTOR_DOCS, SITE_DOCS, USER_DOCS, docs_url
from booley.runtime.images.packaged_docs import PLAIN_TEXT_TARGETS, SHIPPED_DOCS

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = REPO_ROOT / "src/booley"
USER_DOCS_DIR = REPO_ROOT / "docs/user"
_USER_DOC_PATH = re.compile(
    r"docs/user/|\b(?:" + "|".join(re.escape(doc.file) for doc in USER_DOCS) + r")\b"
)
# Modules whose string literals may name user docs by repo path or file name.
_REPO_PATH_ALLOWED = {
    # The slug table itself.
    "runtime/docs_links.py",
    # Locates the packaged TROUBLESHOOTING.md mirror on disk.
    "runtime/paths.py",
    # Owns the shipped-doc allowlist and renders the packaged copies, not printed links.
    "runtime/images/packaged_docs.py",
}


def _python_sources() -> list[Path]:
    """Return Booley's Python sources; packaged data is agent-facing."""
    return [path for path in SOURCE_ROOT.rglob("*.py") if "data" not in path.parts]


def _calls_to(tree: ast.AST, function: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == function
    ]


def _docs_url_calls(tree: ast.AST) -> list[ast.Call]:
    return _calls_to(tree, "docs_url")


def _exempt_ids(tree: ast.AST) -> set[int]:
    """Return ``id()`` of docstrings and ``docs_url()``/``sandbox_doc_path()`` arguments."""
    calls = _docs_url_calls(tree) + _calls_to(tree, "sandbox_doc_path")
    ids = {id(arg) for call in calls for arg in call.args}
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


@pytest.mark.parametrize("slug", ["goal-mode", "stealth", "features", "specialists", "worktrees"])
def test_retired_guide_is_gone_and_unlinked(slug: str) -> None:
    """A retired user guide and every registration, sidebar parent or link to it are gone."""
    file = f"{slug.upper()}.md"
    assert not (USER_DOCS_DIR / file).exists()
    assert file not in {doc.file for doc in USER_DOCS}
    assert file not in {doc.parent for doc in USER_DOCS}
    assert slug not in {doc.slug for doc in USER_DOCS}
    assert not any(file in target for target in SHIPPED_DOCS)
    assert not any(file in target for target in PLAIN_TEXT_TARGETS)
    landing = REPO_ROOT / "website/docs/docs/index.md"
    roots = (SOURCE_ROOT, USER_DOCS_DIR, REPO_ROOT / "docs/internals", REPO_ROOT / "qa")
    paths = [path for root in roots for path in sorted([*root.rglob("*.md"), *root.rglob("*.py")])]
    site_link = re.compile(rf"(?:docs/|\.\./){re.escape(slug)}/")
    linked = [
        str(path.relative_to(REPO_ROOT))
        for path in [*paths, REPO_ROOT / "README.md", REPO_ROOT / "docs/GLOSSARY.md"]
        if "validation" not in path.parts
        and (
            file in path.read_text(encoding="utf-8")
            or site_link.search(path.read_text(encoding="utf-8"))
        )
    ]
    assert linked == []
    assert f"{slug}/" not in landing.read_text(encoding="utf-8")


def test_user_docs_table_matches_docs_user() -> None:
    files = [doc.file for doc in USER_DOCS]
    slugs = [doc.slug for doc in USER_DOCS]
    assert sorted(files) == sorted(path.name for path in USER_DOCS_DIR.glob("*.md"))
    assert len(set(slugs)) == len(slugs)


def test_contributor_docs_are_published_once_beside_the_user_docs() -> None:
    """Contributor docs live outside docs/user/ and clash with no user doc's page."""
    for doc in CONTRIBUTOR_DOCS:
        assert (REPO_ROOT / doc.path).is_file(), doc.path
        assert doc.directory != "docs/user", doc.file
    assert SITE_DOCS == USER_DOCS + CONTRIBUTOR_DOCS
    assert len({doc.file for doc in SITE_DOCS}) == len(SITE_DOCS)
    assert len({doc.slug for doc in SITE_DOCS}) == len(SITE_DOCS)


def test_printed_links_cover_user_docs_only() -> None:
    """Booley prints links to user docs; contributor docs are site-only."""
    with pytest.raises(KeyError):
        docs_url(CONTRIBUTOR_DOCS[0].file)


def test_each_sidebar_section_is_contiguous() -> None:
    """The sidebar starts a new group whenever the section changes."""
    sections = [doc.section for doc in SITE_DOCS]
    starts = [
        section
        for index, section in enumerate(sections)
        if index == 0 or section != sections[index - 1]
    ]
    assert len(starts) == len(set(starts)), starts


def test_child_docs_follow_their_parent_in_the_same_section() -> None:
    """The sidebar indents a child doc under its parent, so it follows the parent or a sibling."""
    for previous, doc in pairwise(SITE_DOCS):
        if doc.parent is not None:
            assert doc.parent in (previous.file, previous.parent), doc.file
            assert previous.section == doc.section, doc.file
    assert USER_DOCS[0].parent is None


def test_docs_url_calls_name_published_docs_and_headings() -> None:
    failures = []
    calls = 0
    for path in _python_sources():
        for node in _docs_url_calls(ast.parse(path.read_text(encoding="utf-8"))):
            calls += 1
            args = [ast.literal_eval(arg) for arg in node.args]
            where = f"{path.relative_to(REPO_ROOT)}:{node.lineno}"
            try:
                docs_url(*args)
            except KeyError:
                failures.append(f"{where}: unpublished doc {args[0]}")
                continue
            if len(args) > 1 and args[1] not in _markdown_anchors(USER_DOCS_DIR / args[0]):
                failures.append(f"{where}: {args[0]} has no heading #{args[1]}")
    assert calls, "no docs_url() calls found"
    assert not failures, failures


def test_printed_messages_link_user_docs_on_the_site() -> None:
    offenders = []
    for path in _python_sources():
        module = path.relative_to(SOURCE_ROOT).as_posix()
        if module in _REPO_PATH_ALLOWED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        exempt = _exempt_ids(tree)
        offenders += [
            f"{module}:{node.lineno}: {node.value!r}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in exempt
            and _USER_DOC_PATH.search(node.value)
        ]
    assert not offenders, "use booley.runtime.docs_links.docs_url():\n" + "\n".join(offenders)


def test_sandbox_doc_path_calls_name_shipped_docs() -> None:
    shipped = {Path(source).name for source in SHIPPED_DOCS}
    calls = [
        (path, call)
        for path in _python_sources()
        for call in _calls_to(ast.parse(path.read_text(encoding="utf-8")), "sandbox_doc_path")
    ]
    assert calls, "no sandbox_doc_path() calls found"
    unshipped = [
        f"{path.relative_to(REPO_ROOT)}:{call.lineno}"
        for path, call in calls
        if ast.literal_eval(call.args[0]) not in shipped
    ]
    assert not unshipped, f"sandbox_doc_path() must name a shipped doc: {unshipped}"


def test_metric_driven_development_guide_is_registered_under_get_started() -> None:
    """The guide follows Usage in "Get started", has its published URL, and is packaged."""
    from booley.runtime.images.packaged_docs import render_packaged_doc

    files = [doc.file for doc in USER_DOCS]
    entry = USER_DOCS[files.index("METRIC-DRIVEN-DEVELOPMENT.md")]
    assert (entry.slug, entry.title, entry.section) == (
        "metric-driven-development",
        "Metric-Driven Development",
        "Get started",
    )
    assert files[files.index("USAGE.md") + 1] == entry.file
    assert docs_url(entry.file) == "https://booley.dev/docs/metric-driven-development/"
    assert entry.path in SHIPPED_DOCS
    text = (REPO_ROOT / entry.path).read_text(encoding="utf-8")
    assert render_packaged_doc(entry.path, text)
