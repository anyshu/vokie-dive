#!/usr/bin/env bash
set -euo pipefail

# RTX 5090 (32GB Blackwell) vLLM launcher for Skydive-MVP external vision service.
# Default: Qwen/Qwen4-35B-A3B-Instruct (served as qwen4-35b-a3b)
#
# Optional presets (override before running):
#   Qwen4 Dense / Alternative MoE:
#     MODEL_ID="Qwen/Qwen4-35B-A3B-Instruct" SERVED_NAME="qwen4-35b-a3b" ./deploy/vllm_rtx5090.sh
#   Legacy Holo4-27B / Holo4-35B-A3B:
#     MODEL_ID="Hcompany/Holo4-27B-NVFP4" SERVED_NAME="holo4-27b" ./deploy/vllm_rtx5090.sh
#     MODEL_ID="Hcompany/Holo4-35B-A3B-NVFP4" SERVED_NAME="holo4-35b-a3b" ./deploy/vllm_rtx5090.sh
#   Half-VRAM Chinese-strong 8B (~16GB, leaves room for other services):
#     MODEL_ID="mPLUG/GUI-Owl-1.5-8B-Instruct" SERVED_NAME="gui-owl-8b" KV_DTYPE="auto" ./deploy/vllm_rtx5090.sh

MODEL_ID="${MODEL_ID:-Qwen/Qwen4-35B-A3B-Instruct}"
SERVED_NAME="${SERVED_NAME:-qwen4-35b-a3b}"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
GPU_UTIL="${GPU_UTIL:-0.92}"
KV_DTYPE="${KV_DTYPE:-fp8}"
VLLM_API_KEY="${VLLM_API_KEY:-}"

ARGS=(
  serve "$MODEL_ID"
  --served-model-name "$SERVED_NAME"
  --host "$HOST"
  --port "$PORT"
  --dtype bfloat16
  --max-model-len "$MAX_MODEL_LEN"
  --gpu-memory-utilization "$GPU_UTIL"
  --kv-cache-dtype "$KV_DTYPE"
  --enable-prefix-caching
  --enable-chunked-prefill
  --default-chat-template-kwargs '{"enable_thinking": false}'
  --trust-remote-code
  --limit-mm-per-prompt '{"image": 2}'
)

if [[ -n "$VLLM_API_KEY" ]]; then
  ARGS+=(--api-key "$VLLM_API_KEY")
fi

echo "[rtx5090] Starting vLLM for $MODEL_ID as '$SERVED_NAME' on $HOST:$PORT..."
exec vllm "${ARGS[@]}"
