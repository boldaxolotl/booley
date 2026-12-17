# Reviewer

The **Reviewer** is a [Specialist](SPECIALISTS.md) that reads your RTL or
testbench code and reports the problems it finds, graded CRITICAL, MAJOR, or
MINOR. It looks for problems that deterministic EDA tools can't judge because
they depend on the design's intent: RTL that doesn't match its spec, protocol
and clock-domain-crossing (CDC) mistakes, security weaknesses, and tests that
pass without checking anything. Each review covers one focus, so it looks hard
at one kind of problem instead of skimming for everything at once. It reads
code and never edits it. For a pass/fail verdict from an EDA tool, use a
[Flow](FLOW_REFERENCE.md) instead.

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

A `bugs`, `protocol`, or `security` review runs two searches side by side: one
checks the code against a list of known patterns, the other hunts by tracing
scenarios. The `bugs` hunt traces scenarios such as reset, back-to-back
operations, and full or empty states; the `protocol` hunt traces stalls,
back-pressure, aborts, and clock or reset domain crossings through each
interface; the `security` hunt traces attacker-controlled inputs, debug and test
access, resets, and error and fault paths. An `optimization` review pairs its
checklist with a hunt for redundant, oversized, or critical-path logic and
registers that could share storage. Each reports the findings of both searches
and merges findings the two searches report at the same file and line. It uses
about twice the model time and tokens of one search. A search that fails runs
once more; if it fails again, the whole review is an error instead of a partial
result.

A testbench `quality` review runs two searches the same way: the checklist for
the testbench language (SystemVerilog, cocotb or C/C++), and a hunt that traces
how each test decides pass or fail, looking for paths where a test passes
without checking the DUT. The hunt follows the pass and fail messages and
trace files your project configures. Expect about twice the model time and
tokens of the checklist alone.

A review sees only one side of the RTL/testbench split. A testbench review
never reads the RTL, so it judges the tests against the spec rather than
against what the RTL happens to do.
[Features](FEATURES.md#independent-specialists) explains why this matters.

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
itself rather than whole files or untouched lines, using unchanged files in
scope that use the changed ones as context and the diff and commit messages as
its brief. Any pre-existing issues encountered in the changed code are listed
separately as non-blocking observations and never count as open. A change that
touches none of the files in scope finishes without a review.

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
each request. No released version runs them yet. Without the file, a Project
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
| `--base <commit>` | [Review only the change](#reviewing-only-a-change) to `--scope` files since the merge-base of `<commit>` and HEAD (uncommitted changes included), rather than whole files; any pre-existing issues encountered in the changed code are listed separately as non-blocking observations. Pass every file of the category as `--scope` so the Reviewer also reads the unchanged files that use the changed ones. |
| `--fail-on critical\|major\|minor` | Exit 1 when an open finding is at or above that severity. Without it, a completed review exits 0 even with open findings. With `--recheck`, only `still open` and `can't tell` findings count. |
| `--recheck <evidence file>` | [Re-check the open findings](#checking-your-fixes) of the saved review report at that path. It takes the category, focus and files from the report, so it refuses `--category`, `--focus`, `--scope`, `--base`, `--spec`, `--spec-text` and `--steer`. |
| `--waive <finding ID> "<reason>"` | With `--recheck` only: [propose a waiver](#checking-your-fixes) for an open finding. Repeat it for more findings. A reason that starts with `-` is not accepted. |
| `--dry-run` | Preview the call without running the review: lists the checks it would run; a `bugs`, `protocol`, `security`, `optimization` or testbench `quality` review shows two. |

The options every Specialist shares are in [Specialists](SPECIALISTS.md#running-a-specialist).
