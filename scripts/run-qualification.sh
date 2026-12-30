#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

POC_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_SUFFIX="$(openssl rand -hex 3)"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$-$RUN_SUFFIX"
EVIDENCE_DIR="$POC_ROOT/evidence/runs/standalone-gateway-$RUN_ID"
PRIVATE_DIR="$POC_ROOT/private/runs/$RUN_ID"
AUTH_DIR="$PRIVATE_DIR/auth"
TOKEN_DIR="$PRIVATE_DIR/tokens"
RECEIPTS_DIR="$EVIDENCE_DIR/receipts"
FIXTURE_IMAGE="praxis-poc/provider-fixture:$RUN_ID"
OFF_IMAGE="praxis-poc/gateway-feature-off:$RUN_ID"
ON_IMAGE="praxis-poc/gateway-policy-accounting:$RUN_ID"
RUNTIME_IMAGE="ubuntu@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09"
PROJECT=""
COMPOSE_STARTED=0
RUN_STATUS=0
CLEANUP_STATUS=0
PRIVATE_CLEANED=0
OFF_STATUS=0
ON_STATUS=0
PROFILE_READY=0

mkdir -p "$EVIDENCE_DIR" "$RECEIPTS_DIR" "$AUTH_DIR" "$TOKEN_DIR"
chmod 700 "$PRIVATE_DIR" "$AUTH_DIR" "$TOKEN_DIR"
exec > >(tee -a "$EVIDENCE_DIR/run.log") 2>&1

cleanup_active_project() {
  local current_project="$PROJECT"
  [[ -n "$current_project" ]] || return 0
  local compose=(docker compose --project-name "$current_project" --file "$POC_ROOT/compose.yaml")
  local ownership_ok=1
  local container_id network_id owner run_label
  local containers="$(docker ps -aq --filter "label=com.docker.compose.project=$current_project")"
  : >"$EVIDENCE_DIR/runtime-inventory-before-cleanup-$current_project.txt"
  for container_id in $containers; do
    docker inspect --type container "$container_id" \
      --format 'name={{.Name}} image={{.Config.Image}} image_id={{.Image}} state={{.State.Status}} owner={{index .Config.Labels "org.praxis.poc.owner"}} run={{index .Config.Labels "org.praxis.poc.run"}}' \
      >>"$EVIDENCE_DIR/runtime-inventory-before-cleanup-$current_project.txt" 2>&1 || true
    owner="$(docker inspect --format '{{ index .Config.Labels "org.praxis.poc.owner" }}' "$container_id" 2>/dev/null || true)"
    run_label="$(docker inspect --format '{{ index .Config.Labels "org.praxis.poc.run" }}' "$container_id" 2>/dev/null || true)"
    if [[ "$owner" != "standalone-gateway" || "$run_label" != "$RUN_ID" ]]; then
      echo "cleanup refused: container $container_id lacks this run's ownership labels" >&2
      ownership_ok=0
      break
    fi
  done
  local networks="$(docker network ls -q --filter "label=com.docker.compose.project=$current_project")"
  for network_id in $networks; do
    owner="$(docker network inspect --format '{{ index .Labels "org.praxis.poc.owner" }}' "$network_id" 2>/dev/null || true)"
    run_label="$(docker network inspect --format '{{ index .Labels "org.praxis.poc.run" }}' "$network_id" 2>/dev/null || true)"
    if [[ "$owner" != "standalone-gateway" || "$run_label" != "$RUN_ID" ]]; then
      echo "cleanup refused: network $network_id lacks this run's ownership labels" >&2
      ownership_ok=0
      break
    fi
  done
  if (( ownership_ok )); then
    docker compose --project-name "$current_project" --file "$POC_ROOT/compose.yaml" \
      logs --no-color --timestamps 2>&1 \
      | python3 "$POC_ROOT/scripts/redact_logs.py" >"$EVIDENCE_DIR/container-logs-before-cleanup-$current_project.redacted.txt" || true
    "${compose[@]}" down --remove-orphans || CLEANUP_STATUS=1
    containers="$(docker ps -aq --filter "label=com.docker.compose.project=$current_project")"
    networks="$(docker network ls -q --filter "label=com.docker.compose.project=$current_project")"
    if [[ -n "$containers" || -n "$networks" ]]; then
      echo "cleanup verification failed for $current_project" >&2
      CLEANUP_STATUS=1
    fi
  else
    echo "owned resources left for manual review: $current_project" >&2
    CLEANUP_STATUS=1
  fi
  PROJECT=""
  COMPOSE_STARTED=0
}

