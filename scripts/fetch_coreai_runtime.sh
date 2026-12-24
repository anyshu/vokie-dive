#!/usr/bin/env bash
set -euo pipefail

# Fetch & SHA-256 verify pinned LiteRT-LM CoreAI runtime dylibs and
# Gemma 4 E2B Skyfall CoreAI 4K model into models/coreai/.
#
# Usage:
#   bash scripts/fetch_coreai_runtime.sh [--runtime-only] [--verify-only]

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COREAI_DIR="$ROOT_DIR/models/coreai"
LIB_DIR="$COREAI_DIR/lib"
CACHE_DIR="$COREAI_DIR/.cache"

LITERT_LM_VERSION="0.21.0.dev20261217"
LITERT_LM_PKG="litert-lm-api-nightly==${LITERT_LM_VERSION}"
LITERT_LM_LIB="$LIB_DIR/liblitert-lm.dylib"
LITERT_LM_SHA256="2cf700abd2b3ccce104a8728689c2e2e9ca2bdcbc530707f3ae6f132ad56c5a8"

COREAI_SDK_VERSION="2.6.0.dev20261218"
COREAI_SDK_PKG="ai-edge-litert-sdk-apple-coreai-nightly==${COREAI_SDK_VERSION}"
DISPATCH_LIB="$LIB_DIR/libLiteRtDispatch_AppleCoreAI.dylib"
DISPATCH_SHA256="cbc11f6b32e828cf7664760e52b01db5e51fd0e012e2a0dfea034b26bb388f91"

MODEL_URL="https://huggingface.co/KamilPyc/gemma-4-E2B-skyfall-coreai/resolve/3b011f7cc4efee7ea2b7d17cc629ec04f8060104/gemma-4-E2B-skyfall_coreai_4k.litertlm"
MODEL_DEST="$COREAI_DIR/gemma-4-E2B-skyfall_coreai_4k.litertlm"
MODEL_BYTES="3193123456"
MODEL_SHA256="205e18aeb786ebbc435af080a42545948f90e974969baae90482993c3fc57278"

RUNTIME_ONLY=0
VERIFY_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --runtime-only) RUNTIME_ONLY=1 ;;
    --verify-only) VERIFY_ONLY=1 ;;
    -h|--help)
      echo "Usage: $0 [--runtime-only] [--verify-only]"
      exit 0
      ;;
    *)
      echo "[fetch_coreai] Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

sha256_file() {
  local path="$1"
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$path" | awk '{print $1}'
  else
    sha256sum "$path" | awk '{print $1}'
  fi
}

file_bytes() {
  local path="$1"
  stat -f%z "$path" 2>/dev/null || stat -c%s "$path"
}

verify_sha256() {
  local path="$1"
  local expected_sha="$2"
  local expected_bytes="${3:-}"
  [[ -f "$path" ]] || return 1
  if [[ -n "$expected_bytes" ]]; then
    local actual_bytes
    actual_bytes="$(file_bytes "$path")"
    if [[ "$actual_bytes" != "$expected_bytes" ]]; then
      return 1
    fi
  fi
  local actual_sha
  actual_sha="$(sha256_file "$path")"
  [[ "$actual_sha" == "$expected_sha" ]]
}

if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  echo "[fetch_coreai] Verifying pinned artifacts in $COREAI_DIR ..."
  verify_sha256 "$LITERT_LM_LIB" "$LITERT_LM_SHA256" || {
    echo "[fetch_coreai] FAIL: $LITERT_LM_LIB missing or SHA-256 mismatch (expected $LITERT_LM_SHA256)" >&2
    exit 1
  }
  echo "[fetch_coreai] OK: $LITERT_LM_LIB ($LITERT_LM_SHA256)"

  verify_sha256 "$DISPATCH_LIB" "$DISPATCH_SHA256" || {
    echo "[fetch_coreai] FAIL: $DISPATCH_LIB missing or SHA-256 mismatch (expected $DISPATCH_SHA256)" >&2
    exit 1
  }
  echo "[fetch_coreai] OK: $DISPATCH_LIB ($DISPATCH_SHA256)"

  if [[ "$RUNTIME_ONLY" -eq 0 ]]; then
    verify_sha256 "$MODEL_DEST" "$MODEL_SHA256" "$MODEL_BYTES" || {
      echo "[fetch_coreai] FAIL: $MODEL_DEST missing, size mismatch, or SHA-256 mismatch (expected $MODEL_SHA256, $MODEL_BYTES bytes)" >&2
      exit 1
    }
    echo "[fetch_coreai] OK: $MODEL_DEST ($MODEL_SHA256, $MODEL_BYTES bytes)"
  fi
  echo "[fetch_coreai] Verification passed."
  exit 0
