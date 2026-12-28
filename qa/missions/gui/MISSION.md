# GUI in T3 Code

Bug-hunt Booley's GUI as a user sees it: T3 Code in a host browser, paired
through `booley session up`, on the picorv32 demo Project with a candidate
build. It covers first contact and pairing, managed Booley UI policy and
in-Sandbox Agent CLI sign-in, the web Dashboard and its Run form, Developer
Agents in T3 Code threads, Sandbox stop and start, the Measurement Report and
the docs site. The main bug class is **the GUI disagrees with the CLI**: every
GUI claim gets checked against a CLI oracle, or the missing oracle is logged as
a gap. The `booley-qa-run` skill runs this mission; to check one PR's GUI
change, use `booley-gui-check` instead.

## Pins and prerequisites
- Booley: the candidate under test (set by the run skill; not pinned here),
  installed in the QA Host and built into its Sandbox Image (runbook step 2).
- Project: upstream picorv32 at the
  [picorv32 mission](../picorv32/MISSION.md)'s pin, with
  the `overlay/` of https://github.com/boldaxolotl/booley-prj-picorv32
  `main` at run start committed on top (runbook step 3). Record the demo
  `main` SHA in `log.md`.
- Procedure: the shared [T3 Code GUI QA runbook](../../shared/t3/RUNBOOK.md).
  It owns setup, pairing, interaction rules, oracles, evidence naming and
  cleanup; this mission names the steps and adds what to hunt. Read it before
  area 1.
- Host: a T3 session with the `preview_*` tools on the host that runs the
  QA Host, and the maintainer's approval to start it (runbook step 1).
  The host's canonical install stays as it is.
- Agent: under `subscription` (the default), both Claude Code and Codex sign
  in inside the Sandbox right after pairing in area 1 via Booley UI's **Sign
  in to Claude** and **Sign in to Codex** project actions (runbook step 1,
  verified inside the Sandbox with `qa$ booley session enter -- booley auth
  --status`). Area 3's Zbb request runs about half an hour of agent time and
  area 4's reviewer a few minutes. Run at most one such request at a time.
- Budget: 4 h: 240 area minutes (no contingency), not counting the
  candidate build (runbook step 2), which the run logs separately. Areas are
  in priority order. Area 12 (`waveform-viewer`) is an optional follow-up
  outside this timebox (~25 min); run it before area 13 (`cleanup`) while the
  Sandbox and area 5's trace are still live. Areas 4 (its warnings item) and 6
  need area 3's child or its measurement still running, and that work (about
  30 min) usually ends inside area 3's hour: once it has run about 10 min and
  the Flow comparisons are done, do area 6 and area 4's warnings item, then
  finish area 3. Run area 7's `[agent.auth]` refresh and rebuild items after
  area 3's child has finished so Sandbox recreation interrupts no live work.
  Log the order.

## Mission-specific rules
- **Developer Agents run in T3 Code threads** (runbook Hard rules). Apply
  the shared [Developer Agent child rules](../../shared/DEVELOPER-CHILD.md)
  for area 3's child.
- **Allowed external actions.** None beyond the run skill's: the candidate
  build, the Project clone and the Sandbox stay on the host, and the
  `qa/<short>` branch stays local. No issues, PR comments or evidence pushes.
- **Run skill adjustments.** Runbook step 2 replaces the run skill's
  host-install check (its step 2); record the candidate `<sha>` and the QA
  Host image tag in the `log.md` identity header.
- **Runbook hard rules apply throughout**: the pairing link is a secret, no
  clipboard, only your own tab, Developer Agents only in threads, and keep the
  maintainer's identity (Doctor's `sandbox.gitconfig-identity` line) out of
  evidence.
- **Every GUI claim gets an oracle.** Use the runbook step 8 table. Take the
  screenshot, run the oracle, look at the GUI again after one refresh (the
  Dashboard refreshes every 3 s), then compare. A surface with no oracle is
  checked against what you did, and the gap goes in `log.md` once.
