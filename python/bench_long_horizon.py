import argparse
import base64
import io
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
PY_DIR = ROOT_DIR / "python"
if str(PY_DIR) not in sys.path:
    sys.path.insert(0, str(PY_DIR))

from vlm_brain import VLMBrain, load_dotenv_file  # noqa: E402


def _load_or_make_image_b64() -> str:
    debug_img = Path("/tmp/skydive_som_debug.jpg")
    if debug_img.exists():
        return base64.b64encode(debug_img.read_bytes()).decode("ascii")
    buf = io.BytesIO()
    Image.new("RGB", (1260, 738), color=(236, 238, 244)).save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def main() -> int:
    parser = argparse.ArgumentParser(description="Live long-horizon prompt/latency probe against configured VLM.")
    parser.add_argument("--steps", type=int, default=25, help="Number of steps to simulate (default: 25)")
    args = parser.parse_args()

    load_dotenv_file()
    brain = VLMBrain()
    if not brain.is_remote:
        print("Remote VLM backend not configured; skipping live bench.", file=sys.stderr)
        return 1

    url = brain._remote_base_url().rstrip("/") + "/chat/completions"
    api_key = brain._remote_api_key()
    model = brain._resolve_remote_model()
    img_b64 = _load_or_make_image_b64()

    els = [
        {
            "id": i,
            "source": "ax",
            "role": "AXButton",
            "text": f"按钮文本示例 {i} 凡人修仙传 第{i}集",
            "x": (i * 11) % 1000,
            "y": (i * 7) % 1000,
        }
        for i in range(1, 81)
    ]
    apps = [f"App{i} Helper" for i in range(110)]
    screen: dict[str, Any] = {
        "frontmost_app": "Google Chrome",
        "window_title": "bilibili",
        "capture_mode": "window",
        "installed_apps": apps,
        "ui_elements": els,
        "ocr_elements": [],
        "screenshot_b64": img_b64,
    }
    inst = "打开B站搜索凡人修仙传并播放第一集"
    vlm_turns: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    memos: list[str] = []
    max_prompt_tokens = 0

    client = httpx.Client(timeout=90.0)
    try:
        for step in range(1, args.steps + 1):
            up = brain._build_user_prompt(
                inst,
                step,
                history,
                screen,
                session_context={"vlm_turns": vlm_turns, "memos": memos[-3:]},
            )
            msgs, curr = brain._build_remote_messages(
                step,
                history,
                up,
                None,
                screenshot_b64=img_b64,
                screen_info=screen,
                vlm_turns=vlm_turns,
                instruction=inst,
            )
            t0 = time.monotonic()
            resp = client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": model, "temperature": 0.0, "max_tokens": 60, "messages": msgs},
            )
            dt = time.monotonic() - t0
            if resp.status_code != 200:
                print(f"step {step}: HTTP {resp.status_code} {resp.text[:300]}", file=sys.stderr, flush=True)
                return 2
            data = resp.json()
            usage = data.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
            completion_tokens = int(usage.get("completion_tokens", 0) or 0)
            max_prompt_tokens = max(max_prompt_tokens, prompt_tokens)
            out = str(data["choices"][0]["message"]["content"])
            print(
                f"step {step}: prompt_tokens={prompt_tokens} completion={completion_tokens} "
                f"latency={dt:.2f}s out={out[:80]!r}",
                flush=True,
            )
            memo = VLMBrain._extract_memo(out)
            if memo and (not memos or memos[-1] != memo):
                memos.append(memo)
            vlm_turns.append(brain._turn_record(inst, curr, out))
            acts = VLMBrain._extract_actions(out)
            history.append(
                {
                    "step": step,
                    "action": acts[0] if acts else {"action": "click_id", "id": ((step - 1) % 80) + 1},
                    "result": {"ok": True, "settled": True, "active_tiles": 3},
                    "ui_elements": els,
                }
            )
    finally:
        client.close()

    print(f"summary: steps={args.steps} max_prompt_tokens={max_prompt_tokens}", flush=True)
    if max_prompt_tokens > 12000:
        print(f"FAIL: max_prompt_tokens={max_prompt_tokens} > 12000", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
