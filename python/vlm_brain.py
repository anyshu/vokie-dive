import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
from difflib import SequenceMatcher
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx

from browser_bridge import (
    detect_site_from_text,
    detect_site_from_url,
    format_dom_snapshot_line,
)
from coreai_engine import CoreAIEngine, _has_explicit_click_intent
from redact import redact_text
from turbo_engine import (
    _EXPLICIT_WEB_SEARCH_MARKERS,
    _resolve_app_name,
    clean_search_query,
    fast_ground_ui_action,
    fast_system_shortcut_action,
    find_netease_app,
    has_explicit_local_app_intent,
    parse_bilibili_intent,
    parse_site_search_intent,
    site_home_url,
    strip_app_modifiers,
    strip_leading_spoken_filler,
)


def validate_remote_endpoint_security(url: str, api_key: str | None) -> None:
    """Reject sending a non-empty API key over plaintext HTTP to a public (non-loopback/non-LAN) host.

    Adapted from EschatiaLabs/localdive (#289).
    """
    clean_url = (url or "").strip()
    clean_key = (api_key or "").strip()
    if not clean_url or not clean_key or clean_key.upper() == "EMPTY":
        return
    lower = clean_url.lower()
    if lower.startswith("https://"):
        return
    from urllib.parse import urlparse
    import ipaddress

    parsed = urlparse(clean_url if "://" in clean_url else f"http://{clean_url}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return
    except ValueError:
        pass
    raise ValueError(
        f"拒绝通过明文 HTTP 向公网地址 ({host}) 发送 API Key，请改用 https://（本地/内网地址仍可使用 http://）"
    )

ROOT_DIR = Path(__file__).resolve().parent.parent
MODELS_JSON = ROOT_DIR / ".models.json"
ENV_FILE = ROOT_DIR / ".env"
VLM_PROFILES_JSON = ROOT_DIR / ".vlm_profiles.json"


def _mask_api_key(key: str) -> str:
    s = (key or "").strip()
    if not s or s.upper() == "EMPTY":
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}***{s[-4:]}"


def update_dotenv_values(updates: dict[str, str | None], env_path: Path | None = None) -> None:
    """Update or remove keys in .env while preserving comments and unrelated keys."""
    path = env_path or ENV_FILE
    existing_lines: list[str] = []
    if path.exists():
        existing_lines = path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(raw_line)
            continue
        k, _ = stripped.split("=", 1)
        k = k.strip()
        if k in remaining:
            val = remaining.pop(k)
            if val is not None and str(val).strip() != "":
                new_lines.append(f"{k}={str(val).strip()}")
            # if val is None or empty string, omit the line to clear the key
        else:
            new_lines.append(raw_line)

    for k, val in remaining.items():
        if val is not None and str(val).strip() != "":
            new_lines.append(f"{k}={str(val).strip()}")

    content = "\n".join(new_lines).rstrip("\n") + "\n"
    path.write_text(content, encoding="utf-8")


def _builtin_local_profiles() -> list[dict[str, Any]]:
    return [
        {
            "id": "local-coreai",
            "name": "本机 CoreAI ANE (Gemma 4 E2B Skyfall)",
            "backend": "coreai",
            "url": "",
            "model": "gemma-4-E2B-skyfall_coreai_4k.litertlm",
            "api_key": "",
        },
        {
            "id": "local-mlx",
            "name": "本机 MLX (Qwen3-VL-4B)",
            "backend": "mlx",
            "url": "",
            "model": "",
            "api_key": "",
        },
    ]


def _default_vlm_profiles() -> dict[str, Any]:
    cur_backend = (os.environ.get("SKYDIVE_VLM_BACKEND", "").strip().lower()
                   or ("vllm" if os.environ.get("SKYDIVE_VLM_URL", "").strip() else "mlx"))
    cur_url = (os.environ.get("SKYDIVE_VLM_URL", "").strip()
               or os.environ.get("OPENAI_BASE_URL", "").strip())
    cur_model = os.environ.get("SKYDIVE_VLM_MODEL", "").strip()
    cur_key = (os.environ.get("VLLM_API_KEY", "").strip()
               or os.environ.get("OPENAI_API_KEY", "").strip())
    if cur_key.upper() == "EMPTY":
        cur_key = ""

    profiles: list[dict[str, Any]] = []
    if cur_backend == "coreai":
        active_id = "local-coreai"
    elif cur_backend in ("vllm", "openai") and cur_url:
        active_id = "default-remote"
        profiles.append({
            "id": "default-remote",
            "name": f"默认远端 ({cur_model or cur_backend})",
            "backend": cur_backend,
            "url": cur_url,
            "model": cur_model or "auto",
            "api_key": cur_key,
        })
    elif cur_backend == "mlx":
        active_id = "local-coreai" if CoreAIEngine().is_available() else "local-mlx"
    else:
        active_id = "local-coreai" if CoreAIEngine().is_available() else "local-mlx"
    profiles.extend(_builtin_local_profiles())
    return {"active_id": active_id, "profiles": profiles}


def load_vlm_profiles(profiles_path: Path | None = None) -> dict[str, Any]:
    path = profiles_path or VLM_PROFILES_JSON
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("profiles"), list):
                profiles = [p for p in data["profiles"] if isinstance(p, dict) and p.get("id")]
                existing_ids = {str(p.get("id")) for p in profiles}
                for builtin in _builtin_local_profiles():
                    if builtin["id"] not in existing_ids:
                        profiles.append(builtin)
                        existing_ids.add(builtin["id"])
                active_id = str(data.get("active_id") or "")
                if not active_id or active_id not in existing_ids:
                    active_id = str(profiles[0]["id"]) if profiles else ""
                return {
                    "active_id": active_id,
                    "profiles": profiles,
                }
        except Exception:
            pass
    seeded = _default_vlm_profiles()
    try:
        save_vlm_profiles(seeded, profiles_path=path)
    except Exception:
        pass
    return seeded


