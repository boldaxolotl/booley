#!/usr/bin/env bash
# Pick the stable runtime base for a CI image job (#4420): probe
# :contract-<hash> before a tag REFERENCE (or verify a digest REFERENCE directly)
# and reuse it when it carries this tree's contract, else build it locally.
# BUILD_STABLE_BASE=true skips the lookup. Writes build= and image= outputs.
set -euo pipefail
published="$1"
contract_tag_args=()
if [[ "${published}" != *@* ]]; then
  contract_tag_args=(--try-contract-tag)
fi
if [[ "${BUILD_STABLE_BASE:-false}" != "true" ]]; then
  if reason="$(python .github/scripts/docker_base_contract.py --repo . \
      --resolver remote --resolve-image "${published}" \
      ${contract_tag_args[@]+"${contract_tag_args[@]}"} \
      --github-output "${GITHUB_OUTPUT}" 2>&1 >/dev/null)"; then
    echo "build=false" >> "${GITHUB_OUTPUT}"
    exit 0
  fi
  echo "::notice title=Stable runtime base built locally::${published} cannot serve this tree: ${reason}"
fi
echo "build=true" >> "${GITHUB_OUTPUT}"
echo "image=booley-runtime-base:ci" >> "${GITHUB_OUTPUT}"