fi

PYTHON_BIN="${SKYDIVE_PYTHON:-/opt/homebrew/anaconda3/envs/skydive-mvp/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || true)"
fi
if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
  echo "[fetch_coreai] No usable Python interpreter found." >&2
  exit 1
fi

PIP_VERSION="$("$PYTHON_BIN" -m pip --version 2>/dev/null | awk '{print $2}' || true)"
if [[ -z "$PIP_VERSION" ]]; then
  echo "[fetch_coreai] pip not available for $PYTHON_BIN" >&2
  exit 1
fi
PIP_MAJOR="${PIP_VERSION%%.*}"
PIP_REST="${PIP_VERSION#*.}"
PIP_MINOR="${PIP_REST%%.*}"
if (( PIP_MAJOR < 23 || (PIP_MAJOR == 23 && PIP_MINOR < 10) )); then
  echo "[fetch_coreai] pip >= 23.10 required (found $PIP_VERSION on $PYTHON_BIN)" >&2
  exit 1
fi

mkdir -p "$LIB_DIR" "$CACHE_DIR"
echo "[fetch_coreai] Using Python: $PYTHON_BIN (pip $PIP_VERSION)"

NEED_LITERT=1
NEED_DISPATCH=1
if verify_sha256 "$LITERT_LM_LIB" "$LITERT_LM_SHA256"; then
  echo "[fetch_coreai] Cached runtime OK (skipping): $LITERT_LM_LIB"
  NEED_LITERT=0
fi
if verify_sha256 "$DISPATCH_LIB" "$DISPATCH_SHA256"; then
  echo "[fetch_coreai] Cached dispatch OK (skipping): $DISPATCH_LIB"
  NEED_DISPATCH=0
fi

if [[ "$NEED_LITERT" -eq 1 ]]; then
  echo "[fetch_coreai] Downloading $LITERT_LM_PKG ..."
  "$PYTHON_BIN" -m pip download --no-deps --quiet -d "$CACHE_DIR" "$LITERT_LM_PKG"
  API_WHEEL="$(find "$CACHE_DIR" -maxdepth 1 -name 'litert_lm_api_nightly-*.whl' -print -quit)"
  [[ -n "$API_WHEEL" ]] || { echo "[fetch_coreai] Missing downloaded wheel for $LITERT_LM_PKG" >&2; exit 1; }
  EXTRACT_DIR="$CACHE_DIR/extract_litert"
  rm -rf "$EXTRACT_DIR"
  mkdir -p "$EXTRACT_DIR"
  unzip -o -q "$API_WHEEL" 'litert_lm/liblitert-lm.dylib' -d "$EXTRACT_DIR"
  [[ -f "$EXTRACT_DIR/litert_lm/liblitert-lm.dylib" ]] || {
    echo "[fetch_coreai] litert_lm/liblitert-lm.dylib not found in $API_WHEEL" >&2
    exit 1
  }
  cp "$EXTRACT_DIR/litert_lm/liblitert-lm.dylib" "$LITERT_LM_LIB"
  verify_sha256 "$LITERT_LM_LIB" "$LITERT_LM_SHA256" || {
    echo "[fetch_coreai] SHA-256 mismatch for $LITERT_LM_LIB (got $(sha256_file "$LITERT_LM_LIB"))" >&2
    exit 1
  }
  echo "[fetch_coreai] Verified: $LITERT_LM_LIB ($LITERT_LM_SHA256)"
fi

