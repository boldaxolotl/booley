# Sign Agent CLIs in inside the Sandbox

Status: proposed (2026-12-03)

Decided in [#6489](https://github.com/boldaxolotl/booley/issues/6489).

## Context

Under the `subscription` policy, Booley copies the host's Claude and Codex
logins into every Sandbox, again on each start. The host and the Sandbox then
refresh the same OAuth refresh token. Each refresh rotates it, so whichever
side refreshes second is signed out. Most login issues come from this race.
`booley auth` added a stored one-year Claude `setup-token` to work around it,
and Doctor gained checks for it.

Both Agent CLIs can sign in from inside a container with no open port:
`claude auth login` takes a pasted code and `codex login --device-auth` takes
a device code. In a manual test on 2026-12-03, both signed in inside a clean
issued Sandbox. T3 Code threads and the Reviewer then ran on each CLI, and
both logins survived recreating the Sandbox.

## Decision

- **A Sandbox signs in on its own.** Under `subscription`, neither an issued
  Sandbox nor `booley shell` reads, mounts or copies the host's login files or
  `~/.claude.json`, not even on first start. The login lives in the
  `subscription` state volume, so it survives restarts and a switch of policy
  and back.
- **Users sign in from T3 Code.** Two T3 project actions run the commands
  above, and then rerun the first-run settings that
  [ADR 0079](0079-trust-the-project-inside-the-sandbox.md) holds back until a
  credential exists. They are offered only for CLIs under `subscription`.
  A login in an API-key or gateway volume would break that policy.
- **The Sandbox grades its own login.** Under `subscription`, Doctor and
  `booley auth --status` report whether each CLI is signed in inside the
  Sandbox. On the host they don't grade the host login.
- **T3's own Codex sign-in is locked off** in Booley's T3 policy. Specialists
  can't read the token T3 stores. It would also sit in T3's state volume,
  which is shared across policies and so would carry the login into gateway
  Sandboxes.
- **The stored `setup-token` goes away.** An exported
  `CLAUDE_CODE_OAUTH_TOKEN` still reaches the Sandbox for CI, and the API-key
  policy, the gateway ([ADR 0080][adr-0080]) and the visitor mode
  ([ADR 0094](0094-record-the-visitor-mode-explicitly.md)) are unchanged.
- **Existing Sandboxes start clean.** The first start under this rule removes
  the copied login and any stored token in the `subscription` volume, so a
  leftover never outranks the new sign-in.
- **This is a breaking change to the default.** It ships behind a Feature Flag
  ([ADR 0095](0095-gate-major-features-behind-feature-flags.md)) and becomes
  the default in a minor release. The release notes say how to sign in.

## Considered options

- **Copy the host login once, on first start.** The copies still share one
  refresh token, so the race returns.
- **Keep the `setup-token` for unattended runs.** A signed-in Sandbox
  refreshes its own login; CI can export a token.
- **Use T3's own sign-in for both CLIs.** T3 has no Claude sign-in, and its
  Codex token is out of the Specialists' reach.
- **One state volume per Agent CLI whatever the policy.** The login would then
  sit in gateway Sandboxes, which ADR 0080 forbids.
- **One `subscription` login per user, shared by every Project.** That's
  fewer sign-ins, but every Project would share one refresh token, which is
  the race again.

## Consequences

- A person signs each Project's Sandbox in once per CLI, again for each clone
  of the Project, and after the Project's resources are removed.
- Codex sign-in needs device codes allowed in the user's ChatGPT security
  settings, or by their workspace admin.
- The host login and the Sandbox login are separate sessions. Signing out of
  one leaves the other signed in.
- Models granted per account show up in the Sandbox once its own CLI has
  fetched them.
- Several processes in one Sandbox still refresh one login file, as Codex
  Specialists already do. That is unchanged and still untested.

[adr-0080]: 0080-route-codex-specialists-through-an-env-selected-gateway.md
