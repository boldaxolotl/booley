# Admit Jobs against a measured memory budget

Status: accepted

## Context

A Job's memory follows its design: a full-chip synth can need many gigabytes
and a block simulation little. Under one key and the same conditions a Job's
peak memory repeats closely; across conditions the key cannot see, such as an
RTL edit or compiler cache state, it can move by multiples, and wall-clock
more so. Booley measures without per-Job cgroups: the Sandbox's cgroup
filesystem is read-only, and delegating it would loosen the hardening.

## Decision

- Memory is the only admission budget. The Memory Budget is the Sandbox's memory
  limit (`[sandbox].memory`, else the host memory it sees) less a reserve for
  the Developer Agents, the MCP server, `t3 serve` and headless Chrome, measured
  while they run. No setting overrides it, since one would drop that reserve. A
  swap allowance absorbs a short overshoot, and without one the budget also
  holds back a quarter of the memory. A licensed EDA tool also needs a free seat
  under its Seat Cap; a Job using one with no Seat Cap is refused.
- Every Job that runs EDA tools in the Sandbox holds a Memory Reservation:
  its largest phase estimate, the largest retained measurement of the phase's
  key plus a margin. Keys ignore RTL edits, which would otherwise serialize
  the Developer Agent's runs. An unmeasured phase borrows its Target's
  estimate, then the Project's; ASIC synthesis and FPGA implementation borrow
  only within their Target. Pre-Sim Commands take their Target's build estimate
  in place of the Project's, and a coverage merge takes it after the Project's.
  A Job with a phase left without an estimate, or above the budget, runs alone
  once nothing else holds memory; memory never refuses it.
- A reservation shrinks as phases finish and never grows, so a running Job
  never waits partway through. Synthesis phases are its EDA tools (sv2v,
  Yosys, OpenROAD); a Custom Flow or FPGA implementation run is one phase.
  A Simulation Record's work items hold their own reservations once its
  shared build settles, and each Mutant of a Mutation Flow holds its own;
  the Mutation Flow's coordinating Job reserves nothing.
- A Specialist reserves a fixed amount per concurrent Agent CLI call and
  neither reads nor writes measurements: its memory follows the Agent CLI's
  processes, not the design.
- Order is strict priority FIFO: `interactive` before `background`, then
  submission order. The first Job that cannot start blocks every Job behind it,
  and a running Job is never displaced. Some memory idles while the front Job
  waits; in exchange no later Job of its priority overtakes it, and admission
  needs no wall-clock estimate.  ### Out-of-memory kills

- On Linux, EDA subprocesses start through an exec-only launcher that raises
  their `oom_score_adj` to `500` (a failed write leaves it unchanged); Job
  coordinators, the Developer Agent, the MCP server and `t3 serve` stay at `0`.
  The kernel then kills EDA work first unless a protected process outgrows it by
  half the Sandbox's limit. It needs no privilege, and Booley runs no
  memory-pressure watcher.
- A command counts as OOM-killed only when the Sandbox's `oom_kill` count rose
  while it ran, it exited nonzero, and a process of its own tree died by a
  SIGKILL Booley did not send. A timeout or a cancellation never counts. When
  the Sandbox's own `oom` count did not rise, the host ran out of memory.
- A Sandbox-limit kill fails the unit holding the claim, once: the Job, a
  Simulation Record work item, or a Mutant, which is inconclusive. A host
  kill the unit survives leaves its result unchanged. A failed result leads
  with the kill and the remedy. Booley never reruns the unit.
- A kill at the Sandbox's limit stores an OOM lower bound: 1.5 times the
  larger of the peak and the reservation held. It is kept apart from the
  measured peak, which `booley resources` shows, and the next estimate takes
  the larger of the two. A host kill stores no bound.

## Considered options

- **Per-Job cgroups with `memory.peak`.** Exact, but they need cgroup
  delegation.
- **Start any Job that fits.** A large Job could wait forever behind smaller
  ones.
