#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$ROOT_DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT_DIR/.env"
  set +a
fi

if [[ -n "${SKYDIVE_PYTHON:-}" ]]; then
  PY="$SKYDIVE_PYTHON"
elif [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
  PY="$ROOT_DIR/.venv/bin/python"
else
  PY="/opt/homebrew/anaconda3/envs/skydive-mvp/bin/python"
fi
HOST_BIN="$ROOT_DIR/macos-host/.build/release/SkydiveHost"
HOST_PLIST="$ROOT_DIR/macos-host/Info.plist"
HOST_APP="$ROOT_DIR/macos-host/.build/release/SkydiveHost.app"

HEADLESS=0
if [[ "${1:-}" == "--headless-services" ]]; then
  HEADLESS=1
fi

if [[ ! -x "$PY" ]]; then
  echo "Missing Python runtime at $PY (set SKYDIVE_PYTHON or create .venv)" >&2
  exit 1
fi

if [[ $HEADLESS -eq 0 ]]; then
  LIVENET_DIR="$ROOT_DIR/native/livenet"
  LIVENET_A="$LIVENET_DIR/target/release/liblivenet.a"
  LIVENET_DYLIB="$LIVENET_DIR/target/release/liblivenet.dylib"
  LIVENET_MAC_DYLIB="$LIVENET_DIR/target/release/liblivenet_mac.dylib"
  if [[ ! -f "$LIVENET_A" || ! -f "$LIVENET_DYLIB" || -n "$(find "$LIVENET_DIR/Cargo.toml" "$LIVENET_DIR/src" -newer "$LIVENET_A" -print -quit 2>/dev/null)" ]]; then
    echo "Building native/livenet..."
    (cd "$LIVENET_DIR" && env -u MACOSX_DEPLOYMENT_TARGET cargo build --release --locked)
  fi
  if [[ ! -f "$LIVENET_MAC_DYLIB" || "$LIVENET_A" -nt "$LIVENET_MAC_DYLIB" ]]; then
    echo "Linking liblivenet_mac.dylib..."
    clang -dynamiclib -arch arm64 -mmacosx-version-min=14.0 \
      -Wl,-force_load,"$LIVENET_A" \
      -framework Security -framework CoreFoundation -lSystem -liconv -lm \
      -install_name @rpath/liblivenet_mac.dylib \
      -o "$LIVENET_MAC_DYLIB"
  fi

  NEED_BUILD=0
  if [[ ! -x "$HOST_BIN" ]]; then
    NEED_BUILD=1
  elif [[ -n "$(find "$ROOT_DIR/macos-host/Sources" "$ROOT_DIR/macos-host/Package.swift" "$HOST_PLIST" -newer "$HOST_BIN" -print -quit 2>/dev/null)" ]]; then
    NEED_BUILD=1
  fi
  if [[ $NEED_BUILD -eq 1 ]]; then
    echo "Building SkydiveHost..."
    (cd "$ROOT_DIR/macos-host" && swift build -c release)
  fi

  APP_BIN="$HOST_APP/Contents/MacOS/SkydiveHost"
  APP_PLIST="$HOST_APP/Contents/Info.plist"
  if [[ ! -x "$APP_BIN" || "$HOST_BIN" -nt "$APP_BIN" || ! -f "$APP_PLIST" || "$HOST_PLIST" -nt "$APP_PLIST" ]]; then
    echo "Packaging SkydiveHost.app..."
    mkdir -p "$HOST_APP/Contents/MacOS"
    cp "$HOST_BIN" "$APP_BIN"
    cp "$HOST_PLIST" "$APP_PLIST"
    SIGN_ID="${SKYDIVE_CODESIGN_IDENTITY:-}"
    if [[ -z "$SIGN_ID" ]]; then
      SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | awk -F'"' '/Apple Development:/ {print $2; exit}')"
    fi
    if [[ -n "$SIGN_ID" ]]; then
      codesign --force --deep --sign "$SIGN_ID" "$HOST_APP" >/dev/null 2>&1 || codesign --force --deep --sign - "$HOST_APP" >/dev/null 2>&1 || true
    else
      codesign --force --deep --sign - "$HOST_APP" >/dev/null 2>&1 || true
    fi
  fi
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
  echo "[run.sh] Launching SkydiveHost.app HUD (log: /tmp/skydive_host.log)..."
  OPEN_ENV_ARGS=()
  while IFS='=' read -r k v; do
    case "$k" in
      SKYDIVE_*|FLASHCUA_*|VOKIE_*|OPENAI_*|PATH)
        OPEN_ENV_ARGS+=(--env "${k}=${v}")
        ;;
    esac
  done < <(env)
  : > /tmp/skydive_host.log
  open -W -n --stdout /tmp/skydive_host.log --stderr /tmp/skydive_host.log "${OPEN_ENV_ARGS[@]}" "$HOST_APP"
fi
