import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
import json
import os
from pathlib import Path
import re
import time
from typing import Any

import httpx

from turbo_engine import (
    _resolve_app_name,
    canonical_app_key,
    extract_command_template,
    strip_leading_spoken_filler,
)

DEFAULT_VOKIE_CHAT_URL = ""
DEFAULT_PLANNER_MODEL = "vokie-flash"

_QUOTE_PATTERNS = (
    re.compile(r"“([^”\n]+)”"),
    re.compile(r"‘([^’\n]+)’"),
    re.compile(r"「([^」\n]+)」"),
    re.compile(r"『([^』\n]+)"),
    re.compile(r'"([^"\n]+)"'),
    re.compile(r"'([^'\n]+)'"),
)
_TRIVIAL_SHORT_RE = re.compile(
    r"^(?:暂停|继续|暂停播放|继续播放|恢复播放|播放|下一首|上一首|刷新|返回|后退|前进|"
    r"往下滚|向下滚|向下滚动|往上滚|向上滚|向上滚动|回到顶部|滚到底部|"
    r"放大|缩小|全屏|最小化|静音|取消静音|点它|点这里|点一下|停止|取消)$"
)
_APP_OPEN_PREFIX_RE = re.compile(
    r"^(?:请|帮我)?(?:打开|启动|切到|切换到|回到)\s*([^，,、；;。\s]+)"
)
_MULTI_STEP_MARKERS = (
    "，", ",", "；", ";", "并", "然后", "接着", "之后",
    "新建", "创建", "找到", "进入", "发送", "输入", "回复", "搜索", "打字",
)

PLANNER_SYSTEM_PROMPT = """You are a fast, precise macOS task planner for a desktop computer-use agent.
Given Installed Apps, current Frontmost App, and User Instruction, output ONLY minified valid JSON (no markdown fences, no commentary):
{"app":"<exact entry from Installed Apps or null>","slots":{"$T1":"<verbatim text>"},"steps":[{"id":1,"kind":"open_app|navigate|create_new|search|input_and_send|other","goal":"<concise step <=24 chars>","app":"<for open_app>","text_slot":"<$T1 when typing>","submit":true,"done":"<visible done cue <=20 chars>"}]}

Strict Rules:
1. App Resolution: If the user names an app absent from Installed Apps (e.g. ASR homophone/typo), pick the closest phonetic or spelling match in Installed Apps; NEVER substitute an unrelated popular app (for example, do not guess WeChat when a different app name was spoken). Set "app": null if no plausible match exists.
2. Verbatim Slots: Extract EVERY quoted string or explicit text to type/send/search verbatim into "slots" ($T1, $T2, ...) WITHOUT outer quotes and with ZERO character edits or simplified/traditional conversion.
3. No Skipped Intermediate Steps: Every required intermediate action (such as creating a new session/conversation or entering a target group/chat) MUST be its own step BEFORE "input_and_send".
4. Smart Navigation: Combine "find and enter a chat/group/item" into a single "navigate" step (e.g. 若列表已可见直接点进入 $T1，否则搜索并进入 $T1) so the visual actor avoids unnecessary clicks when already visible.
5. Keep JSON compact with at most 6 steps."""


@dataclass
class PlanStep:
    id: int
    kind: str
    goal: str
    app: str = ""
    text_slot: str = ""
    submit: bool = False
    done_when: str = ""


@dataclass
class TaskPlan:
    instruction: str
    resolved_app: str | None
    slots: dict[str, str] = field(default_factory=dict)
    steps: list[PlanStep] = field(default_factory=list)
    planner_model: str = DEFAULT_PLANNER_MODEL
    elapsed_ms: int = 0


