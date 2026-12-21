"""Publish the repository's user docs (docs/user/) on the project site.

docs/user/*.md stays the only authored copy (ADR 0081). This MkDocs hook adds
each file to the build as a virtual page ``docs/<NAME>.md`` served at
``/docs/<slug>/``, so the relative links between the user docs keep working
and MkDocs validates their anchors. Strict-mode warnings therefore name the
virtual path: ``docs/USAGE.md`` means ``docs/user/USAGE.md``.

A few contributor docs (``CONTRIBUTOR_DOCS``, such as
docs/internals/ARCHITECTURE.md) are published the same way, after the user
docs, and also stay where they are in the repository.

The slug table comes from src/booley/runtime/docs_links.py, the same table
Booley's printed links use. It is loaded by path because the site toolchain
does not install booley.

After the build, ``llms.txt`` and ``llms-full.txt`` are written to the site root
(an index of the published docs and the full text of the user docs, for agents), and
Pagefind indexes the site for the header search field.
"""

from __future__ import annotations

import html
import importlib.util
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[2]
USER_DOCS_DIR = REPO / "docs" / "user"
GITHUB_BLOB = "https://github.com/boldaxolotl/booley/blob/main/"


def _load_docs_links():
    path = REPO / "src" / "booley" / "runtime" / "docs_links.py"
    spec = importlib.util.spec_from_file_location("booley_docs_links", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load the docs slug table from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # NamedTuple needs its module importable by name
    spec.loader.exec_module(module)
    return module


docs_links = _load_docs_links()
_FILE_BY_SLUG = {doc.slug: doc.file for doc in docs_links.SITE_DOCS}
# Published docs by virtual name (docs/<NAME>.md) and by repository path.
_DOC_BY_FILE = {doc.file: doc for doc in docs_links.SITE_DOCS}
_DOC_BY_PATH = {doc.path: doc for doc in docs_links.SITE_DOCS}
if len(_DOC_BY_FILE) != len(docs_links.SITE_DOCS):
    raise ValueError("two published docs share a file name, so their site pages would clash")
# Inline Markdown link and image destinations: ](target) or ](<target>).
_LINK = re.compile(r"(\]\(\s*<?)([^)\s>]+)")
_FENCE = re.compile(r"^ *(```+|~~~+)")
_GITHUB_BLOB_URL = re.compile(
    r"^https://github\.com/boldaxolotl/booley/blob/main/(?P<path>[^#?]+)", re.IGNORECASE
)


# ------------------------------------------------------------ link rewriting
def _virtual_path(repo_path: PurePosixPath) -> str | None:
    """Return the virtual docs/ path of a published repository file, else None.

    Everything under docs/user/ (docs and assets) mirrors to docs/; a
    contributor doc maps to its file name.
    """
    if repo_path.parts[:2] == ("docs", "user") and len(repo_path.parts) > 2:
        return PurePosixPath(*repo_path.parts[2:]).as_posix()
    doc = _DOC_BY_PATH.get(repo_path.as_posix())
    return None if doc is None else doc.file


def _site_relative(url: str) -> str | None:
    """Map a public URL of a published doc (GitHub or site) to the virtual docs/ path."""
    parts = urlsplit(url)
    fragment = f"#{parts.fragment}" if parts.fragment else ""
    github = _GITHUB_BLOB_URL.match(url)
    if github:
        virtual = _virtual_path(PurePosixPath(github.group("path")))
        return None if virtual is None else virtual + fragment
    site = urlsplit(docs_links.SITE_URL)
    if parts.netloc != site.netloc or not parts.path.startswith(f"{site.path}docs/"):
        return None
    rest = parts.path.removeprefix(f"{site.path}docs/")
    if rest.startswith("assets/"):
        return rest + fragment
    slug = rest.strip("/")
    if not slug:
        return None  # the landing page itself
    if slug not in _FILE_BY_SLUG:
        raise ValueError(f"no published user doc at {url}")
    return _FILE_BY_SLUG[slug] + fragment


def _rewrite_target(target: str, repo_dir: PurePosixPath | None) -> str:
    if "://" in target:
        return _site_relative(target) or target
    if repo_dir is None or target.startswith(("#", "mailto:")):
        return target
    path, hash_mark, fragment = target.partition("#")
    resolved = PurePosixPath(*_normalized_parts(repo_dir / path))
    virtual = _virtual_path(resolved)
    if virtual is not None:
        return f"{virtual}{hash_mark}{fragment}"
    return f"{GITHUB_BLOB}{resolved}{hash_mark}{fragment}"


def _normalized_parts(path: PurePosixPath) -> list[str]:
    parts: list[str] = []
    for part in path.parts:
        if part == "..":
            if not parts:
                raise ValueError(f"link escapes the repository: {path}")
            parts.pop()
        elif part != ".":
            parts.append(part)
    return parts


def rewrite_links(markdown: str, repo_dir: PurePosixPath | None) -> str:
    """Point a docs page's links where they work on the site.

    - Public URLs of a published doc (GitHub blob or site) become relative
      virtual paths, so MkDocs checks the anchor and ``mkdocs serve`` stays local.
    - When ``repo_dir`` (the page's directory in the repository) is given,
      relative links to published files become virtual paths, and links to
      anything else become GitHub URLs on ``main``.

    Fenced code blocks are left alone.
    """
    return _map_link_targets(markdown, lambda target: _rewrite_target(target, repo_dir))


def _map_link_targets(markdown: str, rewrite: Callable[[str], str]) -> str:
    """Apply ``rewrite`` to every inline link target outside fenced code blocks."""
    lines = markdown.split("\n")
    fence = None
    for index, line in enumerate(lines):
        match = _FENCE.match(line)
        if fence:
            fence = None if match and match.group(1).startswith(fence) else fence
            continue
        if match:
            fence = match.group(1)
            continue
        lines[index] = _LINK.sub(lambda m: m.group(1) + rewrite(m.group(2)), line)
    return "\n".join(lines)


# ------------------------------------------------------- llms.txt and llms-full.txt
LLMS_NOTICE = (
    "This site tracks Booley's `main` branch and may differ from the installed version. "
    "Inside the Sandbox, the version-matched docs are in `/booley-docs/`; "
    "on the host, `booley <command> --help` matches the installed version."
)


def _site_page(doc) -> str:
    return f"{docs_links.SITE_URL}docs/{doc.slug}/"


def _absolute_target(target: str, doc) -> str:
    """Return a link target of ``doc`` as an absolute URL; an unresolvable one raises KeyError."""
    resolved = _rewrite_target(target, PurePosixPath(doc.directory))
    if "://" in resolved or resolved.startswith("mailto:"):
        return resolved
    path, hash_mark, fragment = resolved.partition("#")
    if path.startswith("assets/"):
        return f"{docs_links.SITE_URL}docs/{path}{hash_mark}{fragment}"
    page = _site_page(_DOC_BY_FILE[path]) if path else _site_page(doc)
    return f"{page}{hash_mark}{fragment}"


def llms_txt(summary: str) -> str:
    """Return the llmstxt.org index of every published doc, grouped by sidebar section."""
    lines = [
        "# Booley",
        "",
        f"> {summary}",
        "",
        LLMS_NOTICE,
        "",
        f"The full text of the user docs is at {docs_links.SITE_URL}llms-full.txt.",
    ]
    section = None
    for doc in docs_links.SITE_DOCS:
        if doc.section != section:
            section = doc.section
            lines += ["", f"## {section}", ""]
        lines.append(f"- [{doc.title}]({_site_page(doc)})")
    return "\n".join(lines) + "\n"


def llms_full_txt() -> str:
    """Return the user docs as one Markdown file whose links are all absolute URLs."""
    parts = [f"# Booley user docs\n\n> {LLMS_NOTICE}"]
    for doc in docs_links.USER_DOCS:
        text = (REPO / doc.path).read_text(encoding="utf-8")
        body = _map_link_targets(text, lambda target, doc=doc: _absolute_target(target, doc))
        parts.append(f"Source: {_site_page(doc)}\n\n{body.rstrip(chr(10))}")
    return "\n\n---\n\n".join(parts) + "\n"


def write_llms_files(site_dir: Path, summary: str) -> None:
    """Write llms.txt and llms-full.txt into the built site."""
    (site_dir / "llms.txt").write_text(llms_txt(summary), encoding="utf-8")
    (site_dir / "llms-full.txt").write_text(llms_full_txt(), encoding="utf-8")


# ------------------------------------------------------------- MkDocs events
def on_files(files, config):
    """Add every published doc as a page at docs/<slug>/ and docs/user/assets/ as files."""
    from mkdocs.structure.files import File

    for doc in docs_links.SITE_DOCS:
        page = File.generated(config, f"docs/{doc.file}", abs_src_path=str(REPO / doc.path))
        page.dest_uri = f"docs/{doc.slug}/index.html"
        files.append(page)
    for asset in sorted((USER_DOCS_DIR / "assets").iterdir()):
        files.append(File.generated(config, f"docs/assets/{asset.name}", abs_src_path=str(asset)))
    return files


def on_serve(server, config, builder):  # noqa: ARG001 — MkDocs passes hook arguments by keyword
    server.watch(str(USER_DOCS_DIR))
    for doc in docs_links.CONTRIBUTOR_DOCS:
        server.watch(str(REPO / doc.path))
    server.watch(str(REPO / "src" / "booley" / "runtime" / "docs_links.py"))
    return server


def on_env(env, config, files):  # noqa: ARG001 — MkDocs passes hook arguments by keyword
    """Expose the docs reading order to the templates."""
    env.globals["user_docs"] = [
        {
            "title": doc.title,
            "section": doc.section,
            "child": doc.parent is not None,
            "url": f"docs/{doc.slug}/",
            "src_uri": f"docs/{doc.file}",
        }
        for doc in docs_links.SITE_DOCS
    ]
    return env


def on_page_markdown(markdown, page, config, files):  # noqa: ARG001 — MkDocs passes hook arguments by keyword
    """Give docs pages their template, source link, and site-ready links."""
    src_uri = page.file.src_uri
    if not src_uri.startswith("docs/"):
        return markdown
    page.meta["template"] = "doc.html"
    page.meta["doc_section"] = True  # base.html marks the header's Docs link current
    doc = _DOC_BY_FILE.get(src_uri.removeprefix("docs/"))
    if doc is None:
        return rewrite_links(markdown, None)  # the landing page: no repository-relative links
    page.meta["doc_source"] = f"{GITHUB_BLOB}{doc.path}"
    return rewrite_links(markdown, PurePosixPath(doc.directory))


def on_page_content(content, page, config, files):  # noqa: ARG001 — MkDocs passes hook arguments by keyword
    """Check heading IDs match GitHub's, and let wide tables scroll."""
    if page.meta.get("doc_source"):
        _check_github_anchors(page.toc, page.file.src_uri)
    if page.meta.get("doc_section"):
        content = content.replace("<table>", '<div class="doc-table"><table>')
        content = content.replace("</table>", "</table></div>")
    return content


def _check_github_anchors(toc, src_uri: str) -> None:
    """Fail the build when a site heading ID differs from GitHub's.

    Links into the docs (and printed docs_url anchors) must work on both. The
    usual cause is a repeated heading: GitHub suffixes ``-1``, the site ``_1``.
    """
    mismatches = []
    stack = list(toc)
    while stack:
        item = stack.pop()
        stack.extend(item.children)
        expected = docs_links.github_anchor(html.unescape(item.title))
        if item.id != expected:
            mismatches.append(f"{item.title!r}: site #{item.id}, GitHub #{expected}")
    if mismatches:
        raise ValueError(f"{src_uri} heading IDs differ from GitHub: {'; '.join(mismatches)}")


def on_post_build(config):
    """Write llms.txt and llms-full.txt, then index the site for search; a failure fails the build."""
    write_llms_files(Path(config.site_dir), config.site_description)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pagefind",
            "--site",
            config.site_dir,
            "--exclude-selectors",
            ".headerlink",
        ],
        check=True,
        timeout=300,
    )