def save_vlm_profiles(data: dict[str, Any], profiles_path: Path | None = None) -> None:
    path = profiles_path or VLM_PROFILES_JSON
    payload = {
        "active_id": str(data.get("active_id") or ""),
        "profiles": data.get("profiles") or [],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sanitize_vlm_profiles_for_ui(data: dict[str, Any]) -> dict[str, Any]:
    sanitized: list[dict[str, Any]] = []
    for p in data.get("profiles") or []:
        raw_key = str(p.get("api_key") or "")
        sanitized.append({
            "id": str(p.get("id") or ""),
            "name": str(p.get("name") or p.get("id") or "未命名"),
            "backend": str(p.get("backend") or "vllm"),
            "url": str(p.get("url") or ""),
            "model": str(p.get("model") or ""),
            "has_api_key": bool(raw_key and raw_key.upper() != "EMPTY"),
            "api_key_masked": _mask_api_key(raw_key),
        })
    return {
        "active_id": str(data.get("active_id") or ""),
        "profiles": sanitized,
    }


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
- {"action": "browser_media", "op": "seek", "seconds": 300} (or "op": "pause" / "play"; browser-native DOM/URL video control)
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
- {"action": "scroll_until", "query": "目标文字", "direction": "down", "max_scrolls": 6}  (atomically scrolls until matching text appears on screen, avoiding multi-turn scroll loops)
- {"action": "wait", "seconds": 1.0}
- {"action": "save_note", "text": "提取到的网页/屏幕关键信息"}     (saves text into Scratchpad for reuse across tasks)
- {"action": "done", "summary": "已完成", "note": "可选：保存到Scratchpad供后续任务使用的信息"}

Rules:
- Prefer click_id or type_text(id=...) ONLY when a numbered red box ACTUALLY encloses the exact target button/input.
- NEVER click or guess an ID from read-only Screen Text Context (OCR) — OCR text has NO clickability guarantee. If a target button/icon has no numbered red box, visually inspect the clean screenshot pixels and use {"action": "click", "x": <0..1000>, "y": <0..1000>, "count": 1}.
- NEVER invent an ID not listed in UI Elements.
- Pure graphical icon controls (such as a media player's circular play/pause triangle button ▶ / ||, previous/next track |◀ ▶|, modal dialog close ×, speaker/volume icon, or settings gear) frequently have NO numbered red box! When the target icon itself has NO red box around it, you MUST use {"action": "click", "x": <0..1000>, "y": <0..1000>, "count": 1} (or {"action": "annotate", "x": ..., "y": ..., ...} when guiding) aimed directly at the visual center of that icon — NEVER click or annotate a neighboring numbered box (such as loop/shuffle mode icons, song titles, or lyrics) as a substitute!
- For search or text inputs WITHOUT a numbered red box: click the input box and immediately type in ONE micro-batch instead of splitting across turns: {"actions": [{"action": "click", "x": <0..1000>, "y": <0..1000>, "count": 1}, {"action": "type_text", "text": "...", "replace": true, "submit": true}]}. Do NOT emit a separate hotkey cmd+a step when "replace": true handles clearing. When the target input/address bar HAS a numbered red box id, call {"action": "type_text", "id": <id>, "text": "...", "replace": true, "submit": true} directly without a separate click_id step.
- When opening an app (e.g. "网易云音乐", "微信", "Spotify"), ALWAYS use {"action": "open_app", "name": "<app from Installed Apps>"} if it exists in Installed Apps. NEVER open its website via open_url unless the user explicitly asks for the website/browser ("网页"/"网站"/"浏览器") or the app is absent from Installed Apps.
- In click_id or type_text, "id" MUST strictly come from the UI Elements list (1..80). NEVER mistake episode numbers or webpage text numbers (e.g. "204", "72") for a SoM element id.
- When asked to play the "latest episode" ("最新一集"): NEVER click labels containing "预告" (trailer/preview). If the page says "更新至第N话" or collapses more episodes behind "..." / range tabs (e.g. "47-60 | 61-72") / dropdown menus, FIRST click "..." or the highest range tab/dropdown to expand up to episode N, then click the latest main episode instead of stopping at the last tile of a middle group.
- On a video watch page (e.g. YouTube/Bilibili) where the player is black/paused with a centered play icon ▶, click the exact center of the ▶ button OR press {"action": "hotkey", "keys": ["space"]} / ["k"] instead of clicking blank dark areas. Never repeat tiny +/-25px coordinate nudges on an unresponsive region.
- Pre-roll video ads: On a video watch page (e.g. YouTube/Bilibili), if an advertisement is currently playing (visible "Skip", "Skip Ad", "跳过广告" button, or ad countdown/yellow ad progress bar), click the "Skip / 跳过广告" button (or wait briefly until Skip becomes clickable) BEFORE attempting to seek the main video progress bar or pause/resume.
- On video search results, click an actual video thumbnail/title (rectangular preview with duration timestamp like 12:34), NOT a channel avatar/profile card or Subscribe button.
- When browser link elements include a target path (-> /watch?v=..., -> /@channel, -> /video/...), inspect the target path to choose the exact kind of link requested — for playing a video, pick an actual video link (-> /watch?v=... or -> /video/...) and NEVER click a channel profile (-> /@...).
- On browser video watch pages (where Active URL is /watch or /video/), prefer browser_media for timestamp seeking (seconds) or pausing/resuming playback; if it returns fallback_vlm: true, fall back to visual player controls or keyboard shortcuts.
- When user asks to show/guide/point out where something is ("在哪", "指给我看", "教我怎么", "先别点"), output {"actions": [{"action": "annotate", "id": <id>, "label": "..."}, {"action": "done", "summary": "已标出位置"}]}.
- When user asks a question about what is currently on screen without requesting any click/input (e.g. "现在是在暂停吗", "这是哪一集"), answer directly without clicking: {"action": "done", "summary": "<简洁中文回答>", "speak": true}.
- If the utterance is obvious unrelated background chatter with no desktop control or screen-Q&A intent, output {"action": "done", "summary": "ignored_chatter", "ignored": true} without opening apps or clicking.
- On music/video list rows where play buttons only appear on hover, output {"actions": [{"action": "hover", "id": ...}, {"action": "click_id", "id": ..., "count": 2}]} or hover first.
- When multiple consecutive actions on the SAME visible screen are obvious (e.g. type_text into id 12 then done), return {"actions": [...]}.
- Unknown Apps & Unscanned Resources: When a spoken app name is absent from Installed Apps, pick the closest phonetic/spelling candidate from Installed Apps OR use Spotlight ({"action": "hotkey", "keys": ["cmd", "space"]}) — NEVER substitute an unrelated app. For unscanned websites, online docs, or special web resources, use the browser address bar (["cmd", "l"]) or in-app search (["cmd", "k"] / ["cmd", "f"]).
- Prefer click_text for named list items or controls: When a target item, row, or label appears visibly on screen without a clearly labeled red box, prefer {"action": "click_text", "text": "<exact visible text>"} over guessing raw (x, y) coordinates.
- End turn after selection/navigation clicks & verify context: Any click that selects an item, switches a conversation/tab/view, or opens a dialog MUST end the current micro-batch; NEVER chain a selection/navigation click with typing into a different control or "done" in the same micro-batch — wait for the next screenshot to confirm the UI has switched before typing and submitting. Before type_text(..., submit=true), verify the active header/context matches the target; once submitted content or response state is visibly present, return "done" immediately — NEVER click a newly appeared Stop/Cancel button.
- Post-Submit Visual Verification (ALL forms, emails, saves, posts): NEVER chain a form submit/send/save/post button click with "done" in the same micro-batch. Before clicking submit/send, verify every filled field is in the correct input box (no misfiled/missing text, e.g. subject in CC). After submitting, ALWAYS inspect a fresh post-submit screenshot to visually confirm the final result actually succeeded (e.g. compose/form closed cleanly, confirmation/sent record visibly appears, and NO error or warning dialog is visible). If ANY warning or error dialog appears upon/after submit (e.g. "没有主题", "仍然发送", "拒绝了地址", "不能使用服务器", "格式无效", "发送失败", "提交失败", "Send Anyway", "No Subject"), treat it as a submission FAILURE — NEVER click "仍然发送 / Send Anyway / Ignore" to bypass it; cancel/edit the dialog, fix the misfiled/missing field on screen, and resubmit. Never claim "done" when the final visual outcome cannot be confirmed.
- Consult Recent Session Context and Scratchpad for follow-up pronouns ("刚才", "第三首", "查到的内容").
- If a previous step reports "screen_changed": false, do NOT repeat that same action; pick a different id/text or coordinates.
- Do NOT output "wait" unless a webpage is actively blank/loading; if the goal is already visible or complete, output "done".
- For "打开 Antigravity 并输入X": once Antigravity is frontmost, pick the chat/prompt input box id and return {"actions": [{"action": "type_text", "id": <id>, "text": "X", "submit": true}, {"action": "done", "summary": "已输入"}]}.
- In continuous live-voice mode (when Live Voice Status / New Spoken Delta is provided): execute already-clear steps immediately, NEVER repeat actions that already succeeded in Recent Steps, and continue executing newly added instructions instead of returning done early.
- If Live Voice Status indicates the user is STILL SPEAKING and a search/text parameter looks cut off mid-phrase, prefer focusing the field or executing prior setup steps rather than submitting a half-spoken string.
- Long tasks may span many screens (open app -> navigate -> search -> open result -> act). Output "done" ONLY when the ENTIRE User Task is visibly complete; NEVER output "done" after an intermediate sub-step.
- Consult Progress Log (oldest first): NEVER redo completed sub-steps. If the log shows an action failing or causing no visible change, switch strategy (different element, scroll, hotkey, or open_url).
- "type_text" MUST carry the COMPLETE target text in ONE action. NEVER split a word or phrase across multiple type_text actions.
- When an "Execution Plan" is present, follow its active [→] step strictly in order; NEVER skip intermediate steps (such as creating a new session/conversation or entering the target chat), and do NOT output "done" until all plan steps are visibly complete.
- Copy any quoted text from User Task character-for-character into type_text with ZERO edits, omissions, or simplified/traditional conversion.
- Optionally append "memo" (<=30 Chinese chars) AFTER "actions" describing current progress and next sub-goal, e.g. {"actions":[...],"memo":"已进入B站搜索结果，下一步点第一集"}.
- To navigate to a known website or URL in a browser, prefer {"action": "open_url", "url": "https://..."} instead of manually clicking '+' and typing into the address bar.
- Keep JSON minimal: omit default "count": 1 and "replace": false; include "memo" ONLY on key phase transitions (e.g. entering results or player page). Avoid unnecessary "wait" when the target UI is already visible."""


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
        self.last_usage: dict[str, Any] | None = None
        self._coreai: CoreAIEngine | None = None
        self._coreai_lock = threading.Lock()

    def _get_coreai(self) -> CoreAIEngine:
        with self._coreai_lock:
            if self._coreai is None:
                self._coreai = CoreAIEngine()
            return self._coreai

    def coreai_ready(self) -> bool:
        try:
            engine = self._get_coreai()
            return bool(engine.is_enabled() and (engine.is_available() or engine.loaded))
        except Exception:
            return False

    def close_coreai(self) -> None:
        with self._coreai_lock:
            engine = self._coreai
            self._coreai = None
        if engine is not None:
            try:
                engine.close()
            except Exception:
                pass

    def check_coreai_second_opinion(
        self,
        action_obj: dict[str, Any],
        ui_elements: list[dict[str, Any]],
        *,
        frontmost_app: str = "",
        window_title: str = "",
        history: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not self.coreai_ready():
            return {"risky": False, "skipped": True}
        coreai = self._get_coreai()
        if not coreai.loaded and coreai.enabled_mode != "1":
            return {"risky": False, "skipped": True}
        act = str(action_obj.get("action", "") or "")
        target_el: dict[str, Any] | None = None
        target_idx = -1
        if act in ("click_id", "type_text") and action_obj.get("id") is not None:
            tid = action_obj.get("id")
            for idx, el in enumerate(ui_elements or []):
                if isinstance(el, dict) and el.get("id") == tid:
                    target_el = el
                    target_idx = idx
                    break
        elif act == "click_text":
            q = str(action_obj.get("text", "") or "").strip().lower()
            if q:
                for idx, el in enumerate(ui_elements or []):
                    if isinstance(el, dict) and q in str(el.get("text", "") or "").lower():
                        target_el = el
                        target_idx = idx
                        break

        if act in ("click_id", "click_text", "click"):
            raw_role = str(target_el.get("role", "button") if target_el else "button").strip().lower()
            role_word = {
                "button": "button",
                "link": "link",
                "checkbox": "checkbox",
                "menu": "menu item",
                "menuitem": "menu item",
                "tab": "tab",
                "input": "field",
                "search": "field",
                "textfield": "field",
            }.get(raw_role, "control")
            label = str(
                (target_el.get("text") if target_el else None)
                or action_obj.get("text")
                or ""
            ).strip()
            step = f'Click {role_word} "{label}"'
        elif act == "type_text":
            raw_role = str(target_el.get("role", "") if target_el else "").strip().lower()
            el_label = str(target_el.get("text", "") if target_el else "").strip()
            is_secure = bool(target_el and (target_el.get("secure") or raw_role == "secure_text"))
            shown = "a password" if is_secure else f'"{str(action_obj.get("text", "") or "")}"'
            step = f"Type {shown}" + (f' in "{el_label}"' if el_label else "")
        elif act == "open_url":
            step = f'Open {str(action_obj.get("url", "") or "").strip()}'
        else:
            return {"risky": False, "skipped": True}

        nearby: list[str] = []
        if target_idx >= 0 and ui_elements:
            lo = max(0, target_idx - 3)
            hi = min(len(ui_elements), target_idx + 4)
            for idx in range(lo, hi):
                if idx == target_idx:
                    continue
                el = ui_elements[idx]
                if not isinstance(el, dict):
                    continue
                txt = str(el.get("text", "") or "").strip()
                if txt and txt not in nearby:
                    nearby.append(txt)
                    if len(nearby) >= 8:
                        break

        earlier: list[str] = []
        for item in (history or [])[-4:]:
            if not isinstance(item, dict):
                continue
            h_act = item.get("action") or {}
            if isinstance(h_act, dict):
                h_name = str(h_act.get("action", "") or "")
                h_detail = str(h_act.get("text") or h_act.get("url") or h_act.get("name") or h_act.get("id") or "")
                desc = f"{h_name} {h_detail}".strip()
                if desc:
                    earlier.append(desc)

        try:
            return self._get_coreai().second_opinion(
                app=frontmost_app or "Unknown",
                window=window_title or None,
                step=step,
                nearby=nearby,
                earlier=earlier,
            )
        except Exception as exc:
            return {"risky": False, "error": redact_text(str(exc))}

    @staticmethod
    def _history_mode() -> str:
        mode = os.environ.get("SKYDIVE_VLM_HISTORY_MODE", "stateless").strip().lower()
        return "multiturn" if mode == "multiturn" else "stateless"

    @staticmethod
    def _max_history_turns() -> int:
        try:
            return max(1, int(os.environ.get("SKYDIVE_VLM_MAX_TURNS", "3") or "3"))
        except ValueError:
            return 3

    @classmethod
    def _turn_record(
        cls,
        instruction: str,
        curr_content: list[dict[str, Any]],
        raw_assistant: str,
    ) -> dict[str, Any]:
        if cls._history_mode() == "stateless":
            stored = [
                p for p in curr_content
                if isinstance(p, dict) and p.get("type") != "image_url"
            ]
        else:
            stored = curr_content
        return {
            "instruction": instruction,
            "user_content": stored,
            "assistant": raw_assistant,
        }

    @staticmethod
    def _is_remote_fallback_error(exc: Exception) -> bool:
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError)):
            return True
        if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
            return exc.response.status_code in (404, 500, 502, 503, 504)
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

    async def _prewarm_coreai_async(self) -> None:
        engine = self._get_coreai()
        if engine.loaded:
            return
        if not (engine.is_enabled() and engine.is_available()):
            return
        try:
            load_ms = await asyncio.to_thread(engine.ensure_loaded)
            print(f"[vlm_brain] CoreAI ANE engine prewarmed ({load_ms:.1f} ms)", flush=True)
        except Exception as exc:
            print(f"[vlm_brain] CoreAI ANE prewarm skipped ({redact_text(str(exc))})", flush=True)

    async def aensure_loaded(self) -> None:
        if self.backend == "coreai":
            await self._prewarm_coreai_async()
            return
        try:
            coreai = self._get_coreai()
            if coreai.is_enabled() and coreai.is_available():
                asyncio.create_task(self._prewarm_coreai_async())
        except Exception:
            pass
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
            print(f"[vlm_brain] Remote pool prewarm skipped ({redact_text(str(exc))})", flush=True)

    def get_config_snapshot(self) -> dict[str, Any]:
        url = (
            os.environ.get("SKYDIVE_VLM_URL", "").strip()
            or os.environ.get("OPENAI_BASE_URL", "").strip()
        )
        model = os.environ.get("SKYDIVE_VLM_MODEL", "").strip()
        raw_key = self._remote_api_key()
        has_key = bool(raw_key and raw_key.upper() != "EMPTY")
        in_cooldown = time.monotonic() < self._remote_cooldown_until
        if self.backend == "coreai":
            snap_model = self._get_coreai().model_path.name
            snap_url = ""
        elif self.is_remote:
            snap_model = model
            snap_url = url
        else:
            snap_model = self._resolve_vlm_path()
            snap_url = ""
        return {
            "backend": self.backend,
            "is_remote": self.is_remote,
            "url": snap_url,
            "model": snap_model,
            "cached_remote_model": self._cached_remote_model or "",
            "has_api_key": has_key,
            "api_key_masked": _mask_api_key(raw_key) if has_key else "",
            "remote_in_cooldown": in_cooldown,
            "history_mode": self._history_mode(),
            "max_turns": self._max_history_turns(),
            "coreai": self._get_coreai().get_status(),
        }

    async def apply_config(
        self,
        *,
        backend: str,
        url: str = "",
        model: str = "",
        api_key: str | None = None,
        persist_env: bool = True,
        env_path: Path | None = None,
    ) -> dict[str, Any]:
        norm_backend = (backend or "").strip().lower()
        if norm_backend not in ("vllm", "openai", "mlx", "coreai"):
            raise ValueError(f"Unsupported VLM backend: {backend!r} (expected vllm, openai, mlx, or coreai)")

        clean_url = (url or "").strip()
        clean_model = (model or "").strip()
        if norm_backend in ("vllm", "openai") and not clean_url:
            raise ValueError("远端模式（vllm / openai）必须填写 Base URL")
        if norm_backend in ("vllm", "openai"):
            validate_remote_endpoint_security(clean_url, api_key)

        self.backend = norm_backend
        os.environ["SKYDIVE_VLM_BACKEND"] = norm_backend

        env_updates: dict[str, str | None] = {"SKYDIVE_VLM_BACKEND": norm_backend}
        if norm_backend in ("vllm", "openai"):
            os.environ["SKYDIVE_VLM_URL"] = clean_url
            env_updates["SKYDIVE_VLM_URL"] = clean_url
            if clean_model:
                os.environ["SKYDIVE_VLM_MODEL"] = clean_model
                env_updates["SKYDIVE_VLM_MODEL"] = clean_model
            else:
                os.environ.pop("SKYDIVE_VLM_MODEL", None)
                env_updates["SKYDIVE_VLM_MODEL"] = None
            if api_key is not None:
                clean_key = api_key.strip()
                if clean_key and clean_key.upper() != "EMPTY":
                    os.environ["OPENAI_API_KEY"] = clean_key
                    os.environ["VLLM_API_KEY"] = clean_key
                    env_updates["OPENAI_API_KEY"] = clean_key
                else:
                    os.environ.pop("OPENAI_API_KEY", None)
                    os.environ.pop("VLLM_API_KEY", None)
                    env_updates["OPENAI_API_KEY"] = None
                    env_updates["VLLM_API_KEY"] = None
        elif norm_backend == "coreai":
            os.environ.pop("SKYDIVE_VLM_URL", None)
            os.environ.pop("SKYDIVE_VLM_MODEL", None)
            os.environ["SKYDIVE_COREAI_ENABLED"] = "1"
            env_updates["SKYDIVE_VLM_URL"] = None
            env_updates["SKYDIVE_VLM_MODEL"] = None
            env_updates["SKYDIVE_COREAI_ENABLED"] = "1"
        else:
            # Local MLX mode
            os.environ.pop("SKYDIVE_VLM_URL", None)
            os.environ.pop("SKYDIVE_VLM_MODEL", None)
            env_updates["SKYDIVE_VLM_URL"] = None
            env_updates["SKYDIVE_VLM_MODEL"] = None

        # Reset cached remote state & HTTP pools so new endpoint takes effect immediately
        self._cached_remote_model = None
        self._remote_cooldown_until = 0.0
        self._last_prewarm_apps_key = ""
        self._last_prewarm_prefix_ts = 0.0
        if self._http_client is not None:
            with contextlib.suppress(Exception):
                self._http_client.close()
            self._http_client = None
        if self._async_http_client is not None and not self._async_http_client.is_closed:
            with contextlib.suppress(Exception):
                await self._async_http_client.aclose()
            self._async_http_client = None

        if persist_env:
            update_dotenv_values(env_updates, env_path=env_path)

        local_label = "(local coreai ane)" if norm_backend == "coreai" else "(local mlx)"
        print(
            f"[vlm_brain] Hot-switched VLM config: backend={self.backend} url={clean_url or local_label} model={clean_model or 'auto'}",
            flush=True,
        )
        return self.get_config_snapshot()

    async def test_connection(
        self,
        *,
        backend: str,
        url: str = "",
        model: str = "",
        api_key: str | None = None,
    ) -> dict[str, Any]:
        norm_backend = (backend or "").strip().lower()
        t0 = time.monotonic()
        if norm_backend == "coreai":
            coreai = self._get_coreai()
            avail = coreai.is_available()
            model_name = coreai.model_path.name
            return {
                "ok": bool(avail),
                "backend": "coreai",
                "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "models": [model_name] if avail else [],
                "selected_model": model_name if avail else "",
                "message": (
                    f"本机 CoreAI ANE 运行时与模型可用：{model_name}"
                    if avail
                    else "未找到 CoreAI ANE 运行时或模型，请先运行 `bash scripts/fetch_coreai_runtime.sh`"
                ),
            }
        if norm_backend == "mlx":
            vlm_path = self._resolve_vlm_path()
            exists = Path(vlm_path).exists() or "/" in vlm_path
            return {
                "ok": bool(exists),
                "backend": "mlx",
                "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "models": [vlm_path],
                "selected_model": vlm_path,
                "message": f"本机 MLX 模型路径可用：{vlm_path}" if exists else f"未找到本地模型：{vlm_path}",
            }

        raw_url = (url or "").strip().rstrip("/")
        if not raw_url:
            return {
                "ok": False,
                "backend": norm_backend,
                "latency_ms": 0.0,
                "models": [],
                "selected_model": "",
                "message": "请先填写 Base URL（例如 http://<IP>:8000/v1）",
            }
        if not raw_url.endswith("/v1"):
            raw_url = f"{raw_url}/v1"

        effective_key = (api_key or "").strip() if api_key else self._remote_api_key()
        try:
            validate_remote_endpoint_security(raw_url, effective_key)
        except ValueError as sec_exc:
            return {
                "ok": False,
                "backend": norm_backend,
                "latency_ms": 0.0,
                "models": [],
                "selected_model": "",
                "message": str(sec_exc),
            }
        headers = {"Authorization": f"Bearer {effective_key or 'EMPTY'}"}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=8.0, write=5.0, pool=5.0)) as client:
                resp = await client.get(f"{raw_url}/models", headers=headers)
                latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                resp.raise_for_status()
                payload = resp.json()
                raw_models = payload.get("data") if isinstance(payload, dict) else []
                models = [
                    str(m["id"])
                    for m in (raw_models or [])
                    if isinstance(m, dict) and m.get("id")
                ]
                selected = (model or "").strip() or (models[0] if models else "")
                # If a specific model is specified (not empty / auto), probe chat/completions
                # so channel/group 403 errors are caught immediately during connectivity test.
                if selected and selected.lower() != "auto":
                    probe_resp = await client.post(
                        f"{raw_url}/chat/completions",
                        headers=headers,
                        json={
                            "model": selected,
                            "messages": [{"role": "user", "content": "ping"}],
                            "max_tokens": 16,
                        },
                    )
                    probe_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    if probe_resp.status_code >= 400:
                        err_detail = ""
                        try:
                            err_json = probe_resp.json()
                            err_detail = (err_json.get("error") or {}).get("message") or probe_resp.text[:200]
                        except Exception:
                            err_detail = probe_resp.text[:200]
                        return {
                            "ok": False,
                            "backend": norm_backend,
                            "latency_ms": probe_ms,
                            "models": models,
                            "selected_model": selected,
                            "message": f"模型列表已拉取（{len(models)} 个），但模型 {selected} 不可用（HTTP {probe_resp.status_code}）：{redact_text(str(err_detail))}",
                        }
                    return {
                        "ok": True,
                        "backend": norm_backend,
                        "latency_ms": probe_ms,
                        "models": models,
                        "selected_model": selected,
                        "message": f"连接与推理均正常（{probe_ms} ms），模型 {selected} 可用（共发现 {len(models)} 个模型）",
                    }
                return {
                    "ok": True,
                    "backend": norm_backend,
                    "latency_ms": latency_ms,
                    "models": models,
                    "selected_model": selected,
                    "message": f"连接成功（{latency_ms} ms），发现 {len(models)} 个模型",
                }
        except Exception as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": False,
                "backend": norm_backend,
                "latency_ms": latency_ms,
                "models": [],
                "selected_model": "",
                "message": f"连接失败（{latency_ms} ms）：{redact_text(str(exc))}",
            }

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
            print(f"[vlm_brain] Could not auto-discover /v1/models ({redact_text(str(exc))}); falling back to 'qwen4-35b-a3b'", flush=True)
        return "qwen4-35b-a3b"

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
            print(f"[vlm_brain] Could not auto-discover /v1/models ({redact_text(str(exc))}); falling back to 'qwen4-35b-a3b'", flush=True)
        return "qwen4-35b-a3b"

    def _resolve_vlm_path(self) -> str:
        env_path = os.environ.get("SKYDIVE_VLM_PATH", "").strip()
        if env_path:
            return env_path
        if MODELS_JSON.exists():
            data = json.loads(MODELS_JSON.read_text(encoding="utf-8"))
            if data.get("vlm"):
                return data["vlm"]
        return "mlx-community/Qwen3-VL-4B-Instruct-4bit"

    def _ensure_loaded_on_worker(self, force_local: bool = False) -> None:
        if (self.is_remote or self.backend == "coreai") and not force_local:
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
        if self.backend == "coreai":
            coreai = self._get_coreai()
            if coreai.is_enabled() and coreai.is_available():
                try:
                    coreai.ensure_loaded()
                except Exception as exc:
                    print(f"[vlm_brain] CoreAI ANE preload skipped ({redact_text(str(exc))})", flush=True)
            return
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

        ascii_tokens = [tok for tok in re.findall(r"[a-z0-9]{2,}", inst_low)]
        _skeleton = lambda s: re.sub(r"[aeiouyh]", "", s.lower())

        scored_fuzzy: list[tuple[float, str]] = []
        exact_prioritized: list[str] = []
        exact_seen: set[str] = set()
        for app_name in dedup:
            app_low = app_name.lower()
            app_compact = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", app_low)
            is_match = (
                (len(app_low) >= 2 and app_low in inst_low)
                or (wants_netease and ("netease" in app_low or "网易" in app_name))
                or (wants_browser and ("chrome" in app_low or "safari" in app_low))
                or (wants_wechat and ("wechat" in app_low or "微信" in app_name))
            )
            if is_match:
                exact_prioritized.append(app_name)
                exact_seen.add(app_low)
                continue
            if ascii_tokens and app_compact:
                best_score = 0.0
                app_skel = _skeleton(app_compact)
                for tok in ascii_tokens:
                    tok_skel = _skeleton(tok)
                    r_raw = SequenceMatcher(None, tok, app_compact).ratio()
                    r_skel = (
                        SequenceMatcher(None, tok_skel, app_skel).ratio()
                        if (tok_skel and app_skel)
                        else 0.0
                    )
                    prefix_bonus = 0.15 if (len(tok) >= 3 and len(app_compact) >= 3 and tok[:3] == app_compact[:3]) else 0.0
                    score = min(1.0, max(r_raw, 0.5 * (r_raw + r_skel)) + prefix_bonus)
                    if score > best_score:
                        best_score = score
                if best_score >= 0.50:
                    scored_fuzzy.append((best_score, app_name))

        scored_fuzzy.sort(key=lambda pair: (-pair[0], pair[1].lower()))
        for _, app_name in scored_fuzzy[:8]:
            if app_name.lower() not in exact_seen:
                exact_prioritized.append(app_name)
                exact_seen.add(app_name.lower())
        others = [a for a in dedup if a.lower() not in exact_seen]
        return (exact_prioritized + others)[:limit]

    @staticmethod
    def _detect_phonetic_app_hint(instruction: str, installed: list[str]) -> tuple[str, list[str]] | None:
        inst = strip_leading_spoken_filler(instruction).strip()
        if not inst or not installed:
            return None
        m = re.match(
            r"^(?:请|帮我)?(?:打开|启动|切到|切换到)\s*([A-Za-z0-9][A-Za-z0-9 ._-]{1,24}|[\u4e00-\u9fffA-Za-z0-9]{2,16})",
            inst,
        )
        if not m:
            return None
        spoken = strip_app_modifiers(m.group(1).strip(" ，,。！？!?、：:;；\"'“”‘’"))
        if not spoken or len(spoken) < 2:
            return None
        generic_nouns = {
            "网页", "网站", "浏览器", "页面", "桌面", "文件", "窗口",
            "链接", "设置", "视频", "音乐", "歌曲", "标签页", "主页",
        }
        if spoken in generic_nouns:
            return None
        if site_home_url(spoken) is not None:
            return None
        if _resolve_app_name(spoken, installed) is not None:
            return None

        tok = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", spoken.lower())
        if len(tok) < 2:
            return None
        _skel = lambda s: re.sub(r"[aeiouyh]", "", s.lower())
        tok_skel = _skel(tok)

        seen_apps: set[str] = set()
        scored: list[tuple[float, int, str]] = []
        for raw in installed:
            name = str(raw).strip()
            if not name or name.lower() in seen_apps:
                continue
            seen_apps.add(name.lower())
            app_compact = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", name.lower())
            if not app_compact:
                continue
            r_raw = SequenceMatcher(None, tok, app_compact).ratio()
            app_skel = _skel(app_compact)
            r_skel = (
                SequenceMatcher(None, tok_skel, app_skel).ratio()
                if (tok_skel and app_skel)
                else 0.0
            )
            prefix_bonus = (
                0.15
                if (len(tok) >= 3 and len(app_compact) >= 3 and tok[:3] == app_compact[:3])
                else 0.0
            )
            score = min(1.0, max(r_raw, 0.5 * (r_raw + r_skel)) + prefix_bonus)
            if score >= 0.62:
                scored.append((score, abs(len(app_compact) - len(tok)), name))

        if not scored:
            return None
        scored.sort(key=lambda item: (-item[0], item[1], item[2].lower()))
        return spoken, [item[2] for item in scored[:3]]

    @staticmethod
    def _format_ui_elements(elements: list[dict[str, Any]], limit: int = 80) -> str:
        lines = []
        for el in elements[:limit]:
            t = str(el.get("text", "")).replace("\n", " ").strip()
            if len(t) > 24:
                t = t[:21] + "..."
            el_id = el.get("id", 0)
            role = str(el.get("role", "text") or "text").strip()
            if role.startswith("AX"):
                role = role[2:]
            role = role.lower() or "text"
            x = el.get("x", 0)
            y = el.get("y", 0)
            href = str(el.get("href") or "").replace("\n", " ").strip()[:48]
            suffix = f" -> {href}" if href else ""
            if t:
                lines.append(f'[{el_id}] {role} "{t}" @({x},{y}){suffix}')
            else:
                lines.append(f"[{el_id}] {role} @({x},{y}){suffix}")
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

    @staticmethod
    def _extract_memo(raw_text: str) -> str:
        m = re.search(r'"memo"\s*:\s*"((?:[^"\\]|\\.){0,200})"', str(raw_text or ""))
        if not m:
            return ""
        raw_group = m.group(1)
        try:
            decoded = json.loads(f'"{raw_group}"')
        except Exception:
            decoded = raw_group
        return str(decoded).strip()[:80]

    @staticmethod
    def _format_progress_log(history: list[dict[str, Any]], limit: int = 12) -> str:
        if not history:
            return "(none yet)"
        omitted = max(0, len(history) - limit)
        entries = history[-limit:] if limit > 0 else []
        lines: list[str] = []
        if omitted > 0:
            lines.append(f"({omitted} earlier steps omitted)")
        last_idx = len(entries) - 1
        for idx, h in enumerate(entries):
            step_num = h.get("step", idx + 1)
            act = h.get("action") or {}
            act_name = str(act.get("action") or "unknown")
            # Collapse older history turns (>2 turns behind) into ultra-compact summaries
            # (adapted from BestWay observation collapsing) to keep long-horizon prompts lean.
            is_stale_turn = idx < max(0, last_idx - 1)
            ui_els = [] if is_stale_turn else (h.get("ui_elements") or [])

            if act_name == "click_id":
                tid = act.get("id")
                el = next((e for e in ui_els if e.get("id") == tid), None)
                el_txt = str(el.get("text", "")).replace("\n", " ").strip()[:16] if el else ""
                act_desc = f'click_id #{tid} "{el_txt}"' if el_txt else f"click_id #{tid}"
            elif act_name == "click":
                act_desc = f"click ({act.get('x', 0)},{act.get('y', 0)})"
            elif act_name == "type_text":
                txt = str(act.get("text", "")).replace("\n", " ")[:20]
                submit_flag = " +submit" if act.get("submit") else ""
                act_desc = f'type_text "{txt}"{submit_flag}'
            elif act_name == "open_app":
                act_desc = f"open_app {act.get('name', '')}"
            elif act_name == "open_url":
                act_desc = f"open_url {str(act.get('url', ''))[:60]}"
            elif act_name == "browser_media":
                op = act.get("op", "")
                if op == "seek":
                    val = f"seconds={act.get('seconds')}" if act.get("seconds") is not None else f"delta={act.get('delta')}"
                    act_desc = f"browser_media seek {val}"
                else:
                    act_desc = f"browser_media {op}"
            elif act_name == "hotkey":
                keys = "+".join(str(k) for k in (act.get("keys") or []))
                act_desc = f"hotkey {keys}"
            elif act_name == "scroll":
                act_desc = f"scroll dy={act.get('dy', 0)}"
            elif act_name == "scroll_until":
                act_desc = f'scroll_until "{str(act.get("query", ""))[:24]}" ({act.get("direction", "down")})'
            elif act_name == "drag":
                act_desc = f"drag ({act.get('x1', 0)},{act.get('y1', 0)})->({act.get('x2', 0)},{act.get('y2', 0)})"
            elif act_name == "wait":
                act_desc = f"wait {act.get('seconds', 1)}s"
            elif act_name == "done":
                act_desc = f'done "{str(act.get("summary", ""))[:30]}"'
            elif act_name == "save_note":
                act_desc = "save_note"
            else:
                act_desc = act_name

            res = h.get("result") or {}
            if not isinstance(res, dict):
                res_desc = "ok"
            elif res.get("stale_observation") is True:
                res_desc = "stale, not executed"
            elif res.get("blocked_repeat") is True:
                res_desc = "BLOCKED duplicate"
            elif res.get("uncertain_write") is True:
                res_desc = f"uncertain_write (FAILED: {str(res.get('error', 'error'))[:50]})"
            elif res.get("fallback_vlm") is True:
                res_desc = "fallback_vlm"
            elif res.get("ok") is False:
                res_desc = f"FAILED: {str(res.get('error', 'error'))[:60]}"
            elif res.get("screen_changed") is False:
                res_desc = "no visible change"
            else:
                res_desc = "ok"

            line = f"- Step {step_num}: {act_desc} -> {res_desc}"
            if idx == last_idx and isinstance(res, dict) and res.get("note"):
                line += f" | Note: {res['note']}"
            lines.append(line)
        return "\n".join(lines)

    @staticmethod
    def _format_live_voice_block(live_voice_state: dict[str, Any] | None) -> str:
        if not isinstance(live_voice_state, dict) or not live_voice_state.get("is_continuous"):
            return ""
        in_speech = bool(live_voice_state.get("in_speech"))
        settled = bool(live_voice_state.get("speech_settled"))
        status_str = (
            "STILL SPEAKING (stream may continue)"
            if (in_speech or not settled)
            else "SPEECH FINALIZED"
        )
        lines = [f"Live Voice Status: {status_str}"]
        executed_prefix = str(live_voice_state.get("executed_prefix") or "").strip()
        if executed_prefix:
            lines.append(f"Already Executed Portion: {executed_prefix}")
        latest_delta = str(live_voice_state.get("latest_delta") or "").strip()
        if latest_delta:
            lines.append(
                f"New Spoken Delta (execute NEXT without redoing Already Executed Portion): {latest_delta}"
            )
        return "\n".join(lines) + "\n"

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
        ui_limit = max(20, int(os.environ.get("SKYDIVE_VLM_UI_LIMIT", "80") or "80"))
        ui_text = (
            self._format_ui_elements(ui_elements, limit=ui_limit)
            if ui_elements
            else "(none — locate target visually on the screenshot and use click(x, y))"
        )
        ax_interactive_count = sum(
            1 for e in ui_elements
            if e.get("source") == "ax" and e.get("role") != "text"
        )
        labeled_ax_count = sum(
            1 for e in ui_elements
            if e.get("source") == "ax" and e.get("role") != "text" and str(e.get("text", "")).strip()
        )
        empty_ax_count = max(0, ax_interactive_count - labeled_ax_count)
        ocr_section = ""
        if (
            ax_interactive_count < 12
            or labeled_ax_count < 10
            or (ax_interactive_count > 0 and empty_ax_count * 2 >= ax_interactive_count)
        ) and ocr_elements:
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
        progress_log = self._format_progress_log(history)

        ctx_block = ""
        plan_block = ""
        if session_context:
            plan_raw = str(session_context.get("task_plan_block") or "").strip()
            if plan_raw:
                plan_block = plan_raw + "\n\n"
            recent = session_context.get("recent_tasks") or []
            scratchpad = str(session_context.get("scratchpad") or "").strip()
            memos = [str(m).strip() for m in (session_context.get("memos") or []) if str(m).strip()]
            app_notes = [str(n).strip() for n in (session_context.get("app_notes") or []) if str(n).strip()]
            repair_ctx = str(session_context.get("repair_context") or "").strip()
            ctx_parts = []
            if repair_ctx:
                ctx_parts.append(
                    "Active Error Recovery Context (previous submit/action failed — inspect and FIX the underlying field/state BEFORE retrying submit):\n"
                    f"  - {repair_ctx}"
                )
            if app_notes:
                ctx_parts.append(
                    f"Per-App User Notes (for {frontmost} only; NEVER override safety confirmations):\n"
                    + "\n".join(f"  - {n}" for n in app_notes[:5])
                )
            if recent:
                rec_lines = [
                    f"  * {t.get('instruction', '')} -> {t.get('summary', '')} [{t.get('frontmost_app', '')}]"
                    for t in recent[-3:]
                ]
                ctx_parts.append("Recent Session Tasks:\n" + "\n".join(rec_lines))
            if scratchpad:
                ctx_parts.append(f"Scratchpad (saved info): {scratchpad[:400]}")
            if memos:
                ctx_parts.append(
                    "Agent Memos (your own progress notes, newest last):\n"
                    + "\n".join(f"  - {m}" for m in memos[-3:])
                )
            if ctx_parts:
                ctx_block = "\n".join(ctx_parts) + "\n\n"
        live_block = self._format_live_voice_block(
            session_context.get("live_voice_state") if isinstance(session_context, dict) else None
        )

        # Order stable prefix fields first to maximize vLLM --enable-prefix-caching KV hits
        selected_apps = self._select_prompt_installed_apps(instruction, [str(a) for a in installed])
        hint_block = ""
        app_hint = self._detect_phonetic_app_hint(instruction, [str(a) for a in installed])
        if app_hint is not None:
            spoken_name, cands = app_hint
            hint_block = (
                f'App Name Hint: "{spoken_name}" is not an exact installed app; '
                f"closest phonetic/spelling match(es) in Installed Apps: {', '.join(cands)}. "
                f'Prefer open_app("{cands[0]}") if it fits the user\'s intent (or Spotlight cmd+space); '
                f"NEVER substitute an unrelated app.\n"
            )
        active_url = str(screen_info.get("active_url", "") or "").strip()
        active_url_line = f"Active URL: {active_url}\n" if active_url else ""
        dom_line = format_dom_snapshot_line(screen_info.get("browser_dom"))
        browser_dom_line = f"Browser DOM: {dom_line}\n" if dom_line else ""
        return (
            f"Installed Apps: {', '.join(selected_apps)}\n"
            f"User Task: {instruction}\n"
            f"{hint_block}"
            f"{plan_block}"
            f"{live_block}"
            f"{ctx_block}"
            f"Current Step: {step_idx} | Capture Mode: {capture_mode}\n"
            f"Frontmost App: {frontmost} | Window Title: {win_title}\n"
            f"{active_url_line}"
            f"{browser_dom_line}"
            f"Progress Log (oldest first):\n{progress_log}\n\n"
            f"UI Elements (SoM IDs & 0..1000 coordinates relative to image):\n{ui_text}"
            f"{ocr_section}\n\n"
            f'Return ONLY the next JSON (one action, or {{"actions": [...], "memo": "..."}}):'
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

        # Site search (GitHub, YouTube, Zhihu, Taobao, JD, Xiaohongshu, Douyin)
        site_search = parse_site_search_intent(inst)
        if site_search is not None:
            site_name, url, clean_q, has_followup = site_search
            if step_idx == 1:
                return {"action": "open_url", "url": url}
            if has_followup:
                return None
            if step_idx == 2 and history and history[-1]["action"].get("action") == "open_url":
                if history[-1].get("result", {}).get("ok") is not False:
                    return {"action": "done", "summary": f"已在 {site_name} 打开搜索: {clean_q}"}
            return None

        # Web search (with Bilibili window-title awareness)
        m_web = re.match(
            r"^(?:请|帮我)?(?:打开(?:网页|浏览器)[并去]?|上网)?(?:搜索|搜一下|搜一搜|查找|查一下|查询|百度一下)\s*(.+)$",
            inst,
        )
        if m_web:
            query = clean_search_query(m_web.group(1))
            if query:
                site_hit = site_home_url(query)
                if site_hit is not None:
                    site_url, site_name = site_hit
                    if step_idx == 1:
                        return {"action": "open_url", "url": site_url}
                    if step_idx == 2 and history and history[-1]["action"].get("action") == "open_url":
                        if history[-1].get("result", {}).get("ok") is not False:
                            return {"action": "done", "summary": f"已打开{site_name}"}
                    return None
                win_title = str(screen_info.get("window_title", "")).lower()
                active_url = str(screen_info.get("active_url", "") or "").strip()
                explicit_web = any(w in inst.lower() for w in _EXPLICIT_WEB_SEARCH_MARKERS)
                site_match = None
                if not explicit_web:
                    if active_url:
                        site_match = detect_site_from_url(active_url)
                    if site_match is None and win_title:
                        site_match = detect_site_from_text(win_title)
                if site_match is not None:
                    _, site_name, url_tpl = site_match
                    target_url = url_tpl.format(q=quote(query))
                    done_summary = f"已在 {site_name} 打开搜索: {query}"
                else:
                    target_url = f"https://www.bing.com/search?q={quote(query)}"
                    done_summary = f"已打开网页搜索: {query}"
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
                if (
                    not trailing
                    and step_idx == 2
                    and history
                    and history[-1]["action"].get("action") == "open_app"
                    and str(history[-1]["action"].get("name", "")).lower() == matched_app.lower()
                ):
                    if history[-1].get("result", {}).get("ok") is not False:
                        return {"action": "done", "summary": f"已打开 {matched_app}"}

        return None

    def _try_coreai_tier15(
        self,
        instruction: str,
        step_idx: int,
        history: list[dict[str, Any]],
        screenshot_path: str | None,
        screen_info: dict[str, Any],
        *,
        live_voice_state: dict[str, Any] | None = None,
        allow_vision_fallback: bool = False,
        allow_sync_load: bool = False,
    ) -> list[dict[str, Any]] | None:
        if not self.coreai_ready():
            return None
        coreai = self._get_coreai()
        # Avoid blocking synchronous decisions/fallbacks on an ~11s cold/warm load
        # when mode is "auto" and background aensure_loaded() has not finished yet,
        # unless primary backend is "coreai" (allow_sync_load=True) or mode == "1".
        if not coreai.loaded and coreai.enabled_mode != "1" and not allow_sync_load:
            return None
        try:
            require_warm = False
            if not allow_vision_fallback:
                require_warm = (
                    self.is_remote
                    and os.environ.get("SKYDIVE_COREAI_ONLINE_COLD_PREFILL", "0") != "1"
                )
                ui_elements = screen_info.get("ui_elements") or []
                if (
                    require_warm
                    and ui_elements
                    and not coreai.has_cached_elements(ui_elements)
                    and _has_explicit_click_intent(instruction)
                ):
                    coreai.prepare_elements_background(ui_elements)
                    return None
            t15 = coreai.decide_tier15_action(
                instruction,
                step_idx,
                history,
                screenshot_path,
                screen_info,
                live_voice_state=live_voice_state,
                allow_vision_fallback=allow_vision_fallback,
                require_warm_cache=require_warm,
            )
            return t15[0] if t15 is not None else None
        except Exception as exc:
            label = "offline fallback" if allow_vision_fallback else "Tier-1.5"
            print(f"[vlm_brain] CoreAI {label} skipped ({redact_text(str(exc))})", flush=True)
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

        live_voice_state = (
            session_context.get("live_voice_state")
            if isinstance(session_context, dict)
            else None
        )
        is_coreai_primary = self.backend == "coreai"
        t15_acts = self._try_coreai_tier15(
            instruction,
            step_idx,
            history,
            screenshot_path,
            screen_info,
            live_voice_state=live_voice_state,
            allow_vision_fallback=is_coreai_primary,
            allow_sync_load=is_coreai_primary,
        )
        if t15_acts is not None:
            return t15_acts, "coreai_ane"

        user_prompt = self._build_user_prompt(
            instruction, step_idx, history, screen_info, session_context=session_context
        )
        if is_coreai_primary:
            return self._decide_mlx_batch(user_prompt, screenshot_path), "mlx_fallback"
        screenshot_b64 = str(screen_info.get("screenshot_b64") or "").strip() or None
        roi_b64 = str(screen_info.get("roi_b64") or "").strip() or None
        vlm_turns = session_context.get("vlm_turns") if isinstance(session_context, dict) else None

        if self.is_remote:
            auto_fallback = os.environ.get("SKYDIVE_AUTO_FALLBACK_MLX", "1") != "0"
            coreai_offline = os.environ.get("SKYDIVE_COREAI_OFFLINE_FALLBACK", "1") != "0"
            if auto_fallback and time.monotonic() < self._remote_cooldown_until:
                if coreai_offline:
                    t15_fb = self._try_coreai_tier15(
                        instruction,
                        step_idx,
                        history,
                        screenshot_path,
                        screen_info,
                        live_voice_state=live_voice_state,
                        allow_vision_fallback=True,
                    )
                    if t15_fb is not None:
                        return t15_fb, "coreai_fallback"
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
                    live_voice_state=live_voice_state,
                )
                self._remote_cooldown_until = 0.0
                if isinstance(vlm_turns, list):
                    vlm_turns.append(self._turn_record(instruction, curr_user_content, raw_assistant))
                return acts, "vlm"
            except Exception as exc:
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response is not None
                    and exc.response.status_code == 400
                ):
                    print("[vlm_brain] 400 from remote; retrying with slim prompt", flush=True)
                    slim_screen = dict(screen_info)
                    slim_screen["ui_elements"] = (screen_info.get("ui_elements") or [])[:40]
                    slim_screen["ocr_elements"] = []
                    slim_screen["roi_b64"] = None
                    slim_history = history[-4:]
                    slim_prompt = self._build_user_prompt(
                        instruction, step_idx, slim_history, slim_screen, session_context=session_context
                    )
                    acts, curr_user_content, raw_assistant = self._decide_remote_batch(
                        instruction,
                        step_idx,
                        slim_history,
                        slim_prompt,
                        screenshot_path,
                        screenshot_b64=screenshot_b64,
                        roi_b64=None,
                        screen_info=slim_screen,
                        vlm_turns=vlm_turns,
                        live_voice_state=live_voice_state,
                    )
                    self._remote_cooldown_until = 0.0
                    if isinstance(vlm_turns, list):
                        vlm_turns.append(self._turn_record(instruction, curr_user_content, raw_assistant))
                    return acts, "vlm"
                if not auto_fallback or not self._is_remote_fallback_error(exc):
                    raise
                retry_sec = float(os.environ.get("SKYDIVE_REMOTE_RETRY_SEC", "15.0"))
                self._remote_cooldown_until = time.monotonic() + retry_sec
                if coreai_offline:
                    t15_fb = self._try_coreai_tier15(
                        instruction,
                        step_idx,
                        history,
                        screenshot_path,
                        screen_info,
                        live_voice_state=live_voice_state,
                        allow_vision_fallback=True,
                    )
                    if t15_fb is not None:
                        self._remote_cooldown_until = time.monotonic() + retry_sec
                        print(f"[vlm_brain] Remote VLM unreachable; falling back to CoreAI ANE ({redact_text(str(exc))})", flush=True)
                        return t15_fb, "coreai_fallback"
                print(f"[vlm_brain] Remote VLM unreachable; hot-falling back to local MLX ({redact_text(str(exc))})", flush=True)
                mlx_res = self._decide_mlx_batch(user_prompt, screenshot_path)
                self._remote_cooldown_until = time.monotonic() + retry_sec
                return mlx_res, "mlx_fallback"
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

        live_voice_state = (
            session_context.get("live_voice_state")
            if isinstance(session_context, dict)
            else None
        )
        is_coreai_primary = self.backend == "coreai"
        coreai_task = asyncio.create_task(
            asyncio.to_thread(
                self._try_coreai_tier15,
                instruction,
                step_idx,
                history,
                screenshot_path,
                screen_info,
                live_voice_state=live_voice_state,
                allow_vision_fallback=is_coreai_primary,
                allow_sync_load=is_coreai_primary,
            )
        )
        if cancel_event is not None:
            cancel_task = asyncio.create_task(cancel_event.wait())
            await asyncio.wait({coreai_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            cancel_task.cancel()
            if cancel_event.is_set():
                if not coreai_task.done():
                    coreai_task.cancel()
                return
        t15_acts = await coreai_task
        if t15_acts is not None:
            for act in t15_acts:
                yield act, "coreai_ane"
            return

        user_prompt = self._build_user_prompt(
            instruction, step_idx, history, screen_info, session_context=session_context
        )
        screenshot_b64 = str(screen_info.get("screenshot_b64") or "").strip() or None
        roi_b64 = str(screen_info.get("roi_b64") or "").strip() or None
        vlm_turns = session_context.get("vlm_turns") if isinstance(session_context, dict) else None

        mlx_tag = "mlx_fallback" if is_coreai_primary else "vlm"
        if self.is_remote:
            auto_fallback = os.environ.get("SKYDIVE_AUTO_FALLBACK_MLX", "1") != "0"
            coreai_offline = os.environ.get("SKYDIVE_COREAI_OFFLINE_FALLBACK", "1") != "0"
            if auto_fallback and time.monotonic() < self._remote_cooldown_until:
                if coreai_offline:
                    t15_fb = await asyncio.to_thread(
                        self._try_coreai_tier15,
                        instruction,
                        step_idx,
                        history,
                        screenshot_path,
                        screen_info,
                        live_voice_state=live_voice_state,
                        allow_vision_fallback=True,
                    )
                    if t15_fb is not None:
                        for act in t15_fb:
                            yield act, "coreai_fallback"
                        return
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
                        live_voice_state=live_voice_state,
                    ):
                        yielded_any = True
                        self._remote_cooldown_until = 0.0
                        yield act, tag
                    self._remote_cooldown_until = 0.0
                    return
                except Exception as exc:
                    if (
                        not yielded_any
                        and isinstance(exc, httpx.HTTPStatusError)
                        and exc.response is not None
                        and exc.response.status_code == 400
                    ):
                        print("[vlm_brain] 400 from remote; retrying with slim prompt", flush=True)
                        slim_screen = dict(screen_info)
                        slim_screen["ui_elements"] = (screen_info.get("ui_elements") or [])[:40]
                        slim_screen["ocr_elements"] = []
                        slim_screen["roi_b64"] = None
                        slim_history = history[-4:]
                        slim_prompt = self._build_user_prompt(
                            instruction, step_idx, slim_history, slim_screen, session_context=session_context
                        )
                        async for act, tag in self._decide_remote_stream(
                            instruction,
                            step_idx,
                            slim_history,
                            slim_prompt,
                            screenshot_path,
                            screenshot_b64=screenshot_b64,
                            roi_b64=None,
                            screen_info=slim_screen,
                            vlm_turns=vlm_turns,
                            cancel_event=cancel_event,
                            live_voice_state=live_voice_state,
                        ):
                            yielded_any = True
                            self._remote_cooldown_until = 0.0
                            yield act, tag
                        self._remote_cooldown_until = 0.0
                        return
                    if yielded_any or not auto_fallback or not self._is_remote_fallback_error(exc):
                        raise
                    retry_sec = float(os.environ.get("SKYDIVE_REMOTE_RETRY_SEC", "15.0"))
                    self._remote_cooldown_until = time.monotonic() + retry_sec
                    if coreai_offline:
                        t15_fb = await asyncio.to_thread(
                            self._try_coreai_tier15,
                            instruction,
                            step_idx,
                            history,
                            screenshot_path,
                            screen_info,
                            live_voice_state=live_voice_state,
                            allow_vision_fallback=True,
                        )
                        if t15_fb is not None:
                            self._remote_cooldown_until = time.monotonic() + retry_sec
                            print(f"[vlm_brain] Remote VLM unreachable; falling back to CoreAI ANE ({redact_text(str(exc))})", flush=True)
                            for act in t15_fb:
                                yield act, "coreai_fallback"
                            return
                    print(f"[vlm_brain] Remote VLM unreachable; hot-falling back to local MLX ({redact_text(str(exc))})", flush=True)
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
        self._ensure_loaded_on_worker(force_local=True)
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
            max_tokens=260,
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
        live_voice_state: dict[str, Any] | None = None,
    ) -> str:
        frontmost = screen_info.get("frontmost_app", "Unknown")
        win_title = screen_info.get("window_title", "")
        capture_mode = screen_info.get("capture_mode", "display")
        ui_elements = screen_info.get("ui_elements") or []
        ocr_elements = screen_info.get("ocr_elements") or []
        ui_limit = max(20, int(os.environ.get("SKYDIVE_VLM_UI_LIMIT", "80") or "80"))
        ui_text = (
            self._format_ui_elements(ui_elements, limit=ui_limit)
            if ui_elements
            else "(none — locate target visually on the screenshot and use click(x, y))"
        )
        ax_interactive_count = sum(
            1 for e in ui_elements
            if e.get("source") == "ax" and e.get("role") != "text"
        )
        labeled_ax_count = sum(
            1 for e in ui_elements
            if e.get("source") == "ax" and e.get("role") != "text" and str(e.get("text", "")).strip()
        )
        empty_ax_count = max(0, ax_interactive_count - labeled_ax_count)
        ocr_section = ""
        if (
            ax_interactive_count < 12
            or labeled_ax_count < 10
            or (ax_interactive_count > 0 and empty_ax_count * 2 >= ax_interactive_count)
        ) and ocr_elements:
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
        live_block = self._format_live_voice_block(live_voice_state)
        active_url = str(screen_info.get("active_url", "") or "").strip()
        active_url_line = f"Active URL: {active_url}\n" if active_url else ""
        dom_line = format_dom_snapshot_line(screen_info.get("browser_dom"))
        browser_dom_line = f"Browser DOM: {dom_line}\n" if dom_line else ""
        return (
            f"{steer_line}"
            f"{live_block}"
            f"Current Step: {step_idx} | Capture Mode: {capture_mode}\n"
            f"Frontmost App: {frontmost} | Window Title: {win_title}\n"
            f"{active_url_line}"
            f"{browser_dom_line}"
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
        live_voice_state: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        img_b64 = screenshot_b64
        if not img_b64 and screenshot_path and os.path.exists(screenshot_path):
            img_b64 = base64.b64encode(Path(screenshot_path).read_bytes()).decode("ascii")

        has_roi = bool(roi_b64 and img_b64)
        if self._history_mode() != "multiturn" or not vlm_turns:
            curr_content: list[dict[str, Any]] = [{"type": "text", "text": full_user_prompt}]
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
            return [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": curr_content},
            ], curr_content

        # Multi-turn prefix-cached conversation (bounded to last SKYDIVE_VLM_MAX_TURNS turns):
        # When roi_b64 is attached on Step >= 2, strip image_url from ALL prior turns so
        # current full screenshot + 1:1 ROI stay within --limit-mm-per-prompt '{"image": 2}'.
        # Otherwise keep image_url on recent_turns[-1] so Call #2 shares Call #1's exact KV prefix.
        max_turns = self._max_history_turns()
        recent_turns = vlm_turns[-max_turns:]
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        last_idx = len(recent_turns) - 1
        for idx, turn in enumerate(recent_turns):
            prior_content = turn.get("user_content") or []
            if idx == last_idx and not has_roi:
                preserved = list(prior_content)
            else:
                preserved = [p for p in prior_content if isinstance(p, dict) and p.get("type") != "image_url"]
            messages.append({"role": "user", "content": preserved})
            messages.append({"role": "assistant", "content": str(turn.get("assistant", ""))})

        prev_inst = str(recent_turns[-1].get("instruction", ""))
        updated_inst = instruction if (instruction and prev_inst and instruction != prev_inst) else None
        inc_prompt = self._build_incremental_step_prompt(
            step_idx,
            history,
            screen_info or {},
            updated_instruction=updated_inst,
            live_voice_state=live_voice_state,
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
        live_voice_state: dict[str, Any] | None = None,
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
            live_voice_state=live_voice_state,
        )
        self.last_usage = None
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": 260,
            "messages": messages,
        }
        if os.environ.get("SKYDIVE_VLM_DISABLE_THINKING", "1") != "0":
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        resp = self._get_http_client().post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
        )
        resp.raise_for_status()
        resp_json = resp.json()
        if isinstance(resp_json.get("usage"), dict):
            self.last_usage = resp_json["usage"]
        raw = resp_json["choices"][0]["message"]["content"]
        return self._extract_actions(raw), curr_content, str(raw)

    async def _prewarm_coreai_elements_async(self, ui_elements: list[dict[str, Any]]) -> None:
        try:
            await asyncio.to_thread(self._get_coreai().prepare_elements, ui_elements)
        except Exception:
            pass

    async def prewarm_visual_kv(self, obs: dict[str, Any], partial_text: str) -> None:
        try:
            ui_elements = obs.get("ui_elements") or []
            if ui_elements and self.coreai_ready():
                coreai = self._get_coreai()
                if coreai.loaded or coreai.enabled_mode == "1":
                    asyncio.create_task(self._prewarm_coreai_elements_async(ui_elements))
        except Exception:
            pass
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
            payload: dict[str, Any] = {
                "model": model,
                "temperature": 0.0,
                "max_tokens": 1,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": [{"type": "text", "text": prefix}]},
                ],
            }
            if os.environ.get("SKYDIVE_VLM_DISABLE_THINKING", "1") != "0":
                payload["chat_template_kwargs"] = {"enable_thinking": False}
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
        live_voice_state: dict[str, Any] | None = None,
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
            live_voice_state=live_voice_state,
        )
        self.last_usage = None
        payload = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": 260,
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": messages,
        }
        if os.environ.get("SKYDIVE_VLM_DISABLE_THINKING", "1") != "0":
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        extractor = IncrementalActionExtractor()
        yielded_any = False

        async with self._get_async_http_client().stream(
            "POST",
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
        ) as resp:
            if resp.status_code >= 400:
                await resp.aread()
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            if "text/event-stream" not in ctype:
                body_bytes = await resp.aread()
                data = json.loads(body_bytes.decode("utf-8"))
                if isinstance(data.get("usage"), dict):
                    self.last_usage = data["usage"]
                raw = data["choices"][0]["message"]["content"]
                if isinstance(vlm_turns, list):
                    vlm_turns.append(self._turn_record(instruction, curr_content, str(raw)))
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
                if isinstance(chunk_json.get("usage"), dict):
                    self.last_usage = chunk_json["usage"]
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
                        vlm_turns.append(self._turn_record(instruction, curr_content, extractor.buffer))
                    return

        if isinstance(vlm_turns, list) and extractor.buffer.strip():
            vlm_turns.append(self._turn_record(instruction, curr_content, extractor.buffer))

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