def extract_quoted_literals(instruction: str) -> list[str]:
    """Extract quoted literals in order of appearance without outer quotes."""
    if not instruction:
        return []
    matches: list[tuple[int, str]] = []
    patterns = (
        re.compile(r"“([^”\n]+)”"),
        re.compile(r"‘([^’\n]+)’"),
        re.compile(r"「([^」\n]+)」"),
        re.compile(r"\u300e([^\u300f\n]+)\u300f"),
        re.compile(r"《([^》\n]+)》"),
        re.compile(r'"([^"\n]+)"'),
        re.compile(r"'([^'\n]+)'"),
    )
    occupied: list[tuple[int, int]] = []
    for pat in patterns:
        for m in pat.finditer(instruction):
            span = m.span()
            if any(not (span[1] <= a or span[0] >= b) for a, b in occupied):
                continue
            val = m.group(1).strip()
            if val:
                occupied.append(span)
                matches.append((span[0], val))
    matches.sort(key=lambda x: x[0])
    out: list[str] = []
    seen: set[str] = set()
    for _, val in matches:
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _normalize_chat_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def _candidate_vokie_data_dirs() -> list[Path]:
    dirs: list[Path] = []
    explicit = os.environ.get("VOKIE_USER_DATA_DIR", "").strip()
    if explicit:
        dirs.append(Path(os.path.expanduser(explicit)))
    app_support = Path.home() / "Library" / "Application Support"
    override_name = os.environ.get("VOKIE_DATA_DIR_NAME", "").strip()
    if override_name:
        dirs.append(app_support / override_name)
    for name in ("vokie", "vokie-dev", "com.vokie.native"):
        cand = app_support / name
        if cand not in dirs:
            dirs.append(cand)
    return dirs


def _discover_vokie_http_url() -> str:
    for data_dir in _candidate_vokie_data_dirs():
        cache_file = data_dir / "client-config-cache.json"
        if not cache_file.exists():
            continue
        try:
            rec = json.loads(cache_file.read_text(encoding="utf-8"))
            raw_content = rec.get("contentJSON")
            if isinstance(raw_content, str):
                try:
                    content = json.loads(base64.b64decode(raw_content).decode("utf-8"))
                except Exception:
                    content = json.loads(raw_content)
            elif isinstance(raw_content, dict):
                content = raw_content
            else:
                content = {}
            http_url = str(content.get("http-url") or "").strip()
            if http_url:
                return _normalize_chat_url(http_url)
        except Exception:
            continue

    yaml_path = Path("/Applications/Vokie.app/Contents/Resources/local-config.yaml")
    if yaml_path.exists():
        try:
            for line in yaml_path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped.startswith("http-url:"):
                    val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                    if val:
                        return _normalize_chat_url(val)
        except Exception:
            pass
    return DEFAULT_VOKIE_CHAT_URL


def _parse_iso_expiry(raw_exp: Any) -> float | None:
    if isinstance(raw_exp, (int, float)):
        return float(raw_exp)
    if not isinstance(raw_exp, str) or not raw_exp.strip():
        return None
    s = raw_exp.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _discover_vokie_oauth_token() -> str | None:
    fallback_token: str | None = None
    now = time.time()
    for data_dir in _candidate_vokie_data_dirs():
        session_file = data_dir / ".oauth-session.json"
        if not session_file.exists():
            continue
        try:
            data = json.loads(session_file.read_text(encoding="utf-8"))
            tok = str(data.get("accessToken") or "").strip()
            if not tok:
                continue
            exp = _parse_iso_expiry(data.get("expiresAt"))
            if exp is not None and exp - now > 30:
                return tok
            if fallback_token is None:
                fallback_token = tok
        except Exception:
            continue
    return fallback_token


