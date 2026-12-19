# Publish the user docs on the project site

Status: accepted

## Context

People read Booley's user docs on GitHub, on the PyPI project page (which
cannot resolve the README's relative links) and through URLs Booley prints.
Repository paths mean nothing to someone who installed from PyPI. The Markdown
under `docs/user/` also has many non-human readers: packaged copies, source and
test references, and agents.

## Decision

- The project site at `https://booley.dev/` is the canonical human-facing URL
  for the user docs, with heading anchors equal to GitHub's.
  `booley.runtime.docs_links` holds the one site URL and the file-to-slug table.
  Printed links and the README go through it. Released binaries print these
  URLs, so slugs and anchors are a public contract.
- Links printed by earlier releases name the former GitHub Pages address.
  GitHub redirects them only while the repository's Pages custom domain is set,
  so that setting must stay and the domain must not lapse.
- The docs are published, not moved: `docs/user/` stays the only authored copy
  and the site build reads it in place. The site tracks `main`, not the latest
  release, and its landing page says so.
- The Sandbox has no repository checkout, so agent-facing text (packaged
  skills, the cheatsheet, generated config comments, runtime messages) cites
  the doc copies at `/booley-docs/<FILE>` and marks any other doc
  `(host doc, not shipped)`.
- The build step renders those copies from an allowlist, rewriting links so
  they resolve in one flat directory, and copies `CHANGELOG.md` into a packaged
  location. Both are Git-ignored: nothing commits or syncs them, and tests read
  the rendered output. A checkout that has not been built has neither.
- A short list of contributor docs is also published, in an "Internals" group,
  from `docs/internals/`. Their links to published files stay on the site, other
  links go to GitHub, and `docs_url()` covers user docs only.

## Rejected alternatives

- **Move the docs into `website/`:** every reference would change and GitHub
  rendering of `docs/user/` would break, for no gain.
- **Committed copies or symlinks under `website/docs/`:** copies drift;
  symlinks break on Windows and in some packaging paths.
- **Copy the files in a CI step before the site build:** local and deployed
  builds would differ, and the slug table could diverge.
- **A setuptools build hook or custom backend for the Sandbox copies:** backend
  code runs in every isolated build; build scripts already render first.
- **Committed Sandbox copies regenerated at release:** they would drift and
  tests would read stale text.

## Consequences

- Printed links work for PyPI installs and survive repository reorganization
  while the slug table and headings stay stable.
- Tests fail when a printed link names an unpublished doc or missing heading,
  when a message names a user doc by repository path instead of its site URL,
  and when agent-facing text cites an unshipped doc without the host-doc marker.
- A docs fix reaches the site on merge, so readers can see behavior newer than
  their installed version.
