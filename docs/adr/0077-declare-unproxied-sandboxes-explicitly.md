# Declare Unproxied Sandboxes explicitly

Status: accepted

## Context

Booley forces an egress-proxy environment (`booley-proxy`) inside every
Sandbox. A Sandbox started by a platform that offers its own network, such as
a Codespace, has no such proxy, so every Booley command inherits dead proxy
variables and agent and model-service calls fail
([#2132](https://github.com/boldaxolotl/booley/issues/2132)).

## Decision

A Sandbox declares `BOOLEY_EGRESS` in its spec's `containerEnv`. The accepted
values are exactly `proxy` and `unproxied`; unset means `proxy`. Under
`unproxied` Booley sets no proxy variable, so spawned agents and nested MCP
servers inherit none.

- The variable is read only inside a Sandbox (`BOOLEY_CONTAINER=1`).
- The mode is chosen explicitly, never inferred from platform signals such as
  `CODESPACES`. Booley writes the variable only when host `config.toml
  [sandbox] egress = "unproxied"` issues the spec; `unproxied` with a
  non-empty `egress_allowlist` is invalid.
- An invalid value makes `booley` and `booley-mcp` refuse to start. `booley
  doctor` is exempt so it can report the invalid value as a FAIL.
- Two issued spec shapes. `proxy` joins the internal egress network and
  carries the proxy environment. `unproxied` joins the routed network
  `booley-unproxied-v1`, a user-defined bridge that session start creates, and
  carries no proxy environment. Issuance accepts only the shape matching host
  policy; after a switch, session start refuses the old spec and names
  `booley init --seed`. Running Sandboxes keep their mode until recreated.
- Doctor WARNs `sandbox.unproxied` under `unproxied`. The check ID is waivable,
  so an accepted Unproxied Sandbox stays visible without failing Doctor.
- Under `proxy`, the Sandbox's enforcement layer blocks direct egress: the
  internal network in an issued Sandbox, the spec's own rules (such as
  root-owned firewall rules) in a hand-written one. Doctor probes the proxy and
  direct egress as the user Doctor runs as, so the rules must block that user:
  - It connects to the effective proxy. An unresolved or unreachable proxy
    FAILs `sandbox.egress-proxy`.
  - It connects to public literals, two operators per family: Cloudflare
    (`1.1.1.1`, `2606:4700:4700::1111`) on 443 and 53, and root server A
    (`198.41.0.4`, `2001:503:ba3e::2:30`) on 53. A connect that succeeds or is
    refused remotely means egress is open and FAILs `sandbox.direct-egress`;
    a timeout, an unreachable network, or a local denial counts as blocked.
    Unknown errors count as open. A local reject that answers like a closed
    port cannot be told from a remote refusal, so rules must drop.
  - Both FAILs are unwaivable. The way out is to declare an Unproxied Sandbox.
  - The whole probe takes at most 3.5 s. It samples six targets and does not
    prove that all direct egress is blocked.
  - The probes ship behind the Feature Flag `egress-probes` until the next
    minor release.
- The variable is a declaration, not the security boundary. Any process in a
  Sandbox can set it for itself, and Booley never removes a proxy variable the
  Sandbox delivered, so flipping it only stops Booley adding its own proxy
  variables in that process. A self-set `unproxied` skips both probes and
  turns their FAILs into the waivable WARN for that run.
- The release Simulation self-test runs the image under `--network none` and
  requires zero Doctor failures, so it declares `BOOLEY_EGRESS=unproxied`.

## Rejected alternatives

**Auto-detect from platform signals.** `CODESPACES` and similar variables are
ambient and spoofable, and a wrong guess silently removes the proxy from a
Sandbox that should have one. Explicit declaration keeps the default-deny
posture the safe default.

**Silent fallback when the proxy is unreachable.** A Sandbox would lose
mediation without anyone choosing it. Doctor FAILs instead and names the
declaration that fixes it.
