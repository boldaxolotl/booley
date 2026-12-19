# Type-checking `tests/` with Pyright

Booley scopes Pyright to `src/booley` (`[tool.pyright] include = ["src/booley"]`)
and does not run Pyright over `tests/`. `tests/ci/test_pyright_scope.py` holds
that scope with `EXCLUDE_CEILING = 0`, using the checks in
`.github/scripts/pyright_scope.py`.

## Why this is out of scope

- **Measured cost and noise:** Running Pyright over `src/booley` (684 files)
  takes ~18.5s with 0 errors. Running it over `tests/` (997 files) adds ~33.4s
  and reports 2,914 pre-existing errors (`tests/harness/` alone has 279 errors
  across 52 of 164 files, dominated by test-idiom `reportArgumentType` and
  `reportOptionalMemberAccess` diagnostics).
- **Partial checks do not solve the motivating case:** Stale call sites after a
  `src/booley` refactor live in untouched test files (as in #6100). A
  changed-test-only check misses them, while an affected-test wrapper pulls in
  untouched test files and trips on pre-existing errors unless Booley maintains
  thousands of test type fixes or a custom diagnostic filter.
- **Redundant with pytest:** Running pytest already catches stale test call
  sites deterministically, and a quick `grep` during signature refactors
  surfaces callers immediately without adding CI runtime or maintenance bloat.

## When to reconsider

Reopen only if Pyright's runtime over `tests/` becomes negligible and the test
suite is otherwise kept type-clean enough that checking callers adds signal
without a parallel exclusion or filter layer.

## Prior requests

- #6652: "pyright: catch stale test call sites against src/booley before slow
  test runs"
