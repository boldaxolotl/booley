- **Flows, synthesis, and FPGA.** All five Flows share one refusal order,
  respect `[flows.<name>].enabled = false`, and format planning errors as
  `<flow> planning failed: ...` (`mutation --dry-run` writes `flow_plan.json`).
  ASIC synthesis runs `sv2v`, `yosys`, and `openroad` directly instead of via a
  generated `Makefile` (first physical run reruns OpenROAD once). FPGA cache
  keys cover all readable files in the FuseSoC build folder (misses once).
