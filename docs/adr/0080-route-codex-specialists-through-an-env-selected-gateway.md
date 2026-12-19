# Route Codex Specialists through an env-selected gateway

Status: accepted

## Context

An operator may run a gateway that fronts and bills the model service. Codex
must run against it with no native OpenAI credential, login or `auth.json` in
the Sandbox. A Codex custom provider with an `auth` command sends the command's
output as the bearer token, and it inherits Codex's environment.

## Decision

### Selection and scope

- Only Codex may be on the gateway. `[agent.auth] codex = "gateway"` selects it
  in a Booley-issued Sandbox, `BOOLEY_PRIMARY_AUTH=gateway` in a hand-written
  one; `claude = "gateway"` is malformed. The per-CLI record also governs
  interactive Codex, whichever CLI is the default.
- `BOOLEY_GATEWAY_URL` and the one token source come only from the environment;
  a `booley.toml` knob would commit a secret's location.
- Only a Sandbox honors the policy, because a host export would silently change
  what a host run bills; the host ignores it and Doctor warns. An issued
  Sandbox forwards only `${localEnv:...}` references, never values or a model
  pin. Validation refuses anything else, including a Codex login seed.
- No native credential variable or `auth.json` reaches Codex, and the token
  stays out of the generated MCP server environment.
- A missing or non-`https` URL, userinfo or whitespace in it, or a missing
  token fails before any spawn, naming the variable and never echoing a value.

### Token delivery

- The token never reaches a config file or process argument: a Booley provider
  `auth` helper prints it from the inherited environment. The helper imports no
  Project code, so a Project `booley/` directory cannot shadow it.
- The generated config explicitly excludes the token from Codex's tool
  environments, and turns the priority tier off because gateways reject it.
- Set exactly one of the token and the token command. The command must be safe
  to run repeatedly and concurrently; its stderr is shown on failure, its
  stdout never. Whoever can run it can mint a token.
- For Specialists the spawning Booley process runs the command, caches the
  result briefly in memory and passes it as a static token, removing the command
  variable. A helper could not cache or retry, and Codex runs it several times
  per launch. An HTTP 401 drops the cache and retries once. A token expiring
  mid-run is out of scope.
- Interactive Codex has no spawning Booley process, so the helper runs the
  command uncached. The command variable stays visible to Codex's shell tools so
  `booley` commands there reach the gateway; a static token is hidden.

### Registrar and text-only Specialists

- The in-Sandbox registrar owns the provider table. It writes provider
  selection, model pin and `fast_mode = false` only when absent: user keys win,
  with a warning when they defeat the gateway. The token exclusion extends any
  existing list.
- Text-only Specialists use the same provider. Booley generates their
  model-catalog entry, with tools off and a short Booley prompt, because the
  native login that fills Codex's cache is excluded. Likewise outside the
  gateway when the cache lacks the model. An unreadable, malformed or
  ambiguous cache still fails loud. A run without a tool allowlist gets no MCP
  server.

### Claude never sees the gateway

In an issued Sandbox with Codex on the gateway, Booley blanks the gateway
variables for every Claude process it starts or configures and sets a marker so
Doctor can tell "hidden" from "never configured". Hand-written Sandboxes keep
their environment. This is not an isolation boundary: terminals, hooks, the HTTP
MCP server, same-user processes and a Claude panel opened before the first start
hook can still see the values; a short-lived token limits exposure. A `booley`
command in Claude's shell cannot reach the gateway. `ANTHROPIC_AUTH_TOKEN` is
scrub-only: it is removed where disallowed and never forwarded into a Sandbox
spec.

## Rejected alternatives

- **`-c` overrides or `env_key` provider auth:** the first exposes the token in
  process arguments, the second has no refresh path.
- **The MCP HTTP server as a token cache:** it would serve bearer tokens on
  loopback to any Sandbox process.
- **Refusing text-only runs under the gateway:** no coverage analysis there.

## Consequences

- VS Code must start from a shell exporting the gateway variables; the spec's
  initialize step refuses the Sandbox without them.
- Operator setup lives in [GATEWAY.md](../internals/GATEWAY.md).
