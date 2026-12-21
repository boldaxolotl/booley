# Greenfield mode (`new`) — from-scratch scaffold setup

> Part of the `booley-setup` skill. This path runs when `$ARGUMENTS` is `new`
> (or `greenfield`): a project **born with Booley** (`booley init --scaffold`),
> not a port of existing RTL. It replaces the plan phase (Steps 0–1) with a
> lightweight grill; Step 2's `AGENTS.md` section and Step 4 run at the end,
> plus report-writing Step 6 in report mode.
>
> **Run it on the host, after plain `booley init`.** The grill and the
> `booley init --scaffold` run happen there; only the shared steps after the
> scaffold need the container. If you are invoked inside the container on a repo
> that is not yet scaffolded, stop and tell the user to run `/booley-setup new`
> on the host (`booley init` refuses in the container).
>
> **Check first:** when `SETUP-PLAN.md` is approved with `scaffold: applied`, skip
> the grill below and take that branch at the end of this file.

In the initial scaffold, every flow is green by construction, including
a conventional simulation fail-path fixture. With lint's known-bad file, which
Booley ships, it lets deep Doctor prove that known-bad inputs fail, so there is
**no feasibility triage**. But
the choices still get made deliberately: run a **lightweight, dependency-aware
grill** in the **onboarding voice** (SKILL.md). Map the choices below as a
decision tree. Ask the whole current frontier — every unresolved choice whose
prerequisites are settled — in one round, then wait for the user's answers.
Because a scaffold starts unconstrained, the entire initial frontier normally
fits in one batched message rather than a long session. If an answer exposes a
dependent choice or contradicts another answer, recompute the frontier and ask
only the newly unblocked questions in the next round.

Assume the user is new to Booley, so each question carries a recommended answer
and a plain-English reason. Use the same format for every question:

```md
❓ **Q1** - **<question title>**: <question body, including choices when useful>

➡️ <recommended answer and why>
```

The grill covers:

- the IP name for `booley init --scaffold <name>` (lowercase `[a-z][a-z0-9_]*`;
  recommend the folder name when it is a valid name);
- which flows to enable (ASIC synthesis? FPGA, and the part?);
- when ASIC synthesis is enabled, synthesis mode: `physical` (recommended default,
  Yosys + OpenROAD with constrained timing and SDC) or `logical` (Yosys mapped
  area only, no SDC). Ask this dependent choice after ASIC enablement is settled;
- simulator (Verilator / Icarus) and testbench style (SystemVerilog / cocotb);
- lint Targets: Verilator with `-Wall` plus Verible style lint (recommend both);
  declining style lint passes `--no-style-lint`, declining the Verilator Target
  passes `--lint-eda-tool verible`;
- whether they want `AGENTS.md`;
- enable metrics now or later? (row 6a; recommend later).

When the frontier is empty, summarize the shared understanding and ask the user
to confirm it. Do not write config or scaffold the project before confirmation.
Then record the answers in a minimal `SETUP-PLAN.md` (header with `Report:`,
decision sheet, approval, and §3 status list; Steps 1 and 5 are `skipped`), and
create the setup scratch root per `SKILL.md`, "Setup scratch":

- **`SETUP-PLAN.md` approved with `scaffold: applied`** (checked first): the
  grill and scaffold already ran on the host. Do not re-grill; continue with
  the container steps below.
- **Repo not yet scaffolded** (no `.core`, no RTL): run
  `booley init --scaffold <name>` on the host, passing **every** answer as a flag
  (`booley init --scaffold` asks nothing and defaults a missing flag):
  `--sim-eda-tool`, `--tb-style`, `--lint-eda-tool`,
  `--no-style-lint` (only when declined), `--asic`/`--no-asic`,
  `--synth-mode logical|physical` (only with ASIC), `--fpga-part <part>` (only
  when FPGA is on). Omit `--synth-mode` when ASIC is
  disabled: an explicit mode with `--no-asic` is rejected. Do not pass
  `--auth`: plain `booley init` already ran, and the scaffold keeps what it
  recorded without asking again. The scaffold
  removes a stray `/.booley` git exclusion when no `.booley/.git` exists; if
  `.booley/.git` is present (even without commits), the scaffold refuses without
  changing anything — show the user its diagnostic (inspect and remove
  `.booley/.git` manually) and change nothing yourself.

  When the scaffold succeeds, record `scaffold: applied` and the exact command in
  `SETUP-PLAN.md` §3. Then tell the user to run `booley session up` on the
  host, open the pairing link it prints, and re-invoke `/booley-setup new` in
  a T3 Code thread on the main checkout; that session takes the first branch
  above.