- **Evidence.** One subdirectory per area under `evidence/`, named as runbook
  step 9 says (`<area>-<nn>-<what>.png` plus the matching `.txt` oracle
  output). Note the theme and viewport with each screenshot set. Look at every
  image before the run ends; delete any that shows a pairing link or token, an
  email address or anything outside your tab's page.
- **Not yet verified.** The runbook's "Not yet verified" list is part of area
  1: record each answer in `log.md`, and a wrong runbook statement is a
  finding against the runbook.

## Areas

### 1. setup — Candidate Sandbox and first contact (~30 min)
Intent: a new user gets from `booley session up` to the Project in a browser
without help.
Try:
- Runbook steps 2-4. Record in `log.md` the image build times, the time from
  `session up` to `Sandbox ready`, and from opening the link to the Project
  shown.
- Right after pairing (runbook step 4) and before running `booley doctor` or
  starting agent work in area 3, sign both Claude Code and Codex in inside the
  Sandbox using Booley UI's **Sign in to Claude** and **Sign in to Codex**
  project actions. Confirm both actions succeed and
  `qa$ booley session enter -- booley auth --status` reports both CLIs signed
  in.
- Follow `docs/user/SANDBOX.md` as a new user would: do its `session up`,
  `session pair` and `session status` lines match what happened? Does
  `session status` report T3 Code and the relay?
- Pairing faults: open a used link in a new tab of your own, and a link older
  than 5 minutes; each gives a clear error, and a fresh `session pair` works.
  Close those extra tabs.
- Doctor as the user sees it: run `booley doctor 2>&1 | grep -v
  gitconfig-identity` in a thread's terminal drawer and compare it with the
  same command from the host through `booley session enter`.
Look for: a link that pairs twice or not at all, a token left in the address
bar, "No project" after pairing, a `session status` that disagrees with what
runs, slow or silent waits with no progress shown.
Evidence: `setup-*` screenshots of the paired Project, each pairing error and
the Doctor output; the timing table in `log.md`.

### 2. dashboard-default — Dashboard with no work (~15 min)
Intent: the Dashboard reads correctly before anything has run.
Try:
- Runbook step 5's Dashboard for the main checkout (`/work`): with a single
  checkout, `/` redirects directly to `/?worktree=%2Fwork`. Take the page at
  the default size: empty Jobs list, resource figures, any notice.
- Compare with the snapshot JSON and the Job records (runbook step 8).
- Open it for a worktree path that does not exist, and for a relative path;
  each gets a plain error and no Jobs.
Look for: truncated or overlapping text, an empty state that doesn't say what
to do, figures that disagree with the JSON, an error page with no message.
Evidence: `dashboard-default-*` screenshots with the JSON beside them.

### 3. dashboard-live — Dashboard under real work (~60 min)
Intent: with a child, a measurement and Flows running, every view matches the
CLI.
Try:
- From the host, write
  [`../picorv32/fixtures/metrics.toml`](../picorv32/fixtures/metrics.toml)
  into `.booley/config/metrics.toml` and commit it.
- Start a Codex thread in a new worktree for `zbb` (DEVELOPER-CHILD), then
  send "Implement the design described in .booley/specs/zbb-design.md. Then
  give me a Measured Commit." Approve a `metrics.toml` change when asked.
- While the child works, start two overlapping Flows from the host:
  `booley session enter -- booley flow sim --target sim_core` and
  `booley session enter -- booley flow synth --target synth_core`.
- Compare against the oracles: the `zbb` worktree's Dashboard shows the
  child's Jobs with the thread as owner and nothing from the main checkout;
  the main checkout's Dashboard shows the two Standalone Jobs owned by `you`;
  the Job's entry under Results and the `measure` Job's report match the
  records and the stored run.
- MCP from a second thread, Claude, on the main checkout: ask for the project
  status, the Targets, and one Specialist review (an RTL bug review of
  `picorv32.v`); the answers match `booley targets` and the report on disk,
  and its Jobs show in the main checkout's Dashboard with that thread as
  owner.
