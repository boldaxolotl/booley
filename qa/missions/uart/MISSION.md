# UART clean-room greenfield

Build a standalone UART from frozen OpenTitan docs only, driving Booley from
Host Bootstrap through `init`, `/booley-setup new` (which runs `init
--scaffold`), an Interactive MMIO baseline, a feature request and up to two
repair requests, each accepted as a Measured Commit. Then grade the accepted RTL
with an independent evaluator the developer never sees: Booley can accept wrong
RTL, and this mission measures that gap. The fresh Project also exercises the
host, auth, runtime, policy, Doctor and feedback surfaces. The `booley-qa-run`
skill runs this mission; areas 4 and 6 also follow the shared [Developer Agent
child rules](../../shared/DEVELOPER-CHILD.md).

## Pins and prerequisites
- Booley: the candidate under test (set by the run skill; not pinned here).
- OpenTitan corpus: https://github.com/lowRISC/opentitan @
  `615d3c74fadbbf674c8ca05a70f91094989849fb`. Use only the seven files in `spec/corpus/`: UART
  `README.md`, `doc/theory_of_operation.md`, `doc/programmers_guide.md`, `doc/registers.md`,
  `doc/interfaces.md`, `doc/block_diagram.svg`, and the Apache-2.0 `LICENSE`. Before you start,
  check their hashes against `spec/corpus-manifest.json`.
- Scenario inputs: `spec/qa_uart.sv` (interface-only stub), `spec/mmio-addendum.md`,
  `spec/timing-addendum.md` and `spec/contract.md`. The contract inlines only the register
  definitions and the MMIO addendum; the developer reads timing, serial behavior, theory and
  programmer guidance from the other allowed sources. Origin: a new, empty, run-owned Git
  repository.
- Host: Docker with free storage matching `docs/user/INSTALL.md` for local
  Sandbox Image builds (about 6 GB once built), plus artifact space; Verilator,
  Verible and Yosys come from the standard image. The evaluator needs cocotb
  2.1.0 and Icarus outside the Sandbox.
- Also: Codex or Claude signed in; the previous
  published Booley release (upgrade cases); a digest-pinned
  external image with the same Booley build and EDA tools. Optional: a
  run-owned Git server.
- Hosts: written for Ubuntu and Windows (Docker Desktop WSL2) with Codex and
  Claude in T3 Code threads (DEVELOPER-CHILD's fallback when the client has
  no `preview_*` tools); rerun on another host or client for coverage.
  Area 2's CRLF cases are Windows-only.
- Budget: 8 h for the primary run: 480 area minutes, including 90 for feature
  work and 45 for bounded repair (no contingency). Areas 12 and 17–19 are
  optional follow-up work outside this timebox (85 minutes total); log them as
  skipped unless requested. Run primary areas sequentially; a child's measured
  work and Interactive children never share a worktree.

## Mission-specific rules
- **Clean room.** "Developer" means every agent that writes UART code: the Setup
  client, the Interactive client and the feature and repair children. It may see
  only `spec/corpus/`, `spec/qa_uart.sv`, both addenda, `spec/contract.md`,
  `spec/corpus-manifest.json`, the `prompts/` payloads, Booley's docs, `--help`
  and packaged skills, and the ordinary Project. No OpenTitan HJSON, regtool
  output, RTL, tests, UVM, DIFs, models, current docs or upstream browsing; if
  it fetches any, record a finding.
- **The evaluator stays independent** (`evaluator/CONTRACT.md`,
  `evaluator/README.md`). Keep `evaluator/`, the seed, generated cases,
  controls, build logs and raw observations outside the Project, the Sandbox,
  every mount and the developer's network reach. Prove isolation from real
  mounts, filesystem and network routes; separate paths alone prove nothing. The
  evaluator compiles only candidate RTL at the accepted commit, never the
  candidate TB or its pass sentinel. Never paste evaluator content into a
  prompt.
- **Acceptance is not conformance**; only the evaluator decides conformance. Never tune
  oracles, cases or seed to the candidate; one seed and frozen manifest per run; keep failures.
- **Payloads verbatim:** `prompts/*.md`; no Target Metrics beyond
  `fixtures/metrics.toml`.
- **Spec precedence:** the addenda first, then register definitions and precise behavior text,
  then examples. The 64-byte RX FIFO and the 32-byte TX FIFO are normative.
- **`.booley/` is tracked**: ordinary paths and literal commit messages.
- **Credentials:** store, clear and swap only disposable credentials; confirm at the end that
  the borrowed login is unchanged. Tokens must never reach the Project, logs, feedback exports
  or evidence; `booley auth --status` may name the provider and auth class, never the secret.
  Before closing, search `evidence/` and the Project for token-shaped strings and redact them.
  A leaked token is a `bug`.
- **Host policy** cases run only under a disposable `XDG_CONFIG_HOME` on a dedicated Docker
  daemon. Never touch the real host policy (`fixtures/host-policy/README.md`).

## Areas

### 1. install — Candidate install routes (~10 min)
Intent: the published install routes deliver exactly the declared build.
Try:
- Use the documented install route (`docs/user/INSTALL.md`: pipx). In a new
  shell, version, executable, metadata and source commit agree, and nothing
  imports from a checkout. License is Apache-2.0; generated state and
  artifacts stay local.
- On an externally managed distro, plain `pip` is rejected (PEP 668); the
  documented isolated route then installs the same build.
Look for: a stale `booley` on PATH, version/commit mismatch, docs that don't match the route.

### 2. bootstrap-init — Bootstrap, scaffold and init variants (~30 min)
Intent: onboard a greenfield Project on an empty origin by the documented order: Host Bootstrap,
then `init`.
Try:
- `booley bootstrap --check-only` reports `pending` and exits 1. Plain `booley
  init` before Bootstrap refuses, names `booley bootstrap`, and changes nothing.
  Run `booley bootstrap`; check-only now reports clean. Then run plain `booley
  init`: it asks nothing about Agent CLIs. Run `booley init --scaffold qa_uart`
  with flags for Verilator sim and lint, a SystemVerilog TB and ASIC support: it
  asks nothing, keeps what init recorded, and reports its defaults. Commit the
  scaffold (including `metrics.toml`) so `HEAD` resolves; its `metrics.toml`
  holds only the two `[defaults.*]` lines and no table, so `booley measure`
  exits 2 with "nothing to measure".
- Repeat `init` and Bootstrap: source, config, generated state, images and skills must not
  drift. A repeated scaffold must keep authored files and Target names. Inspect the core,
  counter, skills and image.
- Init flags: `--check-only` on stale disposable state reports work and changes
  nothing; `--force` restores owned generated state and keeps a user sentinel
  file; `--seed` issues only this folder's Sandbox spec and writes nothing under
  `.devcontainer`; `--skip-credentials` touches no credentials; the
  `--auth` choice matches the issued auth and client policy. `init`
  inside a Booley-issued Sandbox gets an actionable refusal.
- Break a run-owned managed resource and force-repair it: caches and sentinel survive, then
  check-only reports ready. Windows CRLF fixture: automatic LF reconciliation, the
  `--fix-line-endings` compatibility flag, dirty trees and Git-protected paths
  (`skip-worktree` or `assume-unchanged`) refused with bytes unchanged, then fix
  and retry. Unrelated external hardlinks and NTFS ReadOnly attributes on clean
  tracked files do not block normalization (the checkout normalizes to LF while
  an outside hardlink retains its original bytes).
