# T3 Code GUI QA runbook

This runbook takes a QA agent from a Booley commit `<sha>` to the picorv32
demo Project open in T3 Code, Booley's user interface, in a browser tab on
this host. It then checks the GUI against the CLI and cleans up. The
candidate build runs in the QA Host
([its runbook](../qa-host/RUNBOOK.md)), a Docker-in-Docker container with
its own Docker daemon and `HOME`, so the host's canonical Booley install and
its `booley-*` containers stay as they are. The `gui`
mission ([MISSION.md](../../missions/gui/MISSION.md)) and the
`booley-gui-check` skill ([SKILL.md](../../booley-gui-check/SKILL.md)) follow
it and cite its step numbers; they say what to check, this file says how.

"The GUI" here is two web surfaces: the T3 Code web UI that the Sandbox
serves (Project, threads, worktrees) and Booley's web Dashboard (one page per
worktree with its Jobs and the Run form), which T3 Code shows in its preview
panel.

Steps 1-5 are setup: if one fails, stop and report, because nothing after it
is valid. Steps 6-9 are rules and references, and step 10 cleans up.

| Name | Value |
|---|---|
| `<sha>` | The Booley commit under test (full) |
| `<short>` | The first 9 characters of `<sha>`, as `booley --version` prints them |
| `<run-dir>` | The run directory the mission or skill created, on the outer host |
| `qa$ ...` | A command run in the QA Host as user `qa`, as its runbook's table says; add `-w <dir>` for its working directory |
| `$QA_PROJECT` | `/home/qa/gui-project/picorv32` in the QA Host: one fixed path in the `qa-host-home` volume, so the Project keeps its relay port across runs |
| `<port>` | The T3 Code relay port that `booley session up` prints, inside the QA Host (3780-3784) |
| `<outer>` | `<port>` + 110: the outer host port your tab opens (3890-3894) |

Every `booley` command in this runbook runs in the QA Host as `qa$`, in
`$QA_PROJECT` unless it says otherwise. Only the `preview_*` tools, `docker`
commands that manage the QA Host, and `primary-ids.sh` run on the outer
host.

## Hard rules

- **Developer Agents run in T3 Code threads.** In a GUI run, start every
  agent from the T3 Code UI in your tab: the threads are part of the GUI
  under test. A bare `claude` or `codex` session bypasses that GUI, so it is
  never GUI evidence.
- **The pairing link is a secret.** It carries a one-time token. Write
  `booley session up` and `booley session pair` output only to a file created
  with `umask 077` under `/home/qa/scratch/` in the QA Host, copy it out only
  to a `umask 077` file under `<run-dir>/scratch/`, never print the link in a
  shell command's output, and keep it out of `log.md`, evidence, comments and
  screenshots. Use each link once, at once, then delete its file. The
  `preview_open` call that uses it lands in the thread transcript; the
  one-time use and the 5-minute expiry are what make that safe.
- **Never use the clipboard.** No clipboard read or write, no paste, no
  Ctrl+C/Ctrl+V and no "Copy" button: it is the maintainer's real system
  clipboard. Ctrl+C in a terminal with no selection, to interrupt a running
  process, is allowed.
- **Use only your own browser tab.** Tabs belong to the T3 thread you run in,
  and other agents may share it. Open yours with `preview_open` and
  `reuseExistingTab: false`, pass its `tabId` to every `preview_*` call, and
  close only that tab.
- **Leave the host's T3 Code alone.** Change settings only in the Sandbox's
  T3 Code in your tab; it belongs to this run. Never use the host tools that
  change your own T3 Code (`t3_theme_set`, `t3_environment_preferences_update`
  and the like).
- **One GUI run per host at a time.** There is one QA Host per host, with
  fixed ports. Two runs would share it, `$QA_PROJECT`, its relay port and the
  browser profile's session for `127.0.0.1`. A mission that pairs a tab with
  its own Project on the host, for Developer Agent threads
  ([DEVELOPER-CHILD.md](../DEVELOPER-CHILD.md)), shares none of these and
  may run beside it.
- **Leave the outer host's Booley alone.** Never install a candidate on the
  outer host or touch its `booley-*` resources; the QA Host runbook's rules
  apply throughout.
