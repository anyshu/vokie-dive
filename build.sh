#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST_DIR="$ROOT_DIR/macos-host"
GO_DIR="$ROOT_DIR/go-gateway"
GO_BIN_DIR="$GO_DIR/bin"
CONFIG="release"
RUN_TEST=0

for arg in "$@"; do
  case "$arg" in
    --debug) CONFIG="debug" ;;
    --release) CONFIG="release" ;;
    --test) RUN_TEST=1 ;;
    -h|--help)
      echo "Usage: ./build.sh [--release|--debug] [--test]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: ./build.sh [--release|--debug] [--test]" >&2
      exit 1
      ;;
  esac
done

echo "[build.sh] Building Go 1.24 Virtual Live Gateway binaries..."
mkdir -p "$GO_BIN_DIR"
(
  cd "$GO_DIR"
  CGO_ENABLED=0 go build -o "$GO_BIN_DIR/skydive-gateway" ./cmd/skydive-gateway
  CGO_ENABLED=0 go build -o "$GO_BIN_DIR/skydive-mcp" ./cmd/skydive-mcp
  CGO_ENABLED=0 go build -o "$GO_BIN_DIR/skydive-doctor" ./cmd/skydive-doctor
  CGO_ENABLED=0 go build -o "$GO_BIN_DIR/skydive-e2e-live" ./cmd/skydive-e2e-live
)

echo "[build.sh] Building SkydiveHost ($CONFIG)..."
(cd "$HOST_DIR" && swift build -c "$CONFIG")

HOST_BIN="$HOST_DIR/.build/$CONFIG/SkydiveHost"
HOST_PLIST="$HOST_DIR/Info.plist"
HOST_APP="$HOST_DIR/.build/$CONFIG/SkydiveHost.app"

echo "[build.sh] Packaging $HOST_APP..."
mkdir -p "$HOST_APP/Contents/MacOS"
cp "$HOST_BIN" "$HOST_APP/Contents/MacOS/SkydiveHost"
cp "$GO_BIN_DIR/skydive-gateway" "$HOST_APP/Contents/MacOS/skydive-gateway"
cp "$GO_BIN_DIR/skydive-mcp" "$HOST_APP/Contents/MacOS/skydive-mcp"
cp "$GO_BIN_DIR/skydive-doctor" "$HOST_APP/Contents/MacOS/skydive-doctor"
cp "$HOST_PLIST" "$HOST_APP/Contents/Info.plist"

SIGN_ID="${SKYDIVE_CODESIGN_IDENTITY:-}"
if [[ -z "$SIGN_ID" ]]; then
  SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | awk -F'"' '/Apple Development:/ {print $2; exit}')"
fi
if [[ -n "$SIGN_ID" ]]; then
  echo "[build.sh] Signing with certificate: $SIGN_ID"
  codesign --force --deep --sign "$SIGN_ID" "$HOST_APP" >/dev/null 2>&1 || codesign --force --deep --sign - "$HOST_APP" >/dev/null 2>&1 || true
else
  echo "[build.sh] Signing ad-hoc (-)..."
  codesign --force --deep --sign - "$HOST_APP" >/dev/null 2>&1 || true
fi

echo "[build.sh] Done: $HOST_APP"

if [[ $RUN_TEST -eq 1 ]]; then
  echo "[build.sh] Running Go race tests..."
  (cd "$GO_DIR" && go test -race -v ./...)
  if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    echo "[build.sh] Checking local MLX Python syntax (jev_worker.py)..."
    "$ROOT_DIR/.venv/bin/python" -m py_compile "$ROOT_DIR/python/jev_worker.py"
  fi
  echo "[build.sh] Running SkydiveHost --self-test..."
  "$HOST_BIN" --self-test
fi
