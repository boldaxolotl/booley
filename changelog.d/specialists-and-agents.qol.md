- **Reviewer.** A review runs its checklist and its hunt in one model call instead
  of two, for about half the model time and tokens. A failed call is no longer
  retried ([#7852](https://github.com/boldaxolotl/booley/issues/7852)).
- **Developer Agents.** A Specialist whose Agent CLI is not signed in is refused
  at once instead of queueing first. Booley's tools warn in a worktree that
  `booley worktree prepare` has not finished. Simulation results repeat less
  detail for passing Targets, and results name readable logs to link instead of
  only JSON. Tool calls made back to back share one wait, so an agent gets its
  run IDs sooner. Agents can read PDFs in every Sandbox, not only in the RISC-V
  image.