- **Keep the maintainer's identity out of evidence.** Before a screenshot or
  DOM read of Doctor output, filter its identity line
  (`booley doctor 2>&1 | grep -v gitconfig-identity`) or capture only the
  Summary.

## 1. Preconditions

- **Same host.** A T3 session with the `mcp__t3-code__preview_*` tools on the
  host whose Docker runs the QA Host. Its relay ports are published on outer
  `127.0.0.1` only, so a browser on another machine can't reach them.
- **QA Host.** The caller approved starting it (the QA Host runbook's Rules
  say who may). Outer ports 3890-3894 are free (`ss -ltn`) or held by a
  `qa-host` container that this run may reuse (step 2.3). A QA Host that
  can't be built or started, or ports held by anything else, block the run:
  `blocked: qa host`.
- **Agent sign-in.** Under `subscription` (the default), a Sandbox never reads
  or copies host logins (ADR 0100): after pairing in step 4 and before
  starting any Developer Agent thread, sign both Claude Code and Codex in
  inside the Sandbox via Booley UI's **Sign in to Claude** and **Sign in to
  Codex** project actions (or
  `claude auth login && python -m booley.harness.incontainer_t3 post-signin` /
  `codex login --device-auth && python -m booley.harness.incontainer_t3
  post-signin` in a container terminal) and confirm with
  `qa$ booley session enter -- booley auth --status`. For Projects using
  `api_key`, export `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` in the `qa$`
  environment (or copy `~/.config/booley/openai-api-key` for a stored Codex
  key); for `CLAUDE_CODE_OAUTH_TOKEN`, export it in the `qa$` environment.
- **Disk.** Follow [`qa/DISK.md`](../../DISK.md). A new `qa-host-docker`
  volume needs about 20 GiB (QA Host Measurements); a reused one needs room
  for the rebuilt layers and the RISC-V Project image.
- **No leftovers.** In the QA Host, `$QA_PROJECT` is absent or empty, and no
  Sandbox of it runs (`qa$ booley session status` there reports it absent).
  Otherwise ask the maintainer before removing anything: it may be another
  run's live repro. No T3 state volume of an earlier run may be left for that
  path either: its threads and pairings name worktrees that are gone. Step 3
  removes any before the clone.

## 2. Candidate build

1. Save the outer daemon's IDs, as QA Host step 1.1 does, from the source
   checkout:
   `qa/shared/qa-host/primary-ids.sh > <run-dir>/evidence/qa-host/before.txt`.
   Record the outer host's `booley --version` in `log.md`.
2. Make a detached worktree of `<sha>` outside `.worktrees` and the run
   directory, stamp and build a `BuildProfile.RUNTIME_IMAGE` candidate wheel
   from it (preserving the 9-character `<short>`), and prepare a clean shallow
   clone of `<sha>` using absolute paths as QA Host step 1.3 says.
3. Start the QA Host, or reuse it. Its image tag is the last commit that
   changed the image's inputs, read in the source checkout:
   `git log -1 --format=%h --abbrev=9 -- qa/shared/qa-host ':!*.md'`.
   - A `qa-host` container runs that image and no Sandbox runs in it
     (`docker exec qa-host docker ps` lists only `booley-proxy` and
     `booley-reaper`): reuse it. A Sandbox running there is another run's:
     `blocked: qa host`.
   - Any other `qa-host` container: `docker rm -f qa-host`. Its volumes keep
     the images, install and Projects.
   - No `qa-host:<tag>` image: build it, as QA Host step 1.2 does.
   - Unless you reuse one, start the container with QA Host step 1.2's
     `docker run` (with the `qa-host-docker` and `qa-host-home` volumes,
     existing or new). Done when `docker exec qa-host docker info` succeeds.
4. Replace `/home/qa/booley-source` and install the wheel as QA Host step 1.3
   says, then update Host Bootstrap:
   `qa$ booley bootstrap --update --source-checkout /home/qa/booley-source` on
   a reused `qa-host-home` volume, or
   `qa$ booley bootstrap --source-checkout /home/qa/booley-source` on a new
   one. A new `qa-host-docker` volume builds the base Sandbox Image from
   scratch (about 20 minutes); a reused one rebuilds only the changed layers
   (about 1 minute). Note the time.

