#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$ROOT_DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT_DIR/.env"
  set +a
fi

HOST_BIN="$ROOT_DIR/macos-host/.build/release/SkydiveHost"
HOST_APP="$ROOT_DIR/macos-host/.build/release/SkydiveHost.app"
GW_BIN="$ROOT_DIR/go-gateway/bin/skydive-gateway"

HEADLESS=0
if [[ "${1:-}" == "--headless-services" ]]; then
  HEADLESS=1
fi

if [[ ! -x "$GW_BIN" || ($HEADLESS -eq 0 && ! -x "$HOST_BIN") ]]; then
  "$ROOT_DIR/build.sh" --release
fi

JEV_PID=""
GW_PID=""

cleanup() {
  echo ""
  echo "[run.sh] Stopping services..."
  if [[ -n "$GW_PID" ]] && kill -0 "$GW_PID" 2>/dev/null; then
    kill "$GW_PID" 2>/dev/null || true
    wait "$GW_PID" 2>/dev/null || true
  fi
  if [[ -n "$JEV_PID" ]] && kill -0 "$JEV_PID" 2>/dev/null; then
    kill "$JEV_PID" 2>/dev/null || true
    wait "$JEV_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

wait_for_url() {
  local url="$1"
  local name="$2"
  local max_tries="${3:-60}"
  local i=0
  until curl -sf "$url" >/dev/null 2>&1; do
    i=$((i + 1))
    if [[ $i -ge $max_tries ]]; then
      echo "[run.sh] Timeout waiting for $name at $url" >&2
      return 1
    fi
    sleep 0.5
  done
  echo "[run.sh] $name is ready ($url)"
}

# Optional local MLX coprocessor (only started when SKYDIVE_ENABLE_LOCAL_JEV=1)
if [[ "${SKYDIVE_ENABLE_LOCAL_JEV:-0}" == "1" ]]; then
  PY="${SKYDIVE_PYTHON:-$ROOT_DIR/.venv/bin/python}"
  if [[ -x "$PY" ]]; then
    echo "[run.sh] Starting optional local MLX jev_worker on 127.0.0.1:18761..."
    "$PY" "$ROOT_DIR/python/jev_worker.py" > /tmp/skydive_jev_worker.log 2>&1 &
    JEV_PID=$!
    export SKYDIVE_JEV_URL="http://127.0.0.1:18761"
    wait_for_url "http://127.0.0.1:18761/health" "jev_worker" 120 || true
  fi
fi

echo "[run.sh] Starting Go 1.24 skydive-gateway on ${SKYDIVE_GATEWAY_ADDR:-127.0.0.1:18762}..."
SKYDIVE_DATA_DIR="$ROOT_DIR" "$GW_BIN" > /tmp/skydive_gateway.log 2>&1 &
GW_PID=$!
wait_for_url "http://127.0.0.1:18762/status" "skydive-gateway" 40

if [[ $HEADLESS -eq 1 ]]; then
  echo "[run.sh] Headless skydive-gateway running. Press Ctrl+C to stop."
  wait "$GW_PID"
else
  echo "[run.sh] Launching SkydiveHost.app HUD (log: /tmp/skydive_host.log)..."
  OPEN_ENV_ARGS=(--env "SKYDIVE_ORCHESTRATOR_WS=${SKYDIVE_ORCHESTRATOR_WS:-ws://127.0.0.1:18762/live/v1}")
  while IFS='=' read -r k v; do
    case "$k" in
      SKYDIVE_*|VOKIE_*|OPENAI_*|PATH)
        OPEN_ENV_ARGS+=(--env "${k}=${v}")
        ;;
    esac
  done < <(env)
  : > /tmp/skydive_host.log
  open -W -n --stdout /tmp/skydive_host.log --stderr /tmp/skydive_host.log "${OPEN_ENV_ARGS[@]}" "$HOST_APP"
fi
