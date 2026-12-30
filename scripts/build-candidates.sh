#!/usr/bin/env bash
set -Eeuo pipefail

POC_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AI_ROOT="${AI_ROOT:-$POC_ROOT/worktrees/ai}"
CORE_ROOT="${CORE_ROOT:-}"
RUN_EVIDENCE="${RUN_EVIDENCE:?RUN_EVIDENCE must name this run evidence directory}"
RUNTIME_IMAGE="${RUNTIME_IMAGE:-ubuntu@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09}"
OFF_IMAGE="${OFF_IMAGE:?set OFF_IMAGE to a unique local tag}"
ON_IMAGE="${ON_IMAGE:?set ON_IMAGE to a unique local tag}"

# Resolve the evidence path before deriving files from it or changing into the
# AI checkout. The EXIT trap restores the pinned lockfile from this directory.
case "$RUN_EVIDENCE" in
  /*) ;;
  *) RUN_EVIDENCE="$POC_ROOT/$RUN_EVIDENCE" ;;
esac

TARGET_DIR="${CARGO_TARGET_DIR:-$POC_ROOT/target}"
AI_LOCK="$AI_ROOT/Cargo.lock"
LOCK_BACKUP="$RUN_EVIDENCE/ai-Cargo.lock.original"
CONTEXT="$RUN_EVIDENCE/gateway-image-context"

mkdir -p "$RUN_EVIDENCE" "$TARGET_DIR" "$CONTEXT/feature-off" "$CONTEXT/feature-on"
cp "$AI_LOCK" "$LOCK_BACKUP"
LOCK_RESTORED=0

restore_lock() {
  if (( ! LOCK_RESTORED )); then
    cp "$LOCK_BACKUP" "$AI_LOCK"
    LOCK_RESTORED=1
  fi
}
trap restore_lock EXIT INT TERM

exec > >(tee -a "$RUN_EVIDENCE/build-candidates.log") 2>&1

AI_HEAD="$(git -C "$AI_ROOT" rev-parse HEAD)"
AI_DIFF_SHA="$(git -C "$AI_ROOT" diff --binary HEAD | sha256sum | awk '{print $1}')"
PROVENANCE_FILE="$RUN_EVIDENCE/source-provenance.json"
PROVENANCE_ARGS=(--lockfile "$AI_LOCK" --output "$PROVENANCE_FILE")
if [[ -n "$CORE_ROOT" ]]; then
  PROVENANCE_ARGS+=(
    --core-root "$CORE_ROOT"
    --git-config "$RUN_EVIDENCE/cargo-git-config"
    --source-mirror "$RUN_EVIDENCE/core-cargo-source.git"
  )
fi
python3 "$POC_ROOT/scripts/source_provenance.py" "${PROVENANCE_ARGS[@]}"
LOCKED_CORE_REVISION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["locked_core_revision"])' "$PROVENANCE_FILE")"
CORE_DIFF_SHA="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["core_diff_sha256"] or "not-checked")' "$PROVENANCE_FILE")"
LOCK_BEFORE_SHA="$(sha256sum "$AI_LOCK" | awk '{print $1}')"
echo "AI worktree=$AI_HEAD"
echo "Core locked revision=$LOCKED_CORE_REVISION"
echo "AI worktree diff SHA-256=$AI_DIFF_SHA"
echo "Core worktree diff SHA-256=$CORE_DIFF_SHA"
echo "AI Cargo.lock SHA-256 before=$LOCK_BEFORE_SHA"
echo "runtime base=$RUNTIME_IMAGE"
df -h "$POC_ROOT"
free -h

export CARGO_TARGET_DIR="$TARGET_DIR"
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-2}"
export CARGO_PROFILE_DEV_DEBUG=0
if [[ -n "$CORE_ROOT" ]]; then
  export GIT_CONFIG_GLOBAL="$RUN_EVIDENCE/cargo-git-config"
  export CARGO_NET_GIT_FETCH_WITH_CLI=true
  echo "Cargo Git source for the unpublished Core pin is local: $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["cargo_git_source_mirror"])' "$PROVENANCE_FILE")"
fi

cd "$AI_ROOT"

echo "checking the feature-off standard build"
cargo --locked check -p praxis-ai-proxy --no-default-features --features standard

echo "building the feature-off gateway binary"
cargo --locked build -p praxis-ai-proxy --no-default-features --features standard --bin praxis-ai
cp "$TARGET_DIR/debug/praxis-ai" "$CONTEXT/feature-off/praxis-ai"

echo "running AI token usage regression tests with Policy token accounting enabled"
cargo --locked test -p praxis-ai-filters --no-default-features --features full,policy-token-accounting token_usage::count::tests

echo "building the Policy token-accounting gateway binary"
cargo --locked build -p praxis-ai-proxy --no-default-features --features standard,policy-token-accounting --bin praxis-ai
cp "$TARGET_DIR/debug/praxis-ai" "$CONTEXT/feature-on/praxis-ai"

restore_lock
RESTORED_LOCK_SHA="$(sha256sum "$AI_LOCK" | cut -d' ' -f1)"
echo "AI Cargo.lock SHA-256 restored=$RESTORED_LOCK_SHA"

AI_REVISION="$(git -C "$AI_ROOT" rev-parse HEAD)"
CORE_REVISION="$LOCKED_CORE_REVISION"

for PROFILE in feature-off feature-on; do
  cp "$POC_ROOT/Containerfile.gateway" "$CONTEXT/$PROFILE/Containerfile"
done

echo "building source-matched feature-off image"
docker build --pull=false --file "$CONTEXT/feature-off/Containerfile" \
  --build-arg "RUNTIME_IMAGE=$RUNTIME_IMAGE" \
  --build-arg "AI_REVISION=$AI_REVISION" \
  --build-arg "AI_DIFF_SHA256=$AI_DIFF_SHA" \
  --build-arg "CORE_REVISION=$CORE_REVISION" \
  --build-arg "CORE_DIFF_SHA256=$CORE_DIFF_SHA" \
  --build-arg "BUILD_FEATURES=standard" \
  --tag "$OFF_IMAGE" "$CONTEXT/feature-off"

echo "building source-matched Policy accounting image"
docker build --pull=false --file "$CONTEXT/feature-on/Containerfile" \
  --build-arg "RUNTIME_IMAGE=$RUNTIME_IMAGE" \
  --build-arg "AI_REVISION=$AI_REVISION" \
  --build-arg "AI_DIFF_SHA256=$AI_DIFF_SHA" \
  --build-arg "CORE_REVISION=$CORE_REVISION" \
  --build-arg "CORE_DIFF_SHA256=$CORE_DIFF_SHA" \
  --build-arg "BUILD_FEATURES=standard,policy-token-accounting" \
  --tag "$ON_IMAGE" "$CONTEXT/feature-on"

for IMAGE in "$OFF_IMAGE" "$ON_IMAGE" "$RUNTIME_IMAGE"; do
  docker image inspect "$IMAGE" --format \
    'IMAGE={{.RepoTags}} ID={{.Id}} OS={{.Os}} ARCH={{.Architecture}} LABELS={{json .Config.Labels}}'
done | tee "$RUN_EVIDENCE/image-inventory.txt"

for IMAGE in "$OFF_IMAGE" "$ON_IMAGE"; do
  IMAGE_AI_REVISION="$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$IMAGE")"
  IMAGE_AI_DIFF="$(docker image inspect --format '{{ index .Config.Labels "org.praxis.source.ai-diff-sha256" }}' "$IMAGE")"
  IMAGE_CORE_REVISION="$(docker image inspect --format '{{ index .Config.Labels "org.praxis.source.core-revision" }}' "$IMAGE")"
  IMAGE_CORE_DIFF="$(docker image inspect --format '{{ index .Config.Labels "org.praxis.source.core-diff-sha256" }}' "$IMAGE")"
  printf 'IMAGE=%s AI_REVISION=%s AI_DIFF_SHA256=%s CORE_REVISION=%s CORE_DIFF_SHA256=%s\n' \
    "$IMAGE" "$IMAGE_AI_REVISION" "$IMAGE_AI_DIFF" "$IMAGE_CORE_REVISION" "$IMAGE_CORE_DIFF"
  if [[ "$IMAGE_AI_REVISION" != "$AI_REVISION" || "$IMAGE_AI_DIFF" != "$AI_DIFF_SHA" \
    || "$IMAGE_CORE_REVISION" != "$LOCKED_CORE_REVISION" || "$IMAGE_CORE_DIFF" != "$CORE_DIFF_SHA" ]]; then
    echo "source labels on $IMAGE do not match the verified source set" >&2
    exit 1
  fi
done | tee "$RUN_EVIDENCE/source-label-check.txt"

echo "candidate build and local image creation complete"
