# Offer every Agent CLI in every Sandbox

Status: accepted (2026-12-10). Replaces the "Allowed set and default" bullet
of [ADR 0084](0084-run-each-specialist-on-the-agent-cli-its-model-implies.md).

## Context

`[agent] clis` lists the Agent CLIs a Project may use, and `[agent] default`
(alias `provider`) picks the one that runs Specialists and Booley's own model
calls. Every Project had to make that choice in `booley init`, and a second
CLI meant editing `booley.toml` and recreating the Sandbox.

Since then, Booley UI lets the user pick the Agent CLI and model per thread,
and [ADR 0100](0100-sign-agent-clis-in-inside-the-sandbox.md) signs each CLI
in inside the Sandbox, so offering a CLI the user never signs in to copies no
host credential. The list now only hides choices that the user already makes
in Booley UI. The visitor registrar already picks "every CLI with a
credential, Claude first" for the Codespaces demo.

## Decision

- **Every issued Sandbox offers both Agent CLIs.** It gets each CLI's state
  volume for that CLI's billing policy, Booley UI shows both, and a sign-in
  action is offered for each CLI under `subscription`. Which one a thread
  uses is the user's choice in Booley UI.
- **`[agent] clis`, `[agent] default` and `provider` are retired.** A
  `booley.toml` that still sets them loads; the keys are ignored, and Doctor
  warns and names each key to delete. `BOOLEY_PRIMARY_PROVIDER` is retired
  the same way. `booley init` stops asking for a CLI, and `--provider` goes.
- **Unpinned Specialists run on the first usable CLI, Claude before Codex.**
  A CLI is usable when it has a credential under its billing policy: a
  sign-in, an API key, or the gateway. Booley's internal calls use the same
  rule. A `[models]` pin still picks the CLI by model prefix and never falls
  back; a pin whose CLI has no credential fails its launch, naming the key.
- **Billing stays per CLI, and `auth` is optional.** A CLI with no `auth`
  bills its subscription, as at runtime today, and Doctor no longer fails a
  missing `auth`. `[agent] auth` (one policy) or `[agent.auth]` (per CLI)
  still sets `api_key`, or `gateway` for Codex; a table may name either CLI.
  `booley init` records `auth` only for `--auth api-key`.
- **Doctor grades the set, not each CLI.** In the Sandbox, a CLI under
  `subscription` that is not signed in warns. Doctor fails when no CLI is
  usable, when an `api_key` CLI has no key, or when a `[models]` pin's CLI is
  unusable.
- **Hand-written Sandbox specs keep their environment contract.**
  `BOOLEY_AGENT_APP` still narrows a hand-written spec to the CLIs it names,
  so the Codespaces demo still offers only what its visitors can bill.

## Rejected alternatives

**Keep `clis` as an optional narrowing.** It would be a second place, next
to Booley UI, to choose a CLI, and Doctor and Sandbox issuance would keep a
branch for each answer.
**Keep `default` for Specialists.** A Codex-only user must then set it, and a
default whose CLI is not signed in fails every Specialist. A pin in
`[models]` already covers a deliberate choice.
**Fail loading on the retired keys.** Every existing Project sets them, and
ignoring them changes nothing a user relies on, so a refusal would block
every Project for no gain.
**Grade each CLI's sign-in as a failure.** A Claude-only user would then see
Doctor fail on a Codex login they never wanted.

## Consequences

- An unpinned Specialist may run on a different CLI after the user signs in
  to Claude in a Codex-only Sandbox. Every Specialist result records the
  model that ran, so the Review Package shows the switch.
- Sandbox issuance no longer rejects a CLI for being unlisted, and the issued
  spec always records both CLIs' billing policies.
- The glossary's **Agent CLI** entry, `CONFIG.md` and the `booley-setup`
  skill lose the allowed set and the default when this ships.
- A Feature Flag is not needed: old configs keep loading and nothing a user
  relies on stops working.
