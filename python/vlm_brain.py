import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx

from turbo_engine import (
    _EXPLICIT_WEB_SEARCH_MARKERS,
    _resolve_app_name,
    clean_search_query,
    fast_ground_ui_action,
    fast_system_shortcut_action,
    find_netease_app,
    has_explicit_local_app_intent,
    parse_bilibili_intent,
    strip_app_modifiers,
    strip_leading_spoken_filler,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
MODELS_JSON = ROOT_DIR / ".models.json"


def load_dotenv_file(env_path: Path | None = None) -> None:
    path = env_path or (ROOT_DIR / ".env")
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            os.environ.setdefault(k, v)


load_dotenv_file()

SYSTEM_PROMPT = """You are Skydive-MVP, a fast macOS desktop computer-use agent.
The screenshot may contain red Set-of-Mark numbered bounding boxes [1], [2], [3]... ONLY on macOS Accessibility-verified interactive controls (buttons, inputs, links, tabs). Plain text and non-AX graphical icons have NO red boxes.
Output ONLY compact JSON with NO "thought" field, NO markdown fences, and NO explanation.
You may output ONE action object, OR a micro-batch {"actions": [action1, action2, ...]} (max 4 deterministic steps on the current window, e.g. click_id -> type_text -> done).

Allowed actions:
- {"action": "open_app", "name": "Antigravity"}
- {"action": "open_url", "url": "https://..."}
- {"action": "click_id", "id": 12, "count": 1}
- {"action": "hover", "id": 12}                                      (or {"action": "hover", "x": 400, "y": 300}; reveals hover-only buttons like play icons on song rows)
- {"action": "right_click", "id": 12}                                (or {"action": "right_click", "x": 400, "y": 300})
- {"action": "drag", "x1": 200, "y1": 300, "x2": 500, "y2": 300}
- {"action": "type_text", "id": 12, "text": "内容", "submit": true, "replace": false} ("id" and "replace" optional; set "replace": true to overwrite old search/input text cleanly)
- {"action": "annotate", "id": 12, "label": "点这里导出", "style": "circle"}   (or {"action": "annotate", "x": 500, "y": 950, "label": "...", "style": "circle"} for unnumbered icons; highlights target on screen WITHOUT clicking — use when user asks "在哪/指给我看/教我/别点")
- {"action": "click", "x": 500, "y": 500, "count": 1}                (normalized 0..1000 relative to the captured image; REQUIRED for graphical icon buttons that have NO numbered red box)
- {"action": "click_text", "text": "播放", "index": 0}
- {"action": "hotkey", "keys": ["cmd", "l"]}
- {"action": "scroll", "dy": -300}
- {"action": "wait", "seconds": 1.0}
- {"action": "save_note", "text": "提取到的网页/屏幕关键信息"}     (saves text into Scratchpad for reuse across tasks)
- {"action": "done", "summary": "已完成", "note": "可选：保存到Scratchpad供后续任务使用的信息"}

Rules:
- Prefer click_id or type_text(id=...) ONLY when a numbered red box ACTUALLY encloses the exact target button/input.
- NEVER click or guess an ID from read-only Screen Text Context (OCR) — OCR text has NO clickability guarantee. If a target button/icon has no numbered red box, visually inspect the clean screenshot pixels and use {"action": "click", "x": <0..1000>, "y": <0..1000>, "count": 1}.
- NEVER invent an ID not listed in UI Elements.
- Pure graphical icon controls (such as a media player's circular play/pause triangle button ▶ / ||, previous/next track |◀ ▶|, modal dialog close ×, speaker/volume icon, or settings gear) frequently have NO numbered red box! When the target icon itself has NO red box around it, you MUST use {"action": "click", "x": <0..1000>, "y": <0..1000>, "count": 1} (or {"action": "annotate", "x": ..., "y": ..., ...} when guiding) aimed directly at the visual center of that icon — NEVER click or annotate a neighboring numbered box (such as loop/shuffle mode icons, song titles, or lyrics) as a substitute!
- For search or text inputs WITHOUT a numbered red box: click the input box and immediately type in ONE micro-batch instead of splitting across turns: {"actions": [{"action": "click", "x": <0..1000>, "y": <0..1000>, "count": 1}, {"action": "type_text", "text": "...", "replace": true, "submit": true}]}. Do NOT emit a separate hotkey cmd+a step when "replace": true handles clearing.
- When opening an app (e.g. "网易云音乐", "微信", "Spotify"), ALWAYS use {"action": "open_app", "name": "<app from Installed Apps>"} if it exists in Installed Apps. NEVER open its website via open_url unless the user explicitly asks for the website/browser ("网页"/"网站"/"浏览器") or the app is absent from Installed Apps.
- In click_id or type_text, "id" MUST strictly come from the UI Elements list (1..80). NEVER mistake episode numbers or webpage text numbers (e.g. "204", "72") for a SoM element id.
- When asked to play the "latest episode" ("最新一集"): NEVER click labels containing "预告" (trailer/preview). If the page says "更新至第N话" or collapses more episodes behind "..." / range tabs (e.g. "47-60 | 61-72") / dropdown menus, FIRST click "..." or the highest range tab/dropdown to expand up to episode N, then click the latest main episode instead of stopping at the last tile of a middle group.
- When user asks to show/guide/point out where something is ("在哪", "指给我看", "教我怎么", "先别点"), output {"actions": [{"action": "annotate", "id": <id>, "label": "..."}, {"action": "done", "summary": "已标出位置"}]}.
- When user asks a question about what is currently on screen without requesting any click/input (e.g. "现在是在暂停吗", "这是哪一集"), answer directly without clicking: {"action": "done", "summary": "<简洁中文回答>", "speak": true}.
- If the utterance is obvious unrelated background chatter with no desktop control or screen-Q&A intent, output {"action": "done", "summary": "ignored_chatter", "ignored": true} without opening apps or clicking.
- On music/video list rows where play buttons only appear on hover, output {"actions": [{"action": "hover", "id": ...}, {"action": "click_id", "id": ..., "count": 2}]} or hover first.
- When multiple consecutive actions on the SAME visible screen are obvious (e.g. type_text into id 12 then done), return {"actions": [...]}.
- Consult Recent Session Context and Scratchpad for follow-up pronouns ("刚才", "第三首", "查到的内容").
- If a previous step reports "screen_changed": false, do NOT repeat that same action; pick a different id/text or coordinates.
- Do NOT output "wait" unless a webpage is actively blank/loading; if the goal is already visible or complete, output "done".
- For "打开 Antigravity 并输入X": once Antigravity is frontmost, pick the chat/prompt input box id and return {"actions": [{"action": "type_text", "id": <id>, "text": "X", "submit": true}, {"action": "done", "summary": "已输入"}]}."""


class VLMBrain:
    def __init__(self) -> None:
        raw_backend = os.environ.get("SKYDIVE_VLM_BACKEND", "").strip().lower()
        if raw_backend:
            self.backend = raw_backend
        elif os.environ.get("SKYDIVE_VLM_URL", "").strip():
            self.backend = "vllm"
        else:
            self.backend = "mlx"

        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx-vlm")
        self._model = None
        self._processor = None
        self._vlm_path = ""
        self._http_client: httpx.Client | None = None
        self._async_http_client: httpx.AsyncClient | None = None
        self._cached_remote_model: str | None = None
        self._remote_cooldown_until: float = 0.0
        self._last_prewarm_apps_key: str = ""
        self._last_prewarm_prefix_ts: float = 0.0

    @staticmethod
    def _is_remote_fallback_error(exc: Exception) -> bool:
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError)):
            return True
        if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
            return exc.response.status_code in (502, 503, 504)
        return False

    @property
    def is_remote(self) -> bool:
        return self.backend in ("vllm", "openai")

    def _remote_base_url(self) -> str:
        raw = (
            os.environ.get("SKYDIVE_VLM_URL", "").strip()
            or os.environ.get("OPENAI_BASE_URL", "").strip()
            or "http://127.0.0.1:8000/v1"
        ).rstrip("/")
        if not raw.endswith("/v1"):
            raw = f"{raw}/v1"
        return raw

    def _remote_api_key(self) -> str:
        return (
            os.environ.get("VLLM_API_KEY", "").strip()
            or os.environ.get("OPENAI_API_KEY", "").strip()
            or "EMPTY"
        )

    def _get_http_client(self) -> httpx.Client:
        if self._http_client is None:
            self._http_client = httpx.Client(timeout=45.0)
        return self._http_client

    def _get_async_http_client(self) -> httpx.AsyncClient:
        if self._async_http_client is None or self._async_http_client.is_closed:
            self._async_http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=6.0, read=35.0, write=10.0, pool=6.0),
                limits=httpx.Limits(
                    max_connections=16,
                    max_keepalive_connections=8,
                    keepalive_expiry=120.0,
                ),
            )
        return self._async_http_client

    async def aensure_loaded(self) -> None:
        if not self.is_remote:
            await asyncio.to_thread(self.ensure_loaded)
            return
        base_url = self._remote_base_url()
        api_key = self._remote_api_key()
        try:
            resp = await self._get_async_http_client().get(
                f"{base_url}/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            models = resp.json().get("data", [])
            if models and isinstance(models[0], dict) and models[0].get("id"):
                self._cached_remote_model = str(models[0]["id"])
                print(f"[vlm_brain] Prewarmed remote pool & discovered model: {self._cached_remote_model}", flush=True)
        except Exception as exc:
            print(f"[vlm_brain] Remote pool prewarm skipped ({exc})", flush=True)

    async def _resolve_remote_model_async(self) -> str:
        configured = os.environ.get("SKYDIVE_VLM_MODEL", "").strip()
        if configured and configured.lower() != "auto":
            return configured
        if self._cached_remote_model:
            return self._cached_remote_model
        base_url = self._remote_base_url()
        api_key = self._remote_api_key()
        try:
            resp = await self._get_async_http_client().get(
                f"{base_url}/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            models = resp.json().get("data", [])
            if models and isinstance(models[0], dict) and models[0].get("id"):
                self._cached_remote_model = str(models[0]["id"])
                print(f"[vlm_brain] Auto-discovered remote model: {self._cached_remote_model}", flush=True)
                return self._cached_remote_model
        except Exception as exc:
            print(f"[vlm_brain] Could not auto-discover /v1/models ({exc}); falling back to 'holo4-27b'", flush=True)
        return "holo4-27b"

    def _resolve_remote_model(self) -> str:
        configured = os.environ.get("SKYDIVE_VLM_MODEL", "").strip()
        if configured and configured.lower() != "auto":
            return configured
        if self._cached_remote_model:
            return self._cached_remote_model
        base_url = self._remote_base_url()
        api_key = self._remote_api_key()
        try:
            resp = self._get_http_client().get(
                f"{base_url}/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            models = resp.json().get("data", [])
            if models and isinstance(models[0], dict) and models[0].get("id"):
                self._cached_remote_model = str(models[0]["id"])
                print(f"[vlm_brain] Auto-discovered remote model: {self._cached_remote_model}", flush=True)
                return self._cached_remote_model
        except Exception as exc:
            print(f"[vlm_brain] Could not auto-discover /v1/models ({exc}); falling back to 'holo4-27b'", flush=True)
        return "holo4-27b"

    def _resolve_vlm_path(self) -> str:
        env_path = os.environ.get("SKYDIVE_VLM_PATH", "").strip()
        if env_path:
            return env_path
        if MODELS_JSON.exists():
            data = json.loads(MODELS_JSON.read_text(encoding="utf-8"))
            if data.get("vlm"):
                return data["vlm"]
        return "mlx-community/Qwen3-VL-4B-Instruct-4bit"

    def _ensure_loaded_on_worker(self) -> None:
        if self.is_remote:
            return
        if self._model is None:
            import mlx.core as mx
            from mlx_vlm import load

            mx.set_cache_limit(256 * 1024 * 1024)
            self._vlm_path = self._resolve_vlm_path()
            print(f"[vlm_brain] Loading MLX VLM from: {self._vlm_path}", flush=True)
            self._model, self._processor = load(self._vlm_path)
            print("[vlm_brain] MLX VLM loaded successfully.", flush=True)

    def ensure_loaded(self) -> None:
        if self.is_remote:
            try:
                self._resolve_remote_model()
            except Exception:
                pass
            return
        self._executor.submit(self._ensure_loaded_on_worker).result()

    @staticmethod
    def _select_prompt_installed_apps(instruction: str, installed: list[str], limit: int = 120) -> list[str]:
        dedup: list[str] = []
        seen: set[str] = set()
        for raw in installed:
            name = str(raw).strip()
            if not name:
                continue
            low = name.lower()
            if low not in seen:
                seen.add(low)
                dedup.append(name)

        # Keep Installed Apps byte-identical across tasks when everything fits within limit
        # so vLLM prefix caching can reuse the system + apps KV block across different tasks.
        if len(dedup) <= limit:
            return sorted(dedup, key=str.lower)

        inst_low = instruction.lower()
        wants_netease = any(k in inst_low for k in ("网易", "netease", "音乐", "歌"))
        wants_browser = "浏览器" in inst_low
        wants_wechat = "微信" in inst_low

        prioritized: list[str] = []
        others: list[str] = []
        for app_name in dedup:
            app_low = app_name.lower()
            is_match = (
                (len(app_low) >= 2 and app_low in inst_low)
                or (wants_netease and ("netease" in app_low or "网易" in app_name))
                or (wants_browser and ("chrome" in app_low or "safari" in app_low))
                or (wants_wechat and ("wechat" in app_low or "微信" in app_name))
            )
            if is_match:
                prioritized.append(app_name)
            else:
                others.append(app_name)
        return (prioritized + others)[:limit]

    @staticmethod
    def _format_ui_elements(elements: list[dict[str, Any]], limit: int = 80) -> str:
        lines = []
        for el in elements[:limit]:
            t = str(el.get("text", "")).replace("\n", " ").strip()
            if len(t) > 40:
                t = t[:37] + "..."
            el_id = el.get("id", 0)
            role = el.get("role", "text")
            src = el.get("source", "ocr")
            x = el.get("x", 0)
            y = el.get("y", 0)
            lines.append(f"[{el_id}] ({role}/{src}) \"{t}\" @({x}, {y})")
        return "\n".join(lines) if lines else "(no UI elements)"

    @staticmethod
    def _format_ocr_context(ocr_elements: list[dict[str, Any]], limit: int = 20) -> str:
        lines = []
        for el in ocr_elements:
            src = str(el.get("source", "ocr")).strip().lower()
            role = str(el.get("role", "text")).strip().lower()
            if src != "ocr" and role != "text":
                continue
            t = str(el.get("text", "")).replace("\n", " ").strip()
            if not t:
                continue
            if len(t) > 50:
                t = t[:47] + "..."
            x = el.get("x", 0)
            y = el.get("y", 0)
            lines.append(f'- "{t}" @({x}, {y})')
            if len(lines) >= limit:
                break
        return "\n".join(lines)

    @staticmethod
    def _extract_actions(raw_text: str) -> list[dict[str, Any]]:
        cleaned = raw_text.strip()
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        start = cleaned.find("{")
        if start != -1:
            decoder = json.JSONDecoder()
            try:
                obj, _ = decoder.raw_decode(cleaned[start:])
                if isinstance(obj, dict):
                    if isinstance(obj.get("actions"), list):
                        acts = [a for a in obj["actions"] if isinstance(a, dict) and "action" in a]
                        if acts:
                            return acts[:4]
                    if "action" in obj:
                        return [obj]
            except json.JSONDecodeError:
                pass
        return [{"action": "wait", "seconds": 1.0}]

    @staticmethod
    def _extract_json(raw_text: str) -> dict[str, Any]:
        return VLMBrain._extract_actions(raw_text)[0]

    def _build_user_prompt(
        self,
        instruction: str,
        step_idx: int,
        history: list[dict[str, Any]],
        screen_info: dict[str, Any],
        session_context: dict[str, Any] | None = None,
    ) -> str:
        frontmost = screen_info.get("frontmost_app", "Unknown")
        win_title = screen_info.get("window_title", "")
        capture_mode = screen_info.get("capture_mode", "display")
        installed = screen_info.get("installed_apps", [])
        ui_elements = screen_info.get("ui_elements") or []
        ocr_elements = screen_info.get("ocr_elements") or []
        ui_text = (
            self._format_ui_elements(ui_elements)
            if ui_elements
            else "(none — locate target visually on the screenshot and use click(x, y))"
        )
        ax_interactive_count = sum(
            1 for e in ui_elements
            if e.get("source") == "ax" and e.get("role") != "text"
        )
        ocr_section = ""
        if ax_interactive_count < 12 and ocr_elements:
            existing_keys = {
                (str(e.get("text", "")).strip(), int(e.get("x", 0) or 0), int(e.get("y", 0) or 0))
                for e in ui_elements
                if int(e.get("id", 0) or 0) > 0
            }
            filtered_ocr = [
                e for e in ocr_elements
                if (str(e.get("text", "")).strip(), int(e.get("x", 0) or 0), int(e.get("y", 0) or 0)) not in existing_keys
            ]
            ocr_block = self._format_ocr_context(filtered_ocr, limit=20)
            if ocr_block:
                ocr_section = (
                    "\n\nScreen Text Context (read-only OCR, NOT guaranteed clickable — visually verify on screenshot before clicking):\n"
                    f"{ocr_block}"
                )
        hist_lines = [
            f"- Step {h['step']}: {json.dumps(h['action'], ensure_ascii=False)} -> {json.dumps(h.get('result', {}), ensure_ascii=False)}"
            for h in history[-5:]
        ]
        hist_str = "\n".join(hist_lines) if hist_lines else "(none yet)"

        ctx_block = ""
        if session_context:
            recent = session_context.get("recent_tasks") or []
            scratchpad = str(session_context.get("scratchpad") or "").strip()
            ctx_parts = []
            if recent:
                rec_lines = [
                    f"  * {t.get('instruction', '')} -> {t.get('summary', '')} [{t.get('frontmost_app', '')}]"
                    for t in recent[-3:]
                ]
                ctx_parts.append("Recent Session Tasks:\n" + "\n".join(rec_lines))
            if scratchpad:
                ctx_parts.append(f"Scratchpad (saved info): {scratchpad[:400]}")
            if ctx_parts:
                ctx_block = "\n".join(ctx_parts) + "\n\n"

        # Order stable prefix fields first to maximize vLLM --enable-prefix-caching KV hits
        selected_apps = self._select_prompt_installed_apps(instruction, [str(a) for a in installed])
        return (
            f"Installed Apps: {', '.join(selected_apps)}\n"
            f"User Task: {instruction}\n"
            f"{ctx_block}"
            f"Current Step: {step_idx} | Capture Mode: {capture_mode}\n"
            f"Frontmost App: {frontmost} | Window Title: {win_title}\n"
            f"Recent Steps:\n{hist_str}\n\n"
            f"UI Elements (SoM IDs & 0..1000 coordinates relative to image):\n{ui_text}"
            f"{ocr_section}\n\n"
            f"Return ONLY the next JSON action object:"
        )

    def _try_fast_route(
        self,
        instruction: str,
        step_idx: int,
        history: list[dict[str, Any]],
        screen_info: dict[str, Any],
    ) -> dict[str, Any] | None:
        inst = strip_leading_spoken_filler(instruction)
        installed = [str(a) for a in screen_info.get("installed_apps", [])]
        installed_lower = {a.lower(): a for a in installed}
        frontmost = str(screen_info.get("frontmost_app", "")).strip()

        # Skip fast-route when user references scratchpad/prior task results
        if any(k in inst for k in ("刚才", "上面", "查到的", "复制的", "记下的")):
            return None

        wants_local_app = has_explicit_local_app_intent(inst)

        # NetEase Cloud Music
        if "网易" in inst or "netease" in inst.lower() or ("播放" in inst and ("歌" in inst or "音乐" in inst)):
            explicit_web = any(w in inst.lower() for w in ("网页", "网站", "浏览器", "web"))
            netease_app = find_netease_app(installed)
            if netease_app is not None and not explicit_web:
                is_netease_front = ("netease" in frontmost.lower()) or ("网易" in frontmost)
                has_subtask = any(
                    v in inst
                    for v in ("播放", "放一首", "听", "搜索", "搜", "查找", "查", "输入", "点击", "点一下", "双击", "并", "然后", "接着")
                )
                if step_idx == 1 and not is_netease_front:
                    return {"action": "open_app", "name": netease_app}
                if (
                    not has_subtask
                    and step_idx == 2
                    and history
                    and history[-1]["action"].get("action") == "open_app"
                    and history[-1].get("result", {}).get("ok") is not False
                ):
                    return {"action": "done", "summary": f"已打开 {netease_app}"}
                return None

            if wants_local_app:
                return None

            q = re.sub(
                r"^(?:请|帮我)?(?:打开)?(?:网页版|网站|浏览器)?(?:网易云音乐|网易云|网易|netease\s*music)?(?:网页版|网页|网站)?(?:去|并)?(?:搜索|查找|播放|放一首|听)?\s*",
                "",
                inst,
                flags=re.IGNORECASE,
            )
            q = re.sub(r"(?:的歌|的歌曲|歌曲|音乐)$", "", q).strip(" ，,。？！?!")
            if not q:
                q = inst
            if step_idx == 1:
                return {
                    "action": "open_url",
                    "url": f"https://music.163.com/#/search/m/?s={quote(q)}&type=1",
                }
            return None

        # Bilibili homepage or search
        bili = parse_bilibili_intent(inst)
        if bili is not None:
            kind, clean_q, has_followup = bili
            if kind == "home":
                if step_idx == 1:
                    return {"action": "open_url", "url": "https://www.bilibili.com"}
                if step_idx == 2 and history and history[-1]["action"].get("action") == "open_url":
                    if history[-1].get("result", {}).get("ok") is not False:
                        return {"action": "done", "summary": "已打开哔哩哔哩首页"}
                return None
            if kind == "search":
                if step_idx == 1:
                    return {"action": "open_url", "url": f"https://search.bilibili.com/all?keyword={quote(clean_q)}"}
                if has_followup:
                    return None
                if step_idx == 2 and history and history[-1]["action"].get("action") == "open_url":
                    if history[-1].get("result", {}).get("ok") is not False:
                        return {"action": "done", "summary": f"已在 B 站打开搜索: {clean_q}"}
                return None

        # Web search (with Bilibili window-title awareness)
        m_web = re.match(
            r"^(?:请|帮我)?(?:打开(?:网页|浏览器)[并去]?|上网)?(?:搜索|搜一下|搜一搜|查找|查一下|查询|百度一下)\s*(.+)$",
            inst,
        )
        if m_web:
            query = clean_search_query(m_web.group(1))
            if query:
                win_title = str(screen_info.get("window_title", "")).lower()
                explicit_web = any(w in inst.lower() for w in _EXPLICIT_WEB_SEARCH_MARKERS)
                in_bili_win = ("bilibili" in win_title or "哔哩" in win_title) and not explicit_web
                target_url = (
                    f"https://search.bilibili.com/all?keyword={quote(query)}"
                    if in_bili_win
                    else f"https://www.bing.com/search?q={quote(query)}"
                )
                done_summary = f"已在 B 站打开搜索: {query}" if in_bili_win else f"已打开网页搜索: {query}"
                if step_idx == 1:
                    return {"action": "open_url", "url": target_url}
                if step_idx == 2 and history and history[-1]["action"].get("action") == "open_url":
                    if history[-1].get("result", {}).get("ok") is not False:
                        return {"action": "done", "summary": done_summary}

        # Open installed app (+ optional sub-task)
        m_app = re.match(r"^(?:请|帮我)?(?:打开|启动|切到|切换到)\s*(.+)$", inst)
        if m_app:
            rest_all = re.sub(
                r"^(?:本机上的?|本机的?|本地上的?|本地的?|电脑版的?|桌面版的?|客户端的?|系统的?|自带的?)\s*",
                "",
                m_app.group(1).strip(),
                flags=re.IGNORECASE,
            )
            matched_app = None
            trailing = ""

            aliases = {
                "浏览器": installed_lower.get("google chrome", "Safari"),
                "谷歌浏览器": installed_lower.get("google chrome", "Google Chrome"),
                "google浏览器": installed_lower.get("google chrome", "Google Chrome"),
                "google 浏览器": installed_lower.get("google chrome", "Google Chrome"),
                "网页": installed_lower.get("google chrome", "Safari"),
                "默认浏览器": installed_lower.get("google chrome", "Safari"),
                "chrome": installed_lower.get("google chrome", "Google Chrome"),
                "safari": "Safari",
                "终端": "Terminal",
            }
            for alias, target in aliases.items():
                if rest_all.lower().startswith(alias):
                    matched_app = target
                    trailing = rest_all[len(alias):].strip()
                    break

            if matched_app is None:
                for app_name in sorted(installed, key=len, reverse=True):
                    if len(app_name) >= 2 and rest_all.lower().startswith(app_name.lower()):
                        matched_app = app_name
                        trailing = rest_all[len(app_name):].strip()
                        break

            if matched_app is None and not any(m in rest_all for m in ("并", "然后", "再", "，", ",")):
                fuzzy_app = _resolve_app_name(rest_all.rstrip("。！! "), installed, allow_prefix_in_query=False)
                if fuzzy_app:
                    matched_app = fuzzy_app
                    trailing = ""

            trailing = strip_app_modifiers(trailing)
            if matched_app:
                if step_idx == 1 and frontmost.lower() != matched_app.lower():
                    return {"action": "open_app", "name": matched_app}
                if not trailing and step_idx == 2 and history and history[-1]["action"].get("action") == "open_app":
                    if history[-1].get("result", {}).get("ok") is not False:
                        return {"action": "done", "summary": f"已打开 {matched_app}"}

        return None

    def decide_next_actions(
        self,
        instruction: str,
        step_idx: int,
        history: list[dict[str, Any]],
        screenshot_path: str | None,
        screen_info: dict[str, Any],
        session_context: dict[str, Any] | None = None,
        skill_cache: Any = None,
    ) -> tuple[list[dict[str, Any]], str]:
        fast = self._try_fast_route(instruction, step_idx, history, screen_info)
        if fast is not None:
            return [fast], "fast_route"

        sys_fast = fast_system_shortcut_action(instruction)
        if sys_fast is not None:
            return sys_fast, "sys_fast_route"

        if skill_cache is not None and os.environ.get("SKYDIVE_SKILL_CACHE", "1") != "0":
            replayed = skill_cache.try_replay(instruction, screen_info)
            if replayed:
                return replayed, "skill_cache"

        if os.environ.get("SKYDIVE_FAST_GROUND", "1") != "0":
            grounded = fast_ground_ui_action(instruction, step_idx, screen_info)
            if grounded:
                return grounded, "ax_fast_ground"

        user_prompt = self._build_user_prompt(
            instruction, step_idx, history, screen_info, session_context=session_context
        )
        screenshot_b64 = str(screen_info.get("screenshot_b64") or "").strip() or None
        roi_b64 = str(screen_info.get("roi_b64") or "").strip() or None
        vlm_turns = session_context.get("vlm_turns") if isinstance(session_context, dict) else None

        if self.is_remote:
            auto_fallback = os.environ.get("SKYDIVE_AUTO_FALLBACK_MLX", "1") != "0"
            if auto_fallback and time.monotonic() < self._remote_cooldown_until:
                return self._decide_mlx_batch(user_prompt, screenshot_path), "mlx_fallback"
            try:
                acts, curr_user_content, raw_assistant = self._decide_remote_batch(
                    instruction,
                    step_idx,
                    history,
                    user_prompt,
                    screenshot_path,
                    screenshot_b64=screenshot_b64,
                    roi_b64=roi_b64,
                    screen_info=screen_info,
                    vlm_turns=vlm_turns,
                )
                self._remote_cooldown_until = 0.0
                if isinstance(vlm_turns, list):
                    vlm_turns.append({
                        "instruction": instruction,
                        "user_content": curr_user_content,
                        "assistant": raw_assistant,
                    })
                return acts, "vlm"
            except Exception as exc:
                if not auto_fallback or not self._is_remote_fallback_error(exc):
                    raise
                retry_sec = float(os.environ.get("SKYDIVE_REMOTE_RETRY_SEC", "15.0"))
                self._remote_cooldown_until = time.monotonic() + retry_sec
                print(f"[vlm_brain] Remote VLM unreachable; hot-falling back to local MLX ({exc})", flush=True)
                return self._decide_mlx_batch(user_prompt, screenshot_path), "mlx_fallback"
        return self._decide_mlx_batch(user_prompt, screenshot_path), "vlm"

    async def decide_next_actions_stream(
        self,
        instruction: str,
        step_idx: int,
        history: list[dict[str, Any]],
        screenshot_path: str | None,
        screen_info: dict[str, Any],
        session_context: dict[str, Any] | None = None,
        skill_cache: Any = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[tuple[dict[str, Any], str]]:
        fast = self._try_fast_route(instruction, step_idx, history, screen_info)
        if fast is not None:
            yield fast, "fast_route"
            return

        sys_fast = fast_system_shortcut_action(instruction)
        if sys_fast is not None:
            for act in sys_fast:
                yield act, "sys_fast_route"
            return

        if skill_cache is not None and os.environ.get("SKYDIVE_SKILL_CACHE", "1") != "0":
            replayed = skill_cache.try_replay(instruction, screen_info)
            if replayed:
                for act in replayed:
                    yield act, "skill_cache"
                return

        if os.environ.get("SKYDIVE_FAST_GROUND", "1") != "0":
            grounded = fast_ground_ui_action(instruction, step_idx, screen_info)
            if grounded:
                for act in grounded:
                    yield act, "ax_fast_ground"
                return

        user_prompt = self._build_user_prompt(
            instruction, step_idx, history, screen_info, session_context=session_context
        )
        screenshot_b64 = str(screen_info.get("screenshot_b64") or "").strip() or None
        roi_b64 = str(screen_info.get("roi_b64") or "").strip() or None
        vlm_turns = session_context.get("vlm_turns") if isinstance(session_context, dict) else None

        mlx_tag = "vlm"
        if self.is_remote:
            auto_fallback = os.environ.get("SKYDIVE_AUTO_FALLBACK_MLX", "1") != "0"
            if auto_fallback and time.monotonic() < self._remote_cooldown_until:
                mlx_tag = "mlx_fallback"
            else:
                yielded_any = False
                try:
                    async for act, tag in self._decide_remote_stream(
                        instruction,
                        step_idx,
                        history,
                        user_prompt,
                        screenshot_path,
                        screenshot_b64=screenshot_b64,
                        roi_b64=roi_b64,
                        screen_info=screen_info,
                        vlm_turns=vlm_turns,
                        cancel_event=cancel_event,
                    ):
                        yielded_any = True
                        self._remote_cooldown_until = 0.0
                        yield act, tag
                    self._remote_cooldown_until = 0.0
                    return
                except Exception as exc:
                    if yielded_any or not auto_fallback or not self._is_remote_fallback_error(exc):
                        raise
                    retry_sec = float(os.environ.get("SKYDIVE_REMOTE_RETRY_SEC", "15.0"))
                    self._remote_cooldown_until = time.monotonic() + retry_sec
                    print(f"[vlm_brain] Remote VLM unreachable; hot-falling back to local MLX ({exc})", flush=True)
                    mlx_tag = "mlx_fallback"

        mlx_task = asyncio.create_task(asyncio.to_thread(self._decide_mlx_batch, user_prompt, screenshot_path))
        if cancel_event is not None:
            cancel_task = asyncio.create_task(cancel_event.wait())
            done, _ = await asyncio.wait({mlx_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            cancel_task.cancel()
            if cancel_event.is_set() and not mlx_task.done():
                mlx_task.cancel()
                return
        acts = await mlx_task
        for act in acts:
            yield act, mlx_tag

    def decide_next_action(
        self,
        instruction: str,
        step_idx: int,
        history: list[dict[str, Any]],
        screenshot_path: str | None,
        screen_info: dict[str, Any],
        session_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        actions, _ = self.decide_next_actions(
            instruction,
            step_idx,
            history,
            screenshot_path,
            screen_info,
            session_context=session_context,
            skill_cache=None,
        )
        return actions[0]

    def _decide_mlx_on_worker(self, user_prompt: str, screenshot_path: str | None) -> list[dict[str, Any]]:
        self._ensure_loaded_on_worker()
        import mlx.core as mx
        from mlx_vlm import generate
        from mlx_vlm.prompt_utils import apply_chat_template

        full_prompt = f"{SYSTEM_PROMPT}\n\n{user_prompt}"
        has_img = bool(screenshot_path and os.path.exists(screenshot_path))

        formatted = apply_chat_template(
            self._processor,
            self._model.config,
            full_prompt,
            num_images=1 if has_img else 0,
        )
        res = generate(
            self._model,
            self._processor,
            formatted,
            image=[screenshot_path] if has_img else None,
            max_tokens=220,
            temperature=0.0,
            verbose=False,
        )
        mx.clear_cache()
        raw = getattr(res, "text", str(res))
        return self._extract_actions(raw)

    def _decide_mlx_batch(self, user_prompt: str, screenshot_path: str | None) -> list[dict[str, Any]]:
        return self._executor.submit(self._decide_mlx_on_worker, user_prompt, screenshot_path).result()

    def _build_incremental_step_prompt(
        self,
        step_idx: int,
        history: list[dict[str, Any]],
        screen_info: dict[str, Any],
        updated_instruction: str | None = None,
    ) -> str:
        frontmost = screen_info.get("frontmost_app", "Unknown")
        win_title = screen_info.get("window_title", "")
        capture_mode = screen_info.get("capture_mode", "display")
        ui_elements = screen_info.get("ui_elements") or []
        ocr_elements = screen_info.get("ocr_elements") or []
        ui_text = (
            self._format_ui_elements(ui_elements)
            if ui_elements
            else "(none — locate target visually on the screenshot and use click(x, y))"
        )
        ax_interactive_count = sum(
            1 for e in ui_elements
            if e.get("source") == "ax" and e.get("role") != "text"
        )
        ocr_section = ""
        if ax_interactive_count < 12 and ocr_elements:
            existing_keys = {
                (str(e.get("text", "")).strip(), int(e.get("x", 0) or 0), int(e.get("y", 0) or 0))
                for e in ui_elements
                if int(e.get("id", 0) or 0) > 0
            }
            filtered_ocr = [
                e for e in ocr_elements
                if (str(e.get("text", "")).strip(), int(e.get("x", 0) or 0), int(e.get("y", 0) or 0)) not in existing_keys
            ]
            ocr_block = self._format_ocr_context(filtered_ocr, limit=20)
            if ocr_block:
                ocr_section = (
                    "\n\nScreen Text Context (read-only OCR, NOT guaranteed clickable — visually verify on screenshot before clicking):\n"
                    f"{ocr_block}"
                )
        last_hist = history[-1:] if history else []
        hist_str = (
            "\n".join(
                f"- Step {h['step']}: {json.dumps(h['action'], ensure_ascii=False)} -> {json.dumps(h.get('result', {}), ensure_ascii=False)}"
                for h in last_hist
            )
            if last_hist
            else "(none yet)"
        )
        steer_line = (
            f"Updated User Task (Live Steer — follow this immediately): {updated_instruction}\n"
            if updated_instruction
            else ""
        )
        return (
            f"{steer_line}"
            f"Current Step: {step_idx} | Capture Mode: {capture_mode}\n"
            f"Frontmost App: {frontmost} | Window Title: {win_title}\n"
            f"Latest Action Result:\n{hist_str}\n\n"
            f"Updated UI Elements:\n{ui_text}"
            f"{ocr_section}\n\n"
            f"Return ONLY the next JSON action object:"
        )

    def _build_remote_messages(
        self,
        step_idx: int,
        history: list[dict[str, Any]],
        full_user_prompt: str,
        screenshot_path: str | None,
        screenshot_b64: str | None = None,
        roi_b64: str | None = None,
        screen_info: dict[str, Any] | None = None,
        vlm_turns: list[dict[str, Any]] | None = None,
        instruction: str = "",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        img_b64 = screenshot_b64
        if not img_b64 and screenshot_path and os.path.exists(screenshot_path):
            img_b64 = base64.b64encode(Path(screenshot_path).read_bytes()).decode("ascii")

        if not vlm_turns:
            curr_content: list[dict[str, Any]] = [{"type": "text", "text": full_user_prompt}]
            if img_b64:
                curr_content.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}}
                )
            if roi_b64 and img_b64:
                curr_content.append({"type": "text", "text": "Zoomed 1:1 ROI around previous target:"})
                curr_content.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{roi_b64}"}}
                )
            return [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": curr_content},
            ], curr_content

        # Multi-turn prefix-cached conversation:
        # When roi_b64 is attached on Step >= 2, strip image_url from ALL prior turns so
        # current full screenshot + 1:1 ROI stay within --limit-mm-per-prompt '{"image": 2}'.
        # Otherwise keep image_url on vlm_turns[-1] so Call #2 shares Call #1's exact KV prefix.
        has_roi = bool(roi_b64 and img_b64)
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        last_idx = len(vlm_turns) - 1
        for idx, turn in enumerate(vlm_turns):
            prior_content = turn.get("user_content") or []
            if idx == last_idx and not has_roi:
                preserved = list(prior_content)
            else:
                preserved = [p for p in prior_content if isinstance(p, dict) and p.get("type") != "image_url"]
            messages.append({"role": "user", "content": preserved})
            messages.append({"role": "assistant", "content": str(turn.get("assistant", ""))})

        prev_inst = str(vlm_turns[-1].get("instruction", ""))
        updated_inst = instruction if (instruction and prev_inst and instruction != prev_inst) else None
        inc_prompt = self._build_incremental_step_prompt(
            step_idx,
            history,
            screen_info or {},
            updated_instruction=updated_inst,
        )
        curr_content = [{"type": "text", "text": inc_prompt}]
        if img_b64:
            curr_content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}}
            )
        if has_roi:
            curr_content.append({
                "type": "text",
                "text": "Zoomed 1:1 ROI around previous target (inspect pixels carefully and pick a DIFFERENT target):",
            })
            curr_content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{roi_b64}"}}
            )
        messages.append({"role": "user", "content": curr_content})
        return messages, curr_content

    def _decide_remote_batch(
        self,
        instruction: str,
        step_idx: int,
        history: list[dict[str, Any]],
        user_prompt: str,
        screenshot_path: str | None,
        screenshot_b64: str | None = None,
        roi_b64: str | None = None,
        screen_info: dict[str, Any] | None = None,
        vlm_turns: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        base_url = self._remote_base_url()
        api_key = self._remote_api_key()
        model = self._resolve_remote_model()
        messages, curr_content = self._build_remote_messages(
            step_idx,
            history,
            user_prompt,
            screenshot_path,
            screenshot_b64=screenshot_b64,
            roi_b64=roi_b64,
            screen_info=screen_info,
            vlm_turns=vlm_turns,
            instruction=instruction,
        )
        payload = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": 220,
            "messages": messages,
        }
        resp = self._get_http_client().post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
        )
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"]
        return self._extract_actions(raw), curr_content, str(raw)

    async def prewarm_visual_kv(self, obs: dict[str, Any], partial_text: str) -> None:
        if (
            not self.is_remote
            or os.environ.get("SKYDIVE_SPECULATIVE_KV", "1") == "0"
            or time.monotonic() < self._remote_cooldown_until
        ):
            return
        try:
            installed = [str(a) for a in (obs.get("installed_apps") or [])]
            selected_apps = self._select_prompt_installed_apps(partial_text, installed)
            prefix = f"Installed Apps: {', '.join(selected_apps)}\n"
            now = time.monotonic()
            if prefix == self._last_prewarm_apps_key and (now - self._last_prewarm_prefix_ts) < 30.0:
                return
            self._last_prewarm_apps_key = prefix
            self._last_prewarm_prefix_ts = now

            base_url = self._remote_base_url()
            api_key = self._remote_api_key()
            model = await self._resolve_remote_model_async()
            payload = {
                "model": model,
                "temperature": 0.0,
                "max_tokens": 1,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": [{"type": "text", "text": prefix}]},
                ],
            }
            await self._get_async_http_client().post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
                timeout=3.5,
            )
        except Exception:
            pass

    async def _decide_remote_stream(
        self,
        instruction: str,
        step_idx: int,
        history: list[dict[str, Any]],
        user_prompt: str,
        screenshot_path: str | None,
        screenshot_b64: str | None = None,
        roi_b64: str | None = None,
        screen_info: dict[str, Any] | None = None,
        vlm_turns: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[tuple[dict[str, Any], str]]:
        base_url = self._remote_base_url()
        api_key = self._remote_api_key()
        model = await self._resolve_remote_model_async()
        messages, curr_content = self._build_remote_messages(
            step_idx,
            history,
            user_prompt,
            screenshot_path,
            screenshot_b64=screenshot_b64,
            roi_b64=roi_b64,
            screen_info=screen_info,
            vlm_turns=vlm_turns,
            instruction=instruction,
        )
        payload = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": 220,
            "stream": True,
            "messages": messages,
        }

        extractor = IncrementalActionExtractor()
        yielded_any = False

        async with self._get_async_http_client().stream(
            "POST",
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
        ) as resp:
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            if "text/event-stream" not in ctype:
                body_bytes = await resp.aread()
                data = json.loads(body_bytes.decode("utf-8"))
                raw = data["choices"][0]["message"]["content"]
                if isinstance(vlm_turns, list):
                    vlm_turns.append({
                        "instruction": instruction,
                        "user_content": curr_content,
                        "assistant": str(raw),
                    })
                for act in self._extract_actions(raw):
                    yield act, "vlm"
                return

            async def _next_line(aiter: Any) -> str | None:
                try:
                    return await aiter.__anext__()
                except StopAsyncIteration:
                    return None

            line_iter = resp.aiter_lines()
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return
                line_task = asyncio.create_task(_next_line(line_iter))
                if cancel_event is not None:
                    cancel_task = asyncio.create_task(cancel_event.wait())
                    done, _ = await asyncio.wait({line_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
                    cancel_task.cancel()
                    if cancel_event.is_set() and not line_task.done():
                        line_task.cancel()
                        with contextlib.suppress(BaseException):
                            await line_task
                        return
                line = await line_task
                if line is None:
                    break
                line = line.strip()
                if not line or not line.startswith("data:"):
                    continue
                payload_str = line[5:].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    chunk_json = json.loads(payload_str)
                except json.JSONDecodeError:
                    continue
                choices = chunk_json.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if not piece:
                    continue
                for act in extractor.feed(str(piece)):
                    yielded_any = True
                    yield act, "vlm_stream"
                if extractor.yielded_count >= 4:
                    if isinstance(vlm_turns, list):
                        vlm_turns.append({
                            "instruction": instruction,
                            "user_content": curr_content,
                            "assistant": extractor.buffer,
                        })
                    return

        if isinstance(vlm_turns, list) and extractor.buffer.strip():
            vlm_turns.append({
                "instruction": instruction,
                "user_content": curr_content,
                "assistant": extractor.buffer,
            })

        if not yielded_any:
            for act in self._extract_actions(extractor.buffer):
                yield act, "vlm_stream"


class IncrementalActionExtractor:
    """Incrementally parses streamed {"actions": [{...}, ...]} or single {"action": ...} JSON objects."""

    def __init__(self) -> None:
        self.buffer = ""
        self._in_string = False
        self._escaped = False
        self._brace_depth = 0
        self._bracket_depth = 0
        self._root_is_batch: bool | None = None
        self._obj_start: int | None = None
        self.yielded_count = 0

    def feed(self, chunk: str) -> list[dict[str, Any]]:
        ready: list[dict[str, Any]] = []
        base_idx = len(self.buffer)
        self.buffer += chunk
        for offset, ch in enumerate(chunk):
            pos = base_idx + offset
            if self._in_string:
                if self._escaped:
                    self._escaped = False
                elif ch == "\\":
                    self._escaped = True
                elif ch == '"':
                    self._in_string = False
                continue

            if ch == '"':
                self._in_string = True
                continue

            if ch == "{":
                self._brace_depth += 1
                if self._brace_depth == 1 and self._root_is_batch is None:
                    self._obj_start = pos
                elif self._brace_depth == 2 and self._bracket_depth >= 1:
                    if self._root_is_batch is None:
                        self._root_is_batch = True
                    self._obj_start = pos
            elif ch == "}":
                if self._root_is_batch and self._brace_depth == 2 and self._bracket_depth >= 1 and self._obj_start is not None:
                    snippet = self.buffer[self._obj_start : pos + 1]
                    self._obj_start = None
                    try:
                        obj = json.loads(snippet)
                        if isinstance(obj, dict) and "action" in obj and self.yielded_count < 4:
                            self.yielded_count += 1
                            ready.append(obj)
                    except json.JSONDecodeError:
                        pass
                elif self._brace_depth == 1 and not self._root_is_batch and self._obj_start is not None:
                    snippet = self.buffer[self._obj_start : pos + 1]
                    self._obj_start = None
                    for act in VLMBrain._extract_actions(snippet):
                        if self.yielded_count < 4:
                            self.yielded_count += 1
                            ready.append(act)
                self._brace_depth = max(0, self._brace_depth - 1)
            elif ch == "[":
                if self._brace_depth == 1:
                    self._root_is_batch = True
                    self._obj_start = None
                self._bracket_depth += 1
            elif ch == "]":
                self._bracket_depth = max(0, self._bracket_depth - 1)
        return ready
