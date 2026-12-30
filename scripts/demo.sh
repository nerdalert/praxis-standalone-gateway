#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

POC_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ACTION="$1"
QUALIFICATION_ID=""
if (( $# > 1 )); then QUALIFICATION_ID="$2"; fi
ACTIVE_FILE="$POC_ROOT/private/demo/active.env"
RUN_ID=""
DEMO_PRIVATE=""
START_FINISHED=0

usage() {
  cat <<'EOF'
Usage: bash scripts/demo.sh {start [QUALIFICATION_RUN_ID]|walkthrough|status|stop}

start reuses the feature-on and fixture images from the latest successful local
qualification. Use a run ID to select a specific successful qualification.
EOF
}

if [[ "$ACTION" != start && "$ACTION" != reset && "$ACTION" != walkthrough && "$ACTION" != status && "$ACTION" != stop ]]; then
  usage >&2
  exit 2
fi

load_active() {
  if [[ ! -f "$ACTIVE_FILE" || -L "$ACTIVE_FILE" ]]; then
    echo "no active demo state at $ACTIVE_FILE" >&2
    return 1
  fi
  # This file is private and written only by this script using restricted values.
  unset FIXTURE_TLS_PORT OPENAI_TLS_DIR ANTHROPIC_TLS_DIR
  # shellcheck disable=SC1090
  source "$ACTIVE_FILE"
  export RUN_ID PROJECT GATEWAY_IMAGE FIXTURE_IMAGE GATEWAY_CONFIG_DIR AUTH_DIR TOKEN_DIR RECEIPTS_DIR
  export GATEWAY_HOST_PORT GATEWAY_METRICS_HOST_PORT OPENAI_CONTROL_HOST_PORT ANTHROPIC_CONTROL_HOST_PORT
  export OPENAI_UPSTREAM_KEY ANTHROPIC_UPSTREAM_KEY FIXTURE_CONTROL_TOKEN PUID PGID OPERATOR_CONFIG
  export EXPECTED_GATEWAY_IMAGE_ID EXPECTED_FIXTURE_IMAGE_ID
  export FIXTURE_TLS_PORT="${FIXTURE_TLS_PORT:-}" OPENAI_TLS_DIR="${OPENAI_TLS_DIR:-}" ANTHROPIC_TLS_DIR="${ANTHROPIC_TLS_DIR:-}"
  export OPENAI_URL="http://127.0.0.1:$GATEWAY_HOST_PORT/v1/chat/completions"
  export ANTHROPIC_URL="http://127.0.0.1:$GATEWAY_HOST_PORT/v1/messages"
  export METRICS_URL="http://127.0.0.1:$GATEWAY_METRICS_HOST_PORT/metrics"
  export OPENAI_CONTROL_URL="http://127.0.0.1:$OPENAI_CONTROL_HOST_PORT"
  export ANTHROPIC_CONTROL_URL="http://127.0.0.1:$ANTHROPIC_CONTROL_HOST_PORT"
  export EVIDENCE_DIR
  DEMO_PRIVATE="$POC_ROOT/private/demo/$RUN_ID"
}

compose() {
  docker compose --env-file "$ACTIVE_FILE" --project-name "$PROJECT" --file "$POC_ROOT/compose.yaml" "$@"
}

finish_start() {
  local status=$?
  trap - EXIT INT TERM
  if [[ "$ACTION" == start && "$START_FINISHED" != 1 && -n "$DEMO_PRIVATE" ]]; then
    set +e
    if [[ -f "$ACTIVE_FILE" ]]; then
      load_active
      capture_and_cleanup
    else
      python3 - "$POC_ROOT" "$DEMO_PRIVATE" <<'PY'
from pathlib import Path
import shutil
import sys

root = Path(sys.argv[1]).resolve()
target = Path(sys.argv[2])
expected = (root / "private" / "demo").resolve()
if target.is_symlink() or target.parent.resolve() != expected:
    raise SystemExit("refusing to remove partial demo state outside this task-owned directory")
if target.exists():
    shutil.rmtree(target)
PY
    fi
  fi
  exit "$status"
}
trap finish_start EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

capture_and_cleanup() {
  local ids networks resource owner run_label ownership_ok=1
  ids="$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
  : >"$EVIDENCE_DIR/runtime-inventory-before-stop.txt"
  for resource in $ids; do
    docker inspect --type container "$resource" \
      --format 'name={{.Name}} image={{.Config.Image}} image_id={{.Image}} state={{.State.Status}} owner={{index .Config.Labels "org.praxis.poc.owner"}} run={{index .Config.Labels "org.praxis.poc.run"}}' \
      >>"$EVIDENCE_DIR/runtime-inventory-before-stop.txt" 2>&1 || true
    owner="$(docker inspect --format '{{ index .Config.Labels "org.praxis.poc.owner" }}' "$resource" 2>/dev/null || true)"
    run_label="$(docker inspect --format '{{ index .Config.Labels "org.praxis.poc.run" }}' "$resource" 2>/dev/null || true)"
    if [[ "$owner" != standalone-gateway || "$run_label" != "$RUN_ID" ]]; then
      echo "refusing to remove container $resource with mismatched ownership labels" >&2
      ownership_ok=0
    fi
  done
  networks="$(docker network ls -q --filter "label=com.docker.compose.project=$PROJECT")"
  for resource in $networks; do
    owner="$(docker network inspect --format '{{ index .Labels "org.praxis.poc.owner" }}' "$resource" 2>/dev/null || true)"
    run_label="$(docker network inspect --format '{{ index .Labels "org.praxis.poc.run" }}' "$resource" 2>/dev/null || true)"
    if [[ "$owner" != standalone-gateway || "$run_label" != "$RUN_ID" ]]; then
      echo "refusing to remove network $resource with mismatched ownership labels" >&2
      ownership_ok=0
    fi
  done
  if (( ! ownership_ok )); then
    echo "task resources and private state preserved for manual review" >&2
    return 1
  fi
  compose logs --no-color --timestamps 2>&1 \
    | python3 "$POC_ROOT/scripts/redact_logs.py" >"$EVIDENCE_DIR/container-logs.redacted.txt" || true
  compose down --remove-orphans
  ids="$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
  networks="$(docker network ls -q --filter "label=com.docker.compose.project=$PROJECT")"
  if [[ -n "$ids" || -n "$networks" ]]; then
    echo "cleanup verification failed; resources remain for $PROJECT" >&2
    return 1
  fi
  python3 - "$POC_ROOT" "$DEMO_PRIVATE" <<'PY'
from pathlib import Path
import shutil
import sys

root = Path(sys.argv[1]).resolve()
target = Path(sys.argv[2])
expected = (root / "private" / "demo").resolve()
if target.is_symlink() or target.parent.resolve() != expected:
    raise SystemExit("refusing to remove demo state outside this task-owned run directory")
if target.exists():
    shutil.rmtree(target)
PY
  rm -f -- "$ACTIVE_FILE"
  printf '{"run_id":"%s","cleanup_verified":true}\n' "$RUN_ID" >"$EVIDENCE_DIR/cleanup.json"
  echo "demo resources and private credentials cleaned; evidence preserved at $EVIDENCE_DIR"
}

if [[ "$ACTION" == start ]]; then
  if [[ -e "$ACTIVE_FILE" ]]; then
    echo "a demo state already exists; run 'bash scripts/demo.sh status' or stop it first" >&2
    exit 1
  fi

  QUALIFIED_IMAGES="$(python3 - "$POC_ROOT" "$QUALIFICATION_ID" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
requested = sys.argv[2]
runs = root / "evidence" / "runs"
candidates = sorted(runs.glob("standalone-gateway-*/qualification-summary.json"), key=lambda item: item.stat().st_mtime, reverse=True)
for path in candidates:
    summary = json.loads(path.read_text(encoding="utf-8"))
    if requested and summary.get("run_id") != requested:
        continue
    if summary.get("feature_off_exit") != 0 or summary.get("feature_on_exit") != 0 or not summary.get("cleanup_verified"):
        continue
    images = summary.get("images", {})
    image_ids = summary.get("image_ids", {})
    if (
        images.get("feature_on")
        and images.get("fixture")
        and image_ids.get("feature_on")
        and image_ids.get("fixture")
        and summary.get("runtime_images_verified") is True
        and (path.parent / "operator-config.yaml").is_file()
        and (path.parent / "rendered-config-digests.json").is_file()
    ):
        print(images["feature_on"])
        print(images["fixture"])
        print(summary["run_id"])
        print(image_ids["feature_on"])
        print(image_ids["fixture"])
        print(path.parent)
        print(summary.get("upstream_transport", "http"))
        break
else:
    raise SystemExit("no successful local qualification with recorded image tags was found")
PY
)"
  GATEWAY_IMAGE="$(printf '%s\n' "$QUALIFIED_IMAGES" | sed -n '1p')"
  FIXTURE_IMAGE="$(printf '%s\n' "$QUALIFIED_IMAGES" | sed -n '2p')"
  QUALIFICATION_RUN="$(printf '%s\n' "$QUALIFIED_IMAGES" | sed -n '3p')"
  EXPECTED_GATEWAY_IMAGE_ID="$(printf '%s\n' "$QUALIFIED_IMAGES" | sed -n '4p')"
  EXPECTED_FIXTURE_IMAGE_ID="$(printf '%s\n' "$QUALIFIED_IMAGES" | sed -n '5p')"
  QUALIFICATION_DIR="$(printf '%s\n' "$QUALIFIED_IMAGES" | sed -n '6p')"
  IMAGE_ROW_COUNT="$(printf '%s\n' "$QUALIFIED_IMAGES" | wc -l)"
  UPSTREAM_TRANSPORT="$(printf '%s\n' "$QUALIFIED_IMAGES" | sed -n '7p')"
  if [[ "$IMAGE_ROW_COUNT" != 7 || ! "$UPSTREAM_TRANSPORT" =~ ^https?$ ]]; then
    echo "qualified image selection was malformed" >&2
    exit 1
  fi
  ACTUAL_GATEWAY_IMAGE_ID="$(docker image inspect "$GATEWAY_IMAGE" --format '{{.Id}}')"
  ACTUAL_FIXTURE_IMAGE_ID="$(docker image inspect "$FIXTURE_IMAGE" --format '{{.Id}}')"
  if [[ "$ACTUAL_GATEWAY_IMAGE_ID" != "$EXPECTED_GATEWAY_IMAGE_ID" || "$ACTUAL_FIXTURE_IMAGE_ID" != "$EXPECTED_FIXTURE_IMAGE_ID" ]]; then
    echo "cached image tags no longer match the selected qualification's immutable image IDs" >&2
    exit 1
  fi

  RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$-$(openssl rand -hex 3)"
  PROJECT="poc-luna-demo-$(printf '%s' "$RUN_ID" | tr '[:upper:]' '[:lower:]')"
  DEMO_PRIVATE="$POC_ROOT/private/demo/$RUN_ID"
  EVIDENCE_DIR="$POC_ROOT/evidence/demo/$RUN_ID"
  GATEWAY_CONFIG_DIR="$DEMO_PRIVATE/config"
  AUTH_DIR="$DEMO_PRIVATE/auth"
  TOKEN_DIR="$DEMO_PRIVATE/tokens"
  RECEIPTS_DIR="$EVIDENCE_DIR/receipts"
  OPERATOR_CONFIG="$QUALIFICATION_DIR/operator-config.yaml"
  QUALIFIED_GATEWAY_IMAGE_ID="$EXPECTED_GATEWAY_IMAGE_ID"
  QUALIFIED_FIXTURE_IMAGE_ID="$EXPECTED_FIXTURE_IMAGE_ID"
  PUID="$(id -u)"
  PGID="$(id -g)"
  mkdir -p "$GATEWAY_CONFIG_DIR" "$AUTH_DIR" "$TOKEN_DIR" "$RECEIPTS_DIR"
  chmod 700 "$POC_ROOT/private/demo" "$DEMO_PRIVATE" "$AUTH_DIR" "$TOKEN_DIR"
  cp "$QUALIFICATION_DIR/generated-feature-on/gateway.yaml" "$GATEWAY_CONFIG_DIR/gateway.yaml"
  cp "$QUALIFICATION_DIR/generated-feature-on/policy.yaml" "$GATEWAY_CONFIG_DIR/policy.yaml"
  python3 - "$QUALIFICATION_DIR" "$GATEWAY_CONFIG_DIR" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

qualified = Path(sys.argv[1])
copied = Path(sys.argv[2])
summary_path = qualified / "qualification-summary.json"
summary = json.loads(summary_path.read_text(encoding="utf-8"))
digests = summary["rendered_config_sha256"]["generated-feature-on"]
for name in ("gateway.yaml", "policy.yaml"):
    actual = hashlib.sha256((copied / name).read_bytes()).hexdigest()
    if actual != digests[name]:
        raise SystemExit(f"copied qualified config digest mismatch for {name}")
operator_digest = hashlib.sha256((qualified / "operator-config.yaml").read_bytes()).hexdigest()
if operator_digest != summary["operator_config_sha256"]:
    raise SystemExit("operator config snapshot does not match the selected qualification")
PY
  FIXTURE_TLS_PORT=""
  OPENAI_TLS_DIR=""
  ANTHROPIC_TLS_DIR=""
  if [[ "$UPSTREAM_TRANSPORT" == https ]]; then
    TLS_DIR="$DEMO_PRIVATE/tls"
    bash "$POC_ROOT/scripts/setup-tls-fixtures.sh" "$TLS_DIR"
    cp -r "$TLS_DIR/gateway-ca" "$GATEWAY_CONFIG_DIR/tls"
    FIXTURE_TLS_PORT=18443
    OPENAI_TLS_DIR="$TLS_DIR/openai"
    ANTHROPIC_TLS_DIR="$TLS_DIR/anthropic"
  fi
  for subject in alice bob charlie dana; do
    python3 "$POC_ROOT/scripts/keys.py" --operator-config "$OPERATOR_CONFIG" \
      --store "$AUTH_DIR/keys.yaml" create "$subject" --out "$TOKEN_DIR/$subject.token"
  done
  read -r GATEWAY_HOST_PORT GATEWAY_METRICS_HOST_PORT OPENAI_CONTROL_HOST_PORT ANTHROPIC_CONTROL_HOST_PORT \
    <<<"$(python3 - <<'PY'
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
)"
  OPENAI_UPSTREAM_KEY="pxg-demo-openai-$(openssl rand -hex 24)"
  ANTHROPIC_UPSTREAM_KEY="pxg-demo-anthropic-$(openssl rand -hex 24)"
  FIXTURE_CONTROL_TOKEN="$(openssl rand -hex 32)"
  cat >"$ACTIVE_FILE" <<EOF
