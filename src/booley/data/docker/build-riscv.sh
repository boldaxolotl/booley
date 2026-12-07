#!/bin/bash
# Build the wheel-free RISC-V substrate, then apply the current wheel overlay.
# Usage: ./build-riscv.sh [--no-cache]
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
BOOLEY_ROOT="$(cd "$SCRIPT_DIR/../../../.." && pwd -P)"

STANDARD_ARGS=("$@")
RISCV_ARGS=()
for argument in "$@"; do
  if [ "$argument" != --refresh-base ]; then
    RISCV_ARGS+=("$argument")
  fi
done
set -- "${RISCV_ARGS[@]}"

FP_PY=""
for cand in "${PYTHON:-}" python3 /usr/bin/python3 python; do
  [ -n "$cand" ] || continue
  if command -v "$cand" >/dev/null 2>&1 \
     && PYTHONPATH="$BOOLEY_ROOT/src" "$cand" -P -c 'import booley.runtime.images.docker_capacity' 2>/dev/null; then
    FP_PY="$cand"; break
  fi
done
FP_PY="${FP_PY:-python3}"

PYTHONPATH="$BOOLEY_ROOT/src" "$FP_PY" -P -m booley.runtime.images.docker_capacity \
  --required-gib 47 --image booley-sandbox-riscv

# Build the runtime base, standard substrate, and exact wheel once.
echo ">>> Preparing standard substrate and wheel..."
_BOOLEY_CAPACITY_PREFLIGHT_DONE=1 "$SCRIPT_DIR/build.sh" "${STANDARD_ARGS[@]}"

WHEEL_SOURCE_FINGERPRINT="$(PYTHONPATH="$BOOLEY_ROOT/src" "$FP_PY" -P -c \
  'import sys; from pathlib import Path; from booley.runtime.images.build_stamp import resolve_wheel_source_fingerprint; print(resolve_wheel_source_fingerprint(Path(sys.argv[1])) or "")' \
  "$BOOLEY_ROOT")"
WHEEL_SHA256="$(sha256sum "$BOOLEY_ROOT"/dist/booley_rtl-*.whl | cut -d' ' -f1)"
RUNTIME_BASE_CONTRACT="$(docker image inspect booley-sandbox --format '{{ index .Config.Labels "io.booley.runtime-base.contract" }}')"
STANDARD_SUBSTRATE_CONTRACT="$(docker image inspect booley-sandbox --format '{{ index .Config.Labels "io.booley.standard-substrate.contract" }}')"
RECIPE_FINGERPRINT="$(PYTHONPATH="$BOOLEY_ROOT/src" "$FP_PY" -P -c \
  'import sys; from pathlib import Path; from booley.runtime.images.image_provenance import resolve_recipe_fingerprint; print(resolve_recipe_fingerprint((Path(sys.argv[1]),)))' \
  "$SCRIPT_DIR/Dockerfile.riscv")"
STANDARD_ID="$(docker image inspect booley-sandbox-standard-substrate:local --format '{{.Id}}')"

run_docker_build() {
  local required_gib="$1"
  local image="$2"
  shift 2
  PYTHONPATH="$BOOLEY_ROOT/src" "${FP_PY:-python3}" -P -m booley.runtime.images.docker_capacity \
    --required-gib "$required_gib" --image "$image"
  "$@"
}

echo ">>> Building RISC-V tool substrate..."
RISCV_INPUT_HASH="$(PYTHONPATH="$BOOLEY_ROOT/src" "$FP_PY" -P -m booley.runtime.images.image_contract \
  --repo "$BOOLEY_ROOT" --layer riscv-substrate --parent-id "$STANDARD_ID")"
run_docker_build 10 booley-sandbox-riscv-substrate:local docker build "$@" \
  --build-arg "BOOLEY_IMAGE_SCHEMA=1" \
  --build-arg "BOOLEY_IMAGE_INPUT_HASH=$RISCV_INPUT_HASH" \
  --build-arg "BOOLEY_IMAGE_PARENT_ID=$STANDARD_ID" \
  --label "io.booley.provenance.schema=3" \
  --label "io.booley.artifact.role=riscv-substrate" \
  --label "io.booley.artifact.effective-inputs=$RECIPE_FINGERPRINT" \
  --label "io.booley.build.recipe-fingerprint=$RECIPE_FINGERPRINT" \
  --label "io.booley.build.parent-artifact-kind=local-image-id" \
  --label "io.booley.build.parent-artifact=$STANDARD_ID" \
  --label "io.booley.build.origin=local" \
  --label "io.booley.image.schema=1" \
  --label "io.booley.image.input-hash=$RISCV_INPUT_HASH" \
  --label "io.booley.image.parent-id=$STANDARD_ID" \
  --build-context booley-standard-substrate=docker-image://booley-sandbox-standard-substrate:local \
  -t booley-sandbox-riscv-substrate:local \
  -f "$SCRIPT_DIR/Dockerfile.riscv" "$SCRIPT_DIR"
