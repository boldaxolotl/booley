# Reviewer

The **Reviewer** is a [Specialist](FLOW_REFERENCE.md#specialists) that reads
your RTL or testbench code and reports the problems it finds, graded CRITICAL,
MAJOR, or MINOR. It looks for problems that deterministic EDA tools can't judge
because they depend on the design's intent: RTL that doesn't match its spec,
protocol and clock-domain-crossing (CDC) mistakes, security weaknesses, and
tests that pass without checking anything. Each review covers one focus, so it
looks hard at one kind of problem instead of skimming for everything at once.
It reads code and never edits it. For a pass/fail verdict from an EDA tool, use
a [Flow](FLOW_REFERENCE.md) instead.
To have the agent run the Declared Reviews on a commit and report a verdict, see
[Ask for a Reviewed Commit](#ask-for-a-reviewed-commit).

## Choosing a focus

| Code | Focus | What it checks |
|---|---|---|
| RTL | `spec` | The RTL does what the spec asks, no more and no less |
| RTL | `bugs` | Bug patterns, synthesis hazards, reset/overflow/signing mistakes, `ifdef` consistency across the configurations your Targets build |
| RTL | `protocol` | Bus/protocol rules, handshakes, ordering, and clock-domain crossings (CDC) |
| RTL | `security` | Fault-injection resistance, simple power/timing leakage, secret exposure |
| RTL | `optimization` | Functionally dead RTL and power/performance/area wins with no trade-off |
| RTL | `code_style` | Comments, naming, readability, magic values, assertion quality |
| Testbench | `quality` | False passes, missing checks and edge cases, coverage gaps, sampling mistakes |

The `bugs` review skips problems your [Lint](FLOW-LINT.md) Targets already
report, so run lint alongside it.

A `bugs`, `protocol`, or `security` review gives one search two methods: a
checklist of known patterns and a hunt that traces scenarios. The `bugs` hunt
traces scenarios such as reset, back-to-back operations, and full or empty
states. The `protocol` hunt traces stalls, back-pressure, aborts, and clock or
reset domain crossings through each interface. The `security` hunt traces
attacker-controlled inputs, debug and test access, resets, and error and fault
paths. An `optimization` review pairs its checklist with a hunt for redundant,
oversized, or critical-path logic and registers that could share storage. A
failed review is an error, never a partial result.

A testbench `quality` review works the same way. It has the checklist for the
testbench language (SystemVerilog, cocotb or C/C++). It also has a hunt that
traces how each test decides pass or fail, looking for paths where a test
passes without checking the DUT. The hunt follows the pass and fail messages
and trace files your project configures.

A review sees only one side of the RTL/testbench split. A testbench review
never reads the RTL, so it judges the tests against the spec rather than
against what the RTL happens to do.
This helps catch bugs where the RTL and the tests share one misreading of the
spec. An RTL review likewise never reads the testbench.

## Running a review

1. Ask the agent, naming the focus and the files:

    > *"Review the FIFO RTL for bugs."*
    >
    > *"Check `rtl/axi_bridge.sv` against `docs/spec.md`."*

    A `spec` review needs the specification: point the agent at the file, or
    paste the text.

2. The agent replies with the findings and the path to the report. Each
   finding has an ID, a severity, and a location.
3. Decide which findings to fix, and ask the agent to fix them.

### Checking your fixes

Run one full review, then ask the agent to re-check its findings after each
round of fixes: *"Re-check the review's findings."* The Reviewer looks only at
the findings that are still open, against the current files, and reports each as
`fixed`, `still open`, or `can't tell`. It reports no new findings, and each
`fixed` names the code that shows the fix. Repeat until every finding is fixed;
a `can't tell` finding counts as open. A new full review replaces the earlier
findings, so run one only when you want fresh findings.

To leave a finding as it is on purpose, propose a waiver with the re-check:
*"Re-check the review's findings and waive finding `<ID>` because
`<reason>`."* The Reviewer accepts or refuses each proposal. An accepted
waiver marks the finding `waived`: it does not fail a gated run, the report
lists it under `ACCEPTED WAIVERS` with your reason, and later re-checks keep it
waived. A refused waiver leaves the finding judged as
`fixed`, `still open` or `can't tell`, and the report says why it was refused.

During a re-check, the Reviewer may also re-grade a `still open` finding's
severity up or down with a reason when inspecting the current files justifies
it. Runs that fail on a severity threshold use the new severity, and the report
lists re-grades with their reasons under `RE-GRADES`. Only the Reviewer can
re-grade a finding.

### Reviewing only a change

Ask for a review of what changed since a commit or branch, for example
*"Review my changes since `main` for bugs."* The Reviewer focuses on the change
itself rather than whole files or untouched lines, reading unchanged files in
scope that reference the changed ones for context, with the diff and commit
messages as its brief. Any pre-existing issues encountered in the changed code
are listed separately as non-blocking observations and never count as open. A
change that touches none of the files in scope finishes without a review.

### What a review can read

Each Reviewer has the other side's files hidden, as your `.core` filesets
declare them, and any HDL file (`.v`, `.vh`, `.sv`, `.svh`, backups like
`rom.sv.orig` included) that no fileset declares, unless the review's scope
names that file. A scope that names a file your filesets declare for the
other side is refused. Every other project file, firmware included, is readable
context. A finding in a file outside the review's files is kept in the review
evidence and never counts as open.

## Your project's style rules

The `code_style` and testbench `quality` reviews follow style guides shipped
with Booley. Add your own rules in `.booley/config/rtl_style_guide.md` (RTL)
and `.booley/config/tb_style_guide.md` (testbench), in plain Markdown. Where
your rules and Booley's conflict, yours win.

## Declare reviews in `reviews.toml`

`reviews.toml` sits at `config/reviews.toml` in the Booley Directory
(`.booley/config/reviews.toml` at the top of your Project). It lists, for each
Target, the reviews Booley runs on it, so you write them once instead of in
each request. They drive
[Reviewed Commits](#ask-for-a-reviewed-commit). Without the file, a Project
declares no reviews.

A Target's reviews are a `[<target>.review]` table. Its keys:

- `rtl` and `tb`: the [focuses](#choosing-a-focus) to run on the Target's RTL
  files and testbench files. Use `rtl` for the RTL focuses and `tb` for
  `quality`.
- `spec`: the path of the spec the review checks against. The `spec` focus
  needs one.
- `resolve`: the lowest severity that has to be resolved, `critical`, `major`
  or `minor`. It is `major` when you write none.
- `exclude`: globs of files no review of this Target reads.

`[defaults.review]` takes the same keys and fills each one a Target's table
leaves out. It never creates a table: a Target without a `[<target>.review]`
table declares no review. A key a Target writes replaces the default whole;
lists are not merged.

Add a `[[<target>.review.paths]]` entry to review some files with more
focuses or another `spec` or `resolve`. Its `paths` key lists globs, and it
takes `rtl`, `tb`, `spec` and `resolve`; a `spec` or `resolve` it leaves out
comes from the Target's table. An entry adds reviews to the Target's own and
never replaces them. An excluded file is in no review, not even an entry's.

```toml
[defaults.review]
tb = ["quality"]
resolve = "minor"

[sim_core.review]
rtl = ["spec", "bugs"]
spec = "docs/spec.md"
exclude = ["rtl/gen/*.sv"]

[[sim_core.review.paths]]
paths = ["rtl/*.sv"]
rtl = ["security"]
resolve = "critical"
```

Here `sim_core` gets `spec` and `bugs` reviews of its RTL files and a
`quality` review of its testbench files, all resolved at `minor`, plus a
`security` review of the `.sv` files in `rtl/` resolved at `critical`. The
generated files `rtl/gen/*.sv` are in none of them.

The file fails to load, naming the table and key, when a key, focus or value
is unknown or of the wrong kind, a table or entry names no focus, `spec` is
not a file of the Project, or a glob in `exclude` or `paths` matches no file
of the Target or reaches a file outside it. Write the file type
(`rtl/*.sv`, not `rtl/**`) so a README in `rtl/` is not matched.

## Ask for a Reviewed Commit

A **Reviewed Commit** is a commit whose Declared Reviews ran on its change and
left nothing you set out to resolve open. Ask the agent: *"Give me a Reviewed
Commit."* The agent follows its `booley-reviewed-commit` skill and runs every
review through its `booley_review` MCP tool, which runs `booley review`.

1. The agent commits the work. A review never sees uncommitted changes.
2. Discovery reviews the files the commit changed since its Base with the
   Declared Reviews. Only findings the change introduced block the commit.
3. When nothing is open at or above `resolve`, the commit is Reviewed and the
   agent reports at once. When no Declared Review covers the change, or a file
   lost a review it had at the Base, the agent tells you and stops.
4. Otherwise the agent fixes each finding at or above `resolve`, or proposes a
   waiver when the finding is wrong, commits, and runs one verify. Verify
   re-checks only those findings and adds none.
5. The agent gives you the path of the Review Report and summarizes the
   waivers first. Anything still open is yours to decide; a new loop on the fix
   commit is your call.

### What makes a commit Reviewed

The commit's latest Review Run against the default Base, discovery or verify,
left no finding open at or above `resolve` and had no failed review. These
never make one:

- a run that reviewed nothing, because no Declared Review covers a changed file;
- a run in which a changed file lost a Declared Review it had at the Base;
- a verify run that did not re-check a covered file changed since discovery;
- a run with a requested `--base`.

### The Review Report

Each Review Run writes a Review Report to `common/reviews/<commit>/<run id>.md`
in the Main Booley Directory (`.booley/common/reviews/` of the main checkout).
It lists waivers first, every fix made for a finding, and the changed files no
Declared Review covers. A verify report also lists every file changed since
discovery and whether a review read it.

### On the Dashboard

A worktree's header shows `Reviewed <commit> (<kind> Review Run <id>)` for the
newest Reviewed Commit between HEAD and its Base, and links to its Review
Report. A Reviewed Commit before the Base is not shown.

### Limits

Review Runs are stored in the clone that ran them, shared by its linked
worktrees. A Reviewed Commit is local to one clone: another clone, a pull
request reviewer and CI cannot check it. A rewritten commit (amend, rebase,
squash) has a new SHA and needs a new review. The verdict is advisory because
the agent may waive findings, so read the waivers first. It is independent of a
Measured Commit.

### Checking a Reviewed Commit by hand

In a container terminal:

```bash
booley review                                  # discovery on HEAD
booley review --verify --waive <finding-id> "<reason>"   # re-check once
booley review --status                         # is HEAD a Reviewed Commit?
booley review <sha> --base <sha>               # another commit, another Base
```

It exits 0 when no finding the change introduced is open at or above
`resolve`, 1 when one is open or a fix changed a covered file no review read,
and 2 when a review failed or the options were refused. With `--status` it
exits 0 only when the commit is Reviewed and 1 otherwise. Every option is in the
[CLI reference](CLI-REFERENCE.md#booley-review).

## Running it yourself

In a container terminal:

```bash
booley specialist reviewer --category rtl --focus bugs --scope rtl/fifo.sv
booley specialist reviewer --category rtl --focus spec --scope rtl/fifo.sv --spec docs/spec.md
```

| Option | Effect |
|---|---|
| `--category rtl\|tb` | Review RTL or testbench code. |
| `--focus <focus>` | One focus from [the table above](#choosing-a-focus). |
| `--scope <file,...>` | Files to review: Verilog and SystemVerilog (`.v`, `.vh`, `.sv`, `.svh`); with `--category tb` also Python (`.py`) and C/C++ sources and headers. |
| `--spec <path>` / `--spec-text "<text>"` | The specification to check against (one, not both). Required for `--focus spec`. |
| `--steer "<text>"` | Extra context for the Reviewer. Repeatable. |
| `--base <commit>` | [Review only the change](#reviewing-only-a-change) to `--scope` files since the merge-base of `<commit>` and HEAD (uncommitted changes included), rather than whole files. Pass every file of the category as `--scope` so the Reviewer also reads the unchanged files that use the changed ones. |
| `--fail-on critical\|major\|minor` | Exit 1 when an open finding is at or above that severity. Without it, a completed review exits 0 even with open findings. With `--recheck`, only `still open` and `can't tell` findings count. |
| `--recheck <evidence file>` | [Re-check the open findings](#checking-your-fixes) of the saved review report at that path. It takes the category, focus and files from the report, so it refuses `--category`, `--focus`, `--scope`, `--base`, `--spec`, `--spec-text` and `--steer`. |
| `--waive <finding ID> "<reason>"` | With `--recheck` only: [propose a waiver](#checking-your-fixes) for an open finding. Repeat it for more findings. A reason that starts with `-` is not accepted. |
| `--dry-run` | Preview the call without running the review: lists the checks it would run; a `bugs`, `protocol`, `security`, `optimization` or testbench `quality` review shows two. |

The options every Specialist shares are in
[Running a Specialist](FLOW_REFERENCE.md#running-a-specialist).