RUN_ID=$RUN_ID
PROJECT=$PROJECT
GATEWAY_IMAGE=$GATEWAY_IMAGE
FIXTURE_IMAGE=$FIXTURE_IMAGE
GATEWAY_CONFIG_DIR=$GATEWAY_CONFIG_DIR
AUTH_DIR=$AUTH_DIR
TOKEN_DIR=$TOKEN_DIR
RECEIPTS_DIR=$RECEIPTS_DIR
EVIDENCE_DIR=$EVIDENCE_DIR
GATEWAY_HOST_PORT=$GATEWAY_HOST_PORT
GATEWAY_METRICS_HOST_PORT=$GATEWAY_METRICS_HOST_PORT
OPENAI_CONTROL_HOST_PORT=$OPENAI_CONTROL_HOST_PORT
ANTHROPIC_CONTROL_HOST_PORT=$ANTHROPIC_CONTROL_HOST_PORT
OPENAI_UPSTREAM_KEY=$OPENAI_UPSTREAM_KEY
ANTHROPIC_UPSTREAM_KEY=$ANTHROPIC_UPSTREAM_KEY
FIXTURE_CONTROL_TOKEN=$FIXTURE_CONTROL_TOKEN
FIXTURE_TLS_PORT=$FIXTURE_TLS_PORT
OPENAI_TLS_DIR=$OPENAI_TLS_DIR
ANTHROPIC_TLS_DIR=$ANTHROPIC_TLS_DIR
PUID=$PUID
PGID=$PGID
OPERATOR_CONFIG=$OPERATOR_CONFIG
EXPECTED_GATEWAY_IMAGE_ID=$QUALIFIED_GATEWAY_IMAGE_ID
EXPECTED_FIXTURE_IMAGE_ID=$QUALIFIED_FIXTURE_IMAGE_ID
QUALIFICATION_RUN=$QUALIFICATION_RUN
QUALIFICATION_DIR=$QUALIFICATION_DIR
EOF
  chmod 600 "$ACTIVE_FILE"
  load_active
  if [[ "$POC_ROOT" == *[[:space:]]* ]]; then
    echo "Compose env-file paths cannot contain spaces in this POC; use a path without spaces" >&2
    capture_and_cleanup
    exit 1
  fi
  compose config --quiet
  compose up -d --wait --wait-timeout 60
  python3 "$POC_ROOT/scripts/runtime_images.py" \
    --project "$PROJECT" --run-id "$RUN_ID" \
    --gateway-image "$GATEWAY_IMAGE" --fixture-image "$FIXTURE_IMAGE" \
    --output "$EVIDENCE_DIR/runtime-image-check.json"
  ready=0
  code=000
  for _ in $(seq 1 45); do
    code="$(curl --silent --show-error --max-time 2 --output /dev/null --write-out '%{http_code}' \
      -H 'Content-Type: application/json' -H 'Authorization: Bearer invalid.demo.probe' \
      -d '{"model":"chat-small","messages":[{"role":"user","content":"synthetic readiness"}],"max_tokens":8}' \
      "$OPENAI_URL" 2>/dev/null || true)"
    if [[ "$code" == 401 || "$code" == 403 ]]; then ready=1; break; fi
    sleep 1
  done
  if (( ! ready )); then
    echo "demo gateway was not ready; last status=$code" >&2
    compose logs --no-color --timestamps 2>&1 \
      | python3 "$POC_ROOT/scripts/redact_logs.py" >"$EVIDENCE_DIR/startup-failure.redacted.txt" || true
    exit 1
  fi
  printf 'gateway=http://127.0.0.1:%s\nmetrics=http://127.0.0.1:%s/metrics\n' \
    "$GATEWAY_HOST_PORT" "$GATEWAY_METRICS_HOST_PORT" >"$EVIDENCE_DIR/ports.txt"
  docker inspect --type container $(docker ps -q --filter "label=com.docker.compose.project=$PROJECT") \
    --format 'name={{.Name}} image={{.Config.Image}} image_id={{.Image}} state={{.State.Status}} ports={{json .NetworkSettings.Ports}} owner={{index .Config.Labels "org.praxis.poc.owner"}} run={{index .Config.Labels "org.praxis.poc.run"}}' \
    >"$EVIDENCE_DIR/runtime-inventory.txt"
  printf '{"run_id":"%s","qualification_run":"%s","gateway_image":"%s","fixture_image":"%s","gateway_image_id":"%s","fixture_image_id":"%s","ready_status":%s}\n' \
    "$RUN_ID" "$QUALIFICATION_RUN" "$GATEWAY_IMAGE" "$FIXTURE_IMAGE" \
    "$EXPECTED_GATEWAY_IMAGE_ID" "$EXPECTED_FIXTURE_IMAGE_ID" "$code" \
    >"$EVIDENCE_DIR/demo-start.json"
  echo "demo started from successful qualification $QUALIFICATION_RUN"
  echo "Gateway: $OPENAI_URL"
  echo "Metrics: $METRICS_URL"
  echo "Local Policy key files (secrets are not printed): $TOKEN_DIR/{alice,bob,charlie,dana}.token"
  echo "Run 'make demo' for the scripted walkthrough; run 'make demo-stop' when finished."
  START_FINISHED=1
  trap - EXIT INT TERM
