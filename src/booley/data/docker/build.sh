#!/bin/bash
# Build the booley-sandbox Docker image.
# Builds the Python wheel first, then runs docker build.
# Usage: ./build.sh [--no-cache]
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
BOOLEY_ROOT="$(cd "$SCRIPT_DIR/../../../.." && pwd -P)"

# Resolve a Python that actually ships the pypa `build` module. A project
# `.venv` is often first on PATH but installs Booley without its build deps, so
# a bare `python3` silently fails the wheel step below — and with `set -e` the
# abort is easy to miss when the real damage is the docker COPY layer reusing a
# stale wheel from a previous run. Prefer $PYTHON, then PATH python3, then the
# system interpreter. Fail loud if none can build.
#
# The probe MUST use `-P` (as the wheel step below does): without it, `-c` puts
# the cwd on sys.path, and the repo-root `build/` setuptools artifact dir (a bare
# namespace package) satisfies `import build` — so the probe green-lights a Python
# that has no *pypa* build, then `-P -m build` fails with "No module named build".
# That is the exact false pass this guard exists to prevent, so it has to test
# the same interpreter state the real invocation runs under.
BASE_REFRESH=()
DOCKER_ARGS=()
for argument in "$@"; do
  if [ "$argument" = --refresh-base ]; then
    BASE_REFRESH=(--refresh)
  else
    DOCKER_ARGS+=("$argument")
  fi
done
set -- "${DOCKER_ARGS[@]}"
PYBUILD=""
for cand in "${PYTHON:-}" python3 /usr/bin/python3 python; do
  [ -n "$cand" ] || continue
  if command -v "$cand" >/dev/null 2>&1 && "$cand" -P -c 'import build' 2>/dev/null; then
    PYBUILD="$cand"; break
  fi
done
if [ -z "$PYBUILD" ]; then
  echo "ERROR: no Python with the pypa 'build' module found." >&2
  echo "       Install it (e.g. 'python3 -m pip install build') or set \$PYTHON" >&2
  echo "       to an interpreter that has it — the .venv usually does not." >&2
  exit 1
fi
echo ">>> Using Python for build: $("$PYBUILD" -c 'import sys; print(sys.executable)')"

if [ -z "${_BOOLEY_CAPACITY_PREFLIGHT_DONE:-}" ]; then
  PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -m booley.runtime.images.docker_capacity \
    --required-gib 40 --image booley-sandbox
fi

# Build wheel into dist/ (docker build COPY expects it there).
# -P: keep the repo-root build/ setuptools artifact dir from shadowing the
# pypa `build` module (python -m prepends cwd to sys.path otherwise; the
# failure mode is the docker COPY layer silently reusing a stale wheel).
# Stamp the source commit into the package so the wheel can report which
# commit it was built from. A wheel install has no adjacent .git, so without
# this every image reports a bare `booley <version>` and the prescribed
# freshness check ("confirm the wheel matches the commit") cannot be answered
# (F-5). Generated, not tracked — see .gitignore.
#
# The rule for *what* to stamp (short HEAD, `+dirty` suffix, empty outside a
# checkout) lives in booley.runtime.images.build_stamp, which `booley init`'s own wheel
# build calls too — a second copy here is how init ended up building unstamped
# wheels in the first place (F-3).
STAMP="$BOOLEY_ROOT/src/booley/_build_commit.py"
# Transient: the stamp only has to survive until the wheel is built and the
# docker COPY layer runs. Leaving it behind makes the checkout report a
# baked commit it doesn't have (and fails test_absent_stamp_module_yields_none).
WHEEL_MARKER=""
trap 'rm -f "$STAMP" "${WHEEL_MARKER:-}"' EXIT
COMMIT="$(PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -c \
  'import sys; from pathlib import Path; from booley.runtime.images.build_stamp import BuildProfile, write_build_stamp; print(write_build_stamp(Path(sys.argv[1]), profile=BuildProfile.RUNTIME_IMAGE))' \
  "$BOOLEY_ROOT")"
echo ">>> Stamped build commit: ${COMMIT:-<unknown>}"

echo ">>> Building booley wheel..."
# setuptools incrementally reuses build/lib. That is unsafe across package
# moves: deleted modules remain in the staging tree and leak into the next
# wheel.
# build/ is generated packaging state, so always recreate it from the source
# tree before producing the wheel consumed by Docker.
rm -rf "$BOOLEY_ROOT/build"
# Docker COPY and pip expand this glob, so an older version must not survive
# beside the wheel produced by this run (GitHub issue #66).
rm -f "$BOOLEY_ROOT"/dist/booley_rtl-*.whl
# Marker predating the build: the freshness check below proves the wheel the
# docker COPY layer will pick up was actually (re)written by *this* run, not left
# over from a previous one. Belt-and-suspenders behind `set -e`: if the wheel
# step ever exits 0 without producing a wheel, we still fail loud here instead of
# baking a stale wheel into the image (the very failure the guard above prevents).
WHEEL_MARKER="$(mktemp)"