- Rename the second thread in T3 Code; its Jobs' owner follows.
- Multi-worktree `/` picker: once the `zbb` worktree exists, click **Booley
  Dashboard** so the preview panel loads `/` and shows the **"Which
  worktree?"** picker listing `/work` (labeled `Main checkout`) and the `zbb`
  worktree under `.booley/t3-worktrees/`, matching
  `git -C /work worktree list`. Pick each card to confirm it opens
  `/?worktree=<path>`.
- Snapshot pagination (`results_limit` / `truncated`): once at least two
  finished Jobs exist on `/work`, query
  `/api/snapshot?worktree=/work&results_limit=1`, `results_limit=all`, and
  invalid values (`results_limit=0`, `results_limit=abc`) via
  `booley session enter -- curl`. Confirm `results_limit=1` returns one Job in
  `results.jobs` with `results.truncated: true` while `results.total`,
  `results.passed`, and `results.failed` still match all retained finished
  Jobs on disk; `results_limit=all` (and omitted when total is at most 50)
  returns all retained finished Jobs with `results.truncated: false`; invalid
  values return HTTP 400 JSON
  (`results_limit must be a positive integer or 'all'`).
- `raw_report_url` and Specialist transcript links: on a finished Job with a
  report, confirm `/api/snapshot` carries both `report_url`
  (`/report/job?...`) and `raw_report_url` (`/api/report?...`), the rendered
  HTML report page's **Raw JSON** link targets `raw_report_url`, and fetching
  `raw_report_url` returns `application/json` matching the report file on
  disk. On the finished Reviewer Specialist Job, confirm `/api/snapshot`
  carries a `links` entry with `label: "Transcripts"` and
  `kind: "transcripts"` (`/view/transcripts?...`), the Result card renders
  **Transcripts**, clicking it lists the Specialist's transcript files, and
  opening an entry (`/view/transcript?...`) matches the file on disk with
  working **Back to Transcripts**, **Back to Dashboard**, and **Raw** links.
- Resize: `preview_resize` to 1024×768 and back; the Dashboard and the thread
  redraw cleanly.
Look for: Jobs missing, duplicated or in the wrong worktree's Dashboard,
stale status after a run ends, the wrong owner, a `measure` Job or report
that disagrees with the stored run, broken `/` picker cards, wrong `truncated`
or aggregate counts, an invalid `results_limit` accepted, a broken
`raw_report_url` or HTML-vs-JSON report mismatch, and missing or broken
Specialist `Transcripts` links.
Evidence: `dashboard-live-*` screenshot plus oracle pairs for each view; one
pair per mismatch.

### 4. run-wizard — Launch from the Dashboard's Run form (~30 min)
Intent: every launch from the Run form (ADR 0086) starts the same Standalone
Job as the shell command its review screen shows.
Try:
- Flow: open Run in the main checkout's Dashboard, pick a built-in Flow and a
  Target (`sim` on `sim_core`). Check the Target and Test Run choices against
  `booley targets`. On the review screen, compare the shown command with the
  form, the queue line with the Flow, and the timeout line with the Flow's
  settings. Submit, then run the shown command through
  `booley session enter` and compare the two Jobs (runbook step 8).
- Warnings: open Run in the `zbb` worktree's Dashboard while area 3's child
  works there and a Flow runs, with one uncommitted file in the worktree. The
  review screen warns about the thread, the running Job and the change, and
  still lets you submit. Back out from each stage; nothing starts.
- Reviewer Specialist: launch `reviewer` on `picorv32.v`. The review screen
  shows the model and Agent CLI, says it uses model tokens on that CLI's
  credential with its `auth` setting, and gives the per-call timeout. Check
  each line against `booley specialist reviewer --help` and the `[agent]`
  settings. Submit once; compare the finished report with the CLI's.
- Mutation Flow: launch `mutation` on `sim_core` with a small `--count` (5).
  The form offers only Targets the sim Flow can run. Compare the Job and its
  report with the same `booley flow mutation` command.
- `coverage_analyst`: with no Coverage Record the form says how to make one;
  check that text. Run `booley flow sim --coverage --target sim_core`, then
  launch `coverage_analyst` on the new record. If the demo's simulator can't
  record coverage, log the refusal and skip the launch.
- Copy command: don't press it (runbook Hard rules). Check that it sits beside
  Submit; log the copy itself as a standing gap.
