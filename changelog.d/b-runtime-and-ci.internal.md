- **Runtime and CI hardening.** Switched Claude MCP routing to
  `X-Booley-Checkout`/`X-Booley-T3-Thread` headers
  ([#6290](https://github.com/boldaxolotl/Booley/issues/6290)), unified
  official-release `bootstrap` image planning and untagged staging
  ([#6360](https://github.com/boldaxolotl/Booley/issues/6360),
  [#7373](https://github.com/boldaxolotl/Booley/issues/7373)), removed Icarus
  build reuse ([#4362](https://github.com/boldaxolotl/Booley/issues/4362)),
  aligned Doctor credential checks with the runtime resolver, queued Simulation
  Record items in submission order after shared builds, removed `booley_sleep`,
  `BOOLEY_MCP_DEBUG_TOOLS`, and unreleased-key refusals, and added single serial
  pytest reruns in CI
  ([#4412](https://github.com/boldaxolotl/Booley/issues/4412)).