(cd "$BOOLEY_ROOT" && "$PYBUILD" -P -m build --wheel --outdir dist/)

# Exactly one wheel in dist/ must be newer than the marker, or Docker's glob
# would either fail to COPY a wheel or pass conflicting versions to pip.
mapfile -t FRESH_WHEELS < <(find "$BOOLEY_ROOT/dist" -maxdepth 1 -type f -name 'booley_rtl-*.whl' -newer "$WHEEL_MARKER" -print 2>/dev/null)
if [ "${#FRESH_WHEELS[@]}" -ne 1 ]; then
  echo "ERROR: the wheel step produced ${#FRESH_WHEELS[@]} fresh dist/booley_rtl-*.whl files; expected exactly one." >&2
  echo "       The docker COPY requires one unambiguous wheel — aborting." >&2
  exit 1
fi
FRESH_WHEEL="${FRESH_WHEELS[0]}"
echo ">>> Fresh wheel: $(basename "$FRESH_WHEEL")"

WHEEL_SOURCE_FINGERPRINT="$(PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -c \
  'import sys; from pathlib import Path; from booley.runtime.images.build_stamp import resolve_wheel_source_fingerprint; print(resolve_wheel_source_fingerprint(Path(sys.argv[1])) or "")' \
  "$BOOLEY_ROOT")"
WHEEL_SHA256="$(sha256sum "$FRESH_WHEEL" | cut -d' ' -f1)"
STANDARD_INPUTS="$(PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -c \
  'import sys; from pathlib import Path; from booley.runtime.images.image_build_contracts import standard_substrate_contract; print(standard_substrate_contract(Path(sys.argv[1])))' \
  "$BOOLEY_ROOT")"
recipe_fingerprint() {
  PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -c \
    'import sys; from pathlib import Path; from booley.runtime.images.image_provenance import resolve_recipe_fingerprint; print(resolve_recipe_fingerprint((Path(sys.argv[1]),)))' "$1"
}
BASE_RECIPE="$(recipe_fingerprint "$SCRIPT_DIR/Dockerfile.base")"
STANDARD_RECIPE="$(recipe_fingerprint "$SCRIPT_DIR/Dockerfile.substrate")"
OVERLAY_RECIPE="$(recipe_fingerprint "$SCRIPT_DIR/Dockerfile.wheel")"
SOURCE_UPDATED_AT="$(git -C "$BOOLEY_ROOT" log -1 --format=%cI HEAD 2>/dev/null || true)"
BUILD_METADATA_ARGS=(
  --build-arg "BOOLEY_VERSION=$(cat "$BOOLEY_ROOT/VERSION")"
  --build-arg "BOOLEY_SOURCE_REVISION=${COMMIT:-unknown}"
  --build-arg "BOOLEY_SOURCE_UPDATED_AT=${SOURCE_UPDATED_AT:-unknown}"
  --build-arg "BOOLEY_PAYLOAD_FINGERPRINT=${WHEEL_SOURCE_FINGERPRINT:-unknown}"
  --build-arg "BOOLEY_WHEEL_SHA256=$WHEEL_SHA256"
)

BASE_CONTRACT="$($PYBUILD "$BOOLEY_ROOT/.github/scripts/docker_base_contract.py" \
  --repo "$BOOLEY_ROOT")"
SELECTION_FINGERPRINT="$(PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -c \
  'import sys; from booley.runtime.images.image_identity import logical_selection_fingerprint_for_chain as fingerprint; values=sys.argv[2:]; print(fingerprint(sys.argv[1], tuple(tuple(values[index:index+5]) for index in range(0, len(values), 5))))' \
  booley-sandbox \
  runtime-base "$BASE_CONTRACT" "$BASE_RECIPE" "" "" \
  standard-substrate "$STANDARD_INPUTS" "$STANDARD_RECIPE" "" "" \
  wheel-overlay "" "$OVERLAY_RECIPE" "$BASE_CONTRACT" "$STANDARD_INPUTS")"

run_docker_build() {
  local required_gib="$1"
  local image="$2"
  shift 2
  PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -m booley.runtime.images.docker_capacity \
    --required-gib "$required_gib" --image "$image"
  "$@"
}

