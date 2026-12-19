# Automated glossary `_Avoid_` term linter

Booley does not run a generic automated linter over the `_Avoid_` lists in its
canonical glossaries (`GLOSSARY-MAP.md`). Glossary `_Avoid_` entries remain
contextual prose guidance enforced in review, supplemented by targeted
architecture tests for specific completed renames (such as
`tests/architecture/test_retired_mode_term.py`).

## Why this is out of scope

- **`_Avoid_` entries are contextual, not globally banned:** Across the five
  canonical glossaries, 7 of the 186 multi-word `_Avoid_` phrases are
  themselves canonical Booley terms for other concepts (`Project Setup`,
  `Project Initialization`, `Booley Flow`, `QA Run`, `waveform viewer`,
  `Coverage Record`), many entries carry contextual qualifiers, and dozens of
  multi-word entries legitimately appear in existing `src/` and `docs/` text.
- **Hand-curated mirror lists add bloat:** Avoiding false positives requires
  either a complex allowlist or a separate curated subset of phrases kept in
  sync with the glossaries. When a specific retired term causes recurring
  regressions, a small targeted architecture test already guards it without
  adding another changed-lines script to CI and Agent Readiness.

## When to reconsider

Reopen only if review repeatedly misses the same unambiguous non-canonical
phrases across many PRs and targeted retired-term tests prove too narrow.

## Prior requests

- #6654: "docs/architecture check: flag unambiguous glossary `_Avoid_` terms in
  changed lines"
