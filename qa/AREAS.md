# Capability map

Which mission areas exercise each Booley capability (the Capability Map in
[`qa/GLOSSARY.md`](GLOSSARY.md)). Read it when adding to QA, as the
`booley-add-to-qa` skill does, to spot gaps and place new work. It is a breadth
guide, not a pass/fail contract or execution evidence; each mission says how
its areas run.

Each table link names `mission/area` and points at that mission's file. An area
is marked (optional) exactly when its mission heading calls it an optional
follow-up, outside the mission's primary timebox, so a row whose areas are all
optional is not covered by a primary run.
`test_capability_map_links_resolve_to_mission_areas` in
`tests/qa/test_missions.py` checks both rules.

| Capability | Mission areas |
|---|---|
| Product artifact installation | [coverage/cov-collect](missions/coverage/MISSION.md), [taxi/setup](missions/taxi/MISSION.md), [uart/install](missions/uart/MISSION.md) |
| Host bootstrap | [taxi/setup](missions/taxi/MISSION.md), [uart/bootstrap-init](missions/uart/MISSION.md) |
| Project initialization | [coverage/cov-collect](missions/coverage/MISSION.md), [nextpnr/setup](missions/nextpnr/MISSION.md), [picorv32/baseline](missions/picorv32/MISSION.md), [taxi/observability](missions/taxi/MISSION.md), [taxi/setup](missions/taxi/MISSION.md), [uart/bootstrap-init](missions/uart/MISSION.md) |
| Project scaffolding | [uart/bootstrap-init](missions/uart/MISSION.md) |
| Agent authentication | [gui/ui-policy](missions/gui/MISSION.md), [picorv32/agent-clis](missions/picorv32/MISSION.md), [uart/auth](missions/uart/MISSION.md) |
| Multiple Agent CLIs | [picorv32/agent-clis](missions/picorv32/MISSION.md) |
| Sandbox lifecycle | [coverage/cov-analyst](missions/coverage/MISSION.md), [coverage/cov-collect](missions/coverage/MISSION.md), [gui/stop-resume](missions/gui/MISSION.md), [taxi/cleanup](missions/taxi/MISSION.md), [uart/cleanup](missions/uart/MISSION.md), [uart/external-image](missions/uart/MISSION.md) (optional), [uart/runtime-lifecycle](missions/uart/MISSION.md) |
| Project inventory | [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional), [uart/cleanup](missions/uart/MISSION.md), [uart/project-inventory](missions/uart/MISSION.md) (optional) |
| Host EDA provisioning | [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional) |
| EDA license policy | [scheduler/sched-seats](missions/scheduler/MISSION.md), [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional) |
| Doctor diagnostics | [gui/setup](missions/gui/MISSION.md), [nextpnr/setup](missions/nextpnr/MISSION.md), [picorv32/baseline](missions/picorv32/MISSION.md), [scheduler/sched-cutover](missions/scheduler/MISSION.md), [scheduler/sched-seats](missions/scheduler/MISSION.md), [scheduler/setup](missions/scheduler/MISSION.md), [taxi/final-regression](missions/taxi/MISSION.md), [taxi/targets-doctor](missions/taxi/MISSION.md), [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional), [uart/doctor-upgrade](missions/uart/MISSION.md), [uart/external-image](missions/uart/MISSION.md) (optional), [uart/final-regression](missions/uart/MISSION.md), [uart/sandbox-isolation](missions/uart/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Product upgrade | [uart/doctor-upgrade](missions/uart/MISSION.md) |
| Host policy | [uart/host-policy](missions/uart/MISSION.md) (optional) |
| Unproxied Sandbox | [uart/host-policy](missions/uart/MISSION.md) (optional) |
| Local-first operation | [uart/host-policy](missions/uart/MISSION.md) (optional), [uart/install](missions/uart/MISSION.md) |
| Project setup | [taxi/setup](missions/taxi/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Target catalog | [nextpnr/setup](missions/nextpnr/MISSION.md), [picorv32/baseline](missions/picorv32/MISSION.md), [taxi/observability](missions/taxi/MISSION.md), [taxi/targets-doctor](missions/taxi/MISSION.md) |
| Target selection | [taxi/targets-doctor](missions/taxi/MISSION.md) |
| Simulation test protocol | [uart/sim-protocol](missions/uart/MISSION.md) |
| Test Variants | [uart/sim-protocol](missions/uart/MISSION.md) |
| Seeded Test Runs | [uart/sim-protocol](missions/uart/MISSION.md) |
| Verilator reset and X checking | [uart/sim-protocol](missions/uart/MISSION.md) |
| Cocotb test execution | [taxi/baseline](missions/taxi/MISSION.md) |
| Simulation execution guards | [uart/sim-protocol](missions/uart/MISSION.md) |
| Project Sandbox Image | [taxi/setup](missions/taxi/MISSION.md), [uart/runtime-lifecycle](missions/uart/MISSION.md) |
| RISC-V toolchain | [picorv32/baseline](missions/picorv32/MISSION.md) |
| Vendored core discovery | [taxi/submodules](missions/taxi/MISSION.md) (optional), [taxi/targets-doctor](missions/taxi/MISSION.md) |
| Custom Flow extensions | [scheduler/setup](missions/scheduler/MISSION.md), [uart/interactive-surface](missions/uart/MISSION.md) |
| Developer Agent sessions | [gui/dashboard-live](missions/gui/MISSION.md), [picorv32/agent-clis](missions/picorv32/MISSION.md), [taxi/bwave](missions/taxi/MISSION.md), [taxi/interactive](missions/taxi/MISSION.md), [uart/interactive-surface](missions/uart/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| MCP job control | [taxi/bwave](missions/taxi/MISSION.md), [taxi/interactive](missions/taxi/MISSION.md) |
| Mode-specific MCP surface | [uart/interactive-surface](missions/uart/MISSION.md) |
| Job admission control | [scheduler/sched-admission](missions/scheduler/MISSION.md), [scheduler/sched-specialists](missions/scheduler/MISSION.md), [scheduler/sched-fullchip](missions/scheduler/MISSION.md) (optional), [scheduler/sched-fifo](missions/scheduler/MISSION.md), [scheduler/sched-records](missions/scheduler/MISSION.md), [taxi/sim-record](missions/taxi/MISSION.md), [taxi/interactive](missions/taxi/MISSION.md) |
| Job resource history | [scheduler/sched-history](missions/scheduler/MISSION.md) |
| Memory reservation shrinking | [scheduler/sched-shrink](missions/scheduler/MISSION.md) |
| Out-of-memory kills | [scheduler/sched-oom](missions/scheduler/MISSION.md) |
| Seat Caps | [scheduler/sched-seats](missions/scheduler/MISSION.md) |
| Build thread counts | [scheduler/sched-threads](missions/scheduler/MISSION.md) |
| Retired `[jobs]` keys | [scheduler/sched-cutover](missions/scheduler/MISSION.md) |
| Public capability discovery | [coverage/cov-collect](missions/coverage/MISSION.md), [taxi/interactive](missions/taxi/MISSION.md), [uart/interactive-surface](missions/uart/MISSION.md) |
| Simulation Flow | [gui/setup](missions/gui/MISSION.md), [picorv32/baseline](missions/picorv32/MISSION.md), [taxi/baseline](missions/taxi/MISSION.md), [taxi/final-regression](missions/taxi/MISSION.md), [taxi/repair](missions/taxi/MISSION.md), [uart/evaluate](missions/uart/MISSION.md), [uart/final-regression](missions/uart/MISSION.md), [uart/sim-protocol](missions/uart/MISSION.md) |
| Simulation Record | [coverage/cov-retention](missions/coverage/MISSION.md), [picorv32/sim-record](missions/picorv32/MISSION.md), [scheduler/sched-records](missions/scheduler/MISSION.md), [taxi/sim-record](missions/taxi/MISSION.md), [uart/sim-record](missions/uart/MISSION.md) |
| Lint Flow | [picorv32/baseline](missions/picorv32/MISSION.md), [taxi/final-regression](missions/taxi/MISSION.md), [taxi/repair](missions/taxi/MISSION.md), [taxi/lint-synth](missions/taxi/MISSION.md), [uart/final-regression](missions/uart/MISSION.md), [uart/feature](missions/uart/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Synthesis Flow | [nextpnr/structure](missions/nextpnr/MISSION.md), [picorv32/baseline](missions/picorv32/MISSION.md), [scheduler/sched-shrink](missions/scheduler/MISSION.md), [synth/baseline](missions/synth/MISSION.md), [synth/failures](missions/synth/MISSION.md), [synth/frontends](missions/synth/MISSION.md), [synth/modes](missions/synth/MISSION.md), [synth/reading](missions/synth/MISSION.md), [synth/reuse](missions/synth/MISSION.md), [synth/waivers](missions/synth/MISSION.md), [taxi/cleanup](missions/taxi/MISSION.md), [taxi/final-regression](missions/taxi/MISSION.md), [taxi/lint-synth](missions/taxi/MISSION.md), [taxi/repair](missions/taxi/MISSION.md), [uart/feature](missions/uart/MISSION.md), [uart/final-regression](missions/uart/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Reuse of earlier synthesis runs | [synth/reuse](missions/synth/MISSION.md) |
| Synthesis mode for one run | [synth/modes](missions/synth/MISSION.md) |
| Worst timing paths in synthesis | [synth/reading](missions/synth/MISSION.md) |
| Area by module | [synth/reading](missions/synth/MISSION.md) |
| Yosys Verilog frontend | [synth/frontends](missions/synth/MISSION.md) |
| Flow `--baseline` comparison | [nextpnr/reuse](missions/nextpnr/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [synth/baseline](missions/synth/MISSION.md) |
| FPGA Flow | [nextpnr/boards](missions/nextpnr/MISSION.md), [nextpnr/clocks](missions/nextpnr/MISSION.md), [nextpnr/inputs](missions/nextpnr/MISSION.md), [nextpnr/reuse](missions/nextpnr/MISSION.md), [nextpnr/setup](missions/nextpnr/MISSION.md), [nextpnr/structure](missions/nextpnr/MISSION.md), [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional) |
| Synth Waivers | [nextpnr/structure](missions/nextpnr/MISSION.md), [synth/waivers](missions/synth/MISSION.md), [taxi/lint-synth](missions/taxi/MISSION.md), [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional) |
| Flow output retention (`[retention]`) | [uart/doctor-upgrade](missions/uart/MISSION.md) |
| Specialist reviews | [taxi/repair](missions/taxi/MISSION.md), [uart/reviews-mutation](missions/uart/MISSION.md) |
| Mutation testing | [mutation/mut-determinism](missions/mutation/MISSION.md), [mutation/mut-failures](missions/mutation/MISSION.md), [mutation/mut-kinds](missions/mutation/MISSION.md), [mutation/mut-removed](missions/mutation/MISSION.md), [mutation/mut-scope](missions/mutation/MISSION.md), [mutation/mut-scoring](missions/mutation/MISSION.md), [mutation/mut-selection](missions/mutation/MISSION.md), [mutation/mut-sites](missions/mutation/MISSION.md), [mutation/mut-timeouts](missions/mutation/MISSION.md), [taxi/observability](missions/taxi/MISSION.md), [uart/reviews-mutation](missions/uart/MISSION.md) |
| Specialist isolation | [uart/reviews-mutation](missions/uart/MISSION.md) |
| Target Metrics declaration | [coverage/cov-metrics](missions/coverage/MISSION.md), [nextpnr/reuse](missions/nextpnr/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [taxi/metrics](missions/taxi/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Custom simulation metrics | [picorv32/mdd](missions/picorv32/MISSION.md) |
| Commit measurement | [gui/dashboard-live](missions/gui/MISSION.md), [nextpnr/reuse](missions/nextpnr/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [taxi/metrics](missions/taxi/MISSION.md), [uart/feature](missions/uart/MISSION.md) |
| Unmet bounds | [coverage/cov-closure](missions/coverage/MISSION.md), [coverage/cov-metrics](missions/coverage/MISSION.md), [nextpnr/reuse](missions/nextpnr/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [taxi/repair](missions/taxi/MISSION.md) |
| Measurement `error` verdicts | [coverage/cov-metrics](missions/coverage/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [taxi/metrics](missions/taxi/MISSION.md) |
| Changed Booley Config and coverage waivers | [coverage/cov-closure](missions/coverage/MISSION.md), [taxi/repair](missions/taxi/MISSION.md) |
| Base runs | [picorv32/mdd](missions/picorv32/MISSION.md), [taxi/repair](missions/taxi/MISSION.md), [uart/repair](missions/uart/MISSION.md) |
| Measured Commits kept by tree | [coverage/cov-closure](missions/coverage/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [taxi/repair](missions/taxi/MISSION.md) |
| Measurement cancellation and recovery | [gui/stop-resume](missions/gui/MISSION.md), [uart/measure-resume](missions/uart/MISSION.md) (optional) |
| Measurement Report | [gui/measure-report](missions/gui/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [taxi/observability](missions/taxi/MISSION.md), [taxi/repair](missions/taxi/MISSION.md), [uart/feature](missions/uart/MISSION.md), [uart/repair](missions/uart/MISSION.md) |
| Worktree branch integration | [taxi/observability](missions/taxi/MISSION.md), [uart/feature](missions/uart/MISSION.md) |
| Crash resume and idempotence | [coverage/cov-retention](missions/coverage/MISSION.md), [gui/stop-resume](missions/gui/MISSION.md), [uart/measure-resume](missions/uart/MISSION.md) (optional) |
| Trace Artifact | [taxi/bwave](missions/taxi/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Trace registry | [taxi/bwave](missions/taxi/MISSION.md) |
| Waveform queries | [gui/bwave-gui](missions/gui/MISSION.md), [taxi/bwave](missions/taxi/MISSION.md), [taxi/final-regression](missions/taxi/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Waveform time model | [taxi/bwave](missions/taxi/MISSION.md) |
| Waveform Viewer | [gui/bwave-gui](missions/gui/MISSION.md), [gui/waveform-viewer](missions/gui/MISSION.md) (optional), [taxi/bwave](missions/taxi/MISSION.md) |
| Waveform Viewer hierarchy signal picker and link builder | [gui/bwave-gui](missions/gui/MISSION.md) |
| Booley UI | [gui/docs-site](missions/gui/MISSION.md), [gui/setup](missions/gui/MISSION.md), [gui/stop-resume](missions/gui/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [scheduler/sched-admission](missions/scheduler/MISSION.md), [taxi/interactive](missions/taxi/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Managed Booley UI policy | [gui/ui-policy](missions/gui/MISSION.md) |
| Dashboard | [gui/dashboard-default](missions/gui/MISSION.md), [gui/dashboard-live](missions/gui/MISSION.md), [gui/matrix](missions/gui/MISSION.md), [gui/stop-resume](missions/gui/MISSION.md), [picorv32/mdd](missions/picorv32/MISSION.md), [scheduler/sched-admission](missions/scheduler/MISSION.md), [taxi/observability](missions/taxi/MISSION.md), [taxi/repair](missions/taxi/MISSION.md), [uart/feature](missions/uart/MISSION.md), [uart/repair](missions/uart/MISSION.md) |
| Terminal output rendering | [gui/terminal-output](missions/gui/MISSION.md) |
| Dashboard Run form | [gui/run-wizard](missions/gui/MISSION.md) |
| Git safety policy | [taxi/isolation](missions/taxi/MISSION.md) |
| Sandbox isolation | [coverage/cov-analyst](missions/coverage/MISSION.md), [taxi/isolation](missions/taxi/MISSION.md), [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional), [uart/sandbox-isolation](missions/uart/MISSION.md) |
| Sandbox egress probes | [uart/sandbox-isolation](missions/uart/MISSION.md) |
| Feedback reporting | [uart/interactive-surface](missions/uart/MISSION.md) |
| Documentation usability | [gui/docs-site](missions/gui/MISSION.md), [gui/setup](missions/gui/MISSION.md), [picorv32/baseline](missions/picorv32/MISSION.md), [picorv32/hunt](missions/picorv32/MISSION.md), [taxi/cleanup](missions/taxi/MISSION.md), [taxi/final-regression](missions/taxi/MISSION.md), [taxi/observability](missions/taxi/MISSION.md), [taxi/repair](missions/taxi/MISSION.md), [taxi/interactive](missions/taxi/MISSION.md), [taxi/setup](missions/taxi/MISSION.md), [uart/evaluate](missions/uart/MISSION.md), [uart/feature](missions/uart/MISSION.md), [uart/interactive-surface](missions/uart/MISSION.md) |
| Verilator simulation integration | [coverage/cov-collect](missions/coverage/MISSION.md), [taxi/baseline](missions/taxi/MISSION.md), [taxi/sim-record](missions/taxi/MISSION.md) |
| Verilator lint integration | [picorv32/baseline](missions/picorv32/MISSION.md), [taxi/lint-synth](missions/taxi/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Icarus simulation integration | [picorv32/sim-record](missions/picorv32/MISSION.md), [uart/sim-record](missions/uart/MISSION.md) |
| Verible lint integration | [taxi/lint-synth](missions/taxi/MISSION.md), [uart/setup-interactive](missions/uart/MISSION.md) |
| Yosys logical synthesis integration | [synth/modes](missions/synth/MISSION.md), [synth/reading](missions/synth/MISSION.md), [taxi/lint-synth](missions/taxi/MISSION.md) |
| Slang integration | [synth/frontends](missions/synth/MISSION.md), [taxi/lint-synth](missions/taxi/MISSION.md) |
| Yosys physical synthesis integration | [picorv32/baseline](missions/picorv32/MISSION.md), [synth/reuse](missions/synth/MISSION.md), [taxi/lint-synth](missions/taxi/MISSION.md) |
| sv2v integration | [picorv32/baseline](missions/picorv32/MISSION.md), [synth/frontends](missions/synth/MISSION.md) |
| OpenROAD integration | [picorv32/baseline](missions/picorv32/MISSION.md), [synth/reading](missions/synth/MISSION.md), [synth/reuse](missions/synth/MISSION.md), [taxi/lint-synth](missions/taxi/MISSION.md) |
| Vivado integration | [scheduler/sched-seats](missions/scheduler/MISSION.md), [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional) |
| nextpnr integration | [nextpnr/boards](missions/nextpnr/MISSION.md), [nextpnr/clocks](missions/nextpnr/MISSION.md), [nextpnr/inputs](missions/nextpnr/MISSION.md), [nextpnr/reuse](missions/nextpnr/MISSION.md), [nextpnr/setup](missions/nextpnr/MISSION.md), [nextpnr/structure](missions/nextpnr/MISSION.md) |
| B-Wave with Verilator integration | [taxi/bwave](missions/taxi/MISSION.md) |
| Simulation EDA tool resolution | [picorv32/baseline](missions/picorv32/MISSION.md) |
| Lint EDA tool resolution | [taxi/lint-synth](missions/taxi/MISSION.md) |
| Synthesis EDA tool resolution | [taxi/lint-synth](missions/taxi/MISSION.md) |
| FPGA EDA tool resolution | [nextpnr/inputs](missions/nextpnr/MISSION.md), [nextpnr/setup](missions/nextpnr/MISSION.md), [taxi/vivado-fpga](missions/taxi/MISSION.md) (optional) |
| Native simulation coverage | [coverage/cov-collect](missions/coverage/MISSION.md), [coverage/cov-numeric](missions/coverage/MISSION.md) |
| Approved coverage waivers | [coverage/cov-waivers](missions/coverage/MISSION.md) |
| Coverage bounds | [coverage/cov-closure](missions/coverage/MISSION.md), [coverage/cov-metrics](missions/coverage/MISSION.md) |
| Coverage Record storage | [coverage/cov-numeric](missions/coverage/MISSION.md), [coverage/cov-retention](missions/coverage/MISSION.md), [coverage/cov-storage](missions/coverage/MISSION.md) |
| Per-Test-Run coverage resume | [coverage/cov-retention](missions/coverage/MISSION.md) |
| Uncovered-point listing | [coverage/cov-numeric](missions/coverage/MISSION.md) |
| Older-Booley Coverage Record refusal | [coverage/cov-storage](missions/coverage/MISSION.md) |
| Coverage Analyst | [coverage/cov-analyst](missions/coverage/MISSION.md) |
| Coverage Analyst evidence boundary | [coverage/cov-analyst](missions/coverage/MISSION.md) |