echo ">>> Acquiring Bootstrap-owned EDA/runtime base..."
PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -m booley.runtime.images.host_base_acquisition \
  --repo "$BOOLEY_ROOT" "${BASE_REFRESH[@]}" --required-gib 10
RUNTIME_BASE_ID="$(docker image inspect booley-runtime-base:local --format '{{.Id}}')"
STANDARD_INPUT_HASH="$(PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -m booley.runtime.images.image_contract \
  --repo "$BOOLEY_ROOT" --layer standard-substrate --parent-id "$RUNTIME_BASE_ID")"

echo ">>> Building standard tool substrate..."
run_docker_build 10 booley-sandbox-standard-substrate:local docker build "$@" \
  --build-arg "BOOLEY_IMAGE_SCHEMA=1" \
  --build-arg "BOOLEY_IMAGE_INPUT_HASH=$STANDARD_INPUT_HASH" \
  --build-arg "BOOLEY_IMAGE_PARENT_ID=$RUNTIME_BASE_ID" \
  --label "io.booley.provenance.schema=3" \
  --label "io.booley.artifact.role=standard-substrate" \
  --label "io.booley.artifact.effective-inputs=$STANDARD_INPUTS" \
  --label "io.booley.build.recipe-fingerprint=$STANDARD_RECIPE" \
  --label "io.booley.build.parent-artifact-kind=local-image-id" \
  --label "io.booley.build.parent-artifact=$RUNTIME_BASE_ID" \
  --label "io.booley.build.origin=local" \
  --label "io.booley.image.schema=1" \
  --label "io.booley.image.input-hash=$STANDARD_INPUT_HASH" \
  --label "io.booley.image.parent-id=$RUNTIME_BASE_ID" \
  --build-context booley-runtime-base=docker-image://booley-runtime-base:local \
  -t booley-sandbox-standard-substrate:local \
  -f "$SCRIPT_DIR/Dockerfile.substrate" "$BOOLEY_ROOT"
STANDARD_ID="$(docker image inspect booley-sandbox-standard-substrate:local --format '{{.Id}}')"
OVERLAY_INPUT_HASH="$(PYTHONPATH="$BOOLEY_ROOT/src" "$PYBUILD" -P -m booley.runtime.images.image_contract \
  --repo "$BOOLEY_ROOT" --layer wheel-overlay --flavor standard --parent-id "$STANDARD_ID" \
  --wheel-source-fingerprint "$WHEEL_SOURCE_FINGERPRINT")"

echo ">>> Building booley-sandbox wheel overlay..."
run_docker_build 10 booley-sandbox docker build "${BUILD_METADATA_ARGS[@]}" "$@" \
  --build-arg "BOOLEY_WHEEL_SOURCE_FINGERPRINT=$WHEEL_SOURCE_FINGERPRINT" \
  --build-arg "BOOLEY_IMAGE_SCHEMA=1" \
  --build-arg "BOOLEY_IMAGE_INPUT_HASH=$OVERLAY_INPUT_HASH" \
  --build-arg "BOOLEY_IMAGE_PARENT_ID=$STANDARD_ID" \
  --label "io.booley.provenance.schema=3" \
  --label "io.booley.artifact.role=wheel-overlay" \
  --label "io.booley.artifact.effective-inputs=$WHEEL_SOURCE_FINGERPRINT" \
  --label "io.booley.wheel.source-fingerprint=$WHEEL_SOURCE_FINGERPRINT" \
  --label "io.booley.wheel.sha256=$WHEEL_SHA256" \
  --label "io.booley.runtime-base.contract=$BASE_CONTRACT" \
  --label "io.booley.standard-substrate.contract=$STANDARD_INPUTS" \
  --label "io.booley.build.recipe-fingerprint=$OVERLAY_RECIPE" \
  --label "io.booley.sandbox.selection-fingerprint=$SELECTION_FINGERPRINT" \
  --label "io.booley.build.parent-artifact-kind=local-image-id" \
  --label "io.booley.build.parent-artifact=$STANDARD_ID" \
  --label "io.booley.build.origin=local" \
  --label "io.booley.image.schema=1" \
  --label "io.booley.image.input-hash=$OVERLAY_INPUT_HASH" \
  --label "io.booley.image.parent-id=$STANDARD_ID" \
  --build-context booley-substrate=docker-image://booley-sandbox-standard-substrate:local \
  -t booley-sandbox -f "$SCRIPT_DIR/Dockerfile.wheel" "$BOOLEY_ROOT"
echo "✓ booley-sandbox image built successfully"