elif [[ "$ACTION" == reset ]]; then
  load_active
  selected_run="$QUALIFICATION_RUN"
  capture_and_cleanup
  exec bash "$POC_ROOT/scripts/demo.sh" start "$selected_run"
elif [[ "$ACTION" == status ]]; then
  load_active
  compose ps
  echo "Gateway: $OPENAI_URL"
  echo "Metrics: $METRICS_URL"
  echo "Private keys: $TOKEN_DIR"
  echo "Evidence: $EVIDENCE_DIR"
elif [[ "$ACTION" == walkthrough ]]; then
  load_active
  compose restart gateway
  sleep 2.5
  python3 "$POC_ROOT/scripts/runtime_images.py" \
    --project "$PROJECT" --run-id "$RUN_ID" \
    --gateway-image "$GATEWAY_IMAGE" --fixture-image "$FIXTURE_IMAGE" \
    --output "$EVIDENCE_DIR/runtime-image-check-after-restart.json"
  ready_status="$(curl --silent --show-error --max-time 2 --output /dev/null --write-out '%{http_code}' \
    -H 'Content-Type: application/json' -H 'Authorization: Bearer invalid.demo.probe' \
    -d '{"model":"chat-small","messages":[{"role":"user","content":"synthetic readiness"}],"max_tokens":8}' \
    "$OPENAI_URL" 2>/dev/null || true)"
  if [[ "$ready_status" != 401 && "$ready_status" != 403 ]]; then
    echo "gateway restart did not return to authenticated readiness; HTTP $ready_status" >&2
    exit 1
  fi
  python3 "$POC_ROOT/scripts/demo_requests.py"
elif [[ "$ACTION" == stop ]]; then
  load_active
  capture_and_cleanup
fi
