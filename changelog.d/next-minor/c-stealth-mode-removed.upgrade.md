- **Stealth Mode removed.** `[stealth]` (including `enabled = false`,
  `ignore_native_cores`, and vocabulary filters), `booley init --scaffold
  --stealth`, `.booley/cores/` discovery, and `.booley/.git` pairing are
  removed; Booley refuses Project commands while `[stealth]` exists and stops
  `measure`/`review`/`--baseline` with `.booley/.git`. Leftover
  `.booley-projected-*.core` files are deleted on the next Flow run or `booley
  init`.
  - **Action:** Move authored `.core` files from `.booley/cores/` into the RTL
    repo (use empty `FUSESOC_IGNORE` files in vendored directories to hide
    them), copy custom push-filter terms into your own hook, archive and remove
    `.booley/.git`, delete `[stealth]` from `booley.toml`, and run `booley init`
    to remove Booley hook shims
    ([#6967](https://github.com/boldaxolotl/Booley/issues/6967),
    [#6968](https://github.com/boldaxolotl/Booley/issues/6968),
    [#7106](https://github.com/boldaxolotl/booley/issues/7106)).
