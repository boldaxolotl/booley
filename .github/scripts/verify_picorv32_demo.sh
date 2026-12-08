#!/usr/bin/env bash
set -euo pipefail

export BOOLEY_MCP_DEVELOPER_AGENT=1

source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# The prepare-picorv32-demo action checks the demo project out beside Booley.
# The runner, not this container's user, owns that read-only checkout.
project_checkout="${source_root}/demo-project"
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="${project_checkout}" \
python "${source_root}/.github/scripts/picorv32_demo_contract.py" \
  --contract "${source_root}/.github/contracts/picorv32-demo.toml" \
  --demo-root /work \
  --project-checkout "${project_checkout}"

python "${source_root}/.github/scripts/release_validation/measure_round_trip.py" \
  --project /work \
  --contract "${source_root}/.github/contracts/picorv32-demo.toml" \
  --image-digest "${BOOLEY_IMAGE_DIGEST:?BOOLEY_IMAGE_DIGEST names the image under test}" \
  --evidence "${BOOLEY_MEASUREMENT_EVIDENCE:-/tmp/measurement.json}"

if [[ "${BOOLEY_RUN_PICORV32_FLOWS:-0}" == "1" ]]; then
  python -m booley.flows.lint --project /work --target lint_core
  python -m booley.flows.sim --project /work --target sim_core
fi