Worked when `qa$ booley --version` reads `booley <version> (<short>, <date>)`
and `qa$ booley bootstrap --check-only` reports Host Bootstrap current. A
build that fails or overruns the caller's budget is `blocked: image build`.

## 3. Project

Set the Project up in the QA Host as the demo README's Quick start says:
upstream picorv32 at the
[picorv32 mission](../../missions/picorv32/MISSION.md)'s pin, with the demo's
`overlay/` committed on top. Record the demo `main` SHA
in `log.md`.

First remove what an earlier run left for that path, T3 Code's state volume
included. `$QA_PROJECT` may not exist yet, so run this one from `/home/qa`
(`-w /home/qa`):

```sh
qa$ booley projects forget --purge $QA_PROJECT
```

Worked when it ends with `No Docker resources left behind for this Project.`
A `Removed:` line means an earlier run skipped its cleanup: note it in
`log.md`. A `Left behind` table means something of that path was not
removed: stop and ask the maintainer.

Then clone:

```sh
qa$ git clone https://github.com/YosysHQ/picorv32 $QA_PROJECT
qa$ git -C $QA_PROJECT switch -q -c qa/<short> ef203c2b0a3fb793280f5114941416c425c5b461
qa$ rm -rf ~/scratch/demo-project
qa$ git clone https://github.com/boldaxolotl/booley-prj-picorv32 ~/scratch/demo-project
qa$ cp -R ~/scratch/demo-project/overlay/. $QA_PROJECT/
qa$ git -C $QA_PROJECT add -A
qa$ git -C $QA_PROJECT -c user.name=QA -c user.email=qa@invalid commit -qm "Add the Booley demo"
qa$ rm -rf ~/scratch/demo-project
```

The demo project's `overlay/` holds `.booley/` and the root `.core` files;
committing it on `qa/<short>` makes the Project one repository, as the demo
README's Quick start does.

The pin sits on a local branch `qa/<short>` (never push it): on a detached
checkout a New worktree thread offers `main`, the upstream tip, as its base,
not the pin. Choose `qa/<short>` as the base of every New worktree thread.

Then, in `$QA_PROJECT`:

```sh
qa$ BOOLEY_SOURCE_CHECKOUT=/home/qa/booley-source booley init
qa$ umask 077; mkdir -p ~/scratch; booley session up > ~/scratch/session-up.txt 2>&1
qa$ grep -v 'pair a browser' ~/scratch/session-up.txt
```

`booley init` builds the Project's `booley-sandbox-riscv` Sandbox Image (about
4 minutes), which requires `BOOLEY_SOURCE_CHECKOUT` for its planned build
steps; note its time. Egress-only `booley bootstrap` refreshes reuse
`booley-sandbox` without a source pointer.

Worked when the filtered output shows `Sandbox ready: <name>` and
`T3 Code relay: 127.0.0.1:<port>` with `<port>` in 3780-3784, and the
unfiltered file holds one `pair a browser (link valid 5m): ` line. Never use
that first link: it went through a command's output on the way to the file.
Delete the file. A missing pair line comes with a
`warning: no T3 Code pairing link: ...` line on stderr while `session up`
still exits 0; that is a setup failure, so stop. A `<port>` outside
3780-3784 is not forwarded to the outer host: `blocked: qa host`.

## 4. Pair your tab

1. Make a fresh link in the QA Host with its port changed to `<outer>`,
   copy it out, and delete the inner file:

   ```sh
   qa$ umask 077; booley session pair | sed 's#//127\.0\.0\.1:<port>/#//127.0.0.1:<outer>/#' > ~/scratch/pair.txt
   (umask 077; docker exec qa-host cat /home/qa/scratch/pair.txt > <run-dir>/scratch/pair.txt)
   docker exec qa-host rm /home/qa/scratch/pair.txt
   ```

   The link is the text after `: ` on its one line. Read it with the Read
   tool, not a shell command, and check it holds `127.0.0.1:<outer>`.
