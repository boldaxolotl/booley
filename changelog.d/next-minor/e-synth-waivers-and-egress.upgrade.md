- **Synth Waivers, egress probes, and baseline exports.**
  - Replace refused `expected_latches` and `expected_comb_loops` under
    `[flows.synth]`/`[flows.fpga]` with `[[synth_waivers]]` (`module`, `kind`,
    `reason`), and remove `"synth-waivers"` from `[features].enable`. Unwaived
    latches/loops fail (including ones optimization removed), report
    `conditions` use `unexpected_*`, `--baseline` reruns fresh, and the first
    FPGA build misses cache once
    ([Synth Waivers](https://github.com/boldaxolotl/Booley/blob/main/docs/user/FLOW-SYNTH.md#synth-waivers),
    [#7188](https://github.com/boldaxolotl/Booley/issues/7188)).
  - In `proxy` Sandboxes, `booley doctor` fails unwaivably on unreachable proxy
    (`sandbox.egress-proxy`) or open direct egress (`sandbox.direct-egress`):
    fix egress or set `BOOLEY_EGRESS=unproxied`, and remove `"egress-probes"`
    from `[features].enable`
    ([Sandbox egress](https://github.com/boldaxolotl/Booley/blob/main/docs/user/DOCTOR.md#sandbox-egress),
    [#5939](https://github.com/boldaxolotl/Booley/issues/5939)).
  - `synth --baseline` and `fpga --baseline` export to `TMPDIR` without `.git`;
    repos using Git LFS, filters, `working-tree-encoding`, or hooks invoking
    `git` in baselines are refused.