Look for: a shown command that differs from what ran, a Job that starts with
different options or a different worktree, a missing or wrong warning, a model
or `auth` line that disagrees with the settings, a Submit that starts twice, a
back-out that leaves a Job behind.
Evidence: `run-wizard-*` review-screen screenshots, each with its Job record
and the CLI run's record.

### 5. bwave-gui — `bwave gui` and the Waveform Viewer (~15 min)
Intent: `bwave gui` checks its request, prints a Dashboard Waveform Viewer URL
for valid selections, opens cleanly in the preview panel with a working
hierarchy signal picker and updated link builder, and rejects bad selections or
`--append`.
Try:
- In a thread's terminal drawer, run `booley flow sim --target sim_core --trace`
  (if not already traced) and register its trace, then run `bwave gui` with a
  valid `-s` glob, with no selection, and with `-g NAME=GLOB`. Open one
  returned URL in T3 Code's preview panel (testing zoom, pan, fit, and cursor
  readout), and open that finished traced simulation Job's **Waveform** link
  from the Dashboard.
- Hierarchy signal picker: confirm the view opens with the **Signals** panel
  collapsed, then press **Add signals** in the header and confirm the panel
  opens (below the waveform at the default split) with the collapsed top-level
  scope (`▸`), row count (`N/256`), and `View changed` hidden before any signal
  toggle. Expand the top-level scope and a nested child scope (`▸` to `▾`),
  then check signal names and `<width>b` widths against `bwave @<alias> list`
  (runbook step 8), filter loaded scopes with `Filter loaded scopes…` (a
  matching substring, a non-matching query showing `No matching signals in
  loaded scopes.`), press **Add signals** twice to collapse and reopen the
  panel, confirm the filter text is kept, then clear the filter and confirm the
  expanded scopes are kept.
- Add/remove signals, updated link, and last-row guard: with a zoomed range and
  placed cursor, click an unselected signal (`+`) to add it (check `✓`,
  incremented count, new waveform row, and cursor value against `bwave @<alias>
  value --async --at <tick>t -s '<signal>%h'`). Confirm the header shows `View
  changed` and an enabled **Copy link** button (`⧉`) with no URL text (do not
  press **Copy link** per runbook Hard rules; log the copy itself as a standing
  gap). Click `View changed` (by x/y position in the preview panel) and confirm
  the reopened view loads cleanly with the modified signal list, viewport
  range, and cursor values matching the CLI oracle (and `View changed` hidden
  again). Press **Add signals**, re-expand the scope and click a selected
  signal (`✓`) to remove it (check `+`, decremented count, row removal, and
  that `View changed` reappears); once one row remains (or on a single-signal
  view), click that last selected signal and confirm the panel keeps the row
  and shows `At least one signal row must remain in the view.`.
- CLI faults: run `bwave gui` with a missing trace, `--append`, `-s` globs that
  all match nothing, bare `--time`/`--cursor` without `-s`, and `-s` with a
  `--time` start past the trace end or a `--cursor` past the trace end.
Look for: a valid request that fails or prints a broken URL, a preview-panel
page that fails to load or loses navigation/cursor values, hierarchy picker
names or widths that disagree with `bwave list`, failed scope expansion, lost
cursor values on signal toggle, removal of the last remaining row, a missing or
broken `View changed` link, dropped signals/range/cursor on reopen, a failing
request or `--append` that exits 0, or a selector error that is silent or
unclear.
Evidence: `bwave-gui-*` `.txt` files with each command, CLI oracle output, and
exit code, plus preview-panel screenshots of the expanded **Signals** panel
with an added signal and `View changed` in the header, the last-row refusal,
and the reopened updated-link view.

### 6. stop-resume — Stop and start the Sandbox mid-measurement (~20 min)
Intent: Booley's and T3 Code's state survive `booley session down` and `up`,
and the pairing and the Dashboard come back on their own.
Depends on: area 3's child or measurement still running; run it inside area 3
(see the budget note).
Try:
- Note the Job records, both Dashboards and the `measure` Job. Run
  `booley session down` from the host and time it.