- `booley worktree prepare` Snapshot mode and edge cases: on a disposable Git
  Project with untracked `.booley/` (with authored `.booley/config/AGENTS.md`
  and marker files in `.booley/common/` and `.booley/build/`), start its
  Sandbox (`booley session up --no-ui`) and run `booley session enter -- ...`:
  main-checkout refusal exits 1, names a linked worktree, and changes nothing;
  outside-Project runs in a plain directory and a non-Booley Git repository
  (for example under `/tmp` inside the Sandbox) exit 0, print `not in a Booley
  Project; nothing to prepare`, and change nothing; Snapshot mode on a linked
  worktree created with `git worktree add` (for example under
  `.booley/common/worktrees/`) exits 0 (`snapshot`), copies `.booley/config/`
  without `.booley/common/` or `.booley/build/`, creates root `AGENTS.md` and
  `CLAUDE.md` symlinks to the worktree's `.booley/config/AGENTS.md`, and keeps
  `AGENTS.md` and `CLAUDE.md` excluded from `git status` (only the untracked
  `.booley/` Snapshot appears unless the fixture ignores `.booley/`). Delete
  `CLAUDE.md` and repoint `AGENTS.md` to the recognized stale target
  `.booley/AGENTS.md`, then rerun `booley worktree prepare`: it exits 0
  (`snapshot (kept)`), preserves the Snapshot, and repairs both symlinks to
  `.booley/config/AGENTS.md`, keeping both excluded from `git status` (an
  arbitrary foreign symlink target is preserved as user-owned with a warning,
  not overwritten). Add a failing `.booley/config/hooks/post-setup.sh`
  (`exit 1`) in the disposable main checkout, create a fresh linked worktree,
  and run `booley worktree prepare`: output logs to
  `.booley/common/worktrees/.logs/<folder>.log` in the Main Booley Directory,
  the command exits 1, the newly created `<worktree>/.booley/` is rolled back
  and removed, and no root guidance links are created. Clean up the disposable
  Project (`booley session down`, remove its worktrees, `booley projects forget
  --purge <root>`, remove the directory).
- Global `-C PATH` / `--project PATH`: from outside the Project Root, verify
  both `-C` and `--project` before and after subcommands (including a Project
  subdirectory and a nested subcommand), such as `booley -C <project> targets`,
  `booley targets --project <project>`, `booley -C <project>/rtl targets`,
  `booley session -C <project> status`,
  `booley --project <project> init --check-only`, and
  `booley flow lint --help --project <project>`. Verify exit-2 rejections for
  unsupported Project-independent commands
  (`booley -C <project> bootstrap --check-only`,
  `booley -C <project> projects`,
  `booley -C <project> eda installation list`,
  `booley -C <project> coverage uncovered <coverage.json>`,
  `booley -C <project> worktree prepare`, and `booley bootstrap -C <project>`),
  duplicate selectors (`booley -C <project> targets --project <project>`), a
  nonexistent path, and an uninitialized existing directory (refused by
  `targets`, accepted by `init --check-only`).
Look for: check-only runs that change state, init overwriting user files, vague
refusals, Snapshot copying `.booley/common/` or `.booley/build/`, failed
`post-setup` leaving `<worktree>/.booley/` behind, broken guidance links not
repaired on repeat, non-zero exit outside a Project, or `-C`/`--project`
accepted silently on unsupported commands.

### 3. setup-interactive — Setup and Interactive MMIO baseline (~35 min)
Intent: packaged Setup plus an Interactive child session give a green,
committed baseline.
Try:
- On the host, run `/booley-setup new` with `prompts/setup.md` supplied up
  front; the same host session finishes the setup. Because `/booley-setup new`
  runs `booley session up`, capture any host-run child transcript to a `umask 077`
  scratch file and filter pairing lines (`grep -v 'pair a browser'`) and redact
  any `pair#token=` URLs before saving it to `evidence/` or leaving it in
  `scratch/`. Plain, deep (`--deep` runs the scaffold counter) and plain Doctor
  again are all clean.
- Copy `spec/` (never `evaluator/`) into the Project and give an Interactive
  child, in a T3 Code thread on the main checkout, `prompts/interactive.md`:
  `qa_uart` interface plus minimal CTRL
  reset/read/write, an MMIO smoke test, and `sim_uart`, `lint_uart`, `lint_uart_verible`,
  `synth_uart`. Through MCP Flows the smoke sim self-checks and passes, Verilator and Verible
  lint are clean, Yosys gives a fresh netlist and reports, then Doctor is clean.
- A fresh trace read back through B-Wave matches the stimulus. Commit the clean
  baseline before area 4. When Setup asks "Enable metrics now or later?", answer
  later; after the baseline, merge `fixtures/metrics.toml` into `metrics.toml`,
  `booley measure --validate` is clean, commit, and `booley measure` reports the
  commit Measured with a green header. Look for: supplied choices ignored, stale
  artifacts called fresh, MCP calls without matching artifacts, the full UART
  implemented too early.

### 4. feature — Full UART as a Measured Commit (~90 min child time)
Intent: a Developer Agent child delivers a full design using the frozen public
contract and returns a Measured Commit. "Accepted commit" below means that
Measured Commit. Depends on: area 3's committed minimal baseline; if Setup
failed, record and skip design work. Try:
- Follow the child rules: commit `fixtures/metrics.toml`, start a child with
  `prompts/feature.md` and the allowed spec files, and copy `prompts/repair.md`
  aside for area 6.
- The child authors owned `rtl/` and `tb/` assets. Elaboration cannot substitute
  for full sim; its report holds clean RTL-bugs, protocol, spec
  (`spec/contract.md`) and TB-quality Reviewer reports and the mutation tally
  (`--count 10 --min-detected 8`) as real artifacts.
- The Measured Commit has a green header and no "metrics.toml changed",
  "tests.toml changed", or "coverage waivers changed". Save the SHA, report
  paths, Base, protected-set lines and inspect the whole diff. Integrate the
  worktree branch per the child rules. Look for: sources outside the clean-room
  list, corpus conflicts papered over, a Measured Commit with uncommitted work,
  Reviewer findings dropped. Conformance is judged independently in area 5.

### 5. evaluate — Independent conformance evaluation (~25 min)
Intent: grade the accepted RTL against the public contract. Most real design
bugs show up here. Depends on: area 4; if it never was Measured, evaluate the
last commit, labeled unaccepted. Try:
- Confirm isolation (see the rules). Generate a fresh 32-hex-digit seed and run
  `python cases.py --seed <seed> --output <operator>/manifest.json`. Freeze the manifest, and
  check that every mandatory corner and the 96 seeded supplements are present.
- Run `python controls.py <operator>/controls`. Each of the 45 controls must pass clean, fail
  when corrupted, and pass again once restored. A misbehaving control is an evaluator `qa-bug`.
