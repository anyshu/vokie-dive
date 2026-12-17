#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$ROOT_DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT_DIR/.env"
  set +a
fi

PY="/opt/homebrew/anaconda3/envs/skydive-mvp/bin/python"
HOST_BIN="$ROOT_DIR/macos-host/.build/release/SkydiveHost"

HEADLESS=0
if [[ "${1:-}" == "--headless-services" ]]; then
  HEADLESS=1
fi

if [[ ! -x "$PY" ]]; then
  echo "Missing Conda env python at $PY" >&2
  exit 1
fi

if [[ $HEADLESS -eq 0 && ! -x "$HOST_BIN" ]]; then
  echo "Building SkydiveHost..."
  (cd "$ROOT_DIR/macos-host" && swift build -c release)
fi

JEV_PID=""
ORCH_PID=""

cleanup() {
  echo ""
  echo "[run.sh] Stopping services..."
  if [[ -n "$ORCH_PID" ]] && kill -0 "$ORCH_PID" 2>/dev/null; then
    kill "$ORCH_PID" 2>/dev/null || true
    wait "$ORCH_PID" 2>/dev/null || true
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
  local max_tries="${3:-90}"
  local i=0
  until curl -sf "$url" >/dev/null 2>&1; do
    i=$((i + 1))
    if [[ $i -ge $max_tries ]]; then
      echo "[run.sh] Timeout waiting for $name at $url" >&2
      return 1
    fi
    sleep 1
  done
  echo "[run.sh] $name is ready ($url)"
}

export PYTHONPATH="$ROOT_DIR/python${PYTHONPATH:+:$PYTHONPATH}"

echo "[run.sh] Starting Qwen-Audio-3.1-Jev-Tiny worker on 127.0.0.1:18761..."
"$PY" "$ROOT_DIR/python/jev_worker.py" > /tmp/skydive_jev_worker.log 2>&1 &
JEV_PID=$!
wait_for_url "http://127.0.0.1:18761/health" "jev_worker" 90

VLM_MODE="${SKYDIVE_VLM_BACKEND:-mlx}"
if [[ "$VLM_MODE" == "vllm" || "$VLM_MODE" == "openai" ]]; then
  echo "[run.sh] Starting Orchestrator (Remote VLM: $VLM_MODE -> ${SKYDIVE_VLM_URL:-$OPENAI_BASE_URL}) on 127.0.0.1:18762..."
else
  echo "[run.sh] Starting Orchestrator (Local MLX VLM) on 127.0.0.1:18762..."
fi
"$PY" "$ROOT_DIR/python/orchestrator.py" > /tmp/skydive_orchestrator.log 2>&1 &
ORCH_PID=$!
wait_for_url "http://127.0.0.1:18762/status" "orchestrator" 120

if [[ $HEADLESS -eq 1 ]]; then
  echo "[run.sh] Headless services running. Press Ctrl+C to stop."
  wait "$ORCH_PID"
else
  echo "[run.sh] Launching SkydiveHost HUD..."
  "$HOST_BIN"
fi
