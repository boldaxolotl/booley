# Offer every Agent CLI in every Sandbox

Status: accepted (2026-12-10)

## Context

`[agent] clis` listed the Agent CLIs a Project may use, and `[agent] default`
(alias `provider`) picked the one for Specialists and Booley's own model
calls. Booley UI now lets the user pick the Agent CLI per thread, and
[ADR 0100](0100-sign-agent-clis-in-inside-the-sandbox.md) signs each CLI in
inside the Sandbox, so offering a CLI never copies a host login file. The
list mostly hid choices the user already makes in Booley UI.

## Decision

- **Every issued Sandbox offers both Agent CLIs**, each with the state volume
  of its own billing policy. Booley UI shows both wherever the Sandbox Image
  allows both drivers, as the shipped image does.
- **A credential in the Sandbox is the opt-in to bill a CLI**: a sign-in made
  there, an exported token, an API key, or the gateway settings. A CLI is
  *usable* when it has one under its policy.
- **`[agent] clis`, `default`, `provider` and `BOOLEY_PRIMARY_PROVIDER` are
  retired.** Where honoring them would change which CLI runs Specialists
  (a default other than Claude, or a set without Claude), the config stops
  loading and the error gives the `[models]` lines that keep it. Otherwise
  they are ignored, and Doctor warns and names each key to delete.
- **Specialists.** A `[models]` string pins the CLI by model prefix and never
  falls back; a list keeps ADR 0084's launch and grading rules. A Specialist
  with no entry runs on the first usable CLI, Claude before Codex, chosen
  once per launch. Booley's internal calls use the same rule.
- **Billing.** A CLI with no `auth` bills its subscription. A string `auth`
  applies to every CLI that accepts it: `gateway` to Codex only, and Claude
  then bills its subscription. `[agent.auth]` may name either CLI.
  `booley init` records `auth` only for `--auth api-key`.
- **Doctor grades usability only inside the Sandbox**; on the host it defers
  sign-in checks as now. It fails when no CLI is usable or a `[models]`
  string's CLI is unusable. Any other unusable CLI is a note while another
  offered CLI is usable, and a warning where Doctor cannot tell, such as on
  the host when that CLI signs in inside the Sandbox. Codex on the gateway
  counts as usable from the record, even where a Claude session hides the
  gateway settings. A missing `auth` fails only in a hand-written
  Sandbox ([ADR 0094](0094-record-the-visitor-mode-explicitly.md)).
  `booley auth --status` lists the Sandbox's CLIs; `--cli` filters them.
- **Existing Sandboxes.** An issued spec whose record lists one CLI is
  reissued at the next start. Volume names follow CLI and policy, so logins
  carry over. Issuance still checks the record and mounts exactly. `none`
  still seeds no credential.
- **Hand-written specs keep their environment contract.** `BOOLEY_AGENT_APP`,
  including the choice the `auto` registrar publishes, decides their CLIs,
  and `visitor` keeps its meaning there.
- **Release.** This changes defaults and removes `booley init --provider`, so
  it ships in a minor release: behind a Feature Flag, old behavior by
  default, if it merges outside minor-release preparation
  ([ADR 0095](0095-gate-major-features-behind-feature-flags.md)).

## Rejected alternatives

**Keep `clis` as an optional narrowing.** A second place, next to Booley UI,
to choose a CLI, with a branch in Doctor and issuance for each answer.
**Keep `default`.** A string pin in `[models]` already states a deliberate
choice, and a default whose CLI is not signed in fails every Specialist.
**Ignore every retired key.** A Codex-default Project would move its
unattended Specialists, and their billing, to any Claude credential.
**Fail or warn for each CLI not signed in.** A Claude-only user would have to
fix or waive a Codex login they never wanted.

## Consequences

- After a sign-in, the next Specialist with no `[models]` entry may run on a
  different CLI. When a model runs, the Specialist result records it.
- A Project whose CLIs or billing need a deliberate choice states it in
  `[models]` and `[agent.auth]`.