RISCV_ID="$(docker image inspect booley-sandbox-riscv-substrate:local --format '{{.Id}}')"
OVERLAY_INPUT_HASH="$(PYTHONPATH="$BOOLEY_ROOT/src" "$FP_PY" -P -m booley.runtime.images.image_contract \
  --repo "$BOOLEY_ROOT" --layer wheel-overlay --flavor riscv --parent-id "$RISCV_ID" \
  --wheel-source-fingerprint "$WHEEL_SOURCE_FINGERPRINT")"
OVERLAY_RECIPE="$(PYTHONPATH="$BOOLEY_ROOT/src" "$FP_PY" -P -c \
  'import sys; from pathlib import Path; from booley.runtime.images.image_provenance import resolve_recipe_fingerprint; print(resolve_recipe_fingerprint((Path(sys.argv[1]),)))' \
  "$SCRIPT_DIR/Dockerfile.wheel")"
BASE_INPUTS="$(docker image inspect booley-runtime-base:local --format '{{ with index .Config.Labels "io.booley.artifact.effective-inputs" }}{{ . }}{{ end }}')"
BASE_RECIPE="$(docker image inspect booley-runtime-base:local --format '{{ with index .Config.Labels "io.booley.build.recipe-fingerprint" }}{{ . }}{{ end }}')"
STANDARD_INPUTS="$(docker image inspect booley-sandbox-standard-substrate:local --format '{{ with index .Config.Labels "io.booley.artifact.effective-inputs" }}{{ . }}{{ end }}')"
STANDARD_RECIPE="$(docker image inspect booley-sandbox-standard-substrate:local --format '{{ with index .Config.Labels "io.booley.build.recipe-fingerprint" }}{{ . }}{{ end }}')"
SELECTION_FINGERPRINT="$(PYTHONPATH="$BOOLEY_ROOT/src" "$FP_PY" -P -c \
  'import sys; from booley.runtime.images.image_identity import logical_selection_fingerprint_for_chain as fingerprint; values=sys.argv[2:]; print(fingerprint(sys.argv[1], tuple(tuple(values[index:index+5]) for index in range(0, len(values), 5))))' \
  booley-sandbox-riscv \
  runtime-base "$BASE_INPUTS" "$BASE_RECIPE" "" "" \
  standard-substrate "$STANDARD_INPUTS" "$STANDARD_RECIPE" "" "" \
  riscv-substrate "$RECIPE_FINGERPRINT" "$RECIPE_FINGERPRINT" "" "" \
  wheel-overlay "" "$OVERLAY_RECIPE" "$RUNTIME_BASE_CONTRACT" "$STANDARD_SUBSTRATE_CONTRACT")"

echo ">>> Building booley-sandbox-riscv wheel overlay..."
run_docker_build 10 booley-sandbox-riscv docker build "$@" \
  --build-arg "BOOLEY_VERSION=$(cat "$BOOLEY_ROOT/VERSION")" \
  --build-arg "BOOLEY_SOURCE_REVISION=$(git -C "$BOOLEY_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)" \
  --build-arg "BOOLEY_SOURCE_UPDATED_AT=$(git -C "$BOOLEY_ROOT" log -1 --format=%cI HEAD 2>/dev/null || echo unknown)" \
  --build-arg "BOOLEY_PAYLOAD_FINGERPRINT=$WHEEL_SOURCE_FINGERPRINT" \
  --build-arg "BOOLEY_WHEEL_SOURCE_FINGERPRINT=$WHEEL_SOURCE_FINGERPRINT" \
  --build-arg "BOOLEY_WHEEL_SHA256=$WHEEL_SHA256" \
  --build-arg "BOOLEY_IMAGE_SCHEMA=1" \
  --build-arg "BOOLEY_IMAGE_INPUT_HASH=$OVERLAY_INPUT_HASH" \
  --build-arg "BOOLEY_IMAGE_PARENT_ID=$RISCV_ID" \
  --label "io.booley.provenance.schema=3" \
  --label "io.booley.artifact.role=wheel-overlay" \
  --label "io.booley.artifact.effective-inputs=$WHEEL_SOURCE_FINGERPRINT" \
  --label "io.booley.wheel.source-fingerprint=$WHEEL_SOURCE_FINGERPRINT" \
  --label "io.booley.wheel.sha256=$WHEEL_SHA256" \
  --label "io.booley.runtime-base.contract=$RUNTIME_BASE_CONTRACT" \
  --label "io.booley.standard-substrate.contract=$STANDARD_SUBSTRATE_CONTRACT" \
  --label "io.booley.build.recipe-fingerprint=$OVERLAY_RECIPE" \
  --label "io.booley.sandbox.selection-fingerprint=$SELECTION_FINGERPRINT" \
  --label "io.booley.build.parent-artifact-kind=local-image-id" \
  --label "io.booley.build.parent-artifact=$RISCV_ID" \
  --label "io.booley.build.origin=local" \
  --label "io.booley.image.schema=1" \
  --label "io.booley.image.input-hash=$OVERLAY_INPUT_HASH" \
  --label "io.booley.image.parent-id=$RISCV_ID" \
  --build-context booley-substrate=docker-image://booley-sandbox-riscv-substrate:local \
  -t booley-sandbox-riscv -f "$SCRIPT_DIR/Dockerfile.wheel" "$BOOLEY_ROOT"
echo "✓ booley-sandbox-riscv image built successfully"