2. Open it at once with `preview_open` (`reuseExistingTab: false`), then
   delete `<run-dir>/scratch/pair.txt`. Take one `preview_snapshot`
   (`save: true`, `includeImage: false`) to make the new tab draw (step 6,
   "Hidden tab"), then call `preview_resize` with `freeform` 1440×900 and
   confirm the size with `preview_status`.
3. Check that the URL `preview_status` reports no longer holds the token; a
   paired tab shows `/draft/<id>`. If it holds the token, log a finding, and
   keep the address bar out of every screenshot.

Worked when the page shows the T3 Code UI with the demo Project (`picorv32`)
in its project list, not "No project" and not a pairing prompt. An expired or
used link shows a pairing error: make a new one with step 4.1, never reuse one.

**After a restart.** Pair once per run: `booley session down` keeps T3 Code's
threads, pairings and worktrees, so your tab stays paired across `down` and
`up`. Start the Sandbox again as step 3 does, so its new link stays in a file:

```sh
qa$ umask 077; booley session up > ~/scratch/session-up.txt 2>&1
qa$ grep -v 'pair a browser' ~/scratch/session-up.txt; rm ~/scratch/session-up.txt
```

With no relay warning in the filtered output, `preview_navigate` your tab to
`http://127.0.0.1:<outer>/` and take a `preview_snapshot`. Worked when the
page shows the Project and its threads with no pairing prompt; a pairing
prompt is a finding. Pair again with step 4.1 only when the filtered output
holds `warning: 127.0.0.1:<old> is held by another process; the T3 Code relay
moved to 127.0.0.1:<new>, ...`: `<new>` is the new `<port>`, and one outside
3780-3784 is `blocked: qa host`.

## 5. Dashboard and threads

**Dashboard.** The Sandbox serves the Dashboard on Sandbox `127.0.0.1:8090`
from the moment it starts, with T3 Code. Open it with the **Booley
Dashboard** Project script: open the thread details panel (header icon
"Toggle thread details panel") and click **Booley Dashboard**. Each click
opens another preview panel tab; it never reuses one. The new tab loads `/`:
with T3 Code worktrees it lists the main checkout (`/work`) and each of them,
so pick one; with none it opens `/work` directly. For another worktree, click
the script again: its new tab lists them again. For a path the list does not
show, load `http://127.0.0.1:8090/?worktree=<path>` in the panel. Never start
or stop a Dashboard by hand: a second one finds the port taken, and
`session down` stops this one with the Sandbox. The relay forwards only T3
Code's own port, so your tab can't load the Dashboard directly; it appears
only inside the panel.

Sandbox startup links the image's headless browser where T3 Code looks for
it. A panel that shows "Browser connection was refused." is a finding.

Worked when `qa$ booley session status` reports `Dashboard: running` and the
preview panel shows the Dashboard page for the chosen worktree, refreshing
every 3 s. A Dashboard that does not answer is a finding.

**Threads.** A Developer Agent is a new T3 Code thread on the Project: choose
the provider (Claude or Codex) and the checkout in the T3 Code UI, then send
the prompt. For a child, start the thread in a new worktree, as
[DEVELOPER-CHILD.md](../DEVELOPER-CHILD.md) says: T3 Code creates it under
`t3-worktrees/` in the Booley Directory, names its branch, and runs
`booley worktree prepare` before the first turn; if that fails, the thread
does not start. T3 Code starts a new worktree from the chosen local base
without fetching `origin`. Approve or reject the agent's permission
requests in the thread. Deleting a thread together with its worktree leaves
nothing prunable in `git -C /work worktree list`.

## 6. Interaction rules

- **Clicking:** click T3 Code's own UI by role or text locator or by an
  `aria-ref` from `preview_snapshot`, never at coordinates. Check the result
  right after every click (the thread opened, the dialog closed): a missed
  click fails silently.
  - Exception, inside the preview panel only: it streams a remote browser,
    so its links, buttons (Run, Review, Submit) and form fields can be
    clicked only at x/y. Check the saved screenshot's pixel dimensions (for
    example with `file`) against the viewport size, scale by
    viewport width ÷ screenshot width only when they differ (at 1440×900,
    saved PNGs are 1440×900, i.e., 1:1), and confirm the click with a
    screenshot.
  - A native `<select>` in the panel draws no list: click it to focus it,
    press ArrowDown until the screenshot shows the choice, then Enter.
  - The panel ignores the mouse wheel, so content below its fold, such as
    the Run form's **Submit**, is reached only by enlarging the tab:
    `preview_resize` your tab taller (`freeform`) until Submit shows, and
    back to 1440×900 after.
