# Hand-written devcontainer specs

`booley init` issues a Project's Sandbox spec and keeps it in the host's
private store, not in the Project ([ADR
0105](../adr/0105-keep-the-issued-sandbox-spec-only-in-the-private-store.md)).
A Sandbox started from a `devcontainer.json` written by hand, such as the
Codespace of the
[picorv32 demo](https://github.com/boldaxolotl/booley-prj-picorv32), is not
issued by Booley: its spec must contain the following or the Sandbox will not
start.

## Sandbox egress mode (`BOOLEY_EGRESS`)

In `containerEnv`, set `BOOLEY_EGRESS=unproxied` when the container cannot
reach Booley's egress proxy, as in a Codespace. Booley never guesses it from the
platform, and it must match the host `[sandbox] egress` setting
([ADR 0077](../adr/0077-declare-unproxied-sandboxes-explicitly.md) has the modes).

A `proxy` spec whose proxy runs in the same container passes its loopback proxy
URL in `HTTPS_PROXY`/`HTTP_PROXY` and blocks direct egress with its own rules,
for example root-owned firewall rules that let only the proxy's user out. With
the `egress-probes` Feature Flag on, Doctor connects to the proxy and FAILs
`sandbox.direct-egress` when a public address (Cloudflare on 443 and 53, root
server A on 53, IPv4 and IPv6) is reachable. The probes run as the user Doctor
runs as, so the rules must block that user, not only the agent's. Rules must
drop, or reject as unreachable: a reject that answers like a closed port reads
as open egress. The FAIL cannot be waived; drop direct egress or declare
`BOOLEY_EGRESS=unproxied`.

## Agent app in a hand-written spec (`BOOLEY_AGENT_APP`)

In `containerEnv`, set `BOOLEY_AGENT_APP` to `claude`, `codex`, `none`, or
`auto`. Set `BOOLEY_CONTAINER=1` too when the image has neither `/.dockerenv`
nor `/run/.containerenv`. Never set `BOOLEY_CONTAINER=0` in a Sandbox spec: that
value declares a container that is itself a Booley host (for example a
Docker-in-Docker test host), so host commands such as `booley session up` run
there. A Booley-issued Sandbox stays a Sandbox, because its mount points
outrank the value. Booley picks the agent app at Sandbox start, so the spec's
`postStartCommand` (and `postCreateCommand`, if any) must run
`python -m booley.harness.incontainer_register`.

## Project setup in a hand-written spec (`booley init`)

Run `booley init` in the spec's `onCreateCommand`. In a hand-written Sandbox it
does Project Initialization only, is idempotent, and refuses the host-only
options; run `booley init` on the host for those.

## Billing policy in a hand-written spec (`[agent] auth`)

Record `auth = "visitor"` in the Project's `booley.toml` (or a `visitor` entry
in `[agent.auth]`) for the visitor mode. Each CLI it covers uses the credential
the person in the Sandbox signs in with or exports, else the gateway the spec
provides.

- The mode is honoured only in a hand-written Sandbox: a container with no
  `BOOLEY_AGENT_CLIS` record whose spec sets `BOOLEY_AGENT_APP` or
  `BOOLEY_PRIMARY_AUTH`. Elsewhere `visitor` bills the subscription,
  `booley doctor` fails on it, and `booley init` on the host replaces it with
  the detected policy.
- A missing `auth` bills the subscription in a hand-written Sandbox too, and
  `booley doctor` fails on it.
- With `BOOLEY_AGENT_APP=auto` and no `BOOLEY_PRIMARY_AUTH`, the start-time
  registrar and the in-container credential setup look up each CLI's
  credential under the policy the Project records (`booley.toml` in
  `BOOLEY_DIR`, else the Project's own Booley Directory). A CLI recorded
  `subscription`, or with no `auth`, is not chosen for an exported API key, so
  a key cannot bill an API account behind a `subscription` record. The gateway
  is the fallback only for a Codex recorded `visitor` or `gateway`.
  An unreadable `booley.toml` reads as a missing `auth`. A start whose choice
  leaves out Codex removes Booley's gateway provider from Codex's config. A
  `BOOLEY_PRIMARY_AUTH` hand-off still overrides the recorded policy.
- `booley init` in the spec's `onCreateCommand` keeps a recorded `visitor`.
  `--auth` and the prompt do not offer it.
- `BOOLEY_PRIMARY_AUTH` in the spec still sets the default CLI's policy.

Why: [ADR 0094](../adr/0094-record-the-visitor-mode-explicitly.md).
