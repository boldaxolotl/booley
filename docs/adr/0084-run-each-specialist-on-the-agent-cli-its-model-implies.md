# Run each Specialist on the Agent CLI its model implies

Status: accepted

Mutation testing has no model
([ADR 0088](0088-generate-mutants-deterministically-in-a-mutation-flow.md)).
Which Agent CLIs a Sandbox offers, how each bills and where an unpinned
Specialist runs are decided in
[ADR 0110](0110-offer-every-agent-cli-in-every-sandbox.md).

## Context

One provider per Project, with models chosen by tier, added indirection without
choice: every Specialist resolved to the same tier. It could not put a reviewer
on Codex next to another Specialist on Claude Code, and a Codex model pinned on
a Claude Project went to the wrong CLI.

## Decision

- **The model implies the CLI.** `[models]` has one key per Specialist;
  `claude-*` runs on Claude Code and `gpt-*` on Codex. An unknown key or prefix
  fails loading, naming the key. A Specialist without an entry runs on the CLI
  ADR 0110 picks, with that CLI's built-in model.
- **Tiers are retired with a migration error.** Tier keys, `[models.roles]`,
  per-Specialist minimum tiers and the Specialist `--model` flag are gone. A
  config still using tier keys or `[models.roles]` fails loading with the
  equivalent `[models]` lines; `heavy` and `light` overrides have none.
- **Strict selection.** A string value runs that one model. A refused model
  fails the call, naming the key. Deep Doctor probes each resolved model
  through its own CLI.
- **One backend per CLI.** An agent call names its CLI; the runtime builds each
  backend once, with that CLI's auth policy.

### List fallback

A Specialist value may also be a non-empty list of model IDs. The form is
hidden from user docs; it serves Projects whose visitors have different logins,
such as the Codespaces demo.

- Each entry follows the string rules. An empty list or non-string entry fails
  loading, naming the key.
- Entries are tried in order. One without a login, or whose CLI the Sandbox
  does not offer, is skipped without a model call. Only a model refusal moves
  to the next entry; other errors and timeouts propagate.
- Refusals are remembered for the life of the calling process, so each
  Specialist launch learns them again.
- With no usable entry, the error names the key and every entry with its
  reason.
- Every result carries the model that ran; a fallback adds the passed-over
  entries and reasons to the result detail and report.
- Deep Doctor walks the list: PASS when the first entry works, WARN naming
  skipped or refused entries and the model chosen, FAIL when none works.

## Rejected alternatives

- **Tiers with a CLI per tier:** Specialists share a tier, so they would stay
  pinned together.
- **A separate `cli` key per Specialist:** it can disagree with the model.
- **Falling back from a string value:** it silently changes what a review
  measured and billed; only the opt-in list falls back, and records it.
- **`[models.roles]` as an alias:** two spellings for one setting, one naming
  tiers that no longer exist.
- **Remembering refusals across launches:** needs server-to-subprocess plumbing
  and a staleness rule, since a new login can make the model usable.

## Consequences

- `[agent.auth] codex = "gateway"` is valid and honored inside a Sandbox; URL
  and token come only from the environment.
- Projects with tier keys or `[models.roles]` must migrate before their config
  loads.
- `booley init` keeps an `[agent.auth]` table it finds.