- **Reading:** T3 Code's UI is ordinary page text. Read it with
  `preview_evaluate` or `preview_snapshot`. The Dashboard inside the preview
  panel is not readable from your tab's DOM: read it from screenshots and
  compare with its snapshot JSON (step 8). T3 Code's terminal drawer is a
  canvas, so its output is not page text either: read terminal output from
  screenshots.
- **Waiting:** wait for a known text with `preview_wait_for` (up to 60 s per
  call), never with a fixed sleep. An agent turn can take many minutes: wait
  in a loop and look at the thread between waits. `preview_wait_for` sees
  neither terminal output nor the Dashboard panel: for those, take
  screenshots until the text shows.
- **Hidden tab:** while your tab is not visible (`preview_status` reports
  `visible: false`) it renders no frames, and `preview_resize` fails with
  "desktop did not draw the page", as it does right after `preview_open`.
  Take a `preview_snapshot` (`save: true`, `includeImage: false`) first: it
  forces a repaint. A Booley Dashboard preview panel that stays white while
  the rest of T3 Code draws is the same paint artifact: take a
  `preview_snapshot` and `preview_resize` your tab to another size and back
  before logging a finding; log one only if the panel stays white after that.
- **Snapshot timeouts:** `preview_snapshot` can fail or time out several
  times in a row while `preview_evaluate` still works. When it fails with
  "not producing screenshot frames", call `preview_open` with your tab's
  `tabId` (`open: true`), or `preview_resize` your tab to another size and
  back, then take the snapshot again; waiting does not help. Otherwise wait a
  minute and retry, for up to five minutes. If it still fails, see step 9.
- **Files:** write them from the QA Host with
  `qa$ booley session enter -- sh -c '...'` (heredoc or Python), never by
  typing into an editor view.

## 7. Host commands

Run Sandbox commands as `qa$ booley session enter -- <command>` in
`$QA_PROJECT`; the Project is at `/work` inside the Sandbox. A failing
`booley session enter` exit code of 126 or 127 means the command did not
start, not that a Flow failed.

## 8. Oracles

The CLI is the truth; the main bug class is "GUI disagrees with CLI". Run the
oracle right after the screenshot it checks, then look at the GUI again after
one refresh before calling a mismatch.

| GUI surface | Oracle |
|---|---|
| T3 Code project list, threads and their checkouts | `booley session enter -- git -C /work worktree list`, and what you started |
| Dashboard Now and Results lists | `booley session enter -- curl -s 'http://127.0.0.1:8090/api/snapshot?worktree=<path>'` (plus `&results_limit=<N\|all>` for pagination, `raw_report_url` via `/api/report` against the Job's report JSON on disk, `links` for Specialist `Transcripts` under `/view/transcripts` against the Specialist's transcript directory on disk, and `/` multi-worktree picker against `git -C /work worktree list`) for what the page should render; the Job records for the data: `booley session enter -- find /work/.booley -type f -path '*/.runtime/jobs/*.json' ! -path '*/.runtime/jobs/*/*' -exec jq -c '{run_id,endpoint,status,exit_code,client,thread,started_at,work_dir}' {} +`, plus `ps -eo pid,etime,args` for running ones |
| Job owner | Claude: the thread's T3 Code title, else `claude · <short thread id>`. Codex: `codex · started <time>`, where `<time>` is the record's `started_at` in the user's timezone. `you` for a Standalone Job (CLI-REFERENCE, `booley dashboard`) |
| Dashboard resource figures | The snapshot JSON; roughly, `nproc`, `cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.max` and `df -h /work` |
| Run form choices and review screen | `booley targets`, `booley specialist <name> --help`, the `[agent]` settings; the shown command run in the Sandbox, whose Job record must match the form's |
| A `measure` Job and the report it links | The run's own document by run ID (the Job record carries `run_id`): `find /work/.booley/common/measurements -name '<run_id>.json'` read with `jq .`, and its commit against `git -C <worktree> rev-parse HEAD`. Never run `booley measure` as an oracle on a commit that is not Measured: it starts a measurement |
| Doctor | `booley doctor 2>&1 \| grep -v gitconfig-identity` |
| Waveform Viewer rows, values, and markers | `bwave @<alias> list` for signal names and widths; `bwave @<alias> value --async --at <tick>t -s '<signal>%<radix>'` (or unit-bearing physical time) at the exact screenshot instant for cursor values; `bwave markers @<alias> list` for registered markers |
| Booley UI managed policy and in-Sandbox sign-in | `booley session enter -- t3 policy check /etc/t3code/policy.json`, `booley session enter -- cat /etc/t3code/policy.json`, `booley session enter -- findmnt -no OPTIONS /etc/t3code/policy.json`, and `booley session enter -- booley auth --status` |