- Start the Sandbox again and reload your tab as runbook step 4 ("After a
  restart") says, and time the way back to the Project. Open both Dashboards
  with the **Booley Dashboard** button (runbook step 5).
- After the restart: the tab is still paired and the Dashboard answers
  (`booley session status`); the relay keeps its port; threads, their
  worktrees and uncommitted edits are still there (`git worktree list`);
  finished Jobs and their results are still listed; an interrupted measurement
  is never shown Measured. Confirm in-Sandbox `subscription` sign-in survived:
  `qa$ booley session enter -- booley auth --status` still reports both CLIs
  signed in, and opening the child's thread to continue requires no
  re-sign-in; measuring again needs no `--again`.
Look for: a pairing prompt when the relay did not report a move, a Dashboard
that does not come back, lost threads or worktrees, Jobs reported running
forever, lost results, a cancelled run shown Measured, a relay that moved for
no reason. Each is a finding.
Evidence: `stop-resume-*` before/after pairs with oracle output.

### 7. ui-policy — Managed Booley UI policy and in-Sandbox sign-in (~15 min)
Intent: Booley's managed UI policy enforces its locks and disabled T3 Code
tools inside Sandbox threads, `/etc/t3code/policy.json` is mounted read-only,
and in-Sandbox Agent CLI sign-in actions track `[agent] auth` / `[agent.auth]`
while logins survive restarts and rebuilds.
Depends on: run the `[agent.auth]` refresh and rebuild items after area 3's
child has finished so Sandbox recreation interrupts no live work.
Try:
- Policy oracle and read-only mount: run
  `qa$ booley session enter -- t3 policy check /etc/t3code/policy.json` (exits
  0) and `qa$ booley session enter -- cat /etc/t3code/policy.json` (confirms
  the mounted policy carries `maxRuntimeMode: "auto"`,
  `newWorktreesStartFromOrigin` `false` locked,
  `worktreesDirectory` `"/work/.booley/t3-worktrees"` locked,
  `connect: false`, `telemetry: false`, `updates.mode: "off"`,
  `allowedDrivers: ["claudeAgent", "codex"]`, and Codex instance
  `locked: true`). Confirm `/etc/t3code/policy.json` is bind-mounted read-only
  (`qa$ booley session enter -- findmnt -no OPTIONS /etc/t3code/policy.json`
  includes `ro`, and an attempted write such as
  `qa$ booley session enter -- python3 -c 'open("/etc/t3code/policy.json", "a")'`
  fails with `Read-only file system`).
- UI controls: verify in Booley UI that a thread's runtime mode is capped at
  `auto` (**Full access** unavailable), a new worktree thread defaults **Start
  from remote** to off, and **Open in VS Code** is disabled.
- Disabled T3 Code tools: in both a Claude thread and a Codex thread, ask the
  thread to invoke representative disabled tools across categories
  (`schedule_task`, `t3_environment_link`, `t3_thread_transfer`,
  `request_secret`, `t3_mcp_servers_read`, `t3_feedback`, plus one
  project/device tool such as `t3_project_create` or `device_list`). Confirm
  Claude reports `No such tool available` (or cannot invoke them) and Codex
  reports `The Booley Sandbox turns off the T3 Code tool <tool>.` Also ask a
  thread to start a worktree with `startFromOrigin: true` and confirm the
  local-base refusal (`The Booley Sandbox starts worktrees from the local
  base`).
- Sign-in action visibility per `[agent] auth` / `[agent.auth]`: under the
  default `subscription` config, confirm both **Sign in to Claude** and **Sign
  in to Codex** appear in Booley UI project actions (matching
  `defaultProjectScripts` in `/etc/t3code/policy.json`) and T3 Code's own Codex
  sign-in is locked off. Edit `.booley/config/booley.toml` to mixed
  `[agent.auth]` (`claude = "subscription"`, `codex = "api_key"`), run
  `qa$ BOOLEY_SOURCE_CHECKOUT=/home/qa/booley-source booley session refresh`,
  reload the tab, and confirm only **Sign in to Claude** appears. Switch
  `.booley/config/booley.toml` to `[agent] auth = "api_key"`, run
  `qa$ ANTHROPIC_API_KEY=sk-ant-qa-placeholder BOOLEY_SOURCE_CHECKOUT=/home/qa/booley-source booley session refresh`
  (placeholder key is for this UI-only refresh; run no Claude turn before
  restoring `subscription`), reload, and confirm neither sign-in action
  appears.
- Restore and rebuild persistence: restore `.booley/config/booley.toml`
  (`qa$ git checkout -- .booley/config/booley.toml`), run
  `qa$ BOOLEY_SOURCE_CHECKOUT=/home/qa/booley-source booley session refresh`,
  then rebuild the Sandbox (`qa$ booley session up --rebuild`, redirecting
  output to a `umask 077` scratch file and filtering `'pair a browser'` per
  runbook step 4) and reload the tab. Confirm both **Sign in to Claude** and
  **Sign in to Codex** reappear,
  `qa$ booley session enter -- booley auth --status` still reports the
  in-Sandbox `subscription` logins intact across the policy switch,
  `session down`/`up` (area 6), and rebuild, and a short thread turn succeeds
  without re-signing in.
Look for: a denied T3 Code tool executing or failing with an unexpected error,
**Full access** selectable, **Start from remote** defaulting on for new
threads, **Open in VS Code** enabled, `/etc/t3code/policy.json` writable or
unmounted, sign-in actions disagreeing with `[agent] auth` / `[agent.auth]`,
T3 Code's own Codex sign-in unlocked, a sign-in action opening the preview
browser, a signed-in CLI not selectable in the model picker until its provider
settings are refreshed, or a `subscription` login lost across
`session down`/`up`, policy switch, or rebuild.
Evidence: `ui-policy-*` screenshots (runtime-mode cap, new-thread Start from
remote default off, disabled Open in VS Code, disabled-tool refusals in Claude
and Codex threads, project actions under `subscription` / mixed `[agent.auth]`
/ `api_key`) paired with `/etc/t3code/policy.json`, `findmnt`, write-refusal,
and `booley auth --status` `.txt` oracle logs.

### 8. terminal-output — CLI rendering in T3 Code's terminal drawer (~10 min)
Intent: Booley's CLI output reads as well in the browser as in a desktop
terminal.
Try:
- Glyphs and colors in `booley doctor` (its Summary only; runbook Hard
  rules), `booley targets` and `booley help`; progress output of a running
  Flow; wrapping in a narrow drawer.
- `file:line` paths in Flow and lint output: are they links, and where do
  they lead?
Look for: mojibake, colors unreadable on the theme, links that lead nowhere,
progress that floods the scrollback.
Evidence: `terminal-output-*` screenshots.

### 9. measure-report — Measurement Report from the Dashboard (~15 min)
Intent: a user can read a Measurement Report from the Dashboard.
Depends on: area 3's measurement; if none finished, ask the child's thread to
measure its commit.
Try:
- Open the report from the `measure` Job's report link. Check the verdict line,
  the header, the changed files, failing rows above the metric table, the Δ
  column when a base run exists, the state in words, and that every link
  resolves.
- Compare it with the stored run document (runbook step 8).
Look for: broken links, raw Markdown where a table should be, a report that
disagrees with the stored run.
Evidence: `measure-report-*` screenshots and the run document.

### 10. matrix — Viewport and appearance matrix (~10 min)
Intent: the main views still work at other sizes and color schemes.
Try: the main run is 1440×900 in the tab's default scheme. Do a short pass
over the paired Project, one thread, the main checkout's Dashboard, and the
Waveform Viewer tab from area 5 at 1024×768, then with
`preview_set_appearance` dark and light. Change the scheme only that way,
never in the host's T3 Code.
Look for: status shown by color alone (it never may be), text that vanishes in
a scheme, layout that breaks at 1024.
Evidence: `matrix-*` screenshots named by size and scheme.

### 11. docs-site — Docs site and demo links (~10 min)
Intent: the public docs render and the demo's links lead somewhere real.
Try: open https://booley.dev/ in your tab. Check the pages the demo README
links to, the Sandbox and T3 Code pages, their rendering, code blocks and
images, and every link from the demo README.
Look for: dead links, a docs page that contradicts what the run did.
Evidence: `docs-site-*` screenshots and the list of links checked.

### 12. waveform-viewer — Waveform Viewer styling, markers, records, and URL faults (~25 min, optional follow-up)
Intent: styled and grouped `bwave gui` views, session markers,
keyboard/pointer navigation, stored view records, and inline URL recovery or
fatal errors match the CLI oracle and behave cleanly in the preview panel.
Depends on: area 5's traced simulation and registered trace (with a detected
clock).
Try:
- Styled/grouped view, markers and CLI oracle: add two markers with
  `bwave markers @<alias> set <name> <cycle>` (verify with `list`)—one inside
  `--time START:END` and one outside `--time` but inside the trace. Run
  `bwave gui @<alias>` combining `-s` and repeated `-g NAME=...` (checking
  that repeated group names merge) with `%b`, `%h` and `%d` radices, `@red`,
  `@blue` and `@green` colors, `--time START:END` and `--cursor T`. Open the
  URL in the preview panel and check group headers, colors, radices, the
  `--time` bracket, the initial cursor, and that only the in-window marker is
  shown. Compare the cursor values at that instant and at a newly clicked tick
  against `bwave @<alias> value --async --at <tick>t -s '<signal>%<radix>'`
  (or the displayed unit-bearing physical time; runbook step 8).