- **Already scaffolded** (populated `.booley/` and a `.core`): don't
  re-ask what the scaffold already fixed — read the choices from the config,
  confirm them in the grill message as `pre-set`, and record them in SETUP-PLAN.
  Read `flow_options.synth_mode`; missing mode means the physical default.
  A request that differs from existing choices needs the existing plan/confirmation
  and Target-edit process: record the deviation, never destructively re-scaffold.
- **Repo has existing RTL/`.core` but isn't scaffolded**: it's a port — run
  the normal plan phase instead of guessing.

With row 6a `now`, apply Step 2 §2d to the scaffold's simulation Target before
the Step 4 gate.

In the container, reuse the setup scratch root (`SKILL.md`, "Setup scratch";
report mode reads the Run ID from §3).

Then, in the container, run **Step 2's
[`AGENTS.md` section](2-project-config.md#2e-agentsmd-row-15) (optional — offer
it) and Step 4 (the doctor gate)**. Follow Step 4's one plain and one deep
Doctor run over the settled files; this summary does not schedule an additional
run. Do **not** declare the project ready until the final
`booley doctor --deep` and `booley host doctor` exit 0 with zero active
warnings.
For a scaffolded project
the sim/lint/synth smokes should pass before a line of design is written; that
green gate is the whole point of the mode. Confirm deep Doctor ran both the good
and bad sim/lint cases. Keep the generated Doctor-only fixtures separate from
the public design Targets; do not remove or defer them while presenting the
scaffold as Doctor-clean.

When replacing the scaffold RTL/interface or testbench, refresh the simulation
bad overlay under the resolved Booley Directory's
`config/selftest/sim/bad-overlay/` to match the current interface while
retaining one deliberate behavioral defect that builds and fails the selected
smoke Test. The scaffold's `bad-overlay/<name>.sv` relies on `copyto: <name>.sv`
in the generated `.core`; if you remove `copyto` or overlay a non-`copyto`
file, follow the FuseSoC build-tree path mapping in
[Step 2](2-project-config.md).

## Additional recipe requests

The scaffold is a runnable counter starter. Record each extra request in SETUP-PLAN with what will be applied or why it is excluded; obtain existing setup confirmation for each deviation.

- PPA: keep the `balanced` starter with no mandatory question/profile flag; apply volunteered `compact` or `max_frequency` through existing Target configuration/full setup and report a deviation until applied.
- `frontend` and `flatten`: keep defaults; confirm expert changes in the existing Target recipe through full setup.
- Backend expert settings, technology/physical-library choices and custom EDA tools: require design/environment evidence and full setup provisioning; record unsupported requests and claim only tools/libraries actually used. Logical synthesis cannot consume OpenROAD settings.
- Starter constraints: physical uses a 10 ns SDC, logical emits no SDC, FPGA XDC is independent; design-specific clocks, board pins, sources, interfaces and parameters follow Step 0/2 authority, never invented real-project constraints.
- Sandbox images, the billing policy and EDA provisioning: use existing
  initialization/full setup and record unmet requests.
- Project-specific verification intent (tests, seeds, variants, tracing, coverage, timeout, resources): use full setup; the starter's two deterministic Tests and known-bad Doctor fixtures do not prove unexecuted requested checks.
- IP name, simulator, TB style, linter, ASIC/FPGA enablement and part, optional
  AGENTS.md: use the existing choices above.

In report mode, after Doctor run **Step 6 §2 (write the report), §3 (walk
through it), and §5 (close out)** per the shared **Delivered Flow results**
contract in `refs/reporting.md`, including its snapshot into
`.booley/common/setup-evidence/<run-id>/`; triage and any `/booley-feedback`
draft keep Step 6's existing consent requirements. The final summary then reuses
the report's evidence rows, including unverified checks and deviations.

In both modes, finish with SKILL.md's cleanup item (execution item 8).
