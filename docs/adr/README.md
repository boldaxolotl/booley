# Architecture Decision Records

One file per design decision that is hard to reverse, surprising without
context, and the result of a real trade-off. Read an ADR to learn the decision
that holds today and why. `git log` keeps how it got there.

## Rules

- **State the current decision.** When a decision changes, rewrite the ADR in
  place. No "Amendments", "Implemented by", or "as built" sections.
- **Delete an ADR with its subject.** The pull request that removes a feature,
  or replaces a decision with a new ADR, deletes the old ADR and the links to
  it.
- **Keep it under about 4 KB.** Write the context, the decision, and the
  consequences or rejected alternatives that still constrain future work.
  Paths, constants, flags, schemas, and UI layout belong in the code.
- **Number a new ADR one above the highest existing file**, as
  `NNNN-slug.md`. Never reuse a number: code comments cite ADRs by number.
- **Keep the index current.** Add, rename, or remove the file's row in
  [Index](#index) in the same pull request.

The `domain-modeling` skill covers when a decision deserves an ADR and how to
word one.

## Index

### Product, releases, and documentation

| ADR | Decision |
| --- | --- |
| [ADR 0081](0081-publish-user-docs-on-the-project-site.md) | Publish the user docs on the project site |
| [ADR 0083](0083-position-booley-as-an-agentic-development-environment.md) | Position Booley as an agentic development environment |
| [ADR 0090](0090-rename-simulation-and-coverage-campaigns-to-records.md) | Rename Simulation and Coverage Campaigns to Records |
| [ADR 0095](0095-gate-major-features-behind-feature-flags.md) | Gate major features behind Feature Flags |

### Project layout, initialization, and host readiness

| ADR | Decision |
| --- | --- |
| [ADR 0056](0056-separate-host-bootstrap-from-project-initialization.md) | Separate Host Bootstrap from Project Initialization |
| [ADR 0057](0057-keep-booley-source-outside-project-policy.md) | Keep Booley Source Outside Project Policy |
| [ADR 0073](0073-use-dot-booley-as-the-booley-directory.md) | Use `.booley/` as the Booley Directory |
| [ADR 0085](0085-run-project-initialization-anywhere.md) | Run Project Initialization anywhere |
| [ADR 0096](0096-one-booley-install-per-docker-daemon.md) | One canonical Booley install per Docker daemon |
| [ADR 0107](0107-split-host-and-sandbox-doctor.md) | Give host readiness its own read-only Doctor command |
| [ADR 0108](0108-keep-booley-in-the-project-repository.md) | Keep Booley in the Project repository |
| [ADR 0111](0111-split-the-booley-directory-into-config-common-and-build.md) | Split the Booley Directory into `config/`, `common/` and `build/` |
| [ADR 0112](0112-remember-project-roots-explicitly.md) | Remember Project Roots Explicitly |

### Sandbox, images, trust, and Agent CLIs

| ADR | Decision |
| --- | --- |
| [ADR 0053](0053-authoritative-session-image-lifecycle.md) | Make Sandbox Image lifecycle authoritative |
| [ADR 0077](0077-declare-unproxied-sandboxes-explicitly.md) | Declare Unproxied Sandboxes explicitly |
| [ADR 0079](0079-trust-the-project-inside-the-sandbox.md) | Trust the Project inside the Sandbox |
| [ADR 0080](0080-route-codex-specialists-through-an-env-selected-gateway.md) | Route Codex Specialists through an env-selected gateway |
| [ADR 0084](0084-run-each-specialist-on-the-agent-cli-its-model-implies.md) | Run each Specialist on the Agent CLI its model implies |
| [ADR 0094](0094-record-the-visitor-mode-explicitly.md) | Record the visitor mode explicitly |
| [ADR 0100](0100-sign-agent-clis-in-inside-the-sandbox.md) | Sign Agent CLIs in inside the Sandbox |
| [ADR 0104](0104-rebuild-the-issued-sandbox-spec-and-keep-a-short-deny-list.md) | Rebuild the issued Sandbox spec and keep a short deny list |
| [ADR 0105](0105-keep-the-issued-sandbox-spec-only-in-the-private-store.md) | Keep the issued Sandbox spec only in the private store |
| [ADR 0110](0110-offer-every-agent-cli-in-every-sandbox.md) | Offer every Agent CLI in every Sandbox |

### Booley UI, Booley Dashboard, worktrees, and Jobs

| ADR | Decision |
| --- | --- |
| [ADR 0082](0082-let-t3-code-own-worktrees.md) | Let T3 Code own worktrees |
| [ADR 0086](0086-launch-flows-and-specialists-from-the-dashboard.md) | Launch Booley Flows and Specialists from the Dashboard |
| [ADR 0087](0087-admit-jobs-against-a-measured-memory-budget.md) | Admit Jobs against a measured memory budget |
| [ADR 0093](0093-show-jobs-per-worktree-in-the-t3-code-preview-panel.md) | Show Jobs per worktree in the T3 Code preview panel |
| [ADR 0098](0098-draw-scoped-waveform-views-from-b-wave-data.md) | Draw scoped waveform views from B-Wave data in the preview panel |
| [ADR 0113](0113-release-detached-job-workers-from-terminal-attachment-cleanup.md) | Release detached Job workers from terminal attachment cleanup |

### Simulation, coverage, and Mutation Flows

| ADR | Decision |
| --- | --- |
| [ADR 0058](0058-deepen-the-simulation-adapter-seam.md) | Deepen the Simulation Adapter Seam |
| [ADR 0063](0063-bind-coverage-analysis-to-budgeted-evidence.md) | Bind Coverage Analysis to budgeted evidence |
| [ADR 0072](0072-declare-test-variants-and-seeds-instead-of-run-overrides.md) | Declare Test Variants and seeds instead of run-time overrides |
| [ADR 0088](0088-generate-mutants-deterministically-in-a-mutation-flow.md) | Generate Mutants deterministically in a Mutation Flow |
| [ADR 0089](0089-probe-standalone-modules-with-each-targets-simulator.md) | Probe standalone modules with each Target's simulator |
| [ADR 0097](0097-record-coverage-waivers-as-per-point-entries-approved-by-merging.md) | Record coverage waivers as per-point entries approved by merging |
| [ADR 0101](0101-run-each-simulation-attempt-in-its-own-run-view.md) | Run each simulation attempt in its own Run View |
| [ADR 0102](0102-make-simulation-json-checkpoint-the-resume-authority.md) | Make the `simulation.json` checkpoint the resume authority |
| [ADR 0103](0103-store-coverage-points-in-immutable-sqlite.md) | Store Coverage Points in immutable SQLite |

### FuseSoC, synthesis, and EDA tooling

| ADR | Decision |
| --- | --- |
| [ADR 0061](0061-make-target-sdc-the-only-physical-synthesis-timing-authority.md) | Make Target SDC the only physical synthesis timing authority |
| [ADR 0069](0069-follow-tested-spike-master-snapshots.md) | Follow tested Spike master snapshots |
| [ADR 0070](0070-reuse-riscv-tooling-from-a-published-tooling-stage.md) | Reuse RISC-V tooling from a published tooling stage |
| [ADR 0071](0071-follow-date-named-riscv-isa-manual-releases.md) | Follow date-named RISC-V ISA manual releases |
| [ADR 0099](0099-run-fusesoc-through-booleys-launcher.md) | Run FuseSoC through Booley's launcher |
| [ADR 0109](0109-waive-latches-and-loops-per-module.md) | Waive latches and loops per module definition |
| [ADR 0114](0114-select-one-pdk-per-project-for-synthesis.md) | Select one PDK per Project for synthesis |

### Metric-Driven Development and reviews

| ADR | Decision |
| --- | --- |
| [ADR 0074](0074-make-the-review-goal-the-whole-review-contract.md) | Make the Review Goal the whole review contract |
| [ADR 0091](0091-review-commits-outside-measurement.md) | Review commits outside measurement |
| [ADR 0092](0092-measure-commits-against-target-metrics.md) | Measure commits against Target Metrics |