- Interactive navigation and second marker: zoom in (`+` or scroll wheel) so
  the viewport has room to move, then pan with drag, Left/Right,
  `Shift`+Arrow, `Home` and `End`; press `0` or `f` (Fit) and confirm the
  out-of-window marker now appears and cursor readouts stay accurate.
- Clock suppression: run `bwave gui @<alias>` with an exact non-clock `-s`
  selector with and without `--no-clock`, and confirm `--no-clock` omits the
  implicit clock row.
- Stored view record: copy area 5's FST to an unregistered path and open it
  with `bwave gui`; confirm it emits a `record=` URL, loads the same selection
  and cursor value, and survives a page reload.
- URL recovery vs. fatal errors: on an inline URL, verify the viewer stays
  usable with a visible notice when given (a) an invalid row radix or color
  (falling back to `h` / default color) or (b) a negative or past-end cursor
  (with no invalid cursor line). Verify the viewer refuses to load with a
  clear error banner (never a blank or crashed page) for (c) an unknown query
  parameter, (d) a `record=` URL whose ID is replaced with an absent 32-char
  lowercase hex ID, and (e) an inline URL with an unregistered `trace=` path.
- If time and fixture permit: test `--max-signals` above 256 on a trace with
  >256 signals and confirm the 256-row ceiling diagnostic; open a direct
  `.vcd` file and confirm auto-conversion caches a hashed `.fst` under the
  worktree's session `stores/` directory; ask a Developer Agent thread for
  specific signals around an event and verify it calls `bwave gui` and opens
  the view with `preview_open` (or gives a working URL).
Look for: cursor values that disagree with `bwave value --at`, wrong radix or
color rendering, unmerged repeated `-g` groups, a second marker dropped
instead of revealed on Fit, `--no-clock` still adding a clock, broken
`record=` reload, pan/zoom that stalls or leaves stale readouts, recoverable
URL faults that block loading, or fatal URL faults that render blank.
Evidence: `waveform-viewer-*` screenshots (styled/grouped view with markers
and bracket, Fit view showing the second marker, cursor readout paired with
the `bwave value --at` `.txt` oracle, and recovery-notice / fatal-error
states) plus command `.txt` logs.

### 13. cleanup — Runbook cleanup (~10 min)
Try: runbook step 10. Then release every `resources.md` row.
Look for: anything still running after `session down`, an outer-host row
outside `qa-host` in the IDs diff.

## Known traps
- Area 3's request runs about half an hour. Start it as soon as area 3
  begins, and do the resize and MCP items while it works.
- The demo's README still starts agents with the retired chat command
  instead of T3 Code; that is a demo finding, logged once.