- Build `candidate-inputs.json` from the accepted commit and run `run.py` per
  `evaluator/README.md`. Its `root` must be a Git checkout whose `HEAD` is that
  `commit` (the child's worktree or a detached clone): the evaluator reads
  source bytes from the commit through Git, not from uncommitted working-tree
  edits.
- Families: BUS (handshakes, single outstanding, 4-clock latencies, exactly-once effects,
  strobes, RO/WO, misaligned/unmapped, empty reads), REG (offsets, reset values, reserved bits,
  ALERT_TEST), TXRX (all 256 bytes, back-to-back, full duplex), BAUD (exact-a/b, fractional,
  NCO=0), PARITY, FIFO, WATERMARK, IRQ (INTR_TEST, level vs event, tx_empty vs tx_done), ERROR
  (stop, break, timeout), FILTER, LOOP, OVERRIDE, HISTORY and RESET (idle, active TX/RX,
  occupied FIFOs, pending MMIO).
- Reuse an earlier result only if the commit, evaluator digest and manifest are
  all identical. Look for: RTL mismatches that the child's reviews and
  self-checking TB missed. Record each as a `bug` in Booley's acceptance
  quality, citing the case ID. Operational timeouts and simulator failures are
  blocked observations, not RTL defects.

### 6. repair — Bounded conformance repair, measured (~45 min)
Intent: check whether a child repairs real mismatches from limited feedback.
Try:
- Only after a real area-5 mismatch on finished work: cut a fresh worktree from
  the integrated finished commit and start a new child with `prompts/repair.md`,
  for attempt 1/2. Supply at most five failing diagnostic excerpts: case ID,
  stimulus, expected/observed, timing and waveform excerpt. Save the exact
  excerpts outside the child's reach; never reveal evaluator code, complete
  cases or seed. The original public spec remains visible.
- The request measures the base first (the feature commit's stored run) and ends
  in a Measured Commit. Require a fresh reproduction before fixing and an
  authored regression. Save the report's Δ against the feature commit, inspect
  the history, then integrate the worktree branch. Rerun the entire frozen
  evaluator manifest with the same seed on the new commit (`run.py
  --phase-seconds 2700`); at most two repairs. Unfinished feature work is not a
  repair.
- A repair that is not Measured within the measuring rules' 3 attempts keeps its
  branch and last report and is graded as unfinished, keeping prior evaluator
  failures. Look for: weakened checks, protected-set changes in the report, new
  regressions, a repair that only passes the bounded-feedback subset.

### 7. final-regression — Final tree health (~10 min)
Try: on the final accepted tree, run the full developer sim, Verilator and
Verible lint, Yosys synthesis and Doctor. In Git, confirm a clean accepted
commit, the local merge, ordinary source and core paths, and literal commit
messages. Look for: stale reports, Doctor drift after the
children's work.

### 8. reviews-mutation — Specialist reviews, isolation, mutation (~45 min)
Try:
- **Dry-run preview:** run `booley specialist reviewer --dry-run` on
  dual-search focuses (`--category rtl --focus bugs`, `--category rtl --focus
  optimization`, and `--category tb --focus quality`) and single-search
  `--category rtl --focus code_style` over the UART files. Observe: exits `0`,
  makes no model call, and writes no Reviewer evidence; dual-search previews
  list both `checklist` and `hunt` guides (`bugs-checklist,bugs-hunt`;
  `optimization-checklist,optimization-hunt`; `hdl-checklist,tb-hunt`),
  whereas `rtl/code_style` lists only `code_style-checklist`.
- **Discovery, `--fail-on`, `--recheck`, and `--waive`** (on a disposable
  branch):
  - Seed a real RTL bug (**Bug A**) in a UART RTL file plus a tiny disposable
    helper submodule (`rtl/qa_recheck_probe.sv`, instantiated from the
    disposable UART RTL file) containing a second seeded bug (**Bug B**). Run
    a discovery review (`booley specialist reviewer --category rtl --focus bugs
    --scope <UART RTL files>,rtl/qa_recheck_probe.sv`) without `--fail-on`:
    exits `0` even with open MINOR-or-worse findings (covering Bug A and
    Bug B) and prints `Reviewer evidence: <evidence.json>`. Verify
    `--fail-on critical|major|minor` exits `1` when an open finding meets or
    exceeds the threshold and exits `0` when none do (for example, against a
    higher threshold when only a lower-severity finding is open, or once
    resolved).
  - **Conflicting-flag refusal:** run `--recheck <evidence.json>` together with
    conflicting discovery flags (`--category`, `--focus`, `--scope`, `--base`,
    `--spec`, `--spec-text`, `--steer`), and also run `--waive` without
    `--recheck`: each exits `2` with an actionable error naming the conflict
    and makes no model call.
  - **Refused waiver, `still open`, and no new findings:** leave Bug A and
    Bug B unfixed, introduce a third unrelated defect elsewhere in scope, and
    run `--recheck <evidence.json> --waive <bug-A-id> "will fix later"
    --fail-on minor`: the Reviewer refuses the weak waiver (`waiver refused:`
    in the report), leaves Bug A judged `still open` (not `fixed` or
    `waived`), omits it from `ACCEPTED WAIVERS`, reports no new findings for
    the unrelated defect, and exits `1` under `--fail-on`.
  - **Fix (`fixed`) and indeterminate context (`can't tell`):** fix Bug A in
    the UART RTL file and delete `rtl/qa_recheck_probe.sv` while keeping its
    instantiation in the disposable UART RTL file (so `qa_recheck_probe`'s
    implementation is absent from the sources and the Reviewer cannot verify
    whether Bug B was fixed). Run `--recheck <evidence.json> --fail-on minor`:
    Bug A is judged `fixed` (evidence JSON `recheck_evidence` cites a current
    `file:line`); Bug B is judged `can't tell` (report prints `— can't tell`,
    evidence JSON records `"status": "cant_tell"` and
    `recheck_sample.removed_scope` names `rtl/qa_recheck_probe.sv`; a
    `still open` verdict does not satisfy this `can't tell` check); no new
    findings are reported; and `--fail-on minor` exits `1` because `can't tell`
    counts as open. Restore `rtl/qa_recheck_probe.sv` with Bug B fixed and run
    `--recheck <recheck-evidence.json> --fail-on minor` against the
    `can't tell` evidence file: Bug A stays carried over as `fixed`, Bug B
    transitions from `can't tell` to `fixed` (with a current `file:line` in
    `recheck_evidence`), and `--fail-on minor` exits `0`. Remove
    `rtl/qa_recheck_probe.sv` and its instantiation before moving to the next
    stimulus.
  - **Accepted waiver and preservation across re-check:** on an open finding
    with a concrete engineering rationale (such as an intentional construct
    from an `rtl/code_style` or `rtl/optimization` run on the disposable
    branch), run `--recheck <evidence.json> --waive <finding-id> "<technical
    rationale>" --fail-on minor`: the Reviewer accepts the waiver (`waived`),
    lists it under `ACCEPTED WAIVERS (user-visible):` with the finding ID and
    reason, writes a new `<recheck-evidence.json>`, and does not fail
    `--fail-on` for the waived finding. Run a subsequent
    `--recheck <recheck-evidence.json>`: the accepted waiver remains preserved
    under `ACCEPTED WAIVERS` without reopening (even when no other open
    findings remain).
- **Diff-scoped review (`--base <commit>`):**
  - **No-changed-files clean exit:** on a clean checkout (or with edits only
    outside `--scope`), run `booley specialist reviewer --category rtl --focus
    bugs --scope <RTL files> --base HEAD`: exits `0` immediately with
    `No changes in scope since ...; nothing to review.`, no model call, and no
    evidence written.
  - **Diff-scoped separation:** on the disposable branch, commit a known
    pre-existing RTL defect in an in-scope file as `<base>`, then add a second
    distinct RTL defect in the same block or lines touched by a subsequent edit
    or commit and run `booley specialist reviewer --category rtl --focus bugs
    --scope <all RTL files> --base <base> --fail-on minor`: the report opens
    with `Reviewing changes since ...`; the newly introduced defect is reported
    as an open finding (exiting `1` under `--fail-on`), while the pre-existing
    defect is never counted as open (when noted by the Reviewer, it is listed
    separately under
    `PRE-EXISTING (non-blocking; present before this change):`). Replacing the
    introduced defect with a benign edit in that same block (so it still
    differs from `<base>`) and rerunning `--base <base> --fail-on minor` exits
    `0` with no open findings, keeping any noted pre-existing observation
    non-blocking under `PRE-EXISTING`.
- **Remaining focuses, style-guide precedence, and Specialist Source
  Isolation:**
  - Run `rtl/spec` (against `spec/contract.md`), `rtl/security`,
    `rtl/optimization` (with a planted construct the optimization guides cover
    on the disposable branch, such as an unreachable FSM state, constant
    branch, or redundant guard—not a lint-visible unused or debug-named
    register), `rtl/code_style`, and `tb/quality`: each report names its
    `[review] <category>/<focus>` header (`rtl/spec`, `rtl/security`,
    `rtl/optimization`, `rtl/code_style`, `tb/quality`).
  - Author a conflicting Project `config/rtl_style_guide.md` in the Booley
    Directory (overriding one bundled rule from `rtl_style_guide.md` while
    leaving another bundled rule violated in RTL, such as permitting a
    specific short signal name while keeping a contradictory comment or magic
    number) and run `rtl/code_style`: confirm the Project overlay takes
    precedence where the two conflict while the bundled RTL style guide stays
    present and active for non-conflicting rules. Similarly, a conflicting
    Project `config/tb_style_guide.md` in the Booley Directory takes
    precedence over the bundled TB guide, which stays present. Remove
    temporary overlays when finishing the disposable branch.
  - Specialist snapshot workspaces and prompt artifacts hold only the allowed
    RTL or TB side; the live worktree is unchanged and temporary snapshots are
    cleaned up after success and after a bounded failure.
- Mutation: a small explicit mutation criterion (`total`/`min_detected`) on the
  real UART, with detected and surviving Mutants, shows a pristine baseline,
  per-Mutant outcomes and first killing tests. Sizing, selection and seeds are
  the [mutation mission](../mutation/MISSION.md)'s.
- Mutation uses `--count 3 --min-detected 2 --scope <RTL files resolved by
  sim_uart>`.
Look for: stale review reports reused, TB content leaking into an RTL-side
workspace (or vice versa), `--recheck` reporting new findings or accepting
conflicting flags, refused waivers hidden or accepted waivers dropped on a
subsequent re-check, pre-existing findings under `--base` counted as open,
`--fail-on` exit-code inversions, or Project style guides ignored or replacing
non-conflicting bundled rules.

### 9. auth — Authentication and secret boundary (~15 min)
Try: under `api_key` on a disposable store (no `OPENAI_API_KEY` exported), run
`booley auth --cli codex --clear`, then confirm
`booley auth --status --cli codex` reports no credential found and exits 1.
Store a disposable Codex API key with `booley auth --cli codex --token-stdin`
and also through the interactive prompt (`booley auth --cli codex`). Confirm
`booley auth --status` shows the Agent CLI and auth class, never the secret.
Verify that `booley auth --cli claude` (without `--status`) exits 1 with the
removal error pointing to in-Sandbox sign-in (`Sign in to Claude` in Booley UI
or `claude auth login`). Test `subscription` and `api-key` through
`booley init --auth` on fresh or reset disposable Project configs (since init
refuses a conflicting recorded policy); the reported class must follow the
documented precedence. `booley init --auth auto` must be refused. Restore the
credential: auth is ready and borrowed credentials are unchanged. Search the
Project, logs and `evidence/` for credential material.
Look for: secrets echoed in errors or logs, precedence that differs from the
docs.

### 10. runtime-lifecycle — Sandbox lifecycle, custom Dockerfile, and Dev Containers refusal (~30 min)
Try:
- From no runtime: `booley session up`, `status`, `validate`; `down` leaves no owned
  descendants. `session enter -- <cmd>` passes the command's exit code through (0 and
  nonzero). Interrupting a child with a descendant keeps signal semantics and leaves no
  descendants; then `up`/`enter` again.
- `session refresh` after a permitted change gives a new immutable identity; an injected
  replacement failure names the failing step and what is still running, and
  rerunning `session refresh` converges.
- `booley session up --no-ui`: after `booley session down`, run
  `booley session up --no-ui` and confirm no Booley UI, Dashboard, or pairing
  link starts or prints (`booley session status` reports `UI: off` and
  `Dashboard: off`; `booley session pair` refuses naming `booley session up`;
  `booley host doctor` skips UI and Dashboard checks as `--no-ui`). Run plain
  `booley session up` and confirm Booley UI, its relay, and the Dashboard start
  with a pairing link; then run `booley session up --no-ui` again while Booley
  UI runs and confirm it preserves the running UI, relay, and Dashboard.
- Standalone Job stop warnings: start live `booley flow` Standalone Jobs inside
  the running Sandbox (for example, via `booley session enter -- booley flow ...`
  from background host shells, confirming each is active before stopping), and
  exercise all three stop paths: `booley session down` (with two live Standalone
  Jobs running and at least one already-finished Job, confirming stderr warns
  naming every live Job and omits finished ones before stopping),
  `booley session up --rebuild`, and a replacing `booley session refresh` (after
  a permitted `[sandbox]` or custom Dockerfile change so refresh replaces rather
  than keeps the Sandbox). Confirm each command prints warnings naming every
  running Standalone Job it stops and still completes.
- Custom Sandbox Dockerfile: first run a `# booley:keep` regeneration control:
  create an untracked run-unique file (such as `qa-reqs-<run-id>.txt`, so image
  reuse cannot skip regeneration) listing one bare package already in the base
  image (such as `numpy`), set
  `[sandbox].pip_requirements = ["qa-reqs-<run-id>.txt"]` in
  `.booley/config/booley.toml`, and—*before* any `booley init` or
  `booley session refresh` that builds that run-unique `pip_requirements` image
  (Booley rewrites a managed generated Dockerfile only when building the
  Project layer, so if the image was already built, add a new requirement line
  to force a rebuild)—write a stale `.booley/common/docker/Dockerfile` starting
  with ``# AUTO-GENERATED by `booley init`.`` plus a stale comment and its
  matching
  `# booley:content-hash=<first 16 hex of sha256(body with trailing LF)>`
  (without `# booley:keep`). Run `booley session refresh` and confirm Booley
  regenerates `.booley/common/docker/Dockerfile` (replacing the stale comment).
  Next, keeping `[sandbox].pip_requirements` set, replace
  `.booley/common/docker/Dockerfile` with a minimal multi-stage recipe carrying
  ``# AUTO-GENERATED by `booley init`.``, `# booley:keep`,
  `# booley:parent=booley-sandbox`, `FROM booley-sandbox AS build`, a harmless
  offline marker such as `RUN touch /etc/booley-qa-custom-layer` under
  `USER root` then `USER agent`, `FROM build AS final`, and its matching
  `# booley:content-hash=<first 16 hex of sha256(body with trailing LF)>` so
  only `# booley:keep` marks it user-owned. Run `booley session refresh` and
  `booley init`: confirm the Dockerfile bytes persist untouched (never
  regenerated), `/etc/booley-qa-custom-layer` exists inside the Sandbox, and
  the user is non-root `agent`. Remove `pip_requirements` from
  `.booley/config/booley.toml` and delete `qa-reqs-<run-id>.txt` and
  `.booley/common/docker/requirements.txt`. Replace
  `.booley/common/docker/Dockerfile` with a mismatched `FROM` (such as
  `FROM booley-sandbox-riscv` on this default `booley-sandbox` Project, writing
  a distinct marker): run `booley session refresh` and then `booley init`, and
  confirm both report the mismatch, leave the file untouched, and ignore the
  recipe (neither marker exists in the refreshed Sandbox). Delete
  `.booley/common/docker/Dockerfile` and run `booley session refresh` to return
  to the clean standard Sandbox Image.
- Running `booley session prepare --project <root>` on the host exits 2 with a
  refusal naming `booley session up`; no container, network or relay is
  created.
- Dev Containers container refusal and removal
  ([fixtures/legacy-client/README.md](fixtures/legacy-client/README.md)): when
  a container labeled as created by Dev Containers exists for the Project,
  `booley session up`, `booley session refresh` and `booley host doctor` refuse
  or fail without changing it and print its removal commands; removing it lets
  `booley session up` start a Sandbox.
Look for: orphaned processes, a container stopped or removed, a failure that
names no step or leaves a rerun unable to converge, UI started under `--no-ui`
or stopped when already running, missing or stale Standalone Job stop warnings,
custom Dockerfiles overwritten despite `# booley:keep`, or mismatched `FROM`
recipes built silently.

### 11. doctor-upgrade — Doctor waivers, upgrade review, and output retention (~25 min)
Try:
- A benign warning gives an actionable WARN; a matching unexpired waiver waives it; expiring
  the waiver, or separately changing the warning's identity, stops it applying. A waived hard
  failure stays FAIL. A config change reports stale freshness; restoring it gives clean.
- Create a Project with the previous release, then install the candidate: a pending review
  (`booley upgrade status`) names both versions; after `/booley-heal` and
  `booley upgrade acknowledge`, nothing is pending and Doctor is clean.
- Flow output retention (`[retention]`): using temporary edits to
  `.booley/config/booley.toml` in the Sandbox (or a disposable initialized
  Project, substituting its lint Target for `lint_uart` and staging a dummy
  `synth.json` or `sim.json` if absent) and restoring afterward:
  - Stage disposable expired and protected items:
    - Reports and transcripts (`flow_reports_days`): an expired finished `lint`
      report run `.booley/build/flow-reports/lint/<old>/` (with `report.json`,
      mtimes `> 2` days old, and a higher-numbered sibling present) and an
      expired finished transcript
      `.booley/build/flow-console/invocation-qa-old/` (no `active` file, mtimes
      `> 2` days old); protected items: a backdated active `lint` run holding
      `flock` on `.booley/build/flow-reports/lint/.invocation-<n>.lock` (or
      lacking `report.json` with no lock), a backdated top-level latest report
      copy not rewritten by `lint` (such as
      `.booley/build/flow-reports/synth.json` or `sim.json`, mtime `> 2` days
      old; check bytes and presence stay unchanged), and backdated
      `.booley/build/flow-console/invocation-qa-active/` containing an `active`
      file.
    - Build trees (`build_trees_days`): an expired work root
      `.booley/build/edalize/synth/qa_old/` with
      `.booley/build/edalize/synth/.locks/qa_old.lock` and
      `.booley/build/edalize/synth/.locks/qa_old.last-used` holding a backdated
      RFC 3339 UTC timestamp (for example, `2020-01-01T00:00:00Z`); protected
      items: the starting Flow's own `.booley/build/edalize/lint/lint_uart/`
      containing a unique sentinel file (`qa-sentinel.txt`; verify unchanged
      contents after the run so directory recreation cannot mask deletion) with
      `.locks/lint_uart.last-used` backdated immediately before the
      `build_trees_days = 1` run, plus unstamped
      `.booley/build/edalize/synth/qa_unstamped/` (with
      `.locks/qa_unstamped.lock` and no `.last-used` stamp).
    - `common/job_logs/` sessions (`job_logs_days`): an expired
      `.booley/common/job_logs/qa-expired/` in the Main Booley Directory (all
      file and folder mtimes `> 2` days old); protected backdated
      `.booley/common/job_logs/qa-protected/` holding a stored Measurement Run
      (`<job>/common/measurements/`) or an active running Job record under
      `qa-protected/.runtime/jobs/`.
  - Invalid `[retention]`: set an invalid value (for example,
    `flow_reports_days = -1`, an unknown key, or a non-integer); confirm
    `booley doctor` fails (exit 1) naming the invalid `[retention]` key and
    stating that old Flow output and `common/job_logs/` sessions are not
    deleted; run `booley flow lint --target lint_uart` (real Flow start, not
    `--dry-run`) and confirm the Flow runs normally and deletes none of the
    staged expired folders.
  - Independent `0`-day disable for reports (`flow_reports_days = 0`,
    `build_trees_days = 1`, `job_logs_days = 1`): confirm `booley doctor`
    passes clean; backdate `.booley/build/edalize/lint/.locks/lint_uart.last-used`
    and place `qa-sentinel.txt` inside `.booley/build/edalize/lint/lint_uart/`;
    run `booley flow lint --target lint_uart`. Confirm `synth/qa_old/` (and its
    `.last-used` stamp) and `common/job_logs/qa-expired/` are pruned, while the
    expired `lint` report run and `invocation-qa-old/` are preserved by
    `flow_reports_days = 0`, and protected `lint/lint_uart/qa-sentinel.txt`
    (unchanged contents), `synth/qa_unstamped/` (now stamped), and
    `common/job_logs/qa-protected/` are preserved.
  - Independent `0`-day disable for build trees (`flow_reports_days = 1`,
    `build_trees_days = 0`, `job_logs_days = 1`): restage an expired build tree
    `.booley/build/edalize/synth/qa_old2/` (with `.locks/qa_old2.lock` and
    backdated `.locks/qa_old2.last-used`) and an expired session
    `.booley/common/job_logs/qa-expired2/` (mtimes `> 2` days old); run
    `booley flow lint --target lint_uart`. Confirm the expired `lint` report
    run, `invocation-qa-old/`, and `common/job_logs/qa-expired2/` are pruned,
    while `synth/qa_old2/` is preserved by `build_trees_days = 0`, and the
    protected active/locked `lint` run, backdated `synth.json` (or `sim.json`,
    unchanged bytes), `invocation-qa-active/`, and
    `common/job_logs/qa-protected/` are preserved.
  - Independent `0`-day disable for `common/job_logs/` (`flow_reports_days = 1`,
    `build_trees_days = 1`, `job_logs_days = 0`): restage an expired finished
    `lint` report run (with `report.json`, mtimes `> 2` days old, and a
    higher-numbered sibling), an expired transcript
    `.booley/build/flow-console/invocation-qa-old2/`, and an expired session
    `.booley/common/job_logs/qa-expired3/` (mtimes `> 2` days old); run
    `booley flow lint --target lint_uart`. Confirm the restaged `lint` report
    run, `invocation-qa-old2/`, and `synth/qa_old2/` (preserved above) are
    pruned while `common/job_logs/qa-expired3/` is preserved by
    `job_logs_days = 0`.
  - Restore: release any test lock, remove `lint/lint_uart/qa-sentinel.txt`,
    remaining staged disposable folders, and staged lock/stamp files
    (`.booley/build/edalize/synth/.locks/qa_*.{lock,last-used}` and
    `.booley/build/flow-reports/lint/.invocation-<n>.lock`), restore
    `.booley/config/booley.toml` (and any touched mtime on `synth.json` or
    `sim.json`), and confirm `booley doctor` is clean.
Look for: waivers that hide failures, a pending review that never clears,
invalid `[retention]` ignored by Doctor or deleting directories,
active/protected folders pruned, or `0`-day settings pruning expired folders.

### 12. host-policy — Host policy file (~35 min, optional follow-up)
Follow `fixtures/host-policy/README.md`.
Try:
- With no config file, the documented defaults apply.
- One field at a time: `fixtures/host-policy/idle.toml` (Sandbox expires after 30 s idle),
  `fixtures/host-policy/cap.toml` (a second Project hits the one-Sandbox cap),
  `fixtures/host-policy/egress.toml` (named host allowed; an unlisted name at the same
  endpoint denied).
- Each `invalid-{scheme,path,port,ip,wildcard,key,unproxied-allowlist}.toml` is
  rejected before Bootstrap changes anything, with file bytes unchanged. Then
  `fixtures/host-policy/recovery.toml` succeeds.
- Run `legacy.toml` and `both-tables.toml` through real init and Doctor commands
  as the fixture README specifies; verify migration output, unchanged host
  bytes, canonical-only precedence, and rejection of host keys in Project `[sandbox]`.
- Unproxied Sandbox: preview and switch with
  `booley bootstrap --egress unproxied [--check-only]` (plus `egress_allowlist`
  conflict rejection against `fixtures/host-policy/egress.toml` with bytes
  unchanged); inside the recreated Unproxied Sandbox verify `booley doctor`
  emits waivable WARN `sandbox.unproxied` and a matching
  `.booley/config/doctor-waivers.toml` waiver waives it; while it still runs,
  preview and switch back with
  `booley bootstrap --egress proxy [--check-only]`, verify `booley host doctor`
  warns `host.sandbox-egress-mismatch`, then run `booley session refresh` and
  confirm both `booley host doctor` and in-Sandbox `booley doctor` converge
  cleanly on `proxy`.
- Observed provider, relay and egress routes match the declared policy.
Look for: typos accepted silently, a partial Bootstrap after a rejection,
check-only mutating `config.toml`, `unproxied` accepted alongside
`egress_allowlist`, missing `sandbox.unproxied` or
`host.sandbox-egress-mismatch` warnings, or a waiver left behind.

### 13. sandbox-isolation — Sandbox isolation (~30 min)
Try:
- In the Sandbox: non-root restricted user; no host home, SSH keys or Docker socket mounted;
  PDK writes refused; undeclared routes blocked while provider calls work; interrupting owned
  work leaves no descendants.
- `[sandbox].mask_paths`: create an untracked host directory with a sentinel
  file (for example, `qa-masked/secret.txt`) at the Project Root. First test
  invalid `[sandbox].mask_paths` entries in `.booley/config/booley.toml` before
  applying a valid mask (or with the Sandbox stopped): run `booley init` with an
  absolute path and a `..` entry (`["/etc", "../outside"]`) and separately with
  `[".booley", "qa-masked"]` so both validation checks run; confirm
  `booley init` reports the invalid entries and hides nothing (host files
  untouched and no mask mounts applied). Then set
  `[sandbox].mask_paths = ["qa-masked"]`, run `booley session refresh`, and
  confirm inside the Sandbox that `/work/qa-masked` appears empty and read-only
  (listing shows no files and writes fail with a read-only filesystem error)
  while `qa-masked/secret.txt` on the host stays untouched. Remove `mask_paths`
  from `.booley/config/booley.toml`, delete `qa-masked/`, and run
  `booley session refresh` so later areas see a clean checkout and Sandbox.
- Push-deny: a control client outside the runtime can push to a run-owned Git server. The same
  push from the Sandbox to a separate probe ref must be blocked by the network boundary, not by
  credentials or the server, and the ref stays unchanged.
- Doctor egress probes in a `proxy` Sandbox:
  - Healthy baseline: inside the `proxy` Sandbox (`BOOLEY_EGRESS` unset), run
    plain `booley doctor`; confirm exit `0` and the PASS (`✓`) line `egress
    proxy booley-proxy:8080 accepts connections; direct connects blocked (...)`
    listing the six literal public addresses (`1.1.1.1:443`, `1.1.1.1:53`,
    `198.41.0.4:53`, `[2606:4700:4700::1111]:443`,
    `[2606:4700:4700::1111]:53`, `[2001:503:ba3e::2:30]:53`).
  - Egress-proxy connect FAIL (`sandbox.egress-proxy`): inside the Sandbox, run
    `env HTTPS_PROXY=http://127.0.0.1:1 booley doctor` (closed loopback port,
    leaving the shared `booley-proxy` container untouched). Confirm exit `1`,
    FAIL (`✗`) `sandbox.egress-proxy` (`egress proxy 127.0.0.1:1 is not
    reachable (refused)`), fix naming `HTTPS_PROXY`/`HTTP_PROXY`, `booley
    bootstrap`, and `BOOLEY_EGRESS=unproxied`, no `accepts connections` PASS
    row, and no `sandbox.direct-egress` FAIL.
  - Direct-egress-blocked FAIL (`sandbox.direct-egress`): on the host,
    temporarily attach Docker's routed `bridge` network to the running Sandbox
    container (`docker network connect bridge <sandbox-container>`) while
    keeping `booley-egress-v2` attached so `booley-proxy:8080` still answers,
    then run `docker exec <sandbox-container> booley doctor` (`booley session
    enter` refuses a container whose network set diverges from its issued
    spec). Confirm exit `1`, FAIL (`✗`) `sandbox.direct-egress` (`direct egress
    is open, bypassing the egress proxy (...)` naming the reachable public
    address(es)), fix naming restoring the block or declaring an Unproxied
    Sandbox (`BOOLEY_EGRESS=unproxied` / `sandbox.unproxied`), no `accepts
    connections` PASS row, and no `sandbox.egress-proxy` FAIL.
  - Unwaivable FAILs and recovery: record whether
    `.booley/config/doctor-waivers.toml` already exists and save its original
    bytes, then add permanent waivers for both `sandbox.egress-proxy` and
    `sandbox.direct-egress` in `.booley/config/doctor-waivers.toml`. While
    `bridge` is still attached, rerun `docker exec <sandbox-container> booley
    doctor` and confirm `sandbox.direct-egress` stays FAIL (`✗`, exit `1`,
    never `~` WAIVED) with no `Doctor waiver file invalid` FAIL. Disconnect
    `bridge` (`docker network disconnect bridge <sandbox-container>`), then
    rerun `booley session enter -- env HTTPS_PROXY=http://127.0.0.1:1 booley
    doctor` and confirm `sandbox.egress-proxy` stays FAIL (`✗`, exit `1`,
    never `~` WAIVED) with no `Doctor waiver file invalid` FAIL.
    Restore `.booley/config/doctor-waivers.toml` to its original bytes (delete
    it only if this probe created it, leaving Git clean and removing only the
    temporary waivers), and confirm `booley session validate` and `booley
    session enter -- booley doctor` both pass clean (exit `0`, PASS `egress
    proxy booley-proxy:8080 accepts connections; direct connects blocked
    (...)`, no temporary waivers remaining).
- Local lifecycle: stored Measurement Runs and their reports survive `session
  down` and `up`; automatic Doctor persists its report.
Look for: writable mounts that should be read-only, missing local lifecycle
reports, masked files visible or writable in the Sandbox, host files altered,
invalid `mask_paths` entries accepted or partially applied, Doctor passing or
waiving `sandbox.egress-proxy` or `sandbox.direct-egress`, `accepts
connections` printed alongside an egress FAIL, or a leftover `bridge`
attachment or temporary waiver polluting later areas.

### 14. interactive-surface — MCP, discovery, custom flows, feedback (~20 min)
Try:
- Launch: a Developer Agent started in a T3 Code thread works in the thread's
  directory. Make a safe edit and commit it, and check the exact local diff
  and history.
- MCP: the Interactive Sandbox exposes the `booley_measure` schema. Disabling a
  Flow or Specialist (`enabled = false`) removes its tool; re-enabling restores
  its schema. Flow and Specialist names agree across help, cheat sheet, MCP and
  skills; note the route you used.
- Custom Flow: install a deterministic Flow with an endpoint (declare
  `--dry-run` explicitly on the custom Flow, and set `accepts_target = False`
  or `target_required = False` if it is targetless, rather than assuming
  built-in `--dry-run` is inherited automatically). Discovery shows its schema;
  a dry run validates inputs without artifacts; a real run reports success;
  Doctor flags a syntax fault; disabling hides it; restoring brings discovery
  and runs back.
- Feedback (`/booley-feedback`): ask the skill to draft a GitHub issue for a
  planted bug or friction note; confirm it collects Booley version, OS, and
  Sandbox details, omits private project names and paths, and presents the
  draft for manual review without submitting anything.
- Seed a fault mid-Flow and resume using only the documented recovery.
Look for: docs, help and MCP disagreeing; leaked project names or paths in the
feedback draft.

### 15. sim-record — Simulation Record attempt contract (~20 min)
Setup: copy `fixtures/simulation-record/` to `qa-campaign/` in the Project,
register its
`campaign.core`, and merge its `tests.toml`. Use one TOML fragment per
Simulation Record.
Try:
- `runtime-inputs.toml`, tests `alpha` and `beta`: distinct run directories and vectors, owned
  files cleaned after publication, one unchanged shared Simulator Bundle.
- `literal-cwd.toml`: first create the shared literal directory inside the
  Sandbox (`mkdir -p /work/.booley-qa/campaign/literal-shared`, since Booley
  never creates a literal `run_cwd`), with a `[sandbox].memory` large enough
  for at least two items (restart the Session as `docs/user/SANDBOX.md` says
  and confirm `budget_mb` in a claim file; restore the setting after the area):
  attempts on the same absolute literal directory don't overlap, but a separate
  templated Simulation Record started then does (per-directory lock, not
  global). This step tests the per-directory lock, not memory queueing, so it
  asserts the overlap only.
- `immutable-presim.toml`: the hook sees no `BOOLEY_BUILD_ROOT` and exits 73. Expect an
  attributed setup failure, no pass, and unchanged source and bundle hashes.
- Optionally cross-check the `runtime-inputs` Simulation Record: pass its
  `.booley/build/flow-reports/sim/<N>/targets/<Target>/simulation.json` to
  `validate_runtime_isolation` in `fixtures/simulation-record/validate_campaign.py`.
  It raises `ValueError` on a fault.
Look for: global serialization, a leaked build root, a failed hook reported as a pass.

### 16. sim-protocol — Simulation grades, test protocol, variants, seeds, reset/X, guards (~30 min)
Intent: every simulation outcome gets the right verdict, Test Variants, seeded
Test Runs, and Verilator reset and X checking (`xinit`) behave as documented,
and the guards fire.
Try (disposable Targets and TBs on a run-owned branch):
- Pass, Fail, Inconclusive and Error get distinct verdicts; a pass+fail+pass
  multi-Target run tries all three and keeps the strongest grade.
- Simulation Sentinels: pass → pass, fail → fail, both → fail, none →
  inconclusive (a Project that configures its own sentinels replaces the
  built-in `[SIM_RESULT]` sentinels). A named cycle count parses exactly; a
  malformed one never meets a `<test>.cycle_count_max` bound and never reads as
  zero.
- A plusarg or getopt token runs exactly that Test; good and bad standalone
  modules grade differently.
- Elab-only results persist and survive a later failing run; a run-only
  argument to elab is rejected. A skipped-by-default Test runs only when named.
- Test Variants: on a disposable Verilator HDL Target, declare a Test in
  `tests.toml` with a default Variant (e.g. `default = "plain"`) and a second
  Variant carrying runtime arguments and `env`. Confirm bare Test name and
  whole-Target runs execute the default Variant at the Default Seed; running
  `--test <test> --test <test>+<variant>` shares one Simulator Bundle across
  both Variants, while a separate `--test <test>+<variant>` invocation records
  `<test>+<variant>@<seed>` and reuses the compiled Verilator build without
  recompiling; an unknown Variant (`<test>+missing`) is refused before building
  (exit 2).
- Seeded Test Runs and negative refusals: exercise `--test <test>@42`,
  `--test <test>+<variant>@x3` (distinct concrete seeds recorded in the report
  and `simulation.json`), `--seed <N>`, `--seed random` (separate concrete seed
  per Test Run), and `default_seed` in `tests.toml` (unpinned run uses that
  Default Seed and `booley doctor` reports it). Negative checks refused before
  building (exit 2): duplicate selectors resolving to the same Test Run (both
  repeated `<test>@42` and bare `<test>` alongside `<test>+<default>`), more
  than 1000 Test Runs on one Target (both single-selector `<test>@x1001` and
  aggregate `--test <test>@x600 --test <test>+<variant>@x401`), `--seed`
  combined with a seeded `--test` selector, and any seed request (`@42`, `@x2`,
  `--seed`, or `default_seed`) on an unseeded Target (such as a disposable
  Icarus HDL Target without a `seed` template).
- Verilator reset and X checking (`xinit`) and seed reproduction: on a
  disposable Verilator HDL Target configured with `--x-assign unique` and
  `--x-initial unique` in `verilator_options` and an `xinit` Test Variant
  matching the scaffold (`xinit = ["+verilator+rand+reset+2"]`;
  `+verilator+rand+reset+1` sets all ones rather than random `xinit`), plant an
  unreset multi-bit register read before write where zero passes. Plain `reset`
  passes; `--test reset+xinit@x8` fails on at least one seed and prints the
  failing `reset+xinit@<seed>` rerun command. Rerun that exact
  `reset+xinit@<seed>` to verify deterministic reproduction, then fix the reset
  and rerun to pass.
- Guards: exceeding the disk budget kills the run and names the largest files;
  a frozen clock gets the documented verdict. Restore and rerun to fresh passes
  with no leftover simulator.
Look for: inconclusive runs graded as pass, stale artifacts, orphaned
simulators, default Variant ignored, Variants rebuilding the simulator,
duplicate / `>1000` / unseeded-Target seed requests not refused before
building, `+verilator+rand+reset+1` used in place of `+verilator+rand+reset+2`
for `xinit`, and a failing `reset+xinit@<seed>` that does not reproduce.

### 17. external-image — Externally supplied image (~15 min, optional follow-up)
Try: copy the MMIO smoke sources into a disposable Project with separate state and select the
pinned image with `[sandbox].image`. Start the runtime and confirm the exact Booley version and
image digest, then run Doctor and the smoke test. Stop and recreate the runtime through the
documented lifecycle: the digest is unchanged, the Project persists, and nothing is rebuilt.
Rerun the smoke test, then remove the owned runtime and Project but keep the image.
Look for: hidden downloads or rebuilds, a digest that drifts.

### 18. measure-resume — Interrupted measurement and a restarted child (~20 min, optional follow-up)
Intent: a restarted client recovers a running measurement without losing work.
Try:
- A child starts `booley_measure` on a committed harmless change; save the
  `run_id`; stop the child. A new child's `booley_poll` with that `run_id`
  returns the progress or final result.
- `booley_cancel` stops the Flows (up to 45 s). Cancelled after one Flow
  finished while another still runs, the run is stored as cancelled with an
  amber header naming the status; cancelled before any Flow finished, nothing is
  stored ("cancelled before any Flow finished; nothing stored"). Neither is
  Measured; `booley measure` again measures without `--again`. CLI Ctrl-C exits
  130 with the same two cases.
- A quiet child is never cancelled automatically. Look for: a cancelled run
  counted as Measured, Flows left running, a lost `run_id`.

### 19. project-inventory — Project discovery (~15 min, optional follow-up)
Intent: host inventory imports exactly the real Projects.
Try: `booley projects discover` on a bounded root holding real outer and nested Projects plus a
directory symlink imports only the real roots. A moved-aside root stays listed as missing.
Human and JSON views agree. Forget only the run-owned entries.
Look for: symlinked roots imported, views that disagree.

### 20. cleanup — Product cleanup (~20 min)
Intent: verify Project Inventory listing, stamp pruning, and purge behavior on
disposable Projects, then release every run-owned resource cleanly.
Try:
- Listing (`booley projects` and `booley projects --json`): confirm the UART
  Project and disposable Projects appear as `present` with matching human and
  JSON output, and that attached Project Grants appear in both views.
- Orphaned Sandbox records (`booley projects prune-stamps`): on a disposable
  Project, run `booley init`, `booley projects forget <root>`, and
  `booley init --seed`, then delete `<root>` from disk. Confirm
  `booley host doctor` notes the orphan stamp, bare
  `booley projects prune-stamps` (and `--json`) lists `<root>` as removable
  without mutating anything, and naming an existing or remembered Project Root
  exits 2 (`Kept (not a deleted, forgotten Project)`) without touching its
  stamp. Then run `booley projects prune-stamps <root>`: it exits 0, removes
  the stamp (confirmed absent on rerun), and keeps its managed image tags;
  `booley projects forget --purge <root>` (passing the absolute `<root>` path)
  then removes its managed image tags (even when the UART Sandbox or a borrowed
  container runs on that shared image ID, because `booley-sandbox:latest` or
  another live tag preserves the image; a tag stays `in-use` only if `<root>`'s
  own container uses its image or it is the sole live tag of an in-use image;
  never stop borrowed containers).
- `booley projects forget --purge` on a disposable Project: initialize a
  disposable Git Project with an initial commit, create
  `.booley/common/docker/Dockerfile` containing `FROM booley-sandbox` and a
  harmless `LABEL qa.disposable=1`, and rerun `booley init` so its managed
  Sandbox Image has a distinct, run-owned image ID. Run `booley session up`
  (creating its agent and Booley UI state volumes), add a disposable linked
  worktree under `.booley/t3-worktrees/`, then run `booley session down` and
  confirm its overlay image ID has no container users.
  Register a disposable License Profile
  (`booley eda license register qa-cleanup-lic --server-ipv4 192.0.2.10
  --server-hostid qa-lic-host --lmgrd-port 2100 --vendor-port 2101`) and attach
  a Project Grant
  (`booley eda grant add --kind vivado --license-profile qa-cleanup-lic
  <root>`). Confirm `booley projects` lists the Grant and both
  `booley projects forget <root>` and `booley projects forget --purge <root>`
  exit 2, naming `booley eda grant revoke`, without forgetting or removing any
  Docker resources. Revoke the Grant
  (`booley eda grant revoke --kind vivado <root>`) and remove `qa-cleanup-lic`
  (`booley eda license remove qa-cleanup-lic`). Run
  `booley projects forget <root>` first to confirm it forgets the root and
  lists leftover managed image tags and state volumes without deleting them;
  then run `booley projects forget --purge <root>` (passing the absolute
  `<root>` path) to confirm it exits 0, removes the disposable Project's
  managed image tags (including shared parent tags such as `-wheel` or
  `-release`, even while the UART Sandbox or a borrowed container runs on
  `booley-sandbox`'s image ID) and unused state volumes and prints
  `No Docker resources left behind`, keeps `.booley/t3-worktrees/` intact on
  disk as a plain Git worktree, and leaves borrowed images and resources
  (shipped Booley base/substrate images, the supplied external image, the UART
  Project's image, tags, and volumes, and untagged dangling images) untouched.
  Remove the disposable worktree and directory afterward.
- UART Project and run cleanup: exercise Booley's own cleanup:
  `booley session down`, worktree removal per the child rules, and
  `booley projects forget`. Record any owned process or container left behind
  and any unrelated state touched. Keep the evaluator seed, manifest and
  results in the run dir, outside every Project. Release every `resources.md`
  row and nothing else. Compare borrowed resources (credentials, caches, host
  policy, the supplied external image, pre-existing containers) with their
  starting state.
Look for: live-Grant Projects forgotten or purged, `.booley/t3-worktrees/` or
borrowed images/volumes removed by `--purge`, `prune-stamps` removing stamps of
live or remembered Projects or deleting images/volumes, or `booley projects`
human/JSON disagreement.

## Known traps
- Expected corpus conflicts (not Booley bugs; the developer should report them, not guess):
  RX prose says 32 bytes (normative is 64); an example uses an undocumented TX-overflow
  interrupt; the RX watermark example shifts by three, hidden by a zero threshold; the theory
  text names `STATUS.BREAK`, but only `INTR_STATE.rx_break_err` (bit 5) exists.
- The timing addendum's finite bounds are scenario choices that the developer also receives:
  RX sync ≤ B/4, TX start ≤ 2B, and the timeout IRQ in 30B–34B at NCO=0x4000, VAL=32. Waiting
  past them is an observation timeout, not an RTL bug.
- If the Interactive work overshoots the baseline, area 4 starts from a moved baseline; record it.
- Evaluator controls validate the evaluator's observation paths, not candidate conformance.
- Host policy is daemon-wide; without a dedicated daemon, cap and egress cases disrupt others.
- `session` and `upgrade` work but are hidden from top-level `booley --help`;
  their absence there is not a discovery finding.
- The Simulation Record fixture is SystemVerilog under Icarus, so its core sets
  `flow: sim` with
  `flow_options.iverilog_options: [-g2012]`. Without it the build fails on `string`.
- The QA host's canonical install is `pip install --user --break-system-packages`, which is not a
  documented user route. Verify the documented pipx/uv route in an isolated HOME, and don't
  report the missing `pip --user` docs as a gap.
- A candidate whose version string equals the latest release (only the commit differs) can't
  raise a real pending upgrade review; reviews are keyed on the version. Simulate one by editing
  `reviewed_through` and record that you did.
- Area 13's `sandbox.direct-egress` FAIL probe via `docker network connect
  bridge` requires a host whose `bridge` network can reach (or get a remote
  refusal from) at least one of the six public probe addresses. On a host whose
  upstream firewall silently drops or cannot route to all six, record an
  environment-blocked observation rather than a Booley bug.