def resolve_vokie_planner_config() -> tuple[str, str, str | None]:
    """Return (model, chat_completions_url, bearer_token)."""
    model = os.environ.get("SKYDIVE_PLANNER_MODEL", "").strip() or DEFAULT_PLANNER_MODEL
    explicit_url = os.environ.get("SKYDIVE_PLANNER_URL", "").strip()
    url = _normalize_chat_url(explicit_url) if explicit_url else _discover_vokie_http_url()
    token = (
        os.environ.get("SKYDIVE_PLANNER_API_KEY", "").strip()
        or os.environ.get("VOKIE_OAUTH_TOKEN", "").strip()
        or _discover_vokie_oauth_token()
    )
    return model, url, token


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt).strip()
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(txt[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def resolve_and_guard_type_text(
    raw_text: str,
    plan: TaskPlan | None,
    instruction: str,
) -> tuple[str, str | None]:
    """Expand $Tk slot tokens and repair minor VLM typos against verbatim literals."""
    text = "" if raw_text is None else str(raw_text)
    if not text:
        return text, None

    if plan and plan.slots:
        expanded = text
        for key in sorted(plan.slots.keys(), key=len, reverse=True):
            if key and key in expanded:
                expanded = expanded.replace(key, plan.slots[key])
        if expanded != text:
            return expanded, "slot_expand"

    quoted_lits = extract_quoted_literals(instruction)
    m_slot = re.fullmatch(r"\$T(\d+)", text.strip())
    if m_slot and quoted_lits:
        if len(quoted_lits) == 1:
            return quoted_lits[0], "slot_fallback_expand"
        # Pick the longest literal (usually the message payload rather than a short contact/group name).
        # Tie-break toward the last literal in the instruction.
        best_lit = max(enumerate(quoted_lits), key=lambda pair: (len(pair[1]), pair[0]))[1]
        return best_lit, "slot_fallback_expand"

    candidates: list[str] = []
    seen: set[str] = set()
    if plan and plan.slots:
        for val in plan.slots.values():
            if val and val not in seen:
                seen.add(val)
                candidates.append(val)
    for lit in quoted_lits:
        if lit and lit not in seen:
            seen.add(lit)
            candidates.append(lit)

    if not candidates:
        return text, None
    if text in candidates:
        return text, None

    stripped = text.strip()
    outer_pairs = (("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"), ("《", "》"), ('"', '"'), ("'", "'"))
    for left, right in outer_pairs:
        if len(stripped) >= 2 and stripped.startswith(left) and stripped.endswith(right):
            inner = stripped[len(left) : len(stripped) - len(right)]
            if inner in candidates:
                return inner, "strip_outer_quotes"

    # Repair truncated VLM output when it starts with an unmatched quote/book-title mark
    # or is a clean prefix of a longer verbatim candidate (e.g. "《凡人" -> "凡人修仙传").
    core = stripped.lstrip("“‘「『《\"'").rstrip("”’」』》\"'").strip()
    if len(core) >= 2:
        for cand in candidates:
            if len(cand) >= 4 and len(core) < len(cand) and cand.startswith(core):
                return cand, "truncated_prefix_guard"

    best_cand: str | None = None
    best_ratio = 0.0
    for cand in candidates:
        if len(cand) < 4:
            continue
        ratio_len = len(text) / max(1, len(cand))
        if not (0.55 <= ratio_len <= 1.45):
            continue
        sim = SequenceMatcher(None, text, cand).ratio()
        if sim > best_ratio:
            best_ratio = sim
            best_cand = cand

    if best_cand is not None and best_ratio >= 0.65:
        return best_cand, "verbatim_guard"
    return text, None


class TaskPlanner:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=3.0, read=6.5, write=5.0, pool=3.0),
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=120.0),
            )
        return self._client

    @staticmethod
    def is_enabled() -> bool:
        return os.environ.get("SKYDIVE_PLANNER_ENABLED", "0").strip() == "1"

    @staticmethod
    def should_plan(instruction: str, installed_apps: list[str]) -> bool:
        inst = strip_leading_spoken_filler(instruction).strip()
        inst = re.sub(r"(?:[，,；;\s]+|(?:然后|并|并且|接着|之后))+$", "", inst).strip()
        if len(inst) < 4 or _TRIVIAL_SHORT_RE.match(inst):
            return False
        lits = extract_quoted_literals(inst)
        if lits:
            return True
        if installed_apps and extract_command_template(inst, installed_apps) is not None:
            return False
        if any(m in inst for m in _MULTI_STEP_MARKERS):
            return True
        m_open = _APP_OPEN_PREFIX_RE.match(inst)
        if m_open and installed_apps:
            spoken_app = m_open.group(1).strip()
            if spoken_app and _resolve_app_name(spoken_app, installed_apps) is None:
                return True
        return False

    async def plan_task(
        self,
        instruction: str,
        installed_apps: list[str],
        frontmost_app: str = "",
    ) -> TaskPlan | None:
        if not self.is_enabled():
            return None
        model, url, token = resolve_vokie_planner_config()
        if not url or not token:
            return None

        dedup_apps: list[str] = []
        seen_apps: set[str] = set()
        for app in installed_apps:
            s = str(app).strip()
            if s and s.lower() not in seen_apps:
                seen_apps.add(s.lower())
                dedup_apps.append(s)
            if len(dedup_apps) >= 120:
                break

        user_msg = (
            f"Installed Apps: {', '.join(dedup_apps) if dedup_apps else '(unknown)'}\n"
            f"Frontmost App: {frontmost_app or 'Unknown'}\n"
            f"User Instruction: {instruction}"
        )
        t0 = time.monotonic()
        try:
            resp = await self._get_client().post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "model": model,
                    "temperature": 0.0,
                    "max_tokens": 360,
                    "messages": [
                        {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            raw_content = str(data["choices"][0]["message"]["content"])
        except Exception as exc:
            print(f"[planner] skipped ({type(exc).__name__}: {exc})", flush=True)
            return None

        elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
        parsed = _extract_json_object(raw_content)
        if not parsed:
            print(f"[planner] failed to parse JSON from {model}", flush=True)
            return None

        raw_app = parsed.get("app")
        resolved_app: str | None = None
        if isinstance(raw_app, str) and raw_app.strip():
            cand_app = raw_app.strip()
            lower_map = {a.lower(): a for a in dedup_apps}
            if cand_app.lower() in lower_map:
                resolved_app = lower_map[cand_app.lower()]
            else:
                resolved_app = _resolve_app_name(cand_app, dedup_apps)

        slots: dict[str, str] = {}
        raw_slots = parsed.get("slots")
        if isinstance(raw_slots, dict):
            for k, v in raw_slots.items():
                ks = str(k).strip()
                vs = str(v) if v is not None else ""
                if ks and vs:
                    if not ks.startswith("$"):
                        ks = f"${ks}"
                    slots[ks] = vs

        # Ensure deterministic quoted literals are never lost
        existing_vals = set(slots.values())
        next_idx = len(slots) + 1
        for lit in extract_quoted_literals(instruction):
            if lit not in existing_vals:
                while f"$T{next_idx}" in slots:
                    next_idx += 1
                slots[f"$T{next_idx}"] = lit
                existing_vals.add(lit)
                next_idx += 1

        steps: list[PlanStep] = []
        raw_steps = parsed.get("steps")
        if isinstance(raw_steps, list):
            for idx, item in enumerate(raw_steps[:6], start=1):
                if not isinstance(item, dict):
                    continue
                goal = str(item.get("goal") or "").strip()
                if not goal:
                    continue
                kind = str(item.get("kind") or "other").strip() or "other"
                step_app = str(item.get("app") or "").strip()
                if kind == "open_app" and resolved_app:
                    step_app = resolved_app
                text_slot = str(item.get("text_slot") or "").strip()
                if text_slot and not text_slot.startswith("$"):
                    text_slot = f"${text_slot}"
                steps.append(
                    PlanStep(
                        id=int(item.get("id") or idx),
                        kind=kind,
                        goal=goal,
                        app=step_app,
                        text_slot=text_slot,
                        submit=bool(item.get("submit", False)),
                        done_when=str(item.get("done") or item.get("done_when") or "").strip(),
                    )
                )

        if not steps and not slots and not resolved_app:
            return None

        return TaskPlan(
            instruction=instruction,
            resolved_app=resolved_app,
            slots=slots,
            steps=steps,
            planner_model=model,
            elapsed_ms=elapsed_ms,
        )

    @staticmethod
    def format_plan_for_prompt(
        plan: TaskPlan,
        frontmost_app: str,
        completed_slots: set[str] | None = None,
    ) -> str:
        done_slots = completed_slots or set()
        front_key = canonical_app_key(frontmost_app)
        resolved_key = canonical_app_key(plan.resolved_app or "")
        lines: list[str] = ["Execution Plan (follow in strict order; NEVER skip steps):"]
        found_active = False

        for step in plan.steps:
            is_done = False
            if step.kind == "open_app":
                target_key = canonical_app_key(step.app or plan.resolved_app or "")
                if target_key and front_key and (
                    front_key == target_key or frontmost_app.strip().lower() == (step.app or plan.resolved_app or "").strip().lower()
                ):
                    is_done = True
            elif step.kind == "input_and_send" and step.text_slot and step.text_slot in done_slots:
                is_done = True
            elif resolved_key and front_key == resolved_key and step.text_slot and step.text_slot in done_slots:
                is_done = True

            if is_done:
                marker = "[✓]"
            elif not found_active:
                marker = "[→]"
                found_active = True
            else:
                marker = "[ ]"
            done_hint = f" (done when: {step.done_when})" if step.done_when else ""
            lines.append(f"  {marker} {step.id}. [{step.kind}] {step.goal}{done_hint}")

        if plan.resolved_app:
            lines.append(f"Resolved Target App: {plan.resolved_app}")
        if plan.slots:
            lines.append("Verbatim Text Slots (pass '$T1'/'$T2' directly in type_text OR copy character-for-character):")
            for k, v in plan.slots.items():
                lines.append(f"  {k} = {json.dumps(v, ensure_ascii=False)}")
        return "\n".join(lines)