if [[ "$NEED_DISPATCH" -eq 1 ]]; then
  echo "[fetch_coreai] Downloading $COREAI_SDK_PKG ..."
  "$PYTHON_BIN" -m pip download --no-deps --no-binary :all: --quiet -d "$CACHE_DIR" "$COREAI_SDK_PKG"
  SDIST_PATH="$(find "$CACHE_DIR" -maxdepth 1 -name 'ai_edge_litert_sdk_apple_coreai_nightly-*.tar.gz' -print -quit)"
  [[ -n "$SDIST_PATH" ]] || { echo "[fetch_coreai] Missing downloaded sdist for $COREAI_SDK_PKG" >&2; exit 1; }
  EXTRACT_SDK_DIR="$CACHE_DIR/extract_coreai_sdk"
  rm -rf "$EXTRACT_SDK_DIR"
  mkdir -p "$EXTRACT_SDK_DIR"
  tar -xzf "$SDIST_PATH" -C "$EXTRACT_SDK_DIR"
  setup_py="$(find "$EXTRACT_SDK_DIR" -name setup.py -print -quit)"
  [[ -n "$setup_py" ]] || { echo "[fetch_coreai] setup.py not found in $SDIST_PATH" >&2; exit 1; }
  prebuilts_url="$(sed -n "s/.*'url': '\([^']*\)'.*/\1/p" "$setup_py" | head -1)"
  [[ -n "$prebuilts_url" ]] || { echo "[fetch_coreai] Failed to extract prebuilts url from $setup_py" >&2; exit 1; }
  PREBUILTS_ZIP="$CACHE_DIR/$(basename "$prebuilts_url")"
  if [[ ! -f "$PREBUILTS_ZIP" ]]; then
    echo "[fetch_coreai] Downloading prebuilts: $prebuilts_url"
    curl -fL --retry 3 --retry-delay 2 -o "${PREBUILTS_ZIP}.tmp" "$prebuilts_url"
    mv "${PREBUILTS_ZIP}.tmp" "$PREBUILTS_ZIP"
  fi
  EXTRACT_PREBUILTS="$CACHE_DIR/extract_prebuilts"
  rm -rf "$EXTRACT_PREBUILTS"
  mkdir -p "$EXTRACT_PREBUILTS"
  unzip -o -q "$PREBUILTS_ZIP" 'macos_arm64/libLiteRtDispatch_AppleCoreAI.dylib' -d "$EXTRACT_PREBUILTS" || \
    unzip -o -q "$PREBUILTS_ZIP" '*/macos_arm64/libLiteRtDispatch_AppleCoreAI.dylib' -d "$EXTRACT_PREBUILTS"
  FOUND_DISPATCH="$(find "$EXTRACT_PREBUILTS" -name 'libLiteRtDispatch_AppleCoreAI.dylib' -print -quit)"
  [[ -n "$FOUND_DISPATCH" ]] || {
    echo "[fetch_coreai] macos_arm64/libLiteRtDispatch_AppleCoreAI.dylib not found in $PREBUILTS_ZIP" >&2
    exit 1
  }
  cp "$FOUND_DISPATCH" "$DISPATCH_LIB"
  verify_sha256 "$DISPATCH_LIB" "$DISPATCH_SHA256" || {
    echo "[fetch_coreai] SHA-256 mismatch for $DISPATCH_LIB (got $(sha256_file "$DISPATCH_LIB"))" >&2
    exit 1
  }
  echo "[fetch_coreai] Verified: $DISPATCH_LIB ($DISPATCH_SHA256)"
fi

if [[ "$RUNTIME_ONLY" -eq 1 ]]; then
  echo "[fetch_coreai] --runtime-only complete."
  exit 0
fi

if verify_sha256 "$MODEL_DEST" "$MODEL_SHA256" "$MODEL_BYTES"; then
  echo "[fetch_coreai] Cached model OK (skipping): $MODEL_DEST ($MODEL_SHA256)"
else
  MODEL_TMP="$CACHE_DIR/$(basename "$MODEL_DEST").part"
  echo "[fetch_coreai] Downloading Gemma 4 E2B Skyfall CoreAI model (~3.0 GB) ..."
  curl -fL --retry 5 --retry-delay 3 -C - -o "$MODEL_TMP" "$MODEL_URL"
  ACTUAL_BYTES="$(file_bytes "$MODEL_TMP")"
  if [[ "$ACTUAL_BYTES" != "$MODEL_BYTES" ]]; then
    echo "[fetch_coreai] Model byte size mismatch: got $ACTUAL_BYTES, expected $MODEL_BYTES" >&2
    exit 1
  fi
  ACTUAL_SHA="$(sha256_file "$MODEL_TMP")"
  if [[ "$ACTUAL_SHA" != "$MODEL_SHA256" ]]; then
    echo "[fetch_coreai] Model SHA-256 mismatch: got $ACTUAL_SHA, expected $MODEL_SHA256" >&2
    exit 1
  fi
  mv "$MODEL_TMP" "$MODEL_DEST"
  echo "[fetch_coreai] Verified: $MODEL_DEST ($MODEL_SHA256, $MODEL_BYTES bytes)"
fi

echo "[fetch_coreai] All CoreAI runtime & model artifacts ready."
