- **Synthesis and Agent retries.** Fixed `--no-flatten` losing hierarchy on
  `slang` ([#7035](https://github.com/boldaxolotl/booley/issues/7035)), added
  tristate bus and tristate-buffer port handling in ASIC synthesis (failing
  constant-plus-driver nets as multi-driven instead of `WARN`), and stopped
  Agent/Specialist calls from retrying non-transient errors that merely contain
  "500" or "connection".