cleanup_private_run() {
  if (( PRIVATE_CLEANED )); then return 0; fi
  if ! python3 - "$POC_ROOT" "$PRIVATE_DIR" <<'PY'
from pathlib import Path
import shutil
import sys

root = Path(sys.argv[1]).resolve()
target = Path(sys.argv[2])
expected_parent = (root / "private" / "runs").resolve()
if target.is_symlink() or target.parent.resolve() != expected_parent:
    raise SystemExit("refusing to remove private data outside this task-owned run directory")
if target.exists():
    shutil.rmtree(target)
PY
  then
    echo "refusing to remove unexpected private path" >&2
    return 1
  fi
  PRIVATE_CLEANED=1
}

cleanup() {
  RUN_STATUS=$?
  trap - EXIT INT TERM
  if (( COMPOSE_STARTED )); then
    cleanup_active_project
  fi
  if (( CLEANUP_STATUS == 0 )); then
    cleanup_private_run || CLEANUP_STATUS=1
  else
    echo "private task credentials preserved because resource cleanup needs review" >&2
  fi
  if (( CLEANUP_STATUS != 0 || ! PRIVATE_CLEANED )); then RUN_STATUS=1; fi
  echo "evidence=$EVIDENCE_DIR"
  echo "run-owned resources and private credentials cleaned=$(( CLEANUP_STATUS == 0 && PRIVATE_CLEANED ))"
  exit "$RUN_STATUS"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "run=$RUN_ID"
echo "evidence=$EVIDENCE_DIR"
echo "feature-off image=$OFF_IMAGE"
echo "feature-on image=$ON_IMAGE"
echo "fixture image=$FIXTURE_IMAGE"
echo "runtime base=$RUNTIME_IMAGE"
df -h "$POC_ROOT" | tee "$EVIDENCE_DIR/disk-before.txt"
free -h | tee "$EVIDENCE_DIR/memory-before.txt"
CPU_COUNT="$(nproc)"
LOAD_AVERAGE="$(awk '{print $1, $2, $3}' /proc/loadavg)"
printf 'online CPUs=%s\nload average (1/5/15 min)=%s\n' "$CPU_COUNT" "$LOAD_AVERAGE" \
  | tee "$EVIDENCE_DIR/cpu-before.txt"
docker info --format 'Docker={{.ServerVersion}} Driver={{.Driver}}' | tee "$EVIDENCE_DIR/docker.txt"
docker image inspect "$RUNTIME_IMAGE" --format 'runtime-base-ID={{.Id}} OS={{.Os}} ARCH={{.Architecture}}' \
  | tee "$EVIDENCE_DIR/runtime-base.txt"

unset FIXTURE_TLS_PORT OPENAI_TLS_DIR ANTHROPIC_TLS_DIR
OPERATOR_CONFIG="$POC_ROOT/config/operator.yaml"
if [[ "${POC_VERIFY_UPSTREAM_TLS:-0}" == 1 ]]; then
  TLS_DIR="$PRIVATE_DIR/tls"
  bash "$POC_ROOT/scripts/setup-tls-fixtures.sh" "$TLS_DIR" "$OPERATOR_CONFIG"
  export OPENAI_TLS_DIR="$TLS_DIR/openai" ANTHROPIC_TLS_DIR="$TLS_DIR/anthropic" FIXTURE_TLS_PORT=18443
  OPERATOR_CONFIG="$TLS_DIR/operator.yaml"
fi
export OPERATOR_CONFIG
python3 "$POC_ROOT/scripts/render_config.py" --operator-config "$OPERATOR_CONFIG"   --output-dir "$EVIDENCE_DIR/generated-feature-on" | tee "$EVIDENCE_DIR/render-feature-on.txt"
python3 "$POC_ROOT/scripts/render_config.py" --operator-config "$OPERATOR_CONFIG" --without-token-accounting   --output-dir "$EVIDENCE_DIR/generated-feature-off" | tee "$EVIDENCE_DIR/render-feature-off.txt"
if [[ -n "${FIXTURE_TLS_PORT:-}" ]]; then
  for profile in feature-on feature-off; do
    mkdir -p "$EVIDENCE_DIR/generated-$profile/tls"
    cp "$TLS_DIR/gateway-ca/"*.pem "$EVIDENCE_DIR/generated-$profile/tls/"
  done
fi
cp "$OPERATOR_CONFIG" "$EVIDENCE_DIR/operator-config.yaml"
python3 - "$EVIDENCE_DIR" <<'PY'
import hashlib
import json
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
result = {}
for profile in ("generated-feature-off", "generated-feature-on"):
    result[profile] = {
        name: hashlib.sha256((root / profile / name).read_bytes()).hexdigest()
        for name in ("gateway.yaml", "policy.yaml")
    }
(root / "rendered-config-digests.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
PY

subjects=(alice bob charlie dana usage_json usage_sse usage_missing usage_zero usage_missing_sse usage_zero_sse quota_race partial_stream sdk_stream partial_json_input partial_json_output usage_input_only_sse usage_output_only_sse usage_overflow_json usage_overflow_sse partial_sse_compare transport_unknown disabled)
if [[ -n "${FIXTURE_TLS_PORT:-}" ]]; then subjects+=(tls_probe); fi
for subject in "${subjects[@]}"; do
  python3 "$POC_ROOT/scripts/keys.py" --operator-config "$OPERATOR_CONFIG" \
    --store "$AUTH_DIR/keys.yaml" create "$subject" --out "$TOKEN_DIR/$subject.token"
done

export OPENAI_UPSTREAM_KEY="pxg-fixture-openai-$(openssl rand -hex 24)"
export ANTHROPIC_UPSTREAM_KEY="pxg-fixture-anthropic-$(openssl rand -hex 24)"
export FIXTURE_CONTROL_TOKEN="$(openssl rand -hex 32)"
export TOKEN_DIR AUTH_DIR

docker build --pull=false --file "$POC_ROOT/fixtures/Containerfile" \
  --tag "$FIXTURE_IMAGE" "$POC_ROOT"

SDK_VENV="$PRIVATE_DIR/sdk-venv"
python3 -m venv "$SDK_VENV"
"$SDK_VENV/bin/python" -m pip install --disable-pip-version-check --requirement "$POC_ROOT/requirements-sdk.txt"
"$SDK_VENV/bin/python" -m pip freeze | tee "$EVIDENCE_DIR/sdk-dependencies.txt"
export SDK_PYTHON="$SDK_VENV/bin/python"

RUN_EVIDENCE="$EVIDENCE_DIR/candidate-build"
export RUN_EVIDENCE OFF_IMAGE ON_IMAGE RUNTIME_IMAGE
bash "$POC_ROOT/scripts/build-candidates.sh"

run_profile() {
  local profile="$1" image="$2" config_dir="$3" mode="$4"
  local profile_result=0 sdk_result=0
  PROFILE_READY=0
  PROJECT="poc-luna-${RUN_ID,,}-${profile}"
  export RUN_ID PROJECT COMPOSE_PROJECT_NAME="$PROJECT" GATEWAY_IMAGE="$image" GATEWAY_CONFIG_DIR="$config_dir"
  export FIXTURE_IMAGE RECEIPTS_DIR PUID="$(id -u)" PGID="$(id -g)"
  local selected_ports gateway_port metrics_port openai_control_port anthropic_control_port selected_port
  if ! selected_ports="$(python3 - <<'PY'
import socket

sockets = []
try:
    for _ in range(4):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sockets.append(sock)
    print(" ".join(str(sock.getsockname()[1]) for sock in sockets))
finally:
    for sock in sockets:
        sock.close()
PY
)"; then
    echo "failed to select free loopback ports for $profile" >&2
    return 1
  fi
  read -r gateway_port metrics_port openai_control_port anthropic_control_port <<<"$selected_ports"
  for selected_port in "$gateway_port" "$metrics_port" "$openai_control_port" "$anthropic_control_port"; do
    if [[ ! "$selected_port" =~ ^[1-9][0-9]{0,4}$ ]] || ((10#$selected_port > 65535)); then
      echo "invalid selected loopback port: $selected_port" >&2
      return 1
    fi
  done
  export GATEWAY_HOST_PORT="$gateway_port"
  export GATEWAY_METRICS_HOST_PORT="$metrics_port"
  export OPENAI_CONTROL_HOST_PORT="$openai_control_port"
  export ANTHROPIC_CONTROL_HOST_PORT="$anthropic_control_port"
  local compose=(docker compose --project-name "$PROJECT" --file "$POC_ROOT/compose.yaml")
  "${compose[@]}" config --quiet || return 1
  COMPOSE_STARTED=1
  "${compose[@]}" up -d --wait --wait-timeout 45 || return 1
  python3 "$POC_ROOT/scripts/runtime_images.py" \
    --project "$PROJECT" --run-id "$RUN_ID" \
    --gateway-image "$image" --fixture-image "$FIXTURE_IMAGE" \
    --output "$EVIDENCE_DIR/runtime-image-check-$profile.json" || return 1

  export OPENAI_URL="http://127.0.0.1:$gateway_port/v1/chat/completions"
  export ANTHROPIC_URL="http://127.0.0.1:$gateway_port/v1/messages"
  export METRICS_URL="http://127.0.0.1:$metrics_port/metrics"
  export OPENAI_CONTROL_URL="http://127.0.0.1:$openai_control_port"
  export ANTHROPIC_CONTROL_URL="http://127.0.0.1:$anthropic_control_port"
  export EVIDENCE_DIR

  printf 'gateway=127.0.0.1:%s\nmetrics=127.0.0.1:%s\nopenai_control=127.0.0.1:%s\nanthropic_control=127.0.0.1:%s\n' \
    "$gateway_port" "$metrics_port" "$openai_control_port" "$anthropic_control_port" \
    | tee "$EVIDENCE_DIR/ports-$profile.txt"

  docker inspect --type container $(docker ps -q --filter "label=com.docker.compose.project=$PROJECT") \
    --format 'name={{.Name}} ports={{json .NetworkSettings.Ports}} owner={{index .Config.Labels "org.praxis.poc.owner"}} run={{index .Config.Labels "org.praxis.poc.run"}}' \
    | tee "$EVIDENCE_DIR/published-ports-$profile.txt" || return 1

  local ready=0 code=000
  for _ in $(seq 1 45); do
    code="$(curl --silent --show-error --max-time 2 --output /dev/null --write-out '%{http_code}' \
      -H 'Content-Type: application/json' -H 'Authorization: Bearer invalid.readiness.probe' \
      -d '{"model":"chat-small","messages":[{"role":"user","content":"synthetic readiness"}],"max_tokens":8}' \
      "$OPENAI_URL" 2>/dev/null || true)"
    if [[ "$code" == 401 || "$code" == 403 ]]; then ready=1; break; fi
    sleep 1
  done
  if (( ! ready )); then
    echo "gateway did not become ready; last status=$code" >&2
    return 1
  fi
  PROFILE_READY=1
  echo "$profile gateway accepted listener traffic and rejected unauthenticated readiness probe with HTTP $code"
  docker inspect --type container $(docker ps -q --filter "label=com.docker.compose.project=$PROJECT") \
    --format 'name={{.Name}} image={{.Config.Image}} image_id={{.Image}} state={{.State.Status}} owner={{index .Config.Labels "org.praxis.poc.owner"}} run={{index .Config.Labels "org.praxis.poc.run"}}' \
    | tee "$EVIDENCE_DIR/runtime-inventory-$profile.txt" || return 1

  # Run standard-client checks before the gateway suite rotates and revokes
  # Alice's credential. The SDK cases use the same issued Alice/Bob keys as
  # the request tests.
  "$SDK_PYTHON" "$POC_ROOT/scripts/qualify_sdk.py" --mode "$mode" || sdk_result=$?
  python3 "$POC_ROOT/scripts/qualify_gateway.py" --mode "$mode" || profile_result=$?
  if (( sdk_result != 0 )); then profile_result=1; fi

  "${compose[@]}" logs --no-color --timestamps 2>&1 \
    | python3 "$POC_ROOT/scripts/redact_logs.py" >"$EVIDENCE_DIR/container-logs-$profile.redacted.txt" || true
  printf '%s\n' "$profile_result" >"$EVIDENCE_DIR/status-$profile.txt"
  return "$profile_result"
}

mkdir -p "$EVIDENCE_DIR/generated-feature-off" "$EVIDENCE_DIR/generated-feature-on"
set +e
run_profile feature-off "$OFF_IMAGE" "$EVIDENCE_DIR/generated-feature-off" feature-off
OFF_STATUS=$?
set -e
cleanup_active_project

set +e
run_profile feature-on "$ON_IMAGE" "$EVIDENCE_DIR/generated-feature-on" feature-on
ON_STATUS=$?
set -e

if (( COMPOSE_STARTED && PROFILE_READY )); then
  compose=(docker compose --project-name "$PROJECT" --file "$POC_ROOT/compose.yaml")
  pre_restart_status=0
  python3 "$POC_ROOT/scripts/qualify_gateway.py" --mode before-restart || pre_restart_status=$?
  printf '%s\n' "$pre_restart_status" >"$EVIDENCE_DIR/status-before-restart.txt"
  (( pre_restart_status == 0 )) || ON_STATUS=1
  "${compose[@]}" restart gateway
  sleep 2
  restart_status=0
  python3 "$POC_ROOT/scripts/runtime_images.py" \
    --project "$PROJECT" --run-id "$RUN_ID" \
    --gateway-image "$ON_IMAGE" --fixture-image "$FIXTURE_IMAGE" \
    --output "$EVIDENCE_DIR/runtime-image-check-after-restart.json" || restart_status=1
  python3 "$POC_ROOT/scripts/qualify_gateway.py" --mode after-restart || restart_status=$?
  printf '%s\n' "$restart_status" >"$EVIDENCE_DIR/status-after-restart.txt"
  "${compose[@]}" logs --no-color --timestamps 2>&1 \
    | python3 "$POC_ROOT/scripts/redact_logs.py" >"$EVIDENCE_DIR/container-logs-after-restart.redacted.txt" || true
  (( restart_status == 0 )) || ON_STATUS=1
elif (( COMPOSE_STARTED )); then
  echo "skipping feature-on restart checks because the gateway never passed readiness" \
    | tee "$EVIDENCE_DIR/restart-checks-skipped.txt"
fi
cleanup_active_project
if (( CLEANUP_STATUS == 0 )); then
  cleanup_private_run || CLEANUP_STATUS=1
fi

python3 - "$EVIDENCE_DIR" "$OFF_STATUS" "$ON_STATUS" "$RUN_ID" "$CLEANUP_STATUS" "$PRIVATE_CLEANED" <<'PY'
import hashlib
import json
import subprocess
import sys
from pathlib import Path

evidence = Path(sys.argv[1])
result = {
    "run_id": sys.argv[4],
    "feature_off_exit": int(sys.argv[2]),
    "feature_on_exit": int(sys.argv[3]),
    "cleanup_verified": int(sys.argv[5]) == 0 and int(sys.argv[6]) == 1,
    "upstream_transport": "https" if (evidence / "generated-feature-on/tls/trusted.pem").exists() else "http",
    "images": {},
    "image_ids": {},
    "runtime_images": {},
    "runtime_images_verified": False,
    "cases": {},
}
run_log = (evidence / "run.log").read_text(encoding="utf-8")
for key, marker in (
    ("feature_off", "feature-off image="),
    ("feature_on", "feature-on image="),
    ("fixture", "fixture image="),
    ("runtime_base", "runtime base="),
):
    result["images"][key] = next(
        (line.removeprefix(marker) for line in run_log.splitlines() if line.startswith(marker)),
        None,
    )
for key in ("feature_off", "feature_on", "fixture"):
    tag = result["images"].get(key)
    if tag:
        inspected = subprocess.run(
            ["docker", "image", "inspect", tag, "--format", "{{.Id}}"],
            check=True,
            capture_output=True,
            text=True,
        )
        result["image_ids"][key] = inspected.stdout.strip()
for profile in ("feature-off", "feature-on"):
    path = evidence / f"runtime-image-check-{profile}.json"
    if path.exists():
        result["runtime_images"][profile] = json.loads(path.read_text(encoding="utf-8"))
restart_images = evidence / "runtime-image-check-after-restart.json"
if restart_images.exists():
    result["runtime_images"]["after-restart"] = json.loads(
        restart_images.read_text(encoding="utf-8")
    )
result["runtime_images_verified"] = bool(
    result["runtime_images"].get("feature-off", {}).get("verified")
    and result["runtime_images"].get("feature-on", {}).get("verified")
    and result["runtime_images"].get("after-restart", {}).get("verified")
)
result["rendered_config_sha256"] = json.loads(
    (evidence / "rendered-config-digests.json").read_text(encoding="utf-8")
)
result["operator_config_sha256"] = hashlib.sha256(
    (evidence / "operator-config.yaml").read_bytes()
).hexdigest()
for mode in ("feature-off", "feature-on", "before-restart", "after-restart"):
    path = evidence / f"acceptance-{mode}.json"
    if path.exists():
        summary = json.loads(path.read_text(encoding="utf-8"))
        result["cases"][mode] = {
            "passed": sum(item["status"] == "pass" for item in summary["cases"]),
            "failed": [item["name"] for item in summary["cases"] if item["status"] != "pass"],
        }
(evidence / "qualification-summary.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
if not result["runtime_images_verified"]:
    print("runtime image identity checks were missing or failed", file=sys.stderr)
    raise SystemExit(1)
PY

if (( OFF_STATUS != 0 || ON_STATUS != 0 || CLEANUP_STATUS != 0 || ! PRIVATE_CLEANED )); then
  echo "qualification failed; preserved evidence=$EVIDENCE_DIR" >&2
  exit 1
fi
echo "feature-off, feature-on, metering, key lifecycle, and restart checks passed"
echo "qualification evidence=$EVIDENCE_DIR"