A surface with no oracle is still checked against what you did. Record the
gap in `log.md` the first time you meet it.

## 9. Evidence

- Every claim gets a screenshot named `<area>-<nn>-<what>.png` (for example
  `dashboard-live-03-jobs-two-flows.png`). Take it with `preview_snapshot`
  (`save: true`, `includeImage: false`, your `tabId`) and copy the returned
  `screenshotPath` into the run's evidence directory under that name. Save
  the matching oracle output as `<area>-<nn>-<what>.txt` next to it.
- **When screenshots fail.** After the retries in step 6, the claim has no
  screenshot: record the tool's error. `booley-gui-check` then marks the step
  `blocked` (its step 4); the `gui` mission logs a finding and goes on.
- Recordings only to reproduce a finding.
- Screenshots come only from the public demo Project. Before posting any image
  anywhere public, look at it yourself: the confidential-content guard reads
  text, not images. Drop any image that shows a pairing link or token, an
  email address, a private repo, a host notification, or anything beyond
  your tab's page.

## 10. Cleanup

1. Close your tab (`t3_preview_close` with your `tabId`).
2. `qa$ booley session down` in `$QA_PROJECT`, which removes the Sandbox and
   stops T3 Code, the Dashboard and the relay. The relay's port record, in the
   QA config home, stays on purpose: the next run at the same `$QA_PROJECT`
   reuses the port.
3. `qa$ booley projects forget --purge $QA_PROJECT`, which removes the
   Project's T3 state volume (its threads, pairings and worktree records), its
   Agent CLI state volumes and its images, so the next run at that path starts
   with none. Done when it ends with
   `No Docker resources left behind for this Project.` It keeps the relay's
   port record.
4. `qa$ rm -rf $QA_PROJECT`, and remove any link files left in
   `/home/qa/scratch/` and `<run-dir>/scratch/`.
5. Remove the candidate wheel and source checkout inside the QA Host
   (`qa$ rm -rf /home/qa/<wheel-file> /home/qa/booley-source`) and on the outer
   host, along with the detached worktree and shallow clone. The candidate
   stays installed in the QA Host; the next run replaces it.
6. `docker rm -f qa-host`. Keep its volumes and image for the next run.
7. Save `qa/shared/qa-host/primary-ids.sh` output to
   `<run-dir>/evidence/qa-host/after.txt` and `diff` it with `before.txt`
   (QA Host step 3.2). Only `qa-host` rows may differ, such as a new
   `qa-host:<tag>` image. Any other difference is a finding: record each row
   in `log.md` with what made it, if known. A container row present in only
   one snapshot can be another process's short-lived container; still record
   it.

Check: `qa$ booley session status`, run in `$QA_PROJECT` between items 2 and
3, reports the Sandbox absent, and the outer host's `booley --version` prints
the same revision as before the run.

Exception: if a finding needs a live repro, leave the QA Host and its
Sandbox up, skip items 2-6, and tell the maintainer the Project path in the
QA Host, the candidate revision, and the finding. Item 7 still runs.

## Not yet verified

No run has confirmed these yet. The first run that reaches them records each
in its `log.md`; fix this file where it is wrong:

- Two tabs paired with two Projects' T3 Code at once, one in the QA Host
  and one on the host, both stay paired across a reload: Booley names each
  Project's session cookie after the Project.
