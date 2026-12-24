import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
import httpx
import numpy as np
from PIL import Image
from pydantic import BaseModel

from app_notes import app_notes_store
from flashcua.bridge_manager import FlashCUABridgeManager
from flashcua.config import (
    get_active_flashcua_profile,
    has_pyav,
    load_flashcua_profiles,
    probe_native_quic_rtt,
    sanitize_flashcua_profiles_for_ui,
    save_flashcua_profiles,
    test_openai_bridge_target,
)
from browser_bridge import (
    annotate_media_transition,
    canonical_browser_app,
    detect_site_from_url,
    execute_browser_js,
    execute_browser_media_action_async,
    get_active_browser_url,
    get_browser_dom_snapshot,
    is_supported_browser,
    parse_playback_intent,
    parse_video_seek_intent,
    set_active_browser_url,
)
from continuous_stream import (
    classify_action_stream_safety,
    compute_unexecuted_delta,
    extract_closed_executable_prefix,
    has_open_parameter_tail,
    is_possible_interrupt_prefix,
    merge_session_instruction,
    split_spoken_clauses,
)
from planner import (
    TaskPlan,
    TaskPlanner,
    resolve_and_guard_type_text,
)
from turbo_engine import (
    SkillCache,
    _resolve_app_name,
    canonical_app_key,
    find_netease_app,
    has_explicit_local_app_intent,
    headless_web_lookup,
    parse_compound_lookup_and_write,
    try_zero_observe_preflight,
)
from redact import redact_obj, redact_text
from settings_ui import SETTINGS_HTML
from vlm_brain import (
    VLMBrain,
    load_vlm_profiles,
    sanitize_vlm_profiles_for_ui,
    save_vlm_profiles,
)

app = FastAPI(title="Skydive MVP Orchestrator")
brain = VLMBrain()
skill_cache = SkillCache()
task_planner = TaskPlanner()
flashcua_bridge = FlashCUABridgeManager()

FILLER_WORDS = {"嗯", "啊", "呃", "哦", "哎", "额", "um", "uh"}
PAUSE_LISTENING_COMMANDS = {"停止收音", "停止录音", "停止监听", "关闭麦克风", "暂停收音", "暂停监听"}
STOP_COMMANDS = {"停", "停下", "停止", "取消", "别动", "停一下", "停止执行", "全部取消", "全部停止"} | PAUSE_LISTENING_COMMANDS
NON_PREEMPTING_AMBIENT_PHRASES = frozenset({
    "这个", "那个", "什么", "好的", "知道", "知道了", "怎么", "就是", "这样", "那样",
    "对的", "是的", "没事", "明白", "明白了", "收到", "谢谢", "你好", "这里", "那里",
    "刚才", "现在", "可能", "应该", "好像", "挺好", "不错", "可以的", "没关系",
    "行吧", "嗯嗯",
    "well", "yeah", "okay", "ok", "what", "this", "that", "here", "there", "right",
    "thanks", "hello", "hi",
})

MIDFLIGHT_ABANDON_PHRASES = frozenset({
    "算了", "不要了", "不用了", "别弄了", "取消吧", "还是算了", "never mind", "scratch that",
})
CONFIRM_YES = {"确认", "确定", "执行", "可以", "好的", "继续", "同意"}
CONFIRM_NO = {"取消", "不要", "算了", "拒绝", "不执行"}
DEIXIS_ACT_PHRASES = {
    "点它", "点击它", "点一下", "点这个", "点击这个", "就点这个",
    "打开它", "开启", "点开", "点开它", "就是这个", "按它", "按这个",
}
HIGH_RISK_KEYWORDS = (
    "删除", "移除", "清空废纸篓", "格式化", "支付", "付款", "转账",
    "确认购买", "提交订单", "注销", "rm -rf", "sudo rm",
)


def jev_http_base() -> str:
    return os.environ.get("JEV_HTTP_URL", "http://127.0.0.1:18761").rstrip("/")


@dataclass
class TaskItem:
    id: str
    instruction: str
    source: str
    status: str = "queued"
    current_step: int = 0
    step_text: str = ""
    summary: str = ""
    vlm_calls: int = 0
    fast_hits: int = 0
    elapsed_ms: int = 0
    observe_ms: int = 0
    ttfa_ms: int = 0
    exec_ms: int = 0
    accel_tags: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    is_continuous_session: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "instruction": self.instruction,
            "source": self.source,
            "status": self.status,
            "current_step": self.current_step,
            "step_text": self.step_text,
            "summary": self.summary,
            "vlm_calls": self.vlm_calls,
            "fast_hits": self.fast_hits,
            "elapsed_ms": self.elapsed_ms,
            "observe_ms": self.observe_ms,
            "ttfa_ms": self.ttfa_ms,
            "exec_ms": self.exec_ms,
            "accel_tags": self.accel_tags,
            "created_at": self.created_at,
            "is_continuous_session": self.is_continuous_session,
        }


class OrchestratorState:
    def __init__(self) -> None:
        self.jev_ws: Any = None
        self.host_ws: WebSocket | None = None
        self.installed_apps: list[str] = []
        self.host_capabilities: set[str] = set()

        self.speech_prob: float = 0.0
        self.in_speech: bool = False
        self.current_utterance_text: str = ""
        self.last_asr_is_final: bool = False
        self.last_asr_change_ts: float = 0.0

        self.task_queue: asyncio.Queue[TaskItem] = asyncio.Queue()
        self.queued_items: list[TaskItem] = []
        self.running_task: TaskItem | None = None
        self.completed_history: list[TaskItem] = []
        self.cancel_current_event = asyncio.Event()

        self.pending_requests: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.utterance_lock = asyncio.Lock()
        self._last_hud_push_ts: float = 0.0

        self.voiceprint_enrolled: bool = False
        self.voiceprint_armed: bool = False
        self.last_speaker_verified: bool | None = None
        self.last_speaker_prob: float | None = None

        self.session_memory: list[dict[str, Any]] = []
        self.scratchpad: str = ""
        self.pending_confirmation: dict[str, Any] | None = None
        self.confirmation_future: asyncio.Future[bool] | None = None

        self.prefetched_obs: dict[str, Any] | None = None
        self.prefetched_ts: float = 0.0
        self.last_prewarm_app: str = ""
        self.last_prewarm_ts: float = 0.0
        self.prewarm_lock = asyncio.Lock()

        # Full-duplex speech pause & mid-flight steering
        self.speech_onset_ts: float = 0.0
        self.steer_instruction: str | None = None
        self.steer_event = asyncio.Event()

        # Round 2: Deixis Guide->Act follow-up & Cursorless / Dry-Run modes
        self.last_annotated_target: dict[str, Any] | None = None
        self.cursorless: bool = os.environ.get("SKYDIVE_CURSORLESS", "0") == "1"
        self.dry_run: bool = os.environ.get("SKYDIVE_DRY_RUN", "0") == "1"

        # True-stop & utterance deduplication state
        self.listening_paused: bool = False
        self.last_stop_ts: float = 0.0
        self.last_committed_norm: str = ""
        self.last_committed_ts: float = 0.0

        # Round 6: Tri-regime endpointing, speculative prepare_utterance & 15s repeat-scroll memory
        self.last_prepare_sent_ts: float = 0.0
        self.last_preindex_ts: float = 0.0
        self.incomplete_hold_until: float = 0.0
        self.pending_jev_turn_until: float = 0.0
        self.last_scroll_state: dict[str, Any] | None = None

        # Continuous Streaming Execution (live session while speaking)
        self.continuous_execution: bool = os.environ.get("SKYDIVE_CONTINUOUS_EXECUTION", "1") != "0"
        self.voice_engine: str = normalize_voice_engine(os.environ.get("SKYDIVE_VOICE_ENGINE"))
        self.execution_engine: str = normalize_execution_engine(os.environ.get("SKYDIVE_EXECUTION_ENGINE"))
        self.flashcua_status: dict[str, Any] = {
            "host_state": "off",
            "detail": "",
            "rtt_ms": None,
            "answer_ms": None,
            "last_ril": "",
            "last_result": "",
        }
        self.trace_events: list[dict[str, Any]] = []
        self.live_session_task: TaskItem | None = None
        self.live_session_turns: list[str] = []
        self.live_session_steer_notes: list[str] = []
        self.live_session_live_tail: str = ""
        self.live_session_executed_prefix: str = ""
        self.live_goal_version: int = 0
        self.live_speech_settled: bool = True
        self.live_update_event = asyncio.Event()
        self.owner_verified_until: float = 0.0
        self.last_browser_context: dict[str, Any] = {}


def normalize_voice_engine(raw: str | None) -> str:
    norm = (raw or "").strip().lower()
    if norm in ("local", "local_duplex", "local-duplex", "apple", "native", "macos", "duplex"):
        return "local_duplex"
    return "vokie"


def normalize_execution_engine(raw: str | None) -> str:
    norm = (raw or "").strip().lower()
    if norm in ("flashcua", "flash", "ril", "live"):
        return "flashcua"
    return "classic"


TRACE_JSONL_PATH = Path(os.environ.get("SKYDIVE_TRACE_JSONL", "/tmp/skydive_trace.jsonl"))


def record_trace_event(
    stage: str,
    run_id: str = "",
    detail: str = "",
    elapsed_ms: int | float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    evt: dict[str, Any] = {
        "ts": round(time.time(), 3),
        "stage": stage,
        "run_id": run_id,
        "voice_engine": state.voice_engine,
        "detail": redact_text(str(detail))[:200],
    }
    if elapsed_ms is not None:
        evt["elapsed_ms"] = round(float(elapsed_ms), 1)
    if extra:
        evt.update(redact_obj(extra))
    state.trace_events.append(evt)
    if len(state.trace_events) > 200:
        del state.trace_events[:-200]
    try:
        with TRACE_JSONL_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return evt


state = OrchestratorState()


def snapshot_dict() -> dict[str, Any]:
    return {
        "jev_connected": state.jev_ws is not None,
        "host_connected": state.host_ws is not None,
        "vlm_backend": brain.backend,
        "vlm_url": brain.get_config_snapshot().get("url", ""),
        "vlm_model": brain.get_config_snapshot().get("model", ""),
        "voice_engine": state.voice_engine,
        "execution_engine": state.execution_engine,
        "flashcua_status": {
            **state.flashcua_status,
            "bridge": flashcua_bridge.status_dict(),
        },
        "speech_prob": state.speech_prob,
        "in_speech": state.in_speech,
        "live_transcript": state.current_utterance_text,
        "voiceprint_enrolled": state.voiceprint_enrolled,
        "voiceprint_armed": state.voiceprint_armed,
        "pending_confirmation": state.pending_confirmation,
        "scratchpad": state.scratchpad,
        "recent_memory_count": len(state.session_memory),
        "skill_cache_count": len(skill_cache.skills),
        "cursorless": state.cursorless,
        "dry_run": state.dry_run,
        "continuous_execution": state.continuous_execution,
        "live_session_active": state.live_session_task is not None,
        "listening_paused": state.listening_paused,
        "prefetched_app": (
            state.prefetched_obs.get("frontmost_app")
            if state.prefetched_obs and (time.monotonic() - state.prefetched_ts) <= 3.5
            else None
        ),
        "running_task": state.running_task.to_dict() if state.running_task else None,
        "queued_tasks": [t.to_dict() for t in state.queued_items],
        "completed_history": [t.to_dict() for t in state.completed_history[-10:]],
    }


def _should_abort_batch_after_click(
    prev_act_name: str,
    prev_target_id: int | None,
    prev_role: str,
    next_act: dict[str, Any],
) -> bool:
    """Abort micro-batch before cross-control typing or submitting after a non-input click."""
    if prev_act_name not in ("click_id", "click", "click_text"):
        return False
    if not isinstance(next_act, dict) or next_act.get("action") != "type_text":
        return False
    next_id = next_act.get("id")
    if next_id is not None and (prev_act_name != "click_id" or next_id != prev_target_id):
        return True
    if bool(next_act.get("submit")) and prev_role not in ("input", "search", ""):
        return True
    return False


DRY_RUN_INTERCEPTED_ACTIONS = (
    "click_id", "click", "click_text", "right_click", "drag", "hover",
    "type_text", "hotkey", "open_app", "open_url", "browser_media",
    "system_volume", "scroll", "scroll_until", "window_tile",
)


_BROWSER_PRIORITY_ORDER = (
    "Google Chrome",
    "Safari",
    "Arc",
    "Microsoft Edge",
    "Brave Browser",
    "Chromium",
)

_RECENT_WEB_MARKERS = (
    "open_url",
    "已打开网页",
    "已打开youtube",
    "已打开哔哩哔哩",
    "已打开 b 站",
    "已打开b站",
    "已打开github",
    "已打开知乎",
    "已打开淘宝",
    "已打开京东",
    "已打开小红书",
    "已打开抖音",
    "打开搜索",
    "youtube",
    "油管",
    "哔哩",
    "b站",
    "bilibili",
    "github",
    "zhihu",
    "知乎",
    "taobao",
    "淘宝",
    "jd.com",
    "京东",
    "xiaohongshu",
    "小红书",
    "douyin",
    "抖音",
    "http://",
    "https://",
)


def _infer_recent_browser_app(
    frontmost_app: str,
    recent_memory: list[dict[str, Any]],
    installed_apps: list[str],
    last_browser_context: dict[str, Any] | None = None,
) -> str:
    """Infer active browser app from frontmost_app or fresh web-navigation history."""
    direct = canonical_browser_app(frontmost_app)
    if direct is not None:
        return direct
    if (
        not str(frontmost_app or "").strip()
        and isinstance(last_browser_context, dict)
        and last_browser_context
    ):
        ctx_app = canonical_browser_app(str(last_browser_context.get("app", "")))
        ctx_ts = last_browser_context.get("ts")
        ctx_fresh = (
            ctx_app is not None
            and ctx_ts is not None
            and (time.monotonic() - float(ctx_ts)) <= 30.0
        )
        if ctx_fresh and recent_memory and isinstance(recent_memory[-1], dict):
            last_entry = recent_memory[-1]
            last_inst = str(last_entry.get("instruction", ""))
            last_sum = str(last_entry.get("summary", ""))
            if (
                parse_playback_intent(last_inst) is not None
                or parse_video_seek_intent(last_inst) is not None
                or any(tok in last_sum for tok in ("播放", "跳转", "已打开"))
            ):
                return ctx_app
    if not recent_memory:
        return ""
    last = recent_memory[-1]
    if not isinstance(last, dict):
        return ""
    ts = last.get("ts")
    if ts is not None and (time.monotonic() - float(ts)) > 180.0:
        return ""
    last_front = canonical_browser_app(str(last.get("frontmost_app", "")))
    if last_front is not None:
        return last_front
    last_blob = f"{last.get('instruction', '')} {last.get('summary', '')}".lower()
    if any(mk in last_blob for mk in _RECENT_WEB_MARKERS):
        installed_map = {str(a).strip().lower(): str(a).strip() for a in installed_apps}
        for cand in _BROWSER_PRIORITY_ORDER:
            if cand.lower() in installed_map:
                return cand
    return ""


def _resolve_dry_run_preview_element(
    act_name: str,
    action_obj: dict[str, Any],
    ui_elements: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Resolve or synthesize a preview bounding box for dry-run visualization."""
    tid = action_obj.get("id")
    preview_el: dict[str, Any] | None = None
    if act_name in ("click_id", "type_text", "hover", "right_click", "drag") and tid is not None:
        preview_el = next((e for e in ui_elements if e.get("id") == tid), None)
    elif act_name == "click_text":
        q_text = str(action_obj.get("text", "")).strip().lower()
        if q_text:
            matches = [e for e in ui_elements if q_text in str(e.get("text", "")).lower()]
            if matches:
                idx = int(action_obj.get("index", 0) or 0)
                preview_el = matches[idx] if 0 <= idx < len(matches) else matches[0]
    if preview_el is None and (act_name == "click" or tid is None):
        px = int(action_obj["x"]) if action_obj.get("x") is not None else 500
        py = int(action_obj["y"]) if action_obj.get("y") is not None else 500
        preview_el = {
            "id": 0,
            "source": "dry_run",
            "role": "target",
            "text": str(act_name),
            "x": px,
            "y": py,
            "w": 64,
            "h": 36,
        }
    return preview_el


def _percentile_ms(values: list[int], pct: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    if len(s) == 1:
        return int(s[0])
    idx = int(round((pct / 100.0) * (len(s) - 1)))
    idx = max(0, min(len(s) - 1, idx))
    return int(s[idx])


def metrics_dict() -> dict[str, Any]:
    """Compute Doherty-threshold phased latency telemetry from completed_history."""
    completed = [t for t in state.completed_history if t.status == "completed"]
    completed_count = len(completed)
    zero_vlm_count = sum(1 for t in completed if t.vlm_calls == 0)
    zero_vlm_ratio = round(zero_vlm_count / completed_count, 4) if completed_count > 0 else 0.0
    ttfa_vals = [t.ttfa_ms for t in completed]
    elapsed_vals = [t.elapsed_ms for t in completed]
    observe_vals = [t.observe_ms for t in completed]
    exec_vals = [t.exec_ms for t in completed]
    return {
        "completed_count": completed_count,
        "zero_vlm_count": zero_vlm_count,
        "zero_vlm_ratio": zero_vlm_ratio,
        "ttfa_p50_ms": _percentile_ms(ttfa_vals, 50),
        "ttfa_p95_ms": _percentile_ms(ttfa_vals, 95),
        "elapsed_p50_ms": _percentile_ms(elapsed_vals, 50),
        "elapsed_p95_ms": _percentile_ms(elapsed_vals, 95),
        "observe_p50_ms": _percentile_ms(observe_vals, 50),
        "exec_p50_ms": _percentile_ms(exec_vals, 50),
        "skill_cache_count": len(skill_cache.skills),
        "cursorless": state.cursorless,
        "dry_run": state.dry_run,
        "continuous_execution": state.continuous_execution,
        "listening_paused": state.listening_paused,
    }


async def send_host_json(payload: dict[str, Any]) -> bool:
    ws = state.host_ws
    if ws is None:
        return False
    try:
        await ws.send_text(json.dumps(payload, ensure_ascii=False))
        return True
    except Exception:
        return False


async def broadcast_hud_state(force: bool = False) -> None:
    now = time.monotonic()
    if not force and (now - state._last_hud_push_ts) < 0.15:
        return
    state._last_hud_push_ts = now
    running = state.running_task
    await send_host_json(
        {
            "type": "hud_state",
            "speech_prob": state.speech_prob,
            "in_speech": state.in_speech,
            "running_task": running.instruction if running else None,
            "step_text": running.step_text if running else None,
            "queued_count": len(state.queued_items),
            "queued_preview": [t.instruction for t in state.queued_items[:3]],
            "voiceprint_enrolled": state.voiceprint_enrolled,
            "voiceprint_armed": state.voiceprint_armed,
            "pending_confirmation": state.pending_confirmation.get("description") if state.pending_confirmation else None,
            "cursorless": state.cursorless,
            "dry_run": state.dry_run,
            "continuous_execution": state.continuous_execution,
            "voice_engine": state.voice_engine,
            "execution_engine": state.execution_engine,
            "listening_paused": state.listening_paused,
        }
    )


async def sync_voiceprint_status() -> None:
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"{jev_http_base()}/voiceprint")
            if r.status_code == 200:
                data = r.json()
                state.voiceprint_enrolled = bool(data.get("enrolled", False))
                state.voiceprint_armed = bool(data.get("enroll_armed", False))
    except Exception:
        pass


async def _resolve_and_push_flashcua_config(push_switch: bool = False) -> dict[str, Any]:
    profile = get_active_flashcua_profile()
    cfg = await flashcua_bridge.resolve_host_config(profile)
    cfg["dry_run"] = state.dry_run
    if push_switch:
        await send_host_json({
            "type": "set_execution_engine",
            "execution_engine": state.execution_engine,
            "flashcua_config": cfg,
        })
    else:
        await send_host_json({"type": "flashcua_config", "config": cfg})
    return cfg


async def apply_execution_engine_switch(new_engine: str, push_to_host: bool = True) -> None:
    norm = normalize_execution_engine(new_engine)
    prev = state.execution_engine
    state.execution_engine = norm
    if norm == "flashcua":
        if prev != "flashcua":
            if state.running_task is not None:
                state.running_task.status = "cancelled"
                state.running_task.summary = "Switched to flashcua"
                state.cancel_current_event.set()
                await send_host_json({"type": "abort_execution"})
            _reset_live_session_state()
        cfg = await _resolve_and_push_flashcua_config(push_switch=push_to_host)
        record_trace_event("execution_engine_switch", detail=f"flashcua ({cfg.get('mode')})")
    else:
        if prev == "flashcua":
            await send_host_json({"type": "flashcua_stop"})
            if state.running_task is not None and "flashcua_ril" in state.running_task.accel_tags:
                state.running_task.status = "cancelled"
                state.running_task.summary = "Switched to classic"
                state.completed_history.append(state.running_task)
                state.running_task = None
        await flashcua_bridge.stop()
        if push_to_host:
            await send_host_json({
                "type": "set_execution_engine",
                "execution_engine": "classic",
            })
        record_trace_event("execution_engine_switch", detail="classic")
    await broadcast_hud_state(force=True)


async def dispatch_flashcua_instruction(instruction: str, source: str = "voice") -> TaskItem:
    state.last_stop_ts = 0.0
    clean = instruction.strip()
    if state.running_task is not None and "flashcua_ril" in state.running_task.accel_tags:
        prev = state.running_task
        prev.status = "completed"
        prev.summary = prev.summary or "Superseded by new instruction"
        state.completed_history.append(prev)
        if len(state.completed_history) > 20:
            del state.completed_history[:-20]

    item = TaskItem(
        id=uuid.uuid4().hex[:8],
        instruction=clean,
        source=source,
        status="running",
        step_text="⚡️ FlashCUA 执行中...",
        accel_tags=["flashcua_ril"],
    )
    state.running_task = item
    record_trace_event("flashcua_dispatch", run_id=item.id, detail=clean, extra={"source": source})
    await send_host_json({"type": "feedback_sound", "kind": "enqueued"})
    await send_host_json({"type": "flashcua_say", "run_id": item.id, "text": clean})
    await broadcast_hud_state(force=True)
    return item


async def enqueue_task(instruction: str, source: str = "voice") -> TaskItem:
    if state.execution_engine == "flashcua":
        return await dispatch_flashcua_instruction(instruction, source=source)
    state.last_stop_ts = 0.0
    item = TaskItem(
        id=uuid.uuid4().hex[:8],
        instruction=instruction.strip(),
        source=source,
    )
    state.queued_items.append(item)
    await state.task_queue.put(item)
    record_trace_event("enqueue", run_id=item.id, detail=item.instruction, extra={"source": source})
    print(f"[orchestrator] Enqueued task {item.id} ({source}): {item.instruction}", flush=True)
    await send_host_json({"type": "feedback_sound", "kind": "enqueued"})
    await broadcast_hud_state(force=True)
    return item


def _reset_live_session_state() -> None:
    state.live_session_task = None
    state.live_session_turns.clear()
    state.live_session_steer_notes.clear()
    state.live_session_live_tail = ""
    state.live_session_executed_prefix = ""
    state.live_speech_settled = True
    state.live_update_event.set()


async def trigger_stop(
    clear_queue: bool = False,
    reason: str = "stop",
    pause_listening: bool | None = None,
) -> None:
    print(f"[orchestrator] STOP triggered (clear_queue={clear_queue}, reason={reason}, pause_listening={pause_listening})", flush=True)
    state.last_stop_ts = time.monotonic()
    if pause_listening is not None:
        state.listening_paused = bool(pause_listening)
    async with state.utterance_lock:
        state.current_utterance_text = ""
        state.last_asr_is_final = False
        state.last_asr_change_ts = 0.0
        state.incomplete_hold_until = 0.0
        state.pending_jev_turn_until = 0.0
    state.in_speech = False
    state.speech_prob = 0.0
    state.steer_instruction = None
    state.steer_event.clear()
    _reset_live_session_state()

    if state.confirmation_future is not None and not state.confirmation_future.done():
        state.confirmation_future.set_result(False)
    if state.running_task is not None:
        state.running_task.status = "cancelled"
        if reason == "human_mouse_takeover":
            state.running_task.summary = "已手动接管鼠标 (human_mouse_takeover)"
        else:
            state.running_task.summary = f"Stopped ({reason})"
        state.cancel_current_event.set()
        if state.execution_engine == "flashcua":
            asyncio.create_task(send_host_json({"type": "flashcua_stop"}))
            state.completed_history.append(state.running_task)
            if len(state.completed_history) > 20:
                del state.completed_history[:-20]
            state.running_task = None
        else:
            asyncio.create_task(send_host_json({"type": "abort_execution"}))
    elif state.execution_engine == "flashcua":
        asyncio.create_task(send_host_json({"type": "flashcua_stop"}))
    if clear_queue:
        state.last_scroll_state = None
        for item in state.queued_items:
            item.status = "cancelled"
        state.queued_items.clear()
        while not state.task_queue.empty():
            try:
                state.task_queue.get_nowait()
                state.task_queue.task_done()
            except asyncio.QueueEmpty:
                break
    asyncio.create_task(send_host_json({"type": "commit_utterance"}))
    if state.jev_ws is not None:
        with contextlib.suppress(Exception):
            await state.jev_ws.send(json.dumps({"type": "reset"}))
    await broadcast_hud_state(force=True)


def normalize_command(text: str) -> str:
    return text.strip().rstrip("。！!，,？? ")


def _normalize_deixis_phrase(text: str) -> str:
    cleaned = normalize_command(text)
    cleaned = re.sub(r"^(?:请|帮我|麻烦你|麻烦|给我)+\s*", "", cleaned)
    return normalize_command(cleaned)


COMMAND_VERBS = (
    "打开", "启动", "切到", "切换", "关闭", "关掉", "退出",
    "输入", "打字", "写进", "写入", "写一下", "写个", "写一段", "写到", "帮我写", "发送",
    "搜索", "搜一下", "搜一搜", "搜个", "查找", "查一下", "查询",
    "网页", "浏览器", "百度", "谷歌", "必应", "哔哩", "b站", "网易", "音乐",
    "播放", "播一下", "放一下", "放一首", "听歌", "听音乐", "听一首", "听一下", "暂停",
    "点击", "点一下", "点开", "双击",
    "切一下", "切一首", "换歌", "换首歌", "这首歌", "那首歌", "歌曲",
    "在哪", "指给我看", "教我",
    "滚动", "往下", "往上", "翻页", "page down", "page up", "再滑", "再滚",
    "回车", "复制", "粘贴", "刷新", "返回", "新建", "保存",
    "后退", "前进", "撤销", "撤回", "重做", "恢复撤销", "反撤销", "redo",
    "页内查找", "页面查找", "网页查找", "放大", "缩小",
    "顶部", "底部", "音量", "静音", "标签页",
    "第一", "第二", "第三", "第四", "第五",
    "下一首", "上一首", "换一首", "切歌", "下一个", "上一个", "下一集", "上一集", "换一个", "再来一次",
    "下一页", "上一页", "回退", "找到", "进入", "发消息", "发一条", "发个", "开一个", "创建", "登录", "回复", "选择",
    "继续", "确认", "取消", "大声", "小声", "全屏", "最大化", "最小化",
    "分屏", "左半屏", "右半屏", "居中",
)
_LONG_TASK_VERBS = (
    "打开", "搜索", "查找", "播放", "点击", "点开", "输入", "发送",
    "发一条", "发消息", "发个", "找到", "进入", "开一个", "创建",
    "切换", "切到", "登录", "回复", "选择", "关闭", "下载", "上传", "返回", "回退",
)
_SITE_WORDS = (
    "b站", "哔哩", "bilibili", "youtube", "油管", "知乎", "淘宝", "京东",
    "小红书", "抖音", "微信", "github", "谷歌", "百度", "浏览器",
)
BARE_INCOMPLETE_TAILS = {"打开", "启动", "搜索", "查找", "输入", "播放", "点击"}
_CHATTER_OPENER_RE = re.compile(
    r"^(?:你们|他们|她们|大家|有人|感觉|我觉得|我感觉|其实|所以|但是|不过|因为|如果|好像|应该|不是不是|就是说|意思是|对啊|是吧|这个哪个|低一点点)"
)
_CHATTER_DISCUSSION_MARKERS = ("是不是", "对不对", "有没有", "这玩意", "为什么", "干嘛", "啥意思", "没有对啊")
_COMMAND_PREFIXES = (
    "打开", "开启", "启动", "切到", "切换", "关闭", "退出",
    "搜索", "搜", "查找", "查", "播放", "放一首", "点播",
    "点击", "点一下", "点开", "点这", "点那", "双击",
    "输入", "打字", "写", "听", "发送", "帮我", "请", "给我", "麻烦", "把", "换",
    "滚动", "往下", "往上", "翻页", "放大", "缩小", "返回", "回退", "找到", "进入", "刷新",
    "撤销", "重做", "新建", "保存", "复制", "粘贴",
    "全屏", "最大化", "最小化", "分屏", "左半屏", "右半屏", "居中",
    "静音", "大声", "小声", "暂停", "继续",
)

_TRAILING_PAUSE_PUNCT = frozenset("，,、：:；;…")
_TERMINAL_PUNCT = frozenset("。！？!?")
_ALL_TRAILING_PUNCT = "，。！？；,!?;、：:…."
_UNFINISHED_OP_CHARS = frozenset("/\\:+*÷×−＋－＝=-(")
_CN_CONJUNCTION_SUFFIX_RE = re.compile(
    r"(?:然后|接下来|紧接着|接着|随后|并且|而且|以及|或者|还是|如果|假如|要是|因为|所以|但是|不过|还有|另外|顺便|不仅|除了|只要|除非|虽然|(?<![不一重])再|(?<![\u4e00-\u9fff])并|(?<![总求中饱柔温])和|跟|(?<![给赋授参])与)$"
)
_EN_CONJUNCTION_SUFFIX_RE = re.compile(
    r"\b(?:and|then|next|or|if|but|so|because|also|plus|with|after|while|before|until|unless)$",
    re.IGNORECASE,
)
_FILLER_SUFFIX_RE = re.compile(
    r"(?:那个啥|那个|这个|就是说|就是|怎么说|嗯+|呃+|啊+|额+|\b(?:um+|uh+|er+|ah+|hmm+|like|well))$",
    re.IGNORECASE,
)
_ALWAYS_DANGLING_SUFFIX_RE = re.compile(
    r"(?:帮我|给我|帮|把|将|(?<![收找看做得遇回想听达提])到|在|往|从|向|对|给|让|叫|使|拿|用|按|改成|改为|换成|变成|设为|调成|的|地|得|着|第)$"
)
_DANGLING_CN_VERB_SUFFIX_RE = re.compile(
    r"(?:打开|开启|启动|关闭|删除|删掉|移除|卸载|安装|下载|发送|发给|传给|搜索|查找|查一下|查|查看|看一下|计算|算一下|新建|创建|复制|粘贴|移动|点击|点一下|输入|保存|写入|修改|调整|设置|播放|点播|放一首)$"
)
_EN_DANGLING_SUFFIX_RE = re.compile(
    r"\b(?:open|launch|start|close|search|find|lookup|delete|remove|send|change|set|create|click|type|run|execute|calculate|compute|move|copy|save|write|to|in|on|at|for|from|by|about|into|onto|of|the|a|an|my|this|that|these|those)$",
    re.IGNORECASE,
)
_COMPLETE_SINGLE_PHRASES_RE = (
    r"(?:停止|停下|停一下|停止执行|暂停|暂停播放|继续播放|恢复播放|播放暂停|取消|全部取消|全部停止|继续|"
    r"刷新|刷新页面|刷新网页|刷新一下|刷新当前页|刷新当前页面|重新加载|截图|返回|返回上一页|返回上页|退回上一页|"
    r"上一页|下一页|网页后退|网页前进|前进|前进一页|后退|翻页|往下翻页|向下翻页|往上翻页|向上翻页|上一页翻页|"
    r"往下滚|向下滚动|往下翻|向下滚|往下滚动|向下翻|往下滑|向下滑|"
    r"往上滚|向上滚动|往上翻|向上滚|往上滚动|向上翻|往上滑|向上滑|"
    r"回到顶部|滚到顶部|返回顶部|滑到顶部|滚到底部|到底部|滑到底部|拉到底部|"
    r"再滑一点|再滚一点|再往下一点|再往上一点|继续滑|继续滚|再来一次|"
    r"确定|确认|完成|是的|退出|全屏|切换全屏|进入全屏|退出全屏|最小化|最小化窗口|窗口最小化|"
    r"撤销|撤回|撤销一下|撤回一下|重做|恢复撤销|反撤销|"
    r"页面查找|页内查找|网页查找|放大页面|网页放大|放大字号|缩小页面|网页缩小|缩小字号|"
    r"大声点|声音大一点|调大音量|音量加|音量调大|声音大点|大声一点|音量大一点|增大音量|"
    r"小声点|声音小一点|调小音量|音量减|音量调小|声音小点|小声一点|音量小一点|减小音量|降低音量|"
    r"系统静音|静音电脑|电脑静音|取消静音系统|取消系统静音|解除系统静音|电脑取消静音|"
    r"窗口放左边|左半屏|分屏到左边|靠左分屏|窗口放右边|右半屏|分屏到右边|靠右分屏|"
    r"最大化窗口|窗口铺满|铺满屏幕|窗口最大化|窗口居中|居中窗口|"
    r"新建标签页|新开标签页|新建tab|新开tab|打开新标签页|关闭标签页|关闭当前页|关掉标签页|关掉当前页|关闭当前标签页|"
    r"下一个标签页|切到下一个标签|上一个标签页|切到上一个标签|恢复关闭的标签页|恢复刚关的网页|"
    r"算了|不要了|不用了|别弄了|取消吧|还是算了|"
    r"stop|cancel|pause|resume|refresh|reload|back|done|yes|ok|undo|redo|page up|page down|never mind|scratch that)"
)
_COMPLETE_SINGLE_FULL_RE = re.compile(
    rf"^(?:请|帮我|给我|帮|麻烦你|麻烦|(?:please|can you|could you)\s*)*{_COMPLETE_SINGLE_PHRASES_RE}$",
    re.IGNORECASE,
)
_COMPLETE_COMMAND_RE = re.compile(
    rf"^(?:(?:请|帮我|给我|帮|麻烦你|麻烦|(?:please|can you|could you)\s*)*{_COMPLETE_SINGLE_PHRASES_RE}"
    rf"|(?:请|帮我|给我|帮|麻烦你|麻烦)*[把将].+\S"
    rf"|(?:请|帮我|给我|帮|麻烦你|麻烦)*(?:打开|开启|启动|关闭|搜索|查找|查一下|查看|播放|点击|双击|输入|发送|保存|复制|切换到|切到|不对|不是|改成|改为|换成)\s*\S.*"
    rf"|(?:请|帮我|给我|帮|麻烦你|麻烦|(?:please|can you|could you)\s*)*(?:open|launch|start|close|search|find|calculate|compute|run|click|type|delete|send|create|check|show|go to)\s+\S.*)$",
    re.IGNORECASE,
)


def _has_unclosed_delimiters(text: str) -> bool:
    parens = full_parens = brackets = braces = cjk_quotes = curly_quotes = 0
    for ch in text:
        if ch == "(":
            parens += 1
        elif ch == ")":
            parens = max(0, parens - 1)
        elif ch == "（":
            full_parens += 1
        elif ch == "）":
            full_parens = max(0, full_parens - 1)
        elif ch == "[":
            brackets += 1
        elif ch == "]":
            brackets = max(0, brackets - 1)
        elif ch == "{":
            braces += 1
        elif ch == "}":
            braces = max(0, braces - 1)
        elif ch == "「":
            cjk_quotes += 1
        elif ch == "」":
            cjk_quotes = max(0, cjk_quotes - 1)
        elif ch == "“":
            curly_quotes += 1
        elif ch == "”":
            curly_quotes = max(0, curly_quotes - 1)
    return any((parens, full_parens, brackets, braces, cjk_quotes, curly_quotes))


def _is_unclosed_dot(text: str) -> bool:
    if not text.endswith("."):
        return False
    body = text[:-1]
    if not body:
        return True
    prev = body[-1]
    if prev.isdigit() or prev in "/\\:@_-.+":
        return True
    idx = len(body)
    while idx > 0:
        c = body[idx - 1]
        if c.isascii() and (c.isalnum() or c in "_-"):
            idx -= 1
        else:
            break
    token = body[idx:]
    if not token:
        return False
    lower = token.lower()
    if lower in ("www", "http", "https"):
        return True
    prefix = body[:idx].strip()
    if prefix and not prefix[-1].isascii():
        return True
    if not prefix and token == lower:
        return True
    return False


def classify_utterance_regime(text: str, is_final: bool = False) -> str:
    """Classify an ASR transcript into 'complete', 'neutral', or 'incomplete'."""
    _ = is_final
    trimmed = text.strip()
    if not trimmed:
        return "neutral"
    if _has_unclosed_delimiters(trimmed):
        return "incomplete"
    last = trimmed[-1]
    if last in _UNFINISHED_OP_CHARS or last in _TRAILING_PAUSE_PUNCT:
        return "incomplete"
    if _is_unclosed_dot(trimmed):
        return "incomplete"
    core = trimmed.strip(_ALL_TRAILING_PUNCT).strip()
    if not core:
        return "incomplete"
    if (
        _CN_CONJUNCTION_SUFFIX_RE.search(core)
        or _EN_CONJUNCTION_SUFFIX_RE.search(core)
        or _FILLER_SUFFIX_RE.search(core)
        or _ALWAYS_DANGLING_SUFFIX_RE.search(core)
        or _EN_DANGLING_SUFFIX_RE.search(core)
    ):
        return "incomplete"
    if _COMPLETE_SINGLE_FULL_RE.match(core):
        return "complete"
    m_verb = _DANGLING_CN_VERB_SUFFIX_RE.search(core)
    if m_verb is not None:
        prefix_before_verb = core[:m_verb.start()].strip()
        has_preverbal_obj = bool(re.search(r"[把将].+", prefix_before_verb))
        has_governing_verb = bool(
            prefix_before_verb
            and re.match(
                r"^(?:请|帮我|给我|帮|麻烦你|麻烦)*(?:打开|开启|启动|关闭|搜索|查找|查一下|查看|点击|双击|切换到|切到|进入)\S*$",
                prefix_before_verb,
            )
            and not _CN_CONJUNCTION_SUFFIX_RE.search(prefix_before_verb)
            and not _ALWAYS_DANGLING_SUFFIX_RE.search(prefix_before_verb)
        )
        if not has_preverbal_obj and not has_governing_verb:
            return "incomplete"
    if last in _TERMINAL_PUNCT or last == ".":
        return "complete"
    if _COMPLETE_COMMAND_RE.match(core):
        return "complete"
    return "neutral"


def _looks_like_long_command(text: str, installed_apps: list[str] | None = None) -> bool:
    t = re.sub(r"^(?:然后再|然后|接着|再|那就|那|就|嗯|啊|呃)+[，,\s]*", "", text.strip())
    if not t:
        return False
    low = t.lower()
    hits = sum(1 for v in _LONG_TASK_VERBS if v in low)
    if re.match(r"^(?:请|帮我)?在\s*.{1,20}?(?:的)?\s*(?:里面|里边|里|上面|上|中)", t) and hits >= 1:
        return True
    has_target = any(len(a) >= 3 and a.lower() in low for a in (installed_apps or [])) or any(
        sw in low for sw in _SITE_WORDS
    )
    return hits >= 3 or (hits >= 2 and has_target)


def is_actionable_voice_command(
    text: str,
    installed_apps: list[str] | None = None,
    speaker_verified: bool = False,
    has_recent_context: bool = False,
    has_active_annotation: bool | None = None,
) -> tuple[bool, str]:
    cleaned = normalize_command(text)
    cleaned = re.sub(r"^(?:哈喽|哈罗|hello|你好|嗨|喂)[，,\s]*", "", cleaned, flags=re.IGNORECASE).strip()
    while cleaned and any(cleaned.startswith(g) for g in ("哈喽", "哈罗", "你好", "喂")):
        for g in ("哈喽", "哈罗", "你好", "喂"):
            if cleaned.startswith(g):
                cleaned = cleaned[len(g):].lstrip("，, ")
    if len(cleaned) <= 1:
        return False, "内容过短"
    if cleaned in BARE_INCOMPLETE_TAILS:
        return False, "指令不完整"
    ann_active = (
        state.last_annotated_target is not None
        and (time.monotonic() - float(state.last_annotated_target.get("ts", 0.0))) <= 60.0
    ) if has_active_annotation is None else bool(has_active_annotation)
    if (has_recent_context or ann_active) and _normalize_deixis_phrase(cleaned) in DEIXIS_ACT_PHRASES:
        return True, cleaned
    ambient_key = re.sub(r"[。！？!?.,，；;：:]+$", "", cleaned).strip().lower()
    if ambient_key in NON_PREEMPTING_AMBIENT_PHRASES:
        return False, "环境短语/非操控闲聊"
    lower = cleaned.lower()
    starts_with_verb = any(lower.startswith(v) for v in _COMMAND_PREFIXES)
    has_guide_query = any(g in cleaned for g in ("在哪", "指给我看", "教我"))
    is_chatter_opener = bool(_CHATTER_OPENER_RE.match(cleaned))
    is_chatter_discussion = (not has_guide_query) and (
        any(m in cleaned for m in _CHATTER_DISCUSSION_MARKERS)
        or bool(re.search(r"怎么.+呢$", cleaned))
    )
    if not starts_with_verb:
        if is_chatter_opener:
            return False, "疑似环境闲聊（对话开头）"
        if is_chatter_discussion:
            return False, "疑似环境闲聊（讨论/问句）"
        if len(cleaned) > 22 and not _looks_like_long_command(cleaned, installed_apps or []):
            return False, "疑似环境闲聊（过长且非指令开头）"
    if speaker_verified and len(cleaned) <= 24 and not is_chatter_opener and not is_chatter_discussion:
        return True, cleaned
    lower_for_kw = lower.replace("输入法", "")
    # Bare "继续" inside conversational prose ("继续学习", "继续做生意") is not a desktop command.
    if cleaned != "继续" and not any(
        p in lower_for_kw for p in ("继续播放", "继续滑", "继续滚", "继续听", "继续看", "继续执行", "继续任务")
    ):
        lower_for_kw = lower_for_kw.replace("继续", "")
    has_keyword = any(k in lower_for_kw for k in COMMAND_VERBS)
    has_app = any(len(a) >= 3 and a.lower() in lower for a in (installed_apps or []))
    if has_recent_context and len(cleaned) <= 24:
        deixis_head = re.sub(r"^(?:请|帮我|给我|麻烦你|麻烦|把)+\s*", "", cleaned)
        if any(
            deixis_head.startswith(p) for p in (
                "刚才那", "刚才查", "刚才搜", "上面那", "下面那",
                "点这", "点那", "选这", "选那", "打开这", "打开那",
                "用这", "用那", "换这", "换那", "放这", "放那",
                "播放这", "播放那", "切这", "切那", "把这", "把那",
            )
        ):
            return True, cleaned
    if not (has_keyword or has_app):
        return False, "未识别到桌面操控指令关键词"
    return True, cleaned


def is_midflight_steering_command(
    text: str,
    installed_apps: list[str] | None = None,
) -> tuple[bool, str]:
    cleaned = normalize_command(text)
    if not cleaned or len(cleaned) <= 1:
        return False, cleaned
    ambient_key = re.sub(r"[。！？!?.,，；;：:]+$", "", cleaned).strip().lower()
    if ambient_key in NON_PREEMPTING_AMBIENT_PHRASES:
        return False, cleaned
    if cleaned.lower() in MIDFLIGHT_ABANDON_PHRASES:
        return False, cleaned
    steer_markers = (
        "不对", "不是", "错了", "换成", "改成", "改为",
        "不要这个", "别点这个", "点第", "选第", "下面那", "上面那", "旁边那",
        "等一下", "等等", "说错了", "我说错了", "其实", "重来", "重新来", "不是这个",
    )
    matched_pos = [cleaned.find(m) for m in steer_markers if m in cleaned]
    if not matched_pos:
        return False, cleaned
    earliest = min(matched_pos)
    if earliest <= 8 or len(cleaned) <= 14:
        return True, cleaned
    lower = cleaned.lower()
    lower_for_kw = lower.replace("输入法", "")
    has_kw = any(k in lower_for_kw for k in COMMAND_VERBS)
    apps = state.installed_apps if installed_apps is None else installed_apps
    has_app = any(len(a) >= 3 and a.lower() in lower for a in apps)
    if has_kw or has_app:
        return True, cleaned
    return False, cleaned


async def commit_utterance(reason: str) -> None:
    if state.listening_paused:
        async with state.utterance_lock:
            state.current_utterance_text = ""
            state.last_asr_is_final = False
            state.last_asr_change_ts = 0.0
            state.incomplete_hold_until = 0.0
            state.pending_jev_turn_until = 0.0
        return

    async with state.utterance_lock:
        raw = state.current_utterance_text.strip()
        if not raw:
            state.incomplete_hold_until = 0.0
            state.pending_jev_turn_until = 0.0
            return
        state.current_utterance_text = ""
        state.last_asr_is_final = False
        state.last_asr_change_ts = 0.0
        state.incomplete_hold_until = 0.0
        state.pending_jev_turn_until = 0.0

    await send_host_json({"type": "commit_utterance"})

    cleaned = normalize_command(raw)
    spk_verified = state.last_speaker_verified
    spk_prob = state.last_speaker_prob
    state.last_speaker_verified = None
    state.last_speaker_prob = None
    if spk_verified is True:
        state.owner_verified_until = time.monotonic() + 15.0

    if not cleaned or cleaned in FILLER_WORDS or len(cleaned) <= 1:
        if state.continuous_execution and state.live_session_task is not None and state.running_task is state.live_session_task:
            state.live_speech_settled = True
            state.live_update_event.set()
        print(f"[orchestrator] Ignored filler utterance ({reason}): {raw!r}", flush=True)
        return

    if state.pending_confirmation is not None and state.confirmation_future is not None and not state.confirmation_future.done():
        if cleaned in CONFIRM_YES:
            state.confirmation_future.set_result(True)
            return
        if cleaned in CONFIRM_NO or cleaned in STOP_COMMANDS:
            state.confirmation_future.set_result(False)
            return

    if cleaned in STOP_COMMANDS:
        if cleaned in PAUSE_LISTENING_COMMANDS:
            await trigger_stop(clear_queue=True, reason=f"voice:{cleaned}", pause_listening=True)
            await send_host_json({"type": "set_host_stopped", "stopped": True})
            return
        await trigger_stop(clear_queue=("全部" in cleaned), reason=f"voice:{cleaned}")
        return

    if (time.monotonic() - state.last_stop_ts) < 0.75:
        print(f"[orchestrator] Ignored post-stop trailing utterance ({reason}): {cleaned!r}", flush=True)
        return

    if state.voiceprint_enrolled and reason in ("jev_turn", "jev_turn_held") and spk_verified is False:
        print(f"[orchestrator] Rejected non-owner voice (prob={spk_prob}): {cleaned!r}", flush=True)
        return

    if (
        state.continuous_execution
        and state.live_session_task is not None
        and state.running_task is state.live_session_task
        and state.pending_confirmation is None
    ):
        if cleaned.lower() in MIDFLIGHT_ABANDON_PHRASES:
            await trigger_stop(clear_queue=False, reason=f"voice_abandon:{cleaned}")
            return
        is_steer, steer_text = is_midflight_steering_command(cleaned)
        if is_steer:
            state.live_session_steer_notes.append(steer_text)
            state.steer_instruction = steer_text
            state.steer_event.set()
            state.live_session_live_tail = ""
            state.live_speech_settled = not state.in_speech
            state.live_goal_version += 1
            state.live_session_task.instruction = merge_session_instruction(
                state.live_session_turns,
                state.live_session_live_tail,
                state.live_session_steer_notes,
            )
            state.live_update_event.set()
            print(f"[orchestrator] Continuous session steer ({reason}): {steer_text}", flush=True)
            await send_host_json({"type": "feedback_sound", "kind": "enqueued"})
            await broadcast_hud_state(force=True)
            return

        has_ann = bool(
            state.last_annotated_target is not None
            and (time.monotonic() - float(state.last_annotated_target.get("ts", 0.0))) <= 60.0
        )
        actionable_ok = True
        resolved_clean = cleaned
        if os.environ.get("SKYDIVE_STRICT_VOICE_FILTER", "1") != "0":
            ok, result_or_reason = is_actionable_voice_command(
                cleaned,
                state.installed_apps,
                speaker_verified=bool(spk_verified is True),
                has_recent_context=True,
                has_active_annotation=has_ann,
            )
            actionable_ok = ok
            if ok:
                resolved_clean = result_or_reason

        same_as_tail = bool(
            state.live_session_live_tail
            and (
                resolved_clean == state.live_session_live_tail
                or state.live_session_live_tail.startswith(resolved_clean)
                or resolved_clean.startswith(state.live_session_live_tail)
            )
        )
        if actionable_ok or same_as_tail:
            if not state.live_session_turns or state.live_session_turns[-1] != resolved_clean:
                state.live_session_turns.append(resolved_clean)
            state.live_session_live_tail = ""
            state.live_speech_settled = not state.in_speech
            state.live_goal_version += 1
            state.live_session_task.instruction = merge_session_instruction(
                state.live_session_turns,
                state.live_session_live_tail,
                state.live_session_steer_notes,
            )
            state.last_committed_norm = resolved_clean
            state.last_committed_ts = time.monotonic()
            state.live_update_event.set()
            await broadcast_hud_state(force=True)
            print(f"[orchestrator] Continuous session absorbed turn ({reason}): {resolved_clean!r}", flush=True)
        else:
            state.live_speech_settled = not state.in_speech
            state.live_update_event.set()
        return

    if state.running_task is not None and state.pending_confirmation is None:
        if cleaned.lower() in MIDFLIGHT_ABANDON_PHRASES:
            await trigger_stop(clear_queue=False, reason=f"voice_abandon:{cleaned}")
            return
        is_steer, steer_text = is_midflight_steering_command(cleaned)
        if is_steer:
            state.steer_instruction = steer_text
            state.steer_event.set()
            print(f"[orchestrator] Mid-flight voice steer ({reason}): {steer_text}", flush=True)
            await send_host_json({"type": "feedback_sound", "kind": "enqueued"})
            await broadcast_hud_state(force=True)
            return

        if state.continuous_execution and state.running_task.source.startswith("voice:"):
            has_ann = bool(
                state.last_annotated_target is not None
                and (time.monotonic() - float(state.last_annotated_target.get("ts", 0.0))) <= 60.0
            )
            ok = True
            resolved_clean = cleaned
            if os.environ.get("SKYDIVE_STRICT_VOICE_FILTER", "1") != "0":
                ok, result_or_reason = is_actionable_voice_command(
                    cleaned,
                    state.installed_apps,
                    speaker_verified=bool(spk_verified is True),
                    has_recent_context=True,
                    has_active_annotation=has_ann,
                )
                if ok:
                    resolved_clean = result_or_reason
            if ok:
                running = state.running_task
                running.is_continuous_session = True
                if "continuous_append" not in running.accel_tags:
                    running.accel_tags.append("continuous_append")
                state.live_session_task = running
                state.live_session_turns = [running.instruction]
                if state.live_session_turns[-1] != resolved_clean:
                    state.live_session_turns.append(resolved_clean)
                state.live_session_steer_notes = []
                state.live_session_live_tail = ""
                state.live_speech_settled = not state.in_speech
                state.live_goal_version += 1
                running.instruction = merge_session_instruction(
                    state.live_session_turns,
                    state.live_session_live_tail,
                    state.live_session_steer_notes,
                )
                state.last_committed_norm = resolved_clean
                state.last_committed_ts = time.monotonic()
                state.live_update_event.set()
                await send_host_json({"type": "feedback_sound", "kind": "enqueued"})
                await broadcast_hud_state(force=True)
                print(f"[orchestrator] Upgraded running task to continuous session ({reason}): {resolved_clean!r}", flush=True)
                return

    if os.environ.get("SKYDIVE_STRICT_VOICE_FILTER", "1") != "0":
        has_ann = bool(
            state.last_annotated_target is not None
            and (time.monotonic() - float(state.last_annotated_target.get("ts", 0.0))) <= 60.0
        )
        ok, result_or_reason = is_actionable_voice_command(
            cleaned,
            state.installed_apps,
            speaker_verified=bool(spk_verified is True),
            has_recent_context=bool(state.session_memory or state.scratchpad),
            has_active_annotation=has_ann,
        )
        if not ok:
            print(f"[orchestrator] Ignored background chatter ({reason}, {result_or_reason}): {cleaned!r}", flush=True)
            return
        cleaned = result_or_reason

    now_commit = time.monotonic()
    if cleaned == state.last_committed_norm and (now_commit - state.last_committed_ts) < 2.8:
        print(f"[orchestrator] Deduplicated repeat utterance ({reason}): {cleaned!r}", flush=True)
        return
    state.last_committed_norm = cleaned
    state.last_committed_ts = now_commit

    await enqueue_task(cleaned, source=f"voice:{reason}")


async def host_rpc(msg_type: str, extra: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    if state.host_ws is None:
        raise RuntimeError("No macOS host connected on WS /host")
    req_id = uuid.uuid4().hex[:10]
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    state.pending_requests[req_id] = fut

    payload = {"type": msg_type, "request_id": req_id}
    if extra:
        payload.update(extra)

    ok = await send_host_json(payload)
    if not ok:
        state.pending_requests.pop(req_id, None)
        raise RuntimeError("Failed to send RPC to host")

    try:
        return await asyncio.wait_for(fut, timeout=timeout)
    finally:
        state.pending_requests.pop(req_id, None)


_LOGIN_INTENT_RE = re.compile(
    r"(登录|登陆|登入|输入密码|填密码|填写密码|密码|sign\s*in|log\s*in|password)",
    re.I,
)


def has_login_intent(text: str) -> bool:
    return bool(_LOGIN_INTENT_RE.search(text or ""))


async def recheck_confirm_target(
    expected_pid: Any,
    expected_epoch: Any,
    timeout: float = 1.5,
) -> tuple[bool, str]:
    """Fail-closed only on explicit host 'valid: False'; fail-open on old hosts/timeouts."""
    if state.host_ws is None or expected_pid is None:
        return True, "skipped"
    try:
        resp = await host_rpc(
            "validate_target",
            {"expected_pid": expected_pid, "expected_epoch": expected_epoch},
            timeout=timeout,
        )
    except Exception as exc:
        return True, f"unavailable: {exc}"
    result = resp.get("result", resp) if isinstance(resp, dict) else {}
    if isinstance(result, dict) and result.get("valid") is False:
        return False, str(result.get("reason") or "window changed")
    return True, "ok"


def format_step_label(step_idx: int, action_obj: dict[str, Any]) -> str:
    act = action_obj.get("action", "?")
    if act == "open_app":
        return f"Step {step_idx}: 打开 {action_obj.get('name', '')}"
    if act == "open_url":
        return f"Step {step_idx}: 打开网页"
    if act == "browser_media":
        op = action_obj.get("op", "")
        if op == "seek":
            return f"Step {step_idx}: 浏览器视频跳转"
        if op == "pause":
            return f"Step {step_idx}: 浏览器暂停播放"
        if op == "play":
            return f"Step {step_idx}: 浏览器继续播放"
        return f"Step {step_idx}: 浏览器媒体控制 ({op})"
    if act == "click_id":
        return f"Step {step_idx}: 点击 #{action_obj.get('id', '?')}"
    if act == "hover":
        if action_obj.get("id") is not None:
            return f"Step {step_idx}: 悬停 #{action_obj.get('id')}"
        return f"Step {step_idx}: 悬停 ({action_obj.get('x')}, {action_obj.get('y')})"
    if act == "right_click":
        return f"Step {step_idx}: 右键 #{action_obj.get('id', '?')}"
    if act == "drag":
        return f"Step {step_idx}: 拖拽"
    if act == "annotate":
        return f"Step {step_idx}: 指引标注「{action_obj.get('label', '这里')}」"
    if act == "click_text":
        return f"Step {step_idx}: 点击「{action_obj.get('text', '')}」"
    if act == "click":
        return f"Step {step_idx}: 点击 ({action_obj.get('x')}, {action_obj.get('y')})"
    if act == "type_text":
        if action_obj.get("id") is not None:
            return f"Step {step_idx}: 在 #{action_obj.get('id')} 输入文本"
        return f"Step {step_idx}: 输入文本"
    if act == "hotkey":
        return f"Step {step_idx}: 快捷键 {'+'.join(str(k) for k in action_obj.get('keys', []))}"
    if act == "scroll":
        return f"Step {step_idx}: 滚动"
    if act == "scroll_until":
        return f"Step {step_idx}: 滚动查找「{action_obj.get('query', '')}」"
    if act == "system_volume":
        return f"Step {step_idx}: 调节系统音量"
    if act == "window_tile":
        layout_labels = {
            "left_half": "左半屏",
            "right_half": "右半屏",
            "maximize": "最大化",
            "center": "居中",
        }
        layout = str(action_obj.get("layout", "maximize"))
        return f"Step {step_idx}: 窗口{layout_labels.get(layout, layout)}"
    if act == "save_note":
        return f"Step {step_idx}: 暂存信息"
    if act == "done":
        return f"Step {step_idx}: 完成"
    return f"Step {step_idx}: {act}"


# Localized system authorization / privilege / security dialogs that must always stay under
# explicit human control (adapted from EschatiaLabs/localdive #238).
SYSTEM_AUTH_PROCESS_NAMES = {
    "securityagent",
    "coreservicesuiagent",
    "usernotificationcenter",
    "keychain access",
    "钥匙串访问",
    "installer",
    "安装器",
}
SYSTEM_AUTH_TITLE_PATTERNS = (
    "keychain",
    "钥匙串",
    "touch id",
    "触控 id",
    "触摸 id",
    "需要密码",
    "输入密码",
    "系统授权",
    "隐私与安全性",
    "privacy & security",
    "authentication required",
    "administrator password",
    "管理员密码",
    "wants to make changes",
    "想要进行更改",
    "allow access",
    "允许访问",
    "user account control",
    "用户帐户控制",
)


_ERROR_DIALOG_MARKERS = (
    "不能使用服务器",
    "拒绝了地址",
    "没有主题",
    "发送失败",
    "提交失败",
    "保存失败",
    "格式无效",
    "格式不正确",
    "不能为空",
    "必填项",
    "请填写",
    "无效的地址",
    "无法发送",
    "cannot send",
    "send anyway",
    "rejected",
    "invalid format",
    "is required",
    "failed to send",
    "failed to submit",
    "submission failed",
)


def extract_error_dialog_snippet(
    ui_elements: list[dict[str, Any]],
    ocr_elements: list[dict[str, Any]],
    window_title: str = "",
) -> str:
    """Extract a compact generic error/validation dialog summary from current AX/OCR observations.

    Used to preserve error-recovery context across stateless VLM turns even after the dialog
    is dismissed, preventing the model from forgetting why the previous submit failed.
    """
    hits: list[str] = []
    seen: set[str] = set()
    candidates: list[str] = []
    if window_title:
        candidates.append(window_title)
    for item in (ui_elements or [])[:80]:
        txt = str(item.get("text") or "").strip()
        if txt:
            candidates.append(txt)
    for item in (ocr_elements or [])[:60]:
        txt = str(item.get("text") or "").strip()
        if txt:
            candidates.append(txt)

    for raw in candidates:
        low = raw.lower()
        if any(m in low for m in _ERROR_DIALOG_MARKERS):
            norm = " ".join(raw.split())[:100]
            if norm and norm not in seen:
                seen.add(norm)
                hits.append(norm)
                if len(hits) >= 3:
                    break
    return " | ".join(hits)[:220]


def is_turn_fully_refused(step_entries: list[dict[str, Any]]) -> bool:
    """Return True when a turn produced at least one action and every action was refused/blocked.

    Adapted from walidboulanouar/freefall (2a563a4): prevents a run from burning max_steps
    when every emitted action is blocked by safety/repeat/stale guards.
    """
    if not step_entries:
        return False
    refused = 0
    for item in step_entries:
        res = item.get("result")
        if not isinstance(res, dict):
            return False
        if (
            res.get("blocked") is True
            or res.get("blocked_repeat") is True
            or res.get("stale_target") is True
            or res.get("secure_field") is True and res.get("ok") is False
        ):
            refused += 1
        else:
            return False
    return refused > 0


def is_system_auth_dialog(frontmost_app: str, window_title: str = "") -> bool:
    """Return True when the foreground window is a system privilege/auth/keychain dialog."""
    app_low = (frontmost_app or "").strip().lower()
    if app_low in SYSTEM_AUTH_PROCESS_NAMES:
        return True
    title_low = (window_title or "").strip().lower()
    if title_low and any(pat in title_low for pat in SYSTEM_AUTH_TITLE_PATTERNS):
        return True
    return False


def requires_safety_confirmation(
    action_obj: dict[str, Any],
    ui_elements: list[dict[str, Any]],
    instruction: str,
    frontmost_app: str = "",
    window_title: str = "",
) -> tuple[bool, str, dict[str, Any] | None]:
    if os.environ.get("SKYDIVE_SAFETY_GATE", "1") == "0":
        return False, "", None

    act = action_obj.get("action")
    if act in ("click", "click_id", "click_text", "type_text", "hotkey") and is_system_auth_dialog(
        frontmost_app, window_title
    ):
        label = (window_title or frontmost_app or "系统授权弹窗").strip()[:28]
        return True, f"操作系统授权弹窗「{label}」", None

    if act == "type_text" and action_obj.get("submit"):
        txt = str(action_obj.get("text", "")).lower()
        for kw in ("rm -rf", "sudo rm"):
            if kw in txt:
                return True, f"执行高危命令: {txt[:30]}", None

    target_el: dict[str, Any] | None = None
    target_text = ""
    if act == "click_id":
        tid = action_obj.get("id")
        target_el = next((el for el in ui_elements if el.get("id") == tid), None)
        if target_el:
            target_text = str(target_el.get("text", ""))
    elif act == "click_text":
        target_text = str(action_obj.get("text", ""))
        target_el = next((el for el in ui_elements if target_text.lower() in str(el.get("text", "")).lower()), None)
    elif act == "click":
        cx = float(action_obj.get("x", -1000))
        cy = float(action_obj.get("y", -1000))
        for el in ui_elements:
            if abs(float(el.get("x", 0)) - cx) < 35 and abs(float(el.get("y", 0)) - cy) < 25:
                target_el = el
                target_text = str(el.get("text", ""))
                break

    if target_text:
        lower_target = target_text.lower()
        for kw in HIGH_RISK_KEYWORDS:
            if kw in lower_target:
                if f"确认{kw}" in instruction:
                    return False, "", None
                return True, f"点击高危控件「{target_text[:24]}」", target_el
        app_lower = (frontmost_app or "").lower()
        if any(m in app_lower for m in ("mail", "邮件")) and any(
            skw in lower_target for skw in ("发送", "send")
        ) and not any(benign in lower_target for benign in ("已发送", "sent", "发件箱", "outbox")):
            if "确认发送" not in instruction:
                return True, f"邮件发送「{target_text[:24]}」", target_el
    return False, "", None


def compute_frame_diff(prev_arr: np.ndarray | None, img_path: str | None) -> tuple[float | None, np.ndarray | None]:
    if not img_path or not os.path.exists(img_path):
        return None, prev_arr
    try:
        with Image.open(img_path) as im:
            curr = np.asarray(im.convert("L").resize((160, 90)), dtype=np.float32)
    except Exception:
        return None, prev_arr
    if prev_arr is None or prev_arr.shape != curr.shape:
        return None, curr
    abs_diff = np.abs(curr - prev_arr) / 255.0
    mean_diff = float(np.mean(abs_diff))
    # Also measure peak localized change across an 8x5 grid so small UI updates
    # (e.g. Calculator display digits, checkboxes, short search-bar typing) are not
    # misclassified as "screen unchanged".
    grid = abs_diff.reshape(5, 18, 8, 20)
    max_tile_diff = float(np.max(np.mean(grid, axis=(1, 3))))
    effective_diff = max(mean_diff, max_tile_diff * 0.55)
    return effective_diff, curr


async def interruptible_sleep(seconds: float) -> bool:
    try:
        await asyncio.wait_for(state.cancel_current_event.wait(), timeout=seconds)
        return True  # interrupted
    except asyncio.TimeoutError:
        return False


async def maybe_speculative_prewarm(partial_text: str) -> None:
    if state.execution_engine == "flashcua":
        return
    if os.environ.get("SKYDIVE_SPECULATIVE_PREWARM", "1") == "0":
        return
    if (
        state.host_ws is None
        or state.running_task is not None
        or not state.task_queue.empty()
        or state.pending_confirmation is not None
        or state.voiceprint_armed
    ):
        return

    raw_stripped = partial_text.strip()
    wants_local_app = has_explicit_local_app_intent(raw_stripped)
    if any(k in raw_stripped for k in ("打开网易", "网易云")):
        explicit_web = any(w in raw_stripped.lower() for w in ("网页", "网站", "浏览器", "web"))
        netease_app = find_netease_app(state.installed_apps)
        now = time.monotonic()
        if netease_app and not explicit_web:
            if state.last_prewarm_app.lower() != netease_app.lower() or (now - state.last_prewarm_ts) >= 8.0:
                if not state.prewarm_lock.locked():
                    async with state.prewarm_lock:
                        if state.running_task is not None or state.host_ws is None:
                            return
                        state.last_prewarm_app = netease_app
                        state.last_prewarm_ts = time.monotonic()
                        print(f"[turbo] Speculative prewarm: focusing {netease_app}...", flush=True)
                        with contextlib.suppress(Exception):
                            await host_rpc(
                                "execute_action",
                                {"action": {"action": "open_app", "name": netease_app, "wait_settle": False}},
                                timeout=5.0,
                            )
            return
        if wants_local_app and not netease_app:
            return
        if (not netease_app or explicit_web) and (state.last_prewarm_app != "__netease_web__" or (now - state.last_prewarm_ts) >= 15.0):
            if not state.prewarm_lock.locked():
                async with state.prewarm_lock:
                    if state.running_task is not None or state.host_ws is None:
                        return
                    state.last_prewarm_app = "__netease_web__"
                    state.last_prewarm_ts = time.monotonic()
                    print("[turbo] Speculative prewarm: opening NetEase Cloud Music web...", flush=True)
                    with contextlib.suppress(Exception):
                        await host_rpc(
                            "execute_action",
                            {"action": {"action": "open_url", "url": "https://music.163.com", "wait_settle": False}},
                            timeout=5.0,
                        )
            return

    m = re.match(
        r"^(?:哈喽|哈罗|你好|请|帮我|[，,\s])*(?:打开|启动|切到|切换到)\s*(?:本机上的?|本机的?|本地上的?|本地的?|电脑版的?|桌面版的?|客户端的?)?\s*(.+)$",
        raw_stripped,
        flags=re.IGNORECASE,
    )
    if not m:
        return
    rest = m.group(1).strip()
    if len(rest) < 3:
        return

    matched_app: str | None = None
    matched_token_len = 0
    installed_lower = {a.lower(): a for a in state.installed_apps}
    aliases = {
        "浏览器": installed_lower.get("google chrome", "Safari"),
        "chrome": installed_lower.get("google chrome", "Google Chrome"),
        "safari": "Safari",
        "终端": "Terminal",
    }
    for alias, target in aliases.items():
        if rest.lower().startswith(alias) and len(rest) > len(alias):
            matched_app = target
            matched_token_len = len(alias)
            break

    if matched_app is None:
        for app_name in sorted(state.installed_apps, key=len, reverse=True):
            if len(app_name) >= 2 and rest.lower().startswith(app_name.lower()) and len(rest) > len(app_name):
                matched_app = app_name
                matched_token_len = len(app_name)
                break

    if not matched_app or matched_token_len == 0:
        return

    now = time.monotonic()
    if state.last_prewarm_app.lower() == matched_app.lower() and (now - state.last_prewarm_ts) < 8.0:
        return
    if state.prewarm_lock.locked():
        return

    async with state.prewarm_lock:
        if state.running_task is not None or state.host_ws is None:
            return
        state.last_prewarm_app = matched_app
        state.last_prewarm_ts = time.monotonic()
        print(f"[turbo] Speculative prewarm: focusing {matched_app} while user is speaking...", flush=True)
        try:
            await host_rpc(
                "execute_action",
                {"action": {"action": "open_app", "name": matched_app, "wait_settle": True}},
                timeout=6.0,
            )
            if state.running_task is not None or state.host_ws is None:
                return
            obs = await host_rpc("observe_request", timeout=6.0)
            state.prefetched_obs = obs
            state.prefetched_ts = time.monotonic()
            print(f"[turbo] Speculative prewarm ready for {matched_app}", flush=True)
            asyncio.create_task(brain.prewarm_visual_kv(obs, raw_stripped))
        except Exception as exc:
            print(f"[turbo] Speculative prewarm skipped ({exc})", flush=True)


async def pause_briefly_if_user_speaking() -> None:
    if not state.in_speech or state.speech_onset_ts <= 0:
        return
    if state.continuous_execution:
        # In continuous mode, never blindly stall normal mid-speech execution;
        # pause briefly only when the live text looks like an interrupt/steer cue.
        if not is_possible_interrupt_prefix(state.current_utterance_text):
            return
        deadline = time.monotonic() + 0.22
        while state.in_speech and not state.cancel_current_event.is_set() and not state.steer_event.is_set():
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            await asyncio.sleep(min(0.04, rem))
        return
    age = time.monotonic() - state.speech_onset_ts
    if age > 0.9:
        return
    deadline = time.monotonic() + 0.55
    while state.in_speech and not state.cancel_current_event.is_set() and not state.steer_event.is_set():
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        await asyncio.sleep(min(0.05, rem))


async def maybe_advance_continuous_speech(trigger: str = "asr") -> None:
    """Start or incrementally update a continuous live-voice session while the user is still speaking."""
    _ = trigger
    if state.execution_engine == "flashcua":
        return
    if (
        not state.continuous_execution
        or state.listening_paused
        or state.voiceprint_armed
        or state.pending_confirmation is not None
    ):
        return
    now = time.monotonic()
    if (now - state.last_stop_ts) < 0.75:
        return

    text = state.current_utterance_text.strip()
    if not text:
        return
    cleaned = normalize_command(text)
    ambient_key = re.sub(r"[。！？!?.,，；;：:]+$", "", cleaned).strip().lower()
    if (
        not cleaned
        or cleaned in FILLER_WORDS
        or len(cleaned) <= 1
        or ambient_key in NON_PREEMPTING_AMBIENT_PHRASES
        or cleaned in STOP_COMMANDS
        or cleaned.lower() in MIDFLIGHT_ABANDON_PHRASES
    ):
        return

    if state.voiceprint_enrolled and now > state.owner_verified_until:
        return

    # Case A: Active continuous session — stream live updates into the running session
    if state.live_session_task is not None:
        is_steer, steer_text = is_midflight_steering_command(cleaned)
        if is_steer and (state.last_asr_is_final or (now - state.last_asr_change_ts) >= 0.25):
            if steer_text != state.steer_instruction:
                state.steer_instruction = steer_text
                state.steer_event.set()
                state.live_update_event.set()
            return
        if cleaned != state.live_session_live_tail:
            is_tail_ok = (
                len(cleaned) <= 6
                or bool(re.match(r"^(?:然后|接着|再|并且|还有|顺便|另外)", cleaned))
                or is_actionable_voice_command(
                    cleaned,
                    state.installed_apps,
                    speaker_verified=bool(state.owner_verified_until >= now),
                    has_recent_context=True,
                )[0]
            )
            if not is_tail_ok:
                return
            state.live_session_live_tail = cleaned
            state.live_speech_settled = bool(state.last_asr_is_final and not state.in_speech)
            state.live_goal_version += 1
            state.live_session_task.instruction = merge_session_instruction(
                state.live_session_turns,
                state.live_session_live_tail,
                state.live_session_steer_notes,
            )
            state.live_update_event.set()
            await broadcast_hud_state()
        return

    # Case B: A discrete task is currently running — leave steering/append to commit_utterance
    if state.running_task is not None or not state.task_queue.empty():
        return

    # Case C: Idle — respect incomplete hold window if not actively speaking
    if state.incomplete_hold_until > 0.0 and not state.in_speech:
        return

    stable_ms = max(0.0, (now - state.last_asr_change_ts) * 1000.0) if state.last_asr_change_ts > 0 else 0.0
    dispatch_text, is_partial_prefix = extract_closed_executable_prefix(
        text,
        state.installed_apps,
        in_speech=state.in_speech,
        is_final=state.last_asr_is_final,
        stable_ms=stable_ms,
        classify_regime_fn=classify_utterance_regime,
    )
    if not dispatch_text:
        return

    resolved_dispatch = normalize_command(dispatch_text)
    if os.environ.get("SKYDIVE_STRICT_VOICE_FILTER", "1") != "0":
        has_ann = bool(
            state.last_annotated_target is not None
            and (now - float(state.last_annotated_target.get("ts", 0.0))) <= 60.0
        )
        ok, result_or_reason = is_actionable_voice_command(
            resolved_dispatch,
            state.installed_apps,
            speaker_verified=bool(state.owner_verified_until >= now),
            has_recent_context=bool(state.session_memory or state.scratchpad),
            has_active_annotation=has_ann,
        )
        if not ok:
            return
        resolved_dispatch = result_or_reason

    if resolved_dispatch == state.last_committed_norm and (now - state.last_committed_ts) < 2.8:
        return

    item = TaskItem(
        id=uuid.uuid4().hex[:8],
        instruction=resolved_dispatch,
        source="voice:continuous_stream",
        accel_tags=["continuous_stream"],
        is_continuous_session=True,
    )
    state.live_session_task = item
    state.live_session_turns = []
    state.live_session_steer_notes = []
    state.live_session_live_tail = cleaned
    state.live_session_executed_prefix = ""
    state.live_goal_version += 1
    state.live_speech_settled = False
    state.live_update_event.clear()

    state.last_stop_ts = 0.0
    state.queued_items.append(item)
    await state.task_queue.put(item)
    print(
        f"[orchestrator] Started continuous session {item.id} (partial_prefix={is_partial_prefix}): {item.instruction}",
        flush=True,
    )
    await send_host_json({"type": "feedback_sound", "kind": "enqueued"})
    await broadcast_hud_state(force=True)


def _build_deixis_followup_actions(
    ann: dict[str, Any],
    ui_elements: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    ann_id = ann.get("id")
    ann_text = str(ann.get("text", "")).strip()
    matched: dict[str, Any] | None = None
    if ann_id is not None:
        matched = next(
            (
                e for e in ui_elements
                if e.get("id") == ann_id and (not ann_text or str(e.get("text", "")).strip() == ann_text)
            ),
            None,
        )
    if matched is None and ann_text:
        ann_low = ann_text.lower()
        matched = next(
            (e for e in ui_elements if str(e.get("text", "")).strip().lower() == ann_low),
            None,
        )
    if matched is None and ann_id is not None:
        matched = next((e for e in ui_elements if e.get("id") == ann_id), None)

    if matched is not None:
        click_act: dict[str, Any] = {"action": "click_id", "id": matched["id"], "count": 1}
    elif ann.get("x") is not None and ann.get("y") is not None:
        click_act = {"action": "click", "x": ann["x"], "y": ann["y"], "count": 1}
    elif ann_id is not None:
        click_act = {"action": "click_id", "id": ann_id, "count": 1}
    else:
        return None

    target_desc = str(ann.get("label") or ann_text or "目标")
    return [click_act, {"action": "done", "summary": f"已点击标注目标「{target_desc}」"}]


_COMMIT_ACTION_KEYWORDS = (
    "发送", "提交", "发布", "保存", "付款", "支付", "转账", "确认",
    "send", "submit", "post", "save",
)

_SUBMIT_ERROR_UI_MARKERS = (
    "不能使用服务器",
    "拒绝了地址",
    "发送失败",
    "提交失败",
    "无法发送",
    "无法提交",
    "仍然发送",
    "没有主题",
    "此邮件没有主题",
    "收件人无效",
    "邮箱格式",
    "地址无效",
    "格式不正确",
    "不能为空",
    "请填写",
    "验证失败",
    "提交出错",
    "操作失败",
    "was expecting rcpt",
    "failed to send",
    "cannot send",
    "send anyway",
    "no subject",
    "invalid address",
    "invalid email",
    "submission failed",
    "submit failed",
    "cannot be empty",
    "is required",
)

_SUBMIT_BYPASS_SUMMARY_MARKERS = (
    "仍然发送",
    "send anyway",
    "强行发送",
    "忽略警告",
)


def _is_form_submit_action(
    action_obj: dict[str, Any],
    ui_elements: list[dict[str, Any]],
    *,
    is_high_risk: bool = False,
    prior_type_count: int = 0,
) -> bool:
    """Return True when an action is a form/button submission requiring post-submit visual verification."""
    if is_high_risk:
        return True
    act = str(action_obj.get("action") or "")
    if act in ("click_id", "click_text", "click") and _is_commit_or_send_action(action_obj, ui_elements):
        return True
    if prior_type_count >= 1 and _is_commit_or_send_action(action_obj, ui_elements):
        return True
    return False


def _has_visual_evidence(obs: dict[str, Any] | None) -> bool:
    """Return True if an observation contains usable visual/UI evidence to verify submission outcome."""
    if not isinstance(obs, dict):
        return False
    if obs.get("screenshot_b64") or obs.get("screenshot_path") or obs.get("raw_screenshot_path"):
        return True
    if obs.get("ui_elements") or obs.get("ocr_elements"):
        return True
    return False


def _detect_submit_error_or_warning(
    ui_elements: list[dict[str, Any]],
    ocr_elements: list[dict[str, Any]],
    *,
    done_summary: str = "",
    window_title: str = "",
) -> str | None:
    """Inspect visual UI/OCR elements and done summary for post-submit error or validation warning dialogs."""
    summary_low = (done_summary or "").lower()
    for kw in _SUBMIT_BYPASS_SUMMARY_MARKERS:
        if kw in summary_low:
            return f"done_summary indicates bypassed warning ({kw})"

    candidates: list[str] = []
    if window_title:
        candidates.append(str(window_title))
    for el in ui_elements or []:
        if isinstance(el, dict):
            txt = str(el.get("text") or "").strip()
            if txt:
                candidates.append(txt)
    for el in ocr_elements or []:
        if isinstance(el, dict):
            txt = str(el.get("text") or "").strip()
            if txt:
                candidates.append(txt)
        elif isinstance(el, str) and el.strip():
            candidates.append(el.strip())

    for text in candidates:
        low = text.lower()
        for marker in _SUBMIT_ERROR_UI_MARKERS:
            if marker in low:
                snippet = text.replace("\n", " ").strip()[:80]
                return f"visible submit error/warning on screen: {snippet}"
    return None


def _is_commit_or_send_action(
    action_obj: dict[str, Any],
    ui_elements: list[dict[str, Any]],
) -> bool:
    act = str(action_obj.get("action") or "")
    if act == "type_text" and bool(action_obj.get("submit")):
        return True
    if act == "hotkey":
        keys = [str(k).strip().lower() for k in (action_obj.get("keys") or [])]
        if any(k in ("enter", "return", "kp_enter") for k in keys):
            return True
    target_text = ""
    if act == "click_id":
        tid = action_obj.get("id")
        el = next((e for e in ui_elements if e.get("id") == tid), None)
        if el:
            target_text = str(el.get("text", ""))
    elif act == "click_text":
        target_text = str(action_obj.get("text", ""))
    elif act == "click":
        cx = float(action_obj.get("x", -1000))
        cy = float(action_obj.get("y", -1000))
        for el in ui_elements:
            if abs(float(el.get("x", 0)) - cx) < 35 and abs(float(el.get("y", 0)) - cy) < 25:
                target_text = str(el.get("text", ""))
                break
        if not target_text:
            target_text = str(action_obj.get("text", ""))
    if target_text:
        low = target_text.lower()
        return any(kw in low for kw in _COMMIT_ACTION_KEYWORDS)
    return False


def _resolve_click_xy(action_obj: dict[str, Any], ui_elements: list[dict[str, Any]]) -> tuple[float, float] | None:
    act = str(action_obj.get("action") or "")
    if act == "click":
        try:
            return float(action_obj.get("x", -1000)), float(action_obj.get("y", -1000))
        except (TypeError, ValueError):
            return None
    if act == "click_id":
        tid = action_obj.get("id")
        el = next((e for e in ui_elements if e.get("id") == tid), None)
        if el is not None:
            try:
                return float(el.get("x", -1000)), float(el.get("y", -1000))
            except (TypeError, ValueError):
                return None
    return None


def _recent_identical_actions(
    history: list[dict[str, Any]],
    action_obj: dict[str, Any],
    window: int = 6,
) -> tuple[int, int]:
    def _action_key(act: dict[str, Any]) -> str:
        filtered = {
            k: v
            for k, v in act.items()
            if k not in ("count", "wait_settle", "cursorless", "replace")
        }
        return json.dumps(filtered, sort_keys=True, ensure_ascii=False)

    target_key = _action_key(action_obj)
    total_identical = 0
    ineffective_identical = 0
    for h in history[-window:]:
        prev_act = h.get("action") or {}
        if _action_key(prev_act) != target_key:
            continue
        res = h.get("result") or {}
        # Actions aborted due to stale_observation / stale_target were NEVER executed,
        # so retrying the same action after re-observation must NOT be blocked as a duplicate.
        if isinstance(res, dict) and (
            res.get("stale_observation") is True
            or res.get("stale_target") is True
        ):
            continue
        total_identical += 1
        if isinstance(res, dict) and (
            res.get("screen_changed") is False
            or res.get("ok") is False
            or res.get("blocked_repeat") is True
        ):
            ineffective_identical += 1
    return total_identical, ineffective_identical


def is_premature_search_page_done(
    instruction: str,
    current_url: str,
    step_entries: list[dict[str, Any]],
    done_summary: str,
) -> tuple[bool, str]:
    """Reject returning done on a search results page when the user asked to play a video/episode."""
    inst = (instruction or "").lower()
    wants_play = any(k in inst for k in ("播放", "最新一集", "正片", "选集", "play", "watch"))
    if not wants_play:
        return False, ""
    summary_low = (done_summary or "").lower()
    if any(m in summary_low for m in ("未安装", "找不到", "不存在", "无法", "失败", "not found", "not installed")):
        return False, ""

    candidate_url = (current_url or "").strip()
    for entry in reversed(step_entries):
        act = entry.get("action") or {}
        if act.get("action") == "open_url" and act.get("url"):
            candidate_url = str(act.get("url")).strip()
            break
    url_low = candidate_url.lower()
    if not url_low:
        return False, ""
    is_playback = any(p in url_low for p in ("/watch", "youtu.be/", "/video/", "/bangumi/play/"))
    is_search = any(p in url_low for p in ("/search", "search_query=", "keyword=", "/results"))
    if is_search and not is_playback:
        return True, candidate_url
    return False, ""


def _is_same_ineffective_target(
    action_obj: dict[str, Any],
    prev_action: dict[str, Any],
    ui_elements: list[dict[str, Any]],
    frontmost_app: str = "",
) -> bool:
    _ = frontmost_app
    act1 = str(action_obj.get("action") or "")
    act2 = str(prev_action.get("action") or "")
    if act1 in ("click", "click_id") and act2 in ("click", "click_id"):
        if act1 == "click_id" and act2 == "click_id" and action_obj.get("id") == prev_action.get("id"):
            return True
        p1 = _resolve_click_xy(action_obj, ui_elements)
        p2 = _resolve_click_xy(prev_action, ui_elements)
        if p1 is not None and p2 is not None and p1[0] >= 0 and p2[0] >= 0:
            if abs(p1[0] - p2[0]) <= 30 and abs(p1[1] - p2[1]) <= 30:
                return True
        return False
    if act1 == "click_text" and act2 == "click_text":
        t1 = str(action_obj.get("text", "")).strip().lower()
        t2 = str(prev_action.get("text", "")).strip().lower()
        idx1 = int(action_obj.get("index", 0) or 0)
        idx2 = int(prev_action.get("index", 0) or 0)
        return bool(t1 and t1 == t2 and idx1 == idx2)
    if act1 == "open_app" and act2 == "open_app":
        k1 = canonical_app_key(str(action_obj.get("name", "")))
        k2 = canonical_app_key(str(prev_action.get("name", "")))
        return bool(k1 and k1 == k2)
    return False


async def wait_for_action_safety_gate(grade: str, seen_version: int) -> str:
    """Wait for speech stabilization/settlement before executing stabilize/commit_gate actions."""
    if grade == "immediate":
        return "proceed"
    start_ts = time.monotonic()
    max_wait = 4.0 if grade == "commit_gate" else 2.2
    while True:
        if state.cancel_current_event.is_set():
            return "cancelled"
        if state.steer_event.is_set() or state.live_goal_version > seen_version:
            return "replan"

        now = time.monotonic()
        elapsed_since_change = (now - state.last_asr_change_ts) if state.last_asr_change_ts > 0 else 999.0
        cur_txt = state.current_utterance_text.strip()
        if grade == "stabilize":
            clauses = split_spoken_clauses(cur_txt)
            clause_closed = bool(
                cur_txt
                and (
                    cur_txt[-1] in "，,。！？!?;；"
                    or len([c for c in clauses if c]) >= 2
                )
            )
            if (
                state.live_speech_settled
                or not state.in_speech
                or clause_closed
                or elapsed_since_change >= 0.65
                or (now - start_ts) >= max_wait
            ):
                return "proceed"
        else:
            if (
                state.live_speech_settled
                or (not state.in_speech and elapsed_since_change >= 0.45)
                or (now - start_ts) >= max_wait
            ):
                return "proceed"

        state.live_update_event.clear()
        try:
            await asyncio.wait_for(state.live_update_event.wait(), timeout=0.05)
        except asyncio.TimeoutError:
            pass


async def wait_for_live_continuation(seen_version: int) -> bool:
    """Hold a continuous session open across sub-goals while the user is still speaking."""
    if state.running_task is not None:
        state.running_task.step_text = "🎙 边说边做中，继续聆听..."
        await broadcast_hud_state(force=True)

    idle_since: float | None = None
    while True:
        if state.cancel_current_event.is_set():
            return False
        if state.steer_event.is_set() or state.live_goal_version > seen_version:
            return True
        if state.live_speech_settled and not state.in_speech:
            return False

        now = time.monotonic()
        cur_txt = state.current_utterance_text.strip()
        if not state.in_speech:
            if cur_txt and state.last_asr_change_ts > 0:
                elapsed = now - state.last_asr_change_ts
                regime = classify_utterance_regime(cur_txt, is_final=state.last_asr_is_final)
                cutoff = 0.35 if state.last_asr_is_final else (1.4 if regime == "incomplete" else 1.1)
                if elapsed >= cutoff:
                    state.live_speech_settled = True
                    return False
            else:
                if idle_since is None:
                    idle_since = now
                elif (now - idle_since) >= 0.45:
                    state.live_speech_settled = True
                    return False
        else:
            idle_since = None

        state.live_update_event.clear()
        try:
            await asyncio.wait_for(state.live_update_event.wait(), timeout=0.06)
        except asyncio.TimeoutError:
            pass


async def task_runner_loop() -> None:
    base_max_steps = int(os.environ.get("SKYDIVE_MAX_STEPS", "25"))
    continuous_max_steps = int(os.environ.get("SKYDIVE_CONTINUOUS_MAX_STEPS", "30"))
    task_max_sec = float(os.environ.get("SKYDIVE_TASK_MAX_SEC", "240"))
    action_timeout = float(os.environ.get("SKYDIVE_ACTION_TIMEOUT", "20.0"))
    while True:
        task = await state.task_queue.get()
        t_task_start = time.monotonic()
        history: list[dict[str, Any]] = []
        try:
            if task in state.queued_items:
                state.queued_items.remove(task)
            if task.status == "cancelled":
                continue

            t_task_start = time.monotonic()
            state.cancel_current_event.clear()
            state.steer_event.clear()
            state.steer_instruction = None
            task.status = "running"
            task.step_text = "准备观察屏幕..."
            state.running_task = task
            await broadcast_hud_state(force=True)

            working_instruction = task.instruction
            if os.environ.get("SKYDIVE_HEADLESS_WEB", "1") != "0":
                compound = parse_compound_lookup_and_write(working_instruction, state.installed_apps)
                if compound:
                    q_text, target_app = compound
                    task.step_text = f"⚡ 后台极速查询: {q_text[:16]}..."
                    await broadcast_hud_state(force=True)
                    ans = await headless_web_lookup(q_text)
                    if ans:
                        state.scratchpad = ans
                        task.accel_tags.append("headless_web")
                        working_instruction = f"打开 {target_app} 并输入 {ans}"
                        print(f"[turbo] Headless lookup resolved '{q_text}' -> {ans!r}", flush=True)

            history: list[dict[str, Any]] = []
            vlm_turns: list[dict[str, Any]] = []
            task_memos: list[str] = []
            task_plan: TaskPlan | None = None
            planner_attempted = False
            completed_text_slots: set[str] = set()
            premature_done_rejects = 0
            submit_verify_rejects = 0
            last_commit_step = 0
            last_commit_is_form_submit = False
            type_text_count = 0
            consecutive_waits = 0
            total_wait_sec = 0.0
            prev_raw_frame: np.ndarray | None = None
            last_frontmost_app = ""
            last_frontmost_pid: int = 0
            last_ui_elements: list[dict[str, Any]] = []
            finished = False
            ttfa_recorded = False
            task_write_uncertain = False
            stale_reobserve_count = 0
            uncertain_reobserve_used = False
            consecutive_blocked_repeats = 0
            consecutive_no_change_clicks = 0
            consecutive_refused_turns = 0
            prev_browser_dom: dict[str, Any] | None = None
            pending_error_repair_context = ""
            pending_submit_requires_edit = False
            max_steps = continuous_max_steps if task.is_continuous_session else base_max_steps
            step_idx = 1

            processed_goal_version = state.live_goal_version if task.is_continuous_session else 0
            executed_prefix = ""
            delta_instruction = working_instruction
            subgoal_completed = False
            session_subgoals: list[dict[str, Any]] = []

            def _sync_live_session_goal() -> str:
                nonlocal working_instruction, delta_instruction, processed_goal_version, max_steps
                if not task.is_continuous_session or state.live_session_task is not task:
                    delta_instruction = compute_unexecuted_delta(working_instruction, executed_prefix) if executed_prefix else working_instruction
                    return delta_instruction
                full_live = merge_session_instruction(
                    state.live_session_turns,
                    state.live_session_live_tail,
                    state.live_session_steer_notes,
                )
                if not full_live:
                    full_live = working_instruction
                effective_goal = full_live
                if state.in_speech and not state.live_speech_settled and state.live_session_live_tail:
                    now_sync = time.monotonic()
                    stable_ms_sync = (
                        max(0.0, (now_sync - state.last_asr_change_ts) * 1000.0)
                        if state.last_asr_change_ts > 0
                        else 0.0
                    )
                    prefix_cand, is_partial = extract_closed_executable_prefix(
                        state.live_session_live_tail,
                        state.installed_apps,
                        in_speech=state.in_speech,
                        is_final=state.last_asr_is_final,
                        stable_ms=stable_ms_sync,
                        classify_regime_fn=classify_utterance_regime,
                    )
                    if prefix_cand and is_partial:
                        effective_goal = merge_session_instruction(
                            state.live_session_turns,
                            prefix_cand,
                            state.live_session_steer_notes,
                        )
                working_instruction = effective_goal
                task.instruction = full_live
                delta_instruction = (
                    compute_unexecuted_delta(effective_goal, executed_prefix)
                    if executed_prefix
                    else effective_goal
                )
                state.live_session_executed_prefix = executed_prefix
                processed_goal_version = state.live_goal_version
                state.live_update_event.clear()
                max_steps = min(continuous_max_steps, max(max_steps, step_idx + 4))
                return delta_instruction

            def _record_session_memory(summary_txt: str) -> None:
                state.session_memory.append(
                    {
                        "instruction": task.instruction,
                        "frontmost_app": last_frontmost_app,
                        "summary": summary_txt,
                        "ts": time.monotonic(),
                    }
                )
                if len(state.session_memory) > 5:
                    del state.session_memory[:-5]

            def _update_browser_context(app: str, url: str, pid: int = 0) -> None:
                canon = canonical_browser_app(app)
                clean_url = str(url or "").strip()
                if canon and clean_url:
                    state.last_browser_context = {
                        "app": canon,
                        "pid": int(pid or 0),
                        "url": clean_url,
                        "ts": time.monotonic(),
                    }

            async def _bridge_get_url(browser_app: str, preferred_pid: int = 0) -> str:
                if "browser_control" in state.host_capabilities:
                    try:
                        resp = await host_rpc(
                            "browser_control",
                            {"op": "get_url", "app": browser_app, "pid": preferred_pid},
                            timeout=3.5,
                        )
                        return str((resp.get("result") or {}).get("url") or "")
                    except Exception:
                        return ""
                return await asyncio.to_thread(get_active_browser_url, browser_app)

            async def _bridge_set_url(browser_app: str, url: str, preferred_pid: int = 0) -> dict[str, Any]:
                if "browser_control" in state.host_capabilities:
                    try:
                        resp = await host_rpc(
                            "browser_control",
                            {"op": "set_url", "app": browser_app, "pid": preferred_pid, "url": url},
                            timeout=2.5,
                        )
                        res = resp.get("result", resp) if isinstance(resp, dict) else None
                        out = res if isinstance(res, dict) else {"ok": False, "error": "invalid_response"}
                    except Exception as exc:
                        out = {"ok": False, "error": str(exc)}
                else:
                    out = await asyncio.to_thread(set_active_browser_url, browser_app, url)
                if isinstance(out, dict) and out.get("ok"):
                    _update_browser_context(browser_app, str(out.get("url") or url), preferred_pid)
                return out

            async def _bridge_exec_js(browser_app: str, js: str, preferred_pid: int = 0) -> dict[str, Any]:
                if "browser_control" in state.host_capabilities:
                    try:
                        resp = await host_rpc(
                            "browser_control",
                            {"op": "exec_js", "app": browser_app, "pid": preferred_pid, "js": js},
                            timeout=2.5,
                        )
                        res = resp.get("result", resp) if isinstance(resp, dict) else None
                        return res if isinstance(res, dict) else {"ok": False, "error": "invalid_response"}
                    except Exception as exc:
                        return {"ok": False, "error": str(exc)}
                return await asyncio.to_thread(execute_browser_js, browser_app, js)

            async def _bridge_get_dom(browser_app: str, preferred_pid: int = 0) -> dict[str, Any] | None:
                if "browser_control" in state.host_capabilities:
                    try:
                        resp = await host_rpc(
                            "browser_control",
                            {"op": "get_dom", "app": browser_app, "pid": preferred_pid},
                            timeout=1.5,
                        )
                        res = (resp.get("result") or {}) if isinstance(resp, dict) else {}
                        if isinstance(res, dict) and res.get("ok") and isinstance(res.get("dom"), dict):
                            return res.get("dom")
                        return None
                    except Exception:
                        return None
                return await asyncio.to_thread(get_browser_dom_snapshot, browser_app)

            async def _run_browser_media_action(
                action_obj: dict[str, Any],
                browser_app: str,
                active_url: str,
                preferred_pid: int = 0,
            ) -> dict[str, Any]:
                op = str(action_obj.get("op", ""))
                seconds = action_obj.get("seconds")
                delta = action_obj.get("delta")

                async def _js_exec(app: str, script: str) -> dict[str, Any]:
                    return await _bridge_exec_js(app, script, preferred_pid=preferred_pid)

                async def _url_set(app: str, target_url: str) -> dict[str, Any]:
                    return await _bridge_set_url(app, target_url, preferred_pid=preferred_pid)

                res = await execute_browser_media_action_async(
                    browser_app,
                    active_url,
                    op,
                    seconds=seconds,
                    delta=delta,
                    js_executor_async=_js_exec,
                    url_setter_async=_url_set,
                )
                if res.get("method") == "browser_url_seek" and res.get("needs_reload_settle"):
                    await asyncio.sleep(2.2)
                elif res.get("method") == "browser_hotkey_fallback" and res.get("hotkey"):
                    try:
                        if browser_app and canonical_browser_app(last_frontmost_app) != browser_app:
                            await host_rpc(
                                "execute_action",
                                {"action": {"action": "open_app", "name": browser_app, "wait_settle": True}},
                                timeout=action_timeout,
                            )
                        await host_rpc(
                            "execute_action",
                            {"action": {"action": "hotkey", "keys": res["hotkey"], "wait_settle": True}},
                            timeout=action_timeout,
                        )
                        await asyncio.sleep(0.5)
                        _update_browser_context(browser_app, str(res.get("url") or active_url), preferred_pid)
                        return {
                            "ok": True,
                            "method": "browser_hotkey_fallback",
                            "keys": res["hotkey"],
                            "summary": res.get("summary", "已执行播放控制"),
                        }
                    except Exception as exc:
                        return {"ok": False, "error": str(exc)}
                elif res.get("method") == "browser_dom_js" and op in ("pause", "play"):
                    await asyncio.sleep(0.35)
                if res.get("ok"):
                    _update_browser_context(browser_app, str(res.get("url") or active_url), preferred_pid)
                return res

            async def _try_run_preflight(target_inst: str) -> bool:
                """Run zero-observe preflight for initial or chained continuous sub-goal. Returns True if handled."""
                nonlocal finished, ttfa_recorded, step_idx, executed_prefix, subgoal_completed, delta_instruction, working_instruction, last_frontmost_app
                if not target_inst or state.dry_run or is_deixis_followup:
                    return False

                async def _complete_preflight_done(summary_str: str, matched_inst: str) -> bool:
                    nonlocal finished, step_idx, executed_prefix, subgoal_completed
                    if matched_inst == target_inst:
                        executed_prefix = working_instruction
                    else:
                        executed_prefix = (
                            f"{executed_prefix}，{matched_inst}".strip("，")
                            if executed_prefix
                            else matched_inst
                        )
                    state.live_session_executed_prefix = executed_prefix
                    subgoal_completed = True
                    session_subgoals.append(
                        {
                            "instruction": matched_inst,
                            "frontmost_app": last_frontmost_app,
                            "summary": summary_str,
                            "ts": time.monotonic(),
                        }
                    )
                    if matched_inst != target_inst:
                        step_idx += 1
                        return True
                    if task.is_continuous_session and (
                        state.in_speech
                        or not state.live_speech_settled
                        or state.live_goal_version > processed_goal_version
                    ):
                        should_cont = await wait_for_live_continuation(processed_goal_version)
                        if should_cont:
                            step_idx += 1
                            return True
                    if state.cancel_current_event.is_set():
                        task.status = "cancelled"
                        finished = True
                        return True
                    task.status = "completed"
                    task.summary = summary_str
                    task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                    task.step_text = f"完成 ({task.elapsed_ms}ms · VLM×{task.vlm_calls})"
                    _record_session_memory(task.summary)
                    await send_host_json({"type": "feedback_sound", "kind": "done"})
                    finished = True
                    return True

                effective_recent = (state.session_memory + session_subgoals)[-5:]
                hint_browser = _infer_recent_browser_app(
                    last_frontmost_app,
                    effective_recent,
                    state.installed_apps,
                    last_browser_context=state.last_browser_context,
                )
                preflight_pid = last_frontmost_pid if (hint_browser and canonical_browser_app(last_frontmost_app) == hint_browser) else 0
                ctx = state.last_browser_context if isinstance(state.last_browser_context, dict) else {}
                ctx_ts = ctx.get("ts")
                ctx_fresh = bool(
                    hint_browser
                    and ctx
                    and ctx_ts is not None
                    and (time.monotonic() - float(ctx_ts)) <= 30.0
                    and canonical_browser_app(str(ctx.get("app", ""))) == hint_browser
                )
                if preflight_pid == 0 and ctx_fresh:
                    preflight_pid = int(ctx.get("pid", 0) or 0)
                active_url = (
                    await _bridge_get_url(hint_browser, preflight_pid)
                    if (hint_browser and not state.dry_run)
                    else ""
                )
                if not active_url and ctx_fresh:
                    active_url = str(ctx.get("url") or "").strip()

                seek_spec = parse_video_seek_intent(target_inst)
                if seek_spec is not None and hint_browser and active_url:
                    seek_action = {"action": "browser_media", "op": "seek", **seek_spec}
                    task.current_step = step_idx
                    if step_idx == 1:
                        task.observe_ms = 0
                    task.step_text = format_step_label(step_idx, seek_action)
                    await broadcast_hud_state(force=True)
                    if not ttfa_recorded:
                        task.ttfa_ms = max(0, int((time.monotonic() - t_task_start) * 1000))
                        ttfa_recorded = True
                    t_exec0 = time.monotonic()
                    seek_res = await _run_browser_media_action(seek_action, hint_browser, active_url, preferred_pid=preflight_pid)
                    task.exec_ms += max(0, int((time.monotonic() - t_exec0) * 1000))
                    if seek_res.get("ok"):
                        state.prefetched_obs = None
                        last_frontmost_app = hint_browser
                        task.fast_hits += 1
                        for tag in ("zero_observe", "browser_native"):
                            if tag not in task.accel_tags:
                                task.accel_tags.append(tag)
                        history.append(
                            {
                                "step": step_idx,
                                "action": seek_action,
                                "result": seek_res,
                                "ui_elements": last_ui_elements,
                            }
                        )
                        return await _complete_preflight_done(str(seek_res.get("summary", "已跳转")), target_inst)
                    if seek_res.get("fallback_vlm"):
                        return False

                pb_op = parse_playback_intent(target_inst)
                if pb_op is not None and hint_browser and active_url:
                    pb_action = {"action": "browser_media", "op": pb_op}
                    t_exec0 = time.monotonic()
                    pb_res = await _run_browser_media_action(pb_action, hint_browser, active_url, preferred_pid=preflight_pid)
                    task.exec_ms += max(0, int((time.monotonic() - t_exec0) * 1000))
                    if pb_res.get("ok"):
                        state.prefetched_obs = None
                        last_frontmost_app = hint_browser
                        task.current_step = step_idx
                        if step_idx == 1:
                            task.observe_ms = 0
                        task.fast_hits += 1
                        if not ttfa_recorded:
                            task.ttfa_ms = max(0, int((time.monotonic() - t_task_start) * 1000))
                            ttfa_recorded = True
                        for tag in ("zero_observe", "browser_native"):
                            if tag not in task.accel_tags:
                                task.accel_tags.append(tag)
                        history.append(
                            {
                                "step": step_idx,
                                "action": pb_action,
                                "result": pb_res,
                                "ui_elements": last_ui_elements,
                            }
                        )
                        return await _complete_preflight_done(str(pb_res.get("summary", "已执行播放控制")), target_inst)

                matched_inst = target_inst
                preflight = try_zero_observe_preflight(
                    target_inst,
                    state.installed_apps,
                    recent_memory=effective_recent,
                    recent_scroll=state.last_scroll_state,
                    active_url=active_url,
                )
                if preflight is None and task.is_continuous_session:
                    sub_clauses = [c for c in split_spoken_clauses(target_inst) if c]
                    if len(sub_clauses) >= 2:
                        first_pf = try_zero_observe_preflight(
                            sub_clauses[0],
                            state.installed_apps,
                            recent_memory=effective_recent,
                            recent_scroll=state.last_scroll_state,
                            active_url=active_url,
                        )
                        if first_pf is not None:
                            preflight = first_pf
                            matched_inst = sub_clauses[0]
                if preflight is None:
                    return False

                state.prefetched_obs = None
                preflight_actions, preflight_tag = preflight
                for tag in ("zero_observe", preflight_tag):
                    if tag not in task.accel_tags:
                        task.accel_tags.append(tag)
                task.current_step = step_idx
                if step_idx == 1:
                    task.observe_ms = 0

                for action_obj in preflight_actions:
                    if state.cancel_current_event.is_set():
                        task.status = "cancelled"
                        finished = True
                        return True
                    act_name = action_obj.get("action")
                    if act_name == "done":
                        summary_str = str(action_obj.get("summary", "done"))
                        return await _complete_preflight_done(summary_str, matched_inst)

                    if task.is_continuous_session and (state.in_speech or not state.live_speech_settled):
                        safety_grade = classify_action_stream_safety(
                            action_obj,
                            last_ui_elements,
                            target_inst,
                            is_high_risk=False,
                            is_commit_action=_is_commit_or_send_action(action_obj, last_ui_elements),
                        )
                        if safety_grade != "immediate":
                            gate = await wait_for_action_safety_gate(safety_grade, processed_goal_version)
                            if gate == "cancelled":
                                task.status = "cancelled"
                                finished = True
                                return True
                            if gate == "replan":
                                if "stream_replan" not in task.accel_tags:
                                    task.accel_tags.append("stream_replan")
                                return True

                    task.fast_hits += 1
                    task.step_text = format_step_label(step_idx, action_obj)
                    await broadcast_hud_state(force=True)
                    print(
                        f"[task {task.id}] ({preflight_tag}+zero_observe) {task.step_text} -> {json.dumps(action_obj, ensure_ascii=False)}",
                        flush=True,
                    )
                    if not ttfa_recorded:
                        task.ttfa_ms = max(0, int((time.monotonic() - t_task_start) * 1000))
                        ttfa_recorded = True
                    exec_payload = dict(action_obj)
                    exec_payload["wait_settle"] = False if act_name in ("hover", "annotate") else True
                    t_exec0 = time.monotonic()
                    try:
                        target_url = str(action_obj.get("url", ""))
                        active_site = detect_site_from_url(active_url) if active_url else None
                        target_site = detect_site_from_url(target_url) if target_url else None
                        can_reuse_tab = bool(
                            preflight_tag == "context_site_search"
                            and act_name == "open_url"
                            and hint_browser
                            and active_url
                            and (
                                canonical_browser_app(last_frontmost_app) == hint_browser
                                or (
                                    active_site is not None
                                    and target_site is not None
                                    and active_site[0] == target_site[0]
                                )
                            )
                        )
                        if can_reuse_tab:
                            nav_res = await _bridge_set_url(
                                hint_browser,
                                target_url,
                                preferred_pid=preflight_pid,
                            )
                            if nav_res.get("ok"):
                                last_frontmost_app = hint_browser
                                await asyncio.sleep(0.8)
                                result_obj = nav_res
                            else:
                                exec_resp = await host_rpc("execute_action", {"action": exec_payload}, timeout=action_timeout)
                                result_obj = exec_resp.get("result", exec_resp)
                        else:
                            exec_resp = await host_rpc("execute_action", {"action": exec_payload}, timeout=action_timeout)
                            result_obj = exec_resp.get("result", exec_resp)
                    except Exception as exc:
                        result_obj = {"ok": False, "error": str(exc)}
                    finally:
                        task.exec_ms += max(0, int((time.monotonic() - t_exec0) * 1000))

                    history.append(
                        {
                            "step": step_idx,
                            "action": action_obj,
                            "result": result_obj,
                            "ui_elements": last_ui_elements,
                        }
                    )
                    if act_name == "scroll" and not (isinstance(result_obj, dict) and result_obj.get("ok") is False):
                        state.last_scroll_state = {
                            "dy": int(action_obj.get("dy", -480)),
                            "ts": time.monotonic(),
                        }
                    if isinstance(result_obj, dict) and result_obj.get("ok") is False:
                        task.status = "failed"
                        task.summary = str(result_obj.get("error", "Preflight execute failed"))
                        finished = True
                        return True
                if task.status == "running":
                    task.status = "cancelled" if state.cancel_current_event.is_set() else "completed"
                finished = True
                return True

            is_deixis_followup = bool(
                state.last_annotated_target is not None
                and (time.monotonic() - float(state.last_annotated_target.get("ts", 0.0))) <= 60.0
                and _normalize_deixis_phrase(working_instruction) in DEIXIS_ACT_PHRASES
            )
            await _try_run_preflight(working_instruction)

            while step_idx <= max_steps and not finished:
                if task_max_sec > 0 and (time.monotonic() - t_task_start) > task_max_sec:
                    task.status = "failed"
                    task.summary = f"超过时间预算({int(task_max_sec)}s)仍未完成"
                    task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                    await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                    finished = True
                    break

                if state.cancel_current_event.is_set() or finished:
                    if state.cancel_current_event.is_set():
                        task.status = "cancelled"
                    break

                if state.steer_event.is_set():
                    steer_txt = (state.steer_instruction or "").strip()
                    state.steer_event.clear()
                    state.steer_instruction = None
                    if steer_txt:
                        if task.is_continuous_session and state.live_session_task is task:
                            if steer_txt not in state.live_session_steer_notes:
                                state.live_session_steer_notes.append(steer_txt)
                            _sync_live_session_goal()
                        else:
                            working_instruction = f"{task.instruction}（实时纠偏：{steer_txt}）"
                            delta_instruction = working_instruction
                        task.step_text = f"⚡ 实时纠偏: {steer_txt}"
                        task_plan = None
                        if "live_steer" not in task.accel_tags:
                            task.accel_tags.append("live_steer")
                        max_steps = min(continuous_max_steps if task.is_continuous_session else max_steps + 2, max(max_steps, step_idx + 2))
                        await broadcast_hud_state(force=True)
                elif task.is_continuous_session and (state.live_goal_version > processed_goal_version or subgoal_completed):
                    _sync_live_session_goal()
                    if subgoal_completed:
                        if not delta_instruction:
                            if state.in_speech or not state.live_speech_settled:
                                should_cont = await wait_for_live_continuation(processed_goal_version)
                                if should_cont:
                                    continue
                            task.status = "completed"
                            task.summary = task.summary or "已完成"
                            task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                            task.step_text = f"完成 ({task.elapsed_ms}ms · VLM×{task.vlm_calls})"
                            _record_session_memory(task.summary)
                            await send_host_json({"type": "feedback_sound", "kind": "done"})
                            finished = True
                            break
                        if classify_utterance_regime(delta_instruction, is_final=state.last_asr_is_final) == "incomplete" and state.in_speech:
                            should_cont = await wait_for_live_continuation(processed_goal_version)
                            if should_cont:
                                continue
                        subgoal_completed = False
                        if await _try_run_preflight(delta_instruction):
                            continue

                if step_idx == 1 and state.prewarm_lock.locked():
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(state.prewarm_lock.acquire(), timeout=2.5)
                        state.prewarm_lock.release()

                obs_extra: dict[str, Any] = {}
                if step_idx > 1 and history and consecutive_no_change_clicks <= 1:
                    last_h = history[-1]
                    last_res = last_h.get("result") or {}
                    last_act = last_h.get("action") or {}
                    if isinstance(last_res, dict) and (
                        last_res.get("screen_changed") is False or last_res.get("blocked_repeat") is True
                    ):
                        if last_act.get("action") == "click":
                            obs_extra["roi_focus"] = [int(last_act.get("x", 500)), int(last_act.get("y", 500))]
                        elif last_act.get("action") == "click_id":
                            tid = last_act.get("id")
                            el = next((e for e in last_ui_elements if e.get("id") == tid), None)
                            if el:
                                obs_extra["roi_focus"] = [int(el.get("x", 500)), int(el.get("y", 500))]

                obs: dict[str, Any]
                step_observe_ms = 0
                should_plan_now = (
                    step_idx == 1
                    and not planner_attempted
                    and not is_deixis_followup
                    and not state.dry_run
                    and task_planner.is_enabled()
                    and task_planner.should_plan(working_instruction, state.installed_apps)
                )
                async def _plan_with_cancel(apps_list: list[str], front_app: str) -> TaskPlan | None:
                    plan_fut = asyncio.create_task(
                        task_planner.plan_task(working_instruction, apps_list, front_app)
                    )
                    cancel_fut = asyncio.create_task(state.cancel_current_event.wait())
                    try:
                        done, _ = await asyncio.wait(
                            {plan_fut, cancel_fut},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if state.cancel_current_event.is_set() and not plan_fut.done():
                            plan_fut.cancel()
                            with contextlib.suppress(BaseException):
                                await plan_fut
                            return None
                        return await plan_fut
                    finally:
                        if not cancel_fut.done():
                            cancel_fut.cancel()
                            with contextlib.suppress(BaseException):
                                await cancel_fut

                if step_idx == 1 and state.prefetched_obs is not None and (time.monotonic() - state.prefetched_ts) <= 3.5:
                    obs = state.prefetched_obs
                    state.prefetched_obs = None
                    if "speculative_prewarm" not in task.accel_tags:
                        task.accel_tags.append("speculative_prewarm")
                else:
                    state.prefetched_obs = None
                    t_obs0 = time.monotonic()
                    try:
                        if should_plan_now and state.installed_apps:
                            planner_attempted = True
                            task.step_text = "规划任务步骤..."
                            await broadcast_hud_state(force=True)
                            obs, task_plan = await asyncio.gather(
                                host_rpc("observe_request", extra=obs_extra or None, timeout=15.0),
                                _plan_with_cancel(state.installed_apps, last_frontmost_app),
                            )
                        else:
                            obs = await host_rpc("observe_request", extra=obs_extra or None, timeout=15.0)
                    except Exception as exc:
                        step_observe_ms = max(0, int((time.monotonic() - t_obs0) * 1000))
                        task.observe_ms += step_observe_ms
                        task.status = "failed"
                        task.summary = f"Observe failed: {exc}"
                        break
                    step_observe_ms = max(0, int((time.monotonic() - t_obs0) * 1000))
                    task.observe_ms += step_observe_ms

                if state.cancel_current_event.is_set():
                    task.status = "cancelled"
                    break

                if obs.get("installed_apps"):
                    state.installed_apps = [str(a) for a in obs["installed_apps"]]

                last_frontmost_app = str(obs.get("frontmost_app", "Unknown"))
                last_frontmost_pid = int(obs.get("frontmost_pid", 0) or 0)
                if (
                    step_idx == 1
                    and not planner_attempted
                    and not is_deixis_followup
                    and not state.dry_run
                    and task_planner.is_enabled()
                    and task_planner.should_plan(working_instruction, state.installed_apps)
                ):
                    planner_attempted = True
                    task_plan = await _plan_with_cancel(
                        state.installed_apps,
                        last_frontmost_app,
                    )
                if state.cancel_current_event.is_set():
                    task.status = "cancelled"
                    break

                if step_idx == 1 and task_plan is not None:
                    if "vokie_flash_planner" not in task.accel_tags:
                        task.accel_tags.append("vokie_flash_planner")
                    print(
                        f"[task {task.id}] (vokie_flash_planner) {task_plan.elapsed_ms}ms "
                        f"app={task_plan.resolved_app} slots={json.dumps(task_plan.slots, ensure_ascii=False)} "
                        f"steps={[s.goal for s in task_plan.steps]}",
                        flush=True,
                    )
                    if (
                        task_plan.resolved_app
                        and canonical_app_key(last_frontmost_app) != canonical_app_key(task_plan.resolved_app)
                    ):
                        open_act = {"action": "open_app", "name": task_plan.resolved_app}
                        task.fast_hits += 1
                        task.current_step = step_idx
                        task.step_text = format_step_label(step_idx, open_act)
                        await broadcast_hud_state(force=True)
                        print(
                            f"[task {task.id}] (planner_open_app) {task.step_text} -> {json.dumps(open_act, ensure_ascii=False)}",
                            flush=True,
                        )
                        if not ttfa_recorded:
                            task.ttfa_ms = max(0, int((time.monotonic() - t_task_start) * 1000))
                            ttfa_recorded = True
                        exec_payload = dict(open_act)
                        exec_payload["wait_settle"] = True
                        t_exec0 = time.monotonic()
                        try:
                            exec_resp = await host_rpc("execute_action", {"action": exec_payload}, timeout=action_timeout)
                            open_res = exec_resp.get("result", exec_resp)
                        except Exception as exc:
                            open_res = {"ok": False, "error": str(exc)}
                        finally:
                            task.exec_ms += max(0, int((time.monotonic() - t_exec0) * 1000))
                        history.append(
                            {
                                "step": step_idx,
                                "action": open_act,
                                "result": open_res,
                                "ui_elements": obs.get("ui_elements") or [],
                            }
                        )
                        print(
                            f"[task {task.id}] step {step_idx} perf: observe_ms={step_observe_ms} "
                            f"vlm_first_action_ms=0 prompt_tokens=-",
                            flush=True,
                        )
                        step_idx += 1
                        continue
                screenshot_path = obs.get("screenshot_path")
                screenshot_b64 = obs.get("screenshot_b64")
                roi_b64 = obs.get("roi_b64")
                stream_active = bool(obs.get("stream_active", False))
                raw_path = obs.get("raw_screenshot_path") or screenshot_path
                diff_score, prev_raw_frame = compute_frame_diff(prev_raw_frame, raw_path)
                if step_idx > 1 and history and diff_score is not None:
                    if diff_score < 0.008 and history[-1]["action"].get("action") != "wait":
                        res = history[-1].setdefault("result", {})
                        if isinstance(res, dict):
                            res["screen_changed"] = False
                            if not res.get("blocked_repeat") and history[-1]["action"].get("action") in ("click", "click_id", "click_text"):
                                consecutive_no_change_clicks += 1
                            if not res.get("uncertain_write") and not res.get("stale_observation") and not res.get("blocked_repeat"):
                                if consecutive_no_change_clicks >= 2:
                                    res["note"] = (
                                        "CRITICAL: Multiple consecutive clicks had NO visible effect (screen_changed=false). "
                                        "STOP nudging coordinates near the same blank/dark region! Inspect the FULL screenshot and change strategy: "
                                        "click the actual video title text or centered play icon ▶, press hotkey ['space'] / ['k'] on a video player page, or scroll."
                                    )
                                else:
                                    res["note"] = (
                                        f"CRITICAL: Previous action had NO visible effect (diff={diff_score:.4f}, screen_changed=false). "
                                        "You MUST NOT repeat the same target/coordinates; inspect the zoomed ROI and pick a DIFFERENT target, scroll, or return done."
                                    )
                    elif diff_score >= 0.008:
                        consecutive_no_change_clicks = 0
                        consecutive_blocked_repeats = 0

                ui_elements = obs.get("ui_elements") or []
                ocr_elements = obs.get("ocr_elements") or []
                last_ui_elements = ui_elements
                current_active_url = str(obs.get("active_url") or "").strip()
                browser_dom: dict[str, Any] | None = None
                if is_supported_browser(last_frontmost_app) and not state.dry_run:
                    # P2 concurrent read-only browser observation (adapted from best-agent #1031):
                    # fetch active URL and DOM snapshot in parallel when URL was not embedded in obs.
                    if not current_active_url:
                        fetched_url, raw_dom = await asyncio.gather(
                            _bridge_get_url(last_frontmost_app, last_frontmost_pid),
                            _bridge_get_dom(last_frontmost_app, last_frontmost_pid),
                        )
                        current_active_url = fetched_url
                    else:
                        raw_dom = await _bridge_get_dom(last_frontmost_app, last_frontmost_pid)
                    if current_active_url:
                        _update_browser_context(last_frontmost_app, current_active_url, last_frontmost_pid)
                    browser_dom = annotate_media_transition(raw_dom, prev_browser_dom)
                    if isinstance(raw_dom, dict):
                        prev_browser_dom = raw_dom
                screen_info = {
                    "frontmost_app": last_frontmost_app,
                    "window_title": obs.get("window_title", ""),
                    "capture_mode": obs.get("capture_mode", "display"),
                    "installed_apps": obs.get("installed_apps", state.installed_apps),
                    "ui_elements": ui_elements,
                    "ocr_elements": ocr_elements,
                    "screenshot_b64": screenshot_b64,
                    "roi_b64": roi_b64,
                }
                if current_active_url:
                    screen_info["active_url"] = current_active_url
                if browser_dom is not None:
                    screen_info["browser_dom"] = browser_dom
                if last_commit_step > 0 and step_idx > last_commit_step:
                    err_snippet = extract_error_dialog_snippet(
                        ui_elements,
                        ocr_elements,
                        window_title=str(obs.get("window_title", "")),
                    )
                    if err_snippet:
                        pending_error_repair_context = err_snippet
                        pending_submit_requires_edit = True
                        if "error_dialog_captured" not in task.accel_tags:
                            task.accel_tags.append("error_dialog_captured")

                session_context = {
                    "recent_tasks": (state.session_memory + session_subgoals)[-3:],
                    "scratchpad": state.scratchpad,
                    "vlm_turns": vlm_turns,
                    "memos": task_memos[-3:],
                    "app_notes": app_notes_store.get_notes_for_app(last_frontmost_app),
                }
                if pending_error_repair_context:
                    session_context["repair_context"] = pending_error_repair_context
                if task_plan is not None:
                    session_context["task_plan_block"] = task_planner.format_plan_for_prompt(
                        task_plan,
                        last_frontmost_app,
                        completed_text_slots,
                    )
                if task.is_continuous_session:
                    session_context["live_voice_state"] = {
                        "is_continuous": True,
                        "in_speech": state.in_speech,
                        "speech_settled": state.live_speech_settled,
                        "executed_prefix": executed_prefix,
                        "latest_delta": delta_instruction,
                    }

                task.current_step = step_idx
                task.step_text = f"Step {step_idx}: 思考决策中..."
                await broadcast_hud_state(force=True)

                last_result_settled = False
                vlm_counted_this_step = False
                skill_cache_for_attempt: Any = None if task_write_uncertain else skill_cache
                deixis_actions: list[dict[str, Any]] | None = None

                if step_idx == 1 and state.last_annotated_target is not None:
                    ann = state.last_annotated_target
                    if (time.monotonic() - float(ann.get("ts", 0.0))) > 60.0:
                        state.last_annotated_target = None
                    elif _normalize_deixis_phrase(working_instruction) in DEIXIS_ACT_PHRASES:
                        deixis_actions = _build_deixis_followup_actions(ann, ui_elements)
                        if deixis_actions is not None:
                            state.last_annotated_target = None
                            await send_host_json({"type": "clear_annotations"})

                async def _iter_step_actions(attempt_idx: int) -> AsyncIterator[tuple[dict[str, Any], str]]:
                    if deixis_actions is not None and attempt_idx == 0:
                        for d_act in deixis_actions:
                            yield d_act, "deixis_followup"
                        return
                    async for act_item, tag_item in brain.decide_next_actions_stream(
                        delta_instruction if (task.is_continuous_session and executed_prefix and delta_instruction and not vlm_turns) else working_instruction,
                        step_idx,
                        history,
                        screenshot_path,
                        screen_info,
                        session_context=session_context,
                        skill_cache=skill_cache_for_attempt,
                        cancel_event=state.cancel_current_event,
                    ):
                        yield act_item, tag_item

                t_vlm_step0 = time.monotonic()
                vlm_first_action_ms: int | None = None
                try:
                    for attempt in range(2):
                        executed_in_step = 0
                        prev_exec_result: dict[str, Any] | None = None
                        prev_executed_act_name: str = ""
                        prev_executed_target_id: int | None = None
                        prev_executed_role: str = ""
                        need_skill_fallback = False
                        need_stream_replan = False

                        async for action_obj, source_tag in _iter_step_actions(attempt):
                            if vlm_first_action_ms is None:
                                vlm_first_action_ms = max(0, int((time.monotonic() - t_vlm_step0) * 1000))
                            if state.cancel_current_event.is_set():
                                task.status = "cancelled"
                                finished = True
                                break

                            if state.steer_event.is_set():
                                break

                            if (
                                task.is_continuous_session
                                and state.live_goal_version > processed_goal_version
                                and executed_in_step >= 1
                            ):
                                need_stream_replan = True
                                if "stream_replan" not in task.accel_tags:
                                    task.accel_tags.append("stream_replan")
                                print(
                                    f"[task {task.id}] StreamGuard aborted stale micro-batch on live_goal_version update",
                                    flush=True,
                                )
                                break

                            act_name = action_obj.get("action")
                            nav_changed_guard = (
                                prev_executed_act_name in ("click_id", "click", "click_text", "open_app", "open_url")
                                and act_name in ("click_id", "click", "click_text", "right_click", "type_text", "done")
                            )
                            if (
                                executed_in_step >= 1
                                and (
                                    act_name in ("click_id", "click", "click_text", "right_click")
                                    or nav_changed_guard
                                )
                                and isinstance(prev_exec_result, dict)
                            ):
                                changed_tiles = int(prev_exec_result.get("active_tiles", 0) or 0)
                                new_front = str(prev_exec_result.get("frontmost_app", "") or "")
                                app_switched = bool(new_front and last_frontmost_app and new_front != last_frontmost_app)
                                if changed_tiles >= 6 or app_switched:
                                    if "visual_guard" not in task.accel_tags:
                                        task.accel_tags.append("visual_guard")
                                    print(
                                        f"[task {task.id}] Visual guard aborted stale batch before {act_name} "
                                        f"(prev={prev_executed_act_name}, active_tiles={changed_tiles}, app_switched={app_switched})",
                                        flush=True,
                                    )
                                    break

                            if executed_in_step >= 1 and _should_abort_batch_after_click(
                                prev_executed_act_name,
                                prev_executed_target_id,
                                prev_executed_role,
                                action_obj,
                            ):
                                if "visual_guard" not in task.accel_tags:
                                    task.accel_tags.append("visual_guard")
                                print(
                                    f"[task {task.id}] Visual guard aborted cross-control batch before {act_name} "
                                    f"(prev={prev_executed_act_name}, prev_id={prev_executed_target_id}, prev_role={prev_executed_role!r})",
                                    flush=True,
                                )
                                break

                            if source_tag in ("vlm", "vlm_stream", "mlx_fallback"):
                                if not vlm_counted_this_step:
                                    task.vlm_calls += 1
                                    vlm_counted_this_step = True
                                if source_tag not in task.accel_tags:
                                    task.accel_tags.append(source_tag)
                            else:
                                task.fast_hits += 1
                                if source_tag not in task.accel_tags:
                                    task.accel_tags.append(source_tag)

                            task.step_text = format_step_label(step_idx, action_obj)
                            await broadcast_hud_state(force=True)
                            print(
                                f"[task {task.id}] ({source_tag}) {task.step_text} -> {json.dumps(action_obj, ensure_ascii=False)}",
                                flush=True,
                            )

                            if act_name == "save_note":
                                note_txt = str(action_obj.get("text", "")).strip()
                                if note_txt:
                                    state.scratchpad = note_txt
                                history.append(
                                    {
                                        "step": step_idx,
                                        "action": action_obj,
                                        "result": {"ok": True, "detail": "saved to scratchpad"},
                                        "ui_elements": ui_elements,
                                    }
                                )
                                continue

                            if act_name == "done":
                                task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                                if action_obj.get("ignored") is True:
                                    task.status = "completed"
                                    task.summary = "已忽略非操控闲聊"
                                    task.step_text = "已忽略闲聊"
                                    finished = True
                                    break

                                done_summary = str(action_obj.get("summary", "done"))
                                _failure_markers = ("未安装", "找不到", "不存在", "无法", "失败", "not found", "not installed")
                                missing_plan_slots = [
                                    s.text_slot
                                    for s in (task_plan.steps if task_plan else [])
                                    if s.kind == "input_and_send"
                                    and s.text_slot
                                    and s.text_slot not in completed_text_slots
                                ]
                                if (
                                    missing_plan_slots
                                    and premature_done_rejects < 1
                                    and step_idx < max_steps
                                    and not any(m in done_summary.lower() for m in _failure_markers)
                                ):
                                    premature_done_rejects += 1
                                    history.append(
                                        {
                                            "step": step_idx,
                                            "action": action_obj,
                                            "result": {
                                                "ok": False,
                                                "note": (
                                                    f"CRITICAL: Planned input_and_send step ({', '.join(missing_plan_slots)}) "
                                                    "has NOT been executed yet. Continue executing the remaining plan steps instead of returning done early."
                                                ),
                                            },
                                            "ui_elements": ui_elements,
                                        }
                                    )
                                    print(
                                        f"[task {task.id}] Rejected premature done at step {step_idx} (missing {missing_plan_slots})",
                                        flush=True,
                                    )
                                    break
                                step_entries_now = [h for h in history if h.get("step") == step_idx]
                                is_search_done, search_url_hit = is_premature_search_page_done(
                                    working_instruction,
                                    current_active_url,
                                    step_entries_now,
                                    done_summary,
                                )
                                if is_search_done and premature_done_rejects < 2 and step_idx < max_steps:
                                    premature_done_rejects += 1
                                    if "premature_done_rejected" not in task.accel_tags:
                                        task.accel_tags.append("premature_done_rejected")
                                    history.append(
                                        {
                                            "step": step_idx,
                                            "action": action_obj,
                                            "result": {
                                                "ok": False,
                                                "note": (
                                                    f"CRITICAL: You are only on a search results page ({search_url_hit}), "
                                                    "NOT a video playback page! Do NOT return done yet — wait for search results to load, "
                                                    "click the target video/episode, and confirm playback starts."
                                                ),
                                            },
                                            "ui_elements": ui_elements,
                                        }
                                    )
                                    print(
                                        f"[task {task.id}] Rejected premature done on search page at step {step_idx}: {search_url_hit}",
                                        flush=True,
                                    )
                                    break
                                if (
                                    last_commit_step > 0
                                    and submit_verify_rejects < 2
                                    and step_idx < max_steps
                                    and not any(m in done_summary.lower() for m in _failure_markers)
                                ):
                                    if last_commit_is_form_submit and last_commit_step == step_idx:
                                        submit_verify_rejects += 1
                                        if "submit_visual_verify_pending" not in task.accel_tags:
                                            task.accel_tags.append("submit_visual_verify_pending")
                                        history.append(
                                            {
                                                "step": step_idx,
                                                "action": action_obj,
                                                "result": {
                                                    "ok": False,
                                                    "note": (
                                                        "CRITICAL: You performed a form/button submit action in this same step "
                                                        "without visually inspecting the post-submit result. Wait for the fresh "
                                                        "screenshot to visually verify the submission succeeded and no error or "
                                                        "warning dialog appeared before returning done."
                                                    ),
                                                },
                                                "ui_elements": ui_elements,
                                            }
                                        )
                                        print(
                                            f"[task {task.id}] Rejected unverified same-batch submit+done at step {step_idx}; forcing visual verify",
                                            flush=True,
                                        )
                                        break

                                    check_ui = ui_elements
                                    check_ocr = ocr_elements
                                    check_win = str(obs.get("window_title", ""))
                                    visual_ok = _has_visual_evidence(obs)
                                    if (
                                        last_commit_is_form_submit
                                        and not state.dry_run
                                        and step_idx - last_commit_step <= 1
                                    ):
                                        verify_delay_ms = int(os.environ.get("SKYDIVE_POST_SUBMIT_VERIFY_DELAY_MS", "600") or "600")
                                        if verify_delay_ms > 0:
                                            await asyncio.sleep(min(verify_delay_ms, 2000) / 1000.0)
                                        try:
                                            fresh_obs = await host_rpc("observe_request", timeout=10.0)
                                            if _has_visual_evidence(fresh_obs):
                                                check_ui = fresh_obs.get("ui_elements") or []
                                                check_ocr = fresh_obs.get("ocr_elements") or []
                                                check_win = str(fresh_obs.get("window_title", ""))
                                                visual_ok = True
                                            else:
                                                visual_ok = False
                                        except Exception as exc:
                                            visual_ok = False
                                            print(
                                                f"[task {task.id}] Post-submit visual re-observe failed at step {step_idx}: {exc}",
                                                flush=True,
                                            )

                                    submit_err = _detect_submit_error_or_warning(
                                        check_ui,
                                        check_ocr,
                                        done_summary=done_summary,
                                        window_title=check_win,
                                    )
                                    if submit_err or (last_commit_is_form_submit and not visual_ok):
                                        submit_verify_rejects += 1
                                        tag = "submit_visual_verify_rejected" if submit_err else "submit_visual_unverified"
                                        if tag not in task.accel_tags:
                                            task.accel_tags.append(tag)
                                        err_reason = submit_err or "unable to capture visual confirmation after submit"
                                        history.append(
                                            {
                                                "step": step_idx,
                                                "action": action_obj,
                                                "result": {
                                                    "ok": False,
                                                    "note": (
                                                        f"CRITICAL: Post-submit visual verification failed ({err_reason}). "
                                                        "Do NOT bypass validation warnings or claim done without visual confirmation; "
                                                        "inspect the current screenshot, cancel/edit any error dialog, fix the misfiled/missing fields, and resubmit."
                                                    ),
                                                },
                                                "ui_elements": check_ui,
                                            }
                                        )
                                        print(
                                            f"[task {task.id}] Rejected done at step {step_idx} ({tag}: {err_reason})",
                                            flush=True,
                                        )
                                        break
                                if action_obj.get("note"):
                                    state.scratchpad = str(action_obj["note"]).strip()

                                if task.is_continuous_session and (
                                    state.in_speech
                                    or not state.live_speech_settled
                                    or state.live_goal_version > processed_goal_version
                                ):
                                    executed_prefix = working_instruction
                                    state.live_session_executed_prefix = executed_prefix
                                    subgoal_completed = True
                                    session_subgoals.append(
                                        {
                                            "instruction": delta_instruction or working_instruction,
                                            "frontmost_app": last_frontmost_app,
                                            "summary": done_summary,
                                            "ts": time.monotonic(),
                                        }
                                    )
                                    task.summary = done_summary
                                    should_cont = await wait_for_live_continuation(processed_goal_version)
                                    if should_cont:
                                        max_steps = min(continuous_max_steps, max(max_steps, step_idx + 4))
                                        break
                                    if state.cancel_current_event.is_set():
                                        task.status = "cancelled"
                                        finished = True
                                        break

                                task.status = "completed"
                                task.summary = done_summary
                                task.step_text = f"完成 ({task.elapsed_ms}ms · VLM×{task.vlm_calls})"
                                _record_session_memory(task.summary)
                                if (
                                    task.vlm_calls > 0
                                    and not state.dry_run
                                    and not task_write_uncertain
                                    and "dry_run" not in task.accel_tags
                                    and "continuous_append" not in task.accel_tags
                                    and "secure_input" not in task.accel_tags
                                    and os.environ.get("SKYDIVE_SKILL_CACHE", "1") != "0"
                                ):
                                    skill_cache.record_success(
                                        working_instruction,
                                        state.installed_apps,
                                        last_frontmost_app,
                                        history,
                                        last_ui_elements,
                                    )
                                has_physical_action = any(
                                    (h.get("action") or {}).get("action") not in (None, "done", "wait", "save_note")
                                    for h in history
                                )
                                should_speak = bool(action_obj.get("speak") is True) or (
                                    task.vlm_calls > 0
                                    and not has_physical_action
                                    and task.summary.strip() not in ("", "done", "已完成")
                                )
                                if should_speak and task.summary.strip():
                                    await send_host_json({"type": "voice_say", "text": task.summary.strip()[:48]})
                                await send_host_json({"type": "feedback_sound", "kind": "done"})
                                finished = True
                                break

                            if act_name == "wait":
                                clamped_wait = min(1.5, max(0.3, float(action_obj.get("seconds", 1.0) or 1.0)))
                                action_obj["seconds"] = clamped_wait
                                consecutive_waits += 1
                                total_wait_sec += clamped_wait
                                first_noop = step_idx == 1 and executed_in_step == 0 and not history
                                if first_noop and task.is_continuous_session:
                                    should_cont = await wait_for_live_continuation(processed_goal_version)
                                    if should_cont or state.live_goal_version > processed_goal_version:
                                        need_stream_replan = True
                                        if "partial_prefix_replan" not in task.accel_tags:
                                            task.accel_tags.append("partial_prefix_replan")
                                        break
                                if consecutive_waits >= 6 or total_wait_sec >= 24.0:
                                    task.status = "failed"
                                    task.summary = "页面长时间无变化，已停止"
                                    task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                                    await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                                    finished = True
                                    break
                            else:
                                consecutive_waits = 0

                            await pause_briefly_if_user_speaking()
                            if state.cancel_current_event.is_set():
                                task.status = "cancelled"
                                finished = True
                                break
                            if state.steer_event.is_set():
                                break

                            if (
                                task.is_continuous_session
                                and state.live_goal_version > processed_goal_version
                                and executed_in_step >= 1
                            ):
                                need_stream_replan = True
                                if "stream_replan" not in task.accel_tags:
                                    task.accel_tags.append("stream_replan")
                                print(
                                    f"[task {task.id}] StreamGuard aborted stale micro-batch on live_goal_version update",
                                    flush=True,
                                )
                                break

                            if act_name in ("click", "click_id", "click_text") and consecutive_no_change_clicks >= 5:
                                if "repeat_circuit_breaker" not in task.accel_tags:
                                    task.accel_tags.append("repeat_circuit_breaker")
                                task.status = "failed"
                                task.summary = "连续多次点击界面无变化，已自动停止避免无效循环"
                                task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                                await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                                finished = True
                                break

                            if act_name in ("click", "click_id", "click_text", "open_app") and history:
                                prev_h = history[-1]
                                prev_res = prev_h.get("result") or {}
                                prev_act = prev_h.get("action") or {}
                                prev_ineffective = (
                                    isinstance(prev_res, dict)
                                    and prev_res.get("stale_observation") is not True
                                    and (
                                        prev_res.get("screen_changed") is False
                                        or prev_res.get("blocked_repeat") is True
                                        or prev_res.get("ok") is False
                                        or (
                                            act_name == "open_app"
                                            and prev_act.get("action") == "open_app"
                                            and prev_res.get("ok") is not False
                                        )
                                    )
                                )
                                if prev_ineffective and _is_same_ineffective_target(
                                    action_obj, prev_act, ui_elements, last_frontmost_app
                                ):
                                    consecutive_blocked_repeats += 1
                                    if "repeat_guard" not in task.accel_tags:
                                        task.accel_tags.append("repeat_guard")
                                    if consecutive_blocked_repeats >= 3 or consecutive_no_change_clicks >= 5:
                                        if "repeat_circuit_breaker" not in task.accel_tags:
                                            task.accel_tags.append("repeat_circuit_breaker")
                                        task.status = "failed"
                                        task.summary = "连续点击同一位置界面无变化，已自动停止避免重复误点"
                                        task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                                        await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                                        finished = True
                                        break
                                    history.append(
                                        {
                                            "step": step_idx,
                                            "action": action_obj,
                                            "result": {
                                                "ok": False,
                                                "blocked_repeat": True,
                                                "screen_changed": False,
                                                "note": (
                                                    "CRITICAL: Blocked duplicate ineffective action at the same target. "
                                                    "Inspect the zoomed ROI crop and choose a DIFFERENT visual target, scroll, or return done explaining why it failed."
                                                ),
                                            },
                                            "ui_elements": ui_elements,
                                        }
                                    )
                                    print(
                                        f"[task {task.id}] Repeat guard blocked duplicate {act_name} at step {step_idx}",
                                        flush=True,
                                    )
                                    break

                            if act_name not in ("scroll", "wait", "hotkey", "done", "save_note", "annotate") and history:
                                total_id, ineffective_id = _recent_identical_actions(history, action_obj, window=6)
                                if ineffective_id >= 1 or total_id >= 2:
                                    consecutive_blocked_repeats += 1
                                    if "repeat_guard" not in task.accel_tags:
                                        task.accel_tags.append("repeat_guard")
                                    if consecutive_blocked_repeats >= 3:
                                        if "repeat_circuit_breaker" not in task.accel_tags:
                                            task.accel_tags.append("repeat_circuit_breaker")
                                        task.status = "failed"
                                        task.summary = "同一动作重复无进展，已自动停止"
                                        task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                                        await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                                        finished = True
                                        break
                                    history.append(
                                        {
                                            "step": step_idx,
                                            "action": action_obj,
                                            "result": {
                                                "ok": False,
                                                "blocked_repeat": True,
                                                "screen_changed": False,
                                                "note": (
                                                    "CRITICAL: This exact action was already executed (repeat/no progress). "
                                                    "Choose a DIFFERENT action or element, or return done explaining why."
                                                ),
                                            },
                                            "ui_elements": ui_elements,
                                        }
                                    )
                                    print(
                                        f"[task {task.id}] Repeat guard blocked duplicate {act_name} at step {step_idx}",
                                        flush=True,
                                    )
                                    break

                            if (
                                pending_submit_requires_edit
                                and _is_commit_or_send_action(action_obj, ui_elements)
                            ):
                                if "unmodified_resubmit_guard" not in task.accel_tags:
                                    task.accel_tags.append("unmodified_resubmit_guard")
                                history.append(
                                    {
                                        "step": step_idx,
                                        "action": action_obj,
                                        "result": {
                                            "ok": False,
                                            "blocked_repeat": True,
                                            "unmodified_resubmit": True,
                                            "note": (
                                                "CRITICAL: Blocked unmodified re-submit! The previous submit failed "
                                                f"with error: [{pending_error_repair_context}]. You have NOT edited "
                                                "any form field since the error appeared. Fix the invalid/misplaced "
                                                "field first (e.g. clear/move misfiled text or fill missing required "
                                                "fields) BEFORE clicking submit/send again."
                                            ),
                                        },
                                        "ui_elements": ui_elements,
                                    }
                                )
                                print(
                                    f"[task {task.id}] Blocked unmodified re-submit at step {step_idx} (repair={pending_error_repair_context[:80]})",
                                    flush=True,
                                )
                                break

                            need_confirm, confirm_desc, target_el = requires_safety_confirmation(
                                action_obj,
                                ui_elements,
                                task.instruction,
                                frontmost_app=last_frontmost_app,
                                window_title=str(obs.get("window_title", "")),
                            )
                            if task.is_continuous_session and (state.in_speech or not state.live_speech_settled):
                                safety_grade = classify_action_stream_safety(
                                    action_obj,
                                    ui_elements,
                                    working_instruction,
                                    is_high_risk=need_confirm,
                                    is_commit_action=_is_commit_or_send_action(action_obj, ui_elements),
                                )
                                if safety_grade != "immediate":
                                    gate = await wait_for_action_safety_gate(safety_grade, processed_goal_version)
                                    if gate == "cancelled":
                                        task.status = "cancelled"
                                        finished = True
                                        break
                                    if gate == "replan":
                                        need_stream_replan = True
                                        if "stream_replan" not in task.accel_tags:
                                            task.accel_tags.append("stream_replan")
                                        break
                            if need_confirm:
                                pre_confirm_pid = obs.get("frontmost_pid")
                                pre_confirm_app = str(obs.get("frontmost_app", ""))
                                pre_confirm_epoch = obs.get("observation_epoch")
                                loop = asyncio.get_running_loop()
                                state.confirmation_future = loop.create_future()
                                state.pending_confirmation = {
                                    "task_id": task.id,
                                    "description": confirm_desc,
                                    "action": action_obj,
                                    "frontmost_app": pre_confirm_app,
                                }
                                task.step_text = f"⚠️ 待确认: {confirm_desc}（说「确认」或「取消」）"
                                await send_host_json({"type": "feedback_sound", "kind": "confirm"})
                                await send_host_json({"type": "voice_say", "text": f"{confirm_desc}，请确认"})
                                if target_el is not None:
                                    await send_host_json({"type": "preview_box", "element": target_el, "color": "red", "duration": 1.2})
                                await broadcast_hud_state(force=True)
                                approved = False
                                try:
                                    approved = await asyncio.wait_for(state.confirmation_future, timeout=15.0)
                                except asyncio.TimeoutError:
                                    approved = False
                                finally:
                                    state.pending_confirmation = None
                                    state.confirmation_future = None
                                if not approved or state.cancel_current_event.is_set():
                                    task.status = "cancelled"
                                    task.summary = f"高危操作未确认，已安全中止 ({confirm_desc})"
                                    await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                                    finished = True
                                    break
                                still_valid, recheck_reason = await recheck_confirm_target(
                                    pre_confirm_pid, pre_confirm_epoch
                                )
                                if not still_valid:
                                    record_trace_event(
                                        "confirm_target_drift",
                                        run_id=task.id,
                                        detail=f"aborted {confirm_desc}: {recheck_reason}",
                                    )
                                    task.status = "cancelled"
                                    task.summary = "确认期间目标窗口已变化，已安全中止"
                                    await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                                    finished = True
                                    break

                            try:
                                if not ttfa_recorded:
                                    task.ttfa_ms = max(0, int((time.monotonic() - t_task_start) * 1000))
                                    ttfa_recorded = True
                                if state.dry_run and act_name in DRY_RUN_INTERCEPTED_ACTIONS:
                                    if "dry_run" not in task.accel_tags:
                                        task.accel_tags.append("dry_run")
                                    preview_el = _resolve_dry_run_preview_element(str(act_name), action_obj, ui_elements)
                                    if preview_el is not None:
                                        await send_host_json({"type": "preview_box", "element": preview_el, "color": "cyan", "duration": 0.9})
                                    result_obj = {"ok": True, "dry_run": True, "settled": True, "detail": f"dry_run skipped {act_name}"}
                                else:
                                    if act_name == "browser_media":
                                        t_exec0 = time.monotonic()
                                        try:
                                            result_obj = await _run_browser_media_action(
                                                action_obj,
                                                last_frontmost_app,
                                                current_active_url,
                                                preferred_pid=last_frontmost_pid,
                                            )
                                        finally:
                                            task.exec_ms += max(0, int((time.monotonic() - t_exec0) * 1000))
                                        if isinstance(result_obj, dict):
                                            if result_obj.get("url"):
                                                current_active_url = str(result_obj["url"])
                                            if result_obj.get("ok") and "browser_native" not in task.accel_tags:
                                                task.accel_tags.append("browser_native")
                                    else:
                                        allow_secure_type = False
                                        if act_name == "type_text":
                                            allow_secure_type = (
                                                has_login_intent(working_instruction)
                                                or has_login_intent(task.instruction)
                                            )
                                            raw_type_txt = str(action_obj.get("text", ""))
                                            resolved_txt, guard_reason = resolve_and_guard_type_text(
                                                raw_type_txt,
                                                task_plan,
                                                working_instruction,
                                            )
                                            if guard_reason:
                                                if allow_secure_type:
                                                    print(
                                                        f"[task {task.id}] ({guard_reason}) type_text: [redacted] -> [redacted]",
                                                        flush=True,
                                                    )
                                                else:
                                                    print(
                                                        f"[task {task.id}] ({guard_reason}) type_text: {raw_type_txt!r} -> {resolved_txt!r}",
                                                        flush=True,
                                                    )
                                                action_obj["text"] = resolved_txt
                                                if guard_reason not in task.accel_tags:
                                                    task.accel_tags.append(guard_reason)
                                        exec_payload = dict(action_obj)
                                        exec_payload["wait_settle"] = False if act_name in ("hover", "annotate") else True
                                        if act_name == "type_text":
                                            exec_payload["allow_secure"] = allow_secure_type
                                            if last_frontmost_pid > 0:
                                                exec_payload["expected_pid"] = last_frontmost_pid
                                        if state.cursorless and act_name in ("click_id", "type_text"):
                                            exec_payload["cursorless"] = True
                                        if act_name == "type_text" and "live_steer" in task.accel_tags and "replace" not in exec_payload:
                                            exec_payload["replace"] = True
                                        t_exec0 = time.monotonic()
                                        try:
                                            exec_resp = await host_rpc("execute_action", {"action": exec_payload}, timeout=action_timeout)
                                        finally:
                                            task.exec_ms += max(0, int((time.monotonic() - t_exec0) * 1000))
                                        result_obj = exec_resp.get("result", exec_resp)
                                        if (
                                            act_name == "type_text"
                                            and not (isinstance(result_obj, dict) and result_obj.get("ok") is False)
                                        ):
                                            type_text_count += 1
                                            if not (isinstance(result_obj, dict) and result_obj.get("type_unverified") is True):
                                                pending_submit_requires_edit = False
                                        elif (
                                            act_name == "hotkey"
                                            and not (isinstance(result_obj, dict) and result_obj.get("ok") is False)
                                        ):
                                            hkeys = {str(k).lower() for k in (action_obj.get("keys") or [])}
                                            if hkeys & {"backspace", "delete", "v", "x", "z"}:
                                                pending_submit_requires_edit = False
                                        if (
                                            not (isinstance(result_obj, dict) and result_obj.get("ok") is False)
                                            and (_is_commit_or_send_action(action_obj, ui_elements) or need_confirm)
                                        ):
                                            last_commit_step = step_idx
                                            if _is_form_submit_action(
                                                action_obj,
                                                ui_elements,
                                                is_high_risk=need_confirm,
                                                prior_type_count=max(0, type_text_count - (1 if act_name == "type_text" else 0)),
                                            ):
                                                last_commit_is_form_submit = True
                                        if (
                                            act_name == "type_text"
                                            and task_plan is not None
                                            and not (isinstance(result_obj, dict) and result_obj.get("ok") is False)
                                        ):
                                            typed_final = str(action_obj.get("text", ""))
                                            for slot_key, slot_val in task_plan.slots.items():
                                                if slot_val == typed_final:
                                                    completed_text_slots.add(slot_key)
                                        if (
                                            act_name == "type_text"
                                            and isinstance(result_obj, dict)
                                            and result_obj.get("secure_field")
                                        ):
                                            if "secure_input" not in task.accel_tags:
                                                task.accel_tags.append("secure_input")
                                            action_obj = {**action_obj, "text": "[redacted-secret]"}
                            except Exception as exc:
                                if _is_commit_or_send_action(action_obj, ui_elements):
                                    task_write_uncertain = True
                                    if "uncertain_write_guard" not in task.accel_tags:
                                        task.accel_tags.append("uncertain_write_guard")
                                    result_obj = {
                                        "ok": False,
                                        "error": str(exc),
                                        "uncertain_write": True,
                                        "note": (
                                            "CRITICAL: Submit/send receipt is UNKNOWN (timeout/interrupted). "
                                            "Inspect live UI first to check if it already took effect; NEVER blindly repeat send/submit."
                                        ),
                                    }
                                else:
                                    result_obj = {"ok": False, "error": str(exc)}

                            if act_name == "scroll" and not state.dry_run and not (isinstance(result_obj, dict) and result_obj.get("ok") is False):
                                state.last_scroll_state = {
                                    "dy": int(action_obj.get("dy", -480)),
                                    "ts": time.monotonic(),
                                }

                            if isinstance(result_obj, dict) and result_obj.get("stale_observation") is True:
                                result_obj = dict(result_obj)
                                result_obj.setdefault(
                                    "note",
                                    "Window focus or frame changed (stale_observation); action was NOT executed. "
                                    "Re-observe live UI and re-ground coordinates on the next step.",
                                )
                            elif (
                                act_name == "open_app"
                                and isinstance(result_obj, dict)
                                and result_obj.get("ok") is False
                            ):
                                err_str = str(result_obj.get("error", "")).lower()
                                if any(
                                    k in err_str
                                    for k in (
                                        "unable to find",
                                        "not found",
                                        "not installed",
                                        "no application",
                                        "找不到",
                                        "未安装",
                                        "does not exist",
                                    )
                                ):
                                    result_obj = dict(result_obj)
                                    result_obj.setdefault(
                                        "note",
                                        "App not found/installed. Do NOT retry case variants of this same app name; "
                                        "pick an exact name from Installed Apps, use Spotlight (cmd+space), or return done explaining it is not installed.",
                                    )

                            executed_in_step += 1
                            prev_exec_result = result_obj if isinstance(result_obj, dict) else None
                            prev_executed_act_name = str(act_name or "")
                            if act_name == "click_id":
                                raw_tid = action_obj.get("id")
                                try:
                                    prev_executed_target_id = int(raw_tid) if raw_tid is not None else None
                                except (TypeError, ValueError):
                                    prev_executed_target_id = None
                                matched_el = (
                                    next((e for e in ui_elements if e.get("id") == prev_executed_target_id), None)
                                    if prev_executed_target_id is not None
                                    else None
                                )
                                prev_executed_role = (
                                    str(matched_el.get("role", "")).strip().lower()
                                    if isinstance(matched_el, dict)
                                    else ""
                                )
                            else:
                                prev_executed_target_id = None
                                prev_executed_role = ""
                            history.append(
                                {
                                    "step": step_idx,
                                    "action": action_obj,
                                    "result": result_obj,
                                    "ui_elements": ui_elements,
                                }
                            )
                            last_result_settled = bool(isinstance(result_obj, dict) and result_obj.get("settled"))

                            if act_name == "annotate" and isinstance(result_obj, dict) and result_obj.get("ok") is not False:
                                ann_id = action_obj.get("id")
                                ann_el = next((e for e in ui_elements if e.get("id") == ann_id), None) if ann_id is not None else None
                                state.last_annotated_target = {
                                    "id": ann_id,
                                    "x": ann_el.get("x") if ann_el else action_obj.get("x"),
                                    "y": ann_el.get("y") if ann_el else action_obj.get("y"),
                                    "text": str(ann_el.get("text", "")) if ann_el else "",
                                    "label": str(action_obj.get("label", "")),
                                    "app": last_frontmost_app,
                                    "ts": time.monotonic(),
                                }
                                await send_host_json(
                                    {"type": "voice_say", "text": str(action_obj.get("label", "在这里"))[:18]}
                                )

                            if isinstance(result_obj, dict) and result_obj.get("stale_observation") is True:
                                if "stale_reobserve" not in task.accel_tags:
                                    task.accel_tags.append("stale_reobserve")
                                state.prefetched_obs = None
                                need_skill_fallback = False
                                if step_idx == max_steps and stale_reobserve_count < 2:
                                    max_steps += 1
                                    stale_reobserve_count += 1
                                print(
                                    f"[task {task.id}] Stale observation detected on {act_name}; aborting micro-batch to re-observe",
                                    flush=True,
                                )
                                break

                            if isinstance(result_obj, dict) and result_obj.get("uncertain_write") is True:
                                need_skill_fallback = False
                                if step_idx == max_steps and not uncertain_reobserve_used:
                                    max_steps += 1
                                    uncertain_reobserve_used = True
                                print(
                                    f"[task {task.id}] Sticky write-uncertainty guard triggered on {act_name}; forcing live UI check",
                                    flush=True,
                                )
                                break

                            if isinstance(result_obj, dict) and result_obj.get("user_takeover") is True:
                                record_trace_event(
                                    "user_pointer_takeover",
                                    run_id=task.id,
                                    detail=str(result_obj.get("detail", "user took over pointer")),
                                )
                                task.status = "cancelled"
                                task.summary = "检测到用户接管鼠标，已暂停当前操作"
                                await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                                finished = True
                                break

                            if isinstance(result_obj, dict) and result_obj.get("stale_target") is True:
                                result_obj = dict(result_obj)
                                result_obj.setdefault(
                                    "note",
                                    "CRITICAL: Foreground window changed before typing (stale_target); "
                                    "keystrokes were NOT sent. Re-observe live UI before continuing.",
                                )
                                need_skill_fallback = False
                                break

                            if isinstance(result_obj, dict) and result_obj.get("type_unverified") is True:
                                if "type_unverified" not in task.accel_tags:
                                    task.accel_tags.append("type_unverified")
                                need_skill_fallback = False
                                print(
                                    f"[task {task.id}] Post-type AX readback did not confirm text at step {step_idx}; breaking micro-batch to re-observe",
                                    flush=True,
                                )
                                break

                            if isinstance(result_obj, dict) and result_obj.get("ok") is False:
                                if source_tag == "skill_cache" and attempt == 0 and not task_write_uncertain:
                                    skill_cache.invalidate(working_instruction, state.installed_apps, last_frontmost_app)
                                    if "skill_evicted" not in task.accel_tags:
                                        task.accel_tags.append("skill_evicted")
                                    skill_cache_for_attempt = None
                                    need_skill_fallback = True
                                break

                        if (
                            not need_skill_fallback
                            or need_stream_replan
                            or finished
                            or state.cancel_current_event.is_set()
                            or state.steer_event.is_set()
                        ):
                            break
                except Exception as exc:
                    if state.cancel_current_event.is_set():
                        task.status = "cancelled"
                        finished = True
                    else:
                        task.status = "failed"
                        task.summary = f"Brain error: {exc}"
                        finished = True

                if vlm_counted_this_step and vlm_turns:
                    step_memo = VLMBrain._extract_memo(str(vlm_turns[-1].get("assistant", "")))
                    if step_memo and (not task_memos or task_memos[-1] != step_memo):
                        task_memos.append(step_memo)

                prompt_tok = (
                    (brain.last_usage or {}).get("prompt_tokens")
                    if vlm_counted_this_step and isinstance(brain.last_usage, dict)
                    else None
                )
                print(
                    f"[task {task.id}] step {step_idx} perf: observe_ms={step_observe_ms} "
                    f"vlm_first_action_ms={vlm_first_action_ms if vlm_first_action_ms is not None else '-'} "
                    f"prompt_tokens={prompt_tok if prompt_tok is not None else '-'}",
                    flush=True,
                )

                if not finished:
                    step_entries = [h for h in history if h.get("step") == step_idx]
                    if is_turn_fully_refused(step_entries):
                        consecutive_refused_turns += 1
                        if consecutive_refused_turns >= 3:
                            record_trace_event(
                                "consecutive_refused_fuse",
                                run_id=task.id,
                                detail=f"stopped after {consecutive_refused_turns} consecutive all-refused turns",
                            )
                            task.status = "failed"
                            task.summary = "连续 3 轮操作被安全或重复护栏拦截，已安全中止"
                            if "refusal_fuse" not in task.accel_tags:
                                task.accel_tags.append("refusal_fuse")
                            await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                            finished = True
                    elif step_entries:
                        consecutive_refused_turns = 0

                if finished:
                    break

                if state.steer_event.is_set():
                    step_idx += 1
                    continue

                if step_idx == max_steps:
                    task.status = "failed"
                    task.summary = f"达到最大步数({max_steps})仍未完成"
                    task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                    state.session_memory.append(
                        {
                            "instruction": task.instruction,
                            "frontmost_app": last_frontmost_app,
                            "summary": task.summary,
                            "ts": time.monotonic(),
                        }
                    )
                    if len(state.session_memory) > 5:
                        del state.session_memory[:-5]
                    await send_host_json({"type": "feedback_sound", "kind": "stopped"})
                    break

                step_idx += 1
                sleep_dur = 0.02 if (last_result_settled or stream_active) else 0.15
                if await interruptible_sleep(sleep_dur):
                    task.status = "cancelled"
                    break
        finally:
            if state.live_session_task is task:
                had_physical_action = any(
                    (h.get("action") or {}).get("action") not in (None, "done", "wait", "save_note")
                    for h in history
                )
                if task.status == "completed" and had_physical_action and state.current_utterance_text.strip():
                    final_norm = normalize_command(state.current_utterance_text)
                    if final_norm:
                        state.last_committed_norm = final_norm
                        state.last_committed_ts = time.monotonic()
                    async with state.utterance_lock:
                        state.current_utterance_text = ""
                        state.last_asr_is_final = False
                        state.last_asr_change_ts = 0.0
                        state.incomplete_hold_until = 0.0
                        state.pending_jev_turn_until = 0.0
                    asyncio.create_task(send_host_json({"type": "commit_utterance"}))
                _reset_live_session_state()
            if task.elapsed_ms == 0:
                task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
            if state.running_task is task:
                state.running_task = None
            state.completed_history.append(task)
            if len(state.completed_history) > 20:
                del state.completed_history[:-20]
            await broadcast_hud_state(force=True)
            state.task_queue.task_done()


async def jev_client_loop() -> None:
    jev_ws_url = os.environ.get("JEV_WS_URL", "ws://127.0.0.1:18761/stream")
    while True:
        try:
            async with websockets.connect(
                jev_ws_url,
                max_size=4 * 1024 * 1024,
                ping_interval=None,
                ping_timeout=None,
            ) as ws:
                state.jev_ws = ws
                print(f"[orchestrator] Connected to Jev worker at {jev_ws_url}", flush=True)
                await sync_voiceprint_status()
                await broadcast_hud_state(force=True)
                async for raw in ws:
                    if not isinstance(raw, str):
                        continue
                    try:
                        evt = json.loads(raw)
                    except Exception:
                        continue
                    etype = evt.get("event")
                    paused_or_cool = state.listening_paused or (time.monotonic() - state.last_stop_ts) < 0.75
                    if etype == "vad":
                        if paused_or_cool:
                            state.speech_prob = 0.0
                            state.in_speech = False
                            continue
                        prev_in = state.in_speech
                        state.speech_prob = float(evt.get("speech_prob", 0.0))
                        state.in_speech = bool(evt.get("in_speech", False))
                        if evt.get("speech_onset") or (not prev_in and state.in_speech):
                            now_onset = time.monotonic()
                            state.speech_onset_ts = now_onset
                            state.incomplete_hold_until = 0.0
                            state.pending_jev_turn_until = 0.0
                            await send_host_json({"type": "voice_stop"})
                            if (
                                state.execution_engine == "classic"
                                and state.running_task is None
                                and state.pending_confirmation is None
                                and state.live_session_task is None
                                and (now_onset - state.last_preindex_ts) >= 0.45
                            ):
                                state.last_preindex_ts = now_onset
                                await send_host_json({"type": "preindex_screen", "reason": "vad_onset"})
                            if state.live_session_task is not None:
                                state.live_speech_settled = False
                                state.live_update_event.set()
                            if state.running_task is not None and state.pending_confirmation is None:
                                state.running_task.step_text = (
                                    "🎙 边听边做中..."
                                    if state.live_session_task is not None
                                    else "👂 检测到开口，准备实时调整..."
                                )
                        elif not state.in_speech and prev_in and state.live_session_task is not None:
                            state.live_update_event.set()
                        elif (
                            state.speech_prob < 0.42
                            and state.current_utterance_text.strip()
                            and (time.monotonic() - state.last_prepare_sent_ts) >= 0.25
                        ):
                            state.last_prepare_sent_ts = time.monotonic()
                            await send_host_json({"type": "prepare_utterance"})
                        await broadcast_hud_state(force=(prev_in != state.in_speech))
                    elif etype == "voiceprint_enrolled":
                        state.voiceprint_enrolled = True
                        state.voiceprint_armed = False
                        async with state.utterance_lock:
                            state.current_utterance_text = ""
                            state.incomplete_hold_until = 0.0
                        await send_host_json({"type": "commit_utterance"})
                        await send_host_json({"type": "feedback_sound", "kind": "enrolled"})
                        await broadcast_hud_state(force=True)
                    elif etype == "voiceprint_too_short":
                        await send_host_json({"type": "commit_utterance"})
                    elif etype == "turn_eval":
                        if paused_or_cool:
                            continue
                        if evt.get("turn_complete") is True:
                            state.last_speaker_prob = evt.get("speaker_prob")
                            state.last_speaker_verified = evt.get("speaker_verified")
                            if state.last_speaker_verified is True:
                                state.owner_verified_until = time.monotonic() + 15.0
                            forced = bool(evt.get("forced", False))
                            cur_txt = state.current_utterance_text.strip()
                            if state.live_session_task is not None and not cur_txt:
                                state.live_speech_settled = True
                                state.live_update_event.set()
                                continue
                            if state.incomplete_hold_until > 0.0:
                                state.incomplete_hold_until = 0.0
                                state.pending_jev_turn_until = 0.0
                                await commit_utterance("jev_turn_held")
                            elif not cur_txt:
                                # Cloud QUIC+Opus ASR transcript may still be in flight for ~50-200ms
                                state.pending_jev_turn_until = time.monotonic() + 0.65
                                state.last_prepare_sent_ts = time.monotonic()
                                await send_host_json({"type": "prepare_utterance"})
                            elif (
                                not forced
                                and cur_txt
                                and classify_utterance_regime(cur_txt, is_final=state.last_asr_is_final) == "incomplete"
                            ):
                                state.incomplete_hold_until = time.monotonic() + 0.65
                                state.last_prepare_sent_ts = time.monotonic()
                                await send_host_json({"type": "prepare_utterance"})
                            else:
                                state.incomplete_hold_until = 0.0
                                state.pending_jev_turn_until = 0.0
                                await commit_utterance("jev_turn")
        except Exception as exc:
            state.jev_ws = None
            state.speech_prob = 0.0
            state.in_speech = False
            await broadcast_hud_state(force=True)
            print(f"[orchestrator] Jev WS disconnected ({exc}); retrying in 1.5s...", flush=True)
            await asyncio.sleep(1.5)


async def asr_watchdog_loop() -> None:
    while True:
        await asyncio.sleep(0.08)
        now = time.monotonic()
        if state.pending_jev_turn_until > 0.0 and (state.in_speech or now >= state.pending_jev_turn_until):
            if not state.in_speech and state.current_utterance_text.strip():
                state.pending_jev_turn_until = 0.0
                await commit_utterance("jev_turn")
                continue
            state.pending_jev_turn_until = 0.0
        text = state.current_utterance_text.strip()
        if not text or state.last_asr_change_ts <= 0:
            state.incomplete_hold_until = 0.0
            continue
        if state.continuous_execution:
            await maybe_advance_continuous_speech("watchdog")
        if state.pending_jev_turn_until > 0.0 and not state.in_speech:
            if state.last_asr_is_final or (now - state.last_asr_change_ts) >= 0.18:
                state.pending_jev_turn_until = 0.0
                await commit_utterance("jev_turn")
                continue
        if state.incomplete_hold_until > 0.0:
            if now >= state.incomplete_hold_until and not state.in_speech:
                state.incomplete_hold_until = 0.0
                await commit_utterance("jev_turn_held")
            continue
        elapsed = now - state.last_asr_change_ts
        regime = classify_utterance_regime(text, is_final=state.last_asr_is_final)
        if state.last_asr_is_final:
            final_cutoff = 0.30 if regime == "complete" else (1.15 if regime == "incomplete" else 0.55)
            if elapsed >= final_cutoff:
                await commit_utterance("asr_final_timeout")
        elif not state.in_speech:
            idle_cutoff = 2.5 if regime == "incomplete" else 2.0
            if elapsed >= idle_cutoff:
                await commit_utterance("asr_idle_timeout")


@app.on_event("startup")
async def on_startup() -> None:
    if brain.is_remote:
        print(
            f"[orchestrator] Using external VLM backend ({brain.backend}) — skipping local MLX VLM preload.",
            flush=True,
        )
        try:
            await brain.aensure_loaded()
        except Exception:
            pass
    elif os.environ.get("SKYDIVE_PRELOAD_VLM", "1") == "1":
        await asyncio.to_thread(brain.ensure_loaded)
    if state.execution_engine == "flashcua":
        try:
            await _resolve_and_push_flashcua_config(push_switch=False)
        except Exception as exc:
            print(f"[orchestrator] FlashCUA startup bridge warning: {exc}", flush=True)
    app.state.bg_tasks = [
        asyncio.create_task(jev_client_loop()),
        asyncio.create_task(task_runner_loop()),
        asyncio.create_task(asr_watchdog_loop()),
    ]


@app.on_event("shutdown")
async def on_shutdown() -> None:
    await flashcua_bridge.stop()
    for t in getattr(app.state, "bg_tasks", []):
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t


@app.get("/status")
async def get_status() -> dict[str, Any]:
    return snapshot_dict()


@app.get("/metrics")
async def get_metrics() -> dict[str, Any]:
    return metrics_dict()


@app.get("/traces")
async def get_traces(limit: int = 50) -> dict[str, Any]:
    n = max(1, min(200, int(limit)))
    return {
        "voice_engine": state.voice_engine,
        "trace_path": str(TRACE_JSONL_PATH),
        "events": state.trace_events[-n:],
    }


class EnqueueBody(BaseModel):
    instruction: str
    source: str = "api"


@app.post("/enqueue")
async def post_enqueue(body: EnqueueBody) -> dict[str, Any]:
    if not body.instruction.strip():
        raise HTTPException(status_code=400, detail="instruction cannot be empty")
    item = await enqueue_task(body.instruction, source=body.source)
    return {"ok": True, "task": item.to_dict()}


class StopBody(BaseModel):
    clear_queue: bool = False
    reason: str = "api_stop"
    pause_listening: bool | None = None


@app.post("/stop")
async def post_stop(body: StopBody) -> dict[str, Any]:
    await trigger_stop(
        clear_queue=body.clear_queue,
        reason=body.reason,
        pause_listening=body.pause_listening,
    )
    return {"ok": True}


class ConfirmBody(BaseModel):
    approve: bool


@app.post("/confirm")
async def post_confirm(body: ConfirmBody) -> dict[str, Any]:
    if state.confirmation_future is not None and not state.confirmation_future.done():
        state.confirmation_future.set_result(body.approve)
        return {"ok": True, "approved": body.approve}
    return {"ok": False, "detail": "No pending confirmation"}


class ModeBody(BaseModel):
    cursorless: bool | None = None
    dry_run: bool | None = None
    continuous_execution: bool | None = None
    voice_engine: str | None = None
    execution_engine: str | None = None


@app.post("/mode")
async def post_mode(body: ModeBody) -> dict[str, Any]:
    if body.cursorless is not None:
        state.cursorless = bool(body.cursorless)
    if body.dry_run is not None:
        state.dry_run = bool(body.dry_run)
    if body.continuous_execution is not None:
        state.continuous_execution = bool(body.continuous_execution)
    if body.voice_engine is not None:
        new_engine = normalize_voice_engine(body.voice_engine)
        if new_engine != state.voice_engine:
            state.voice_engine = new_engine
            await send_host_json({"type": "set_voice_engine", "voice_engine": new_engine})
            record_trace_event("voice_engine_switch", detail=new_engine)
    if body.execution_engine is not None:
        try:
            await apply_execution_engine_switch(body.execution_engine, push_to_host=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    await broadcast_hud_state(force=True)
    return {
        "ok": True,
        "cursorless": state.cursorless,
        "dry_run": state.dry_run,
        "continuous_execution": state.continuous_execution,
        "voice_engine": state.voice_engine,
        "execution_engine": state.execution_engine,
    }


def _vlm_config_response() -> dict[str, Any]:
    profiles_data = sanitize_vlm_profiles_for_ui(load_vlm_profiles())
    return {
        "ok": True,
        "config": brain.get_config_snapshot(),
        "active_id": profiles_data["active_id"],
        "profiles": profiles_data["profiles"],
        "voice_engine": state.voice_engine,
        "execution_engine": state.execution_engine,
    }


def _flashcua_config_response() -> dict[str, Any]:
    profiles_data = sanitize_flashcua_profiles_for_ui(load_flashcua_profiles())
    return {
        "ok": True,
        "active_id": profiles_data["active_id"],
        "profiles": profiles_data["profiles"],
        "pyav_available": has_pyav(),
        "bridge": flashcua_bridge.status_dict(),
        "execution_engine": state.execution_engine,
        "flashcua_status": state.flashcua_status,
    }


@app.get("/flashcua-config")
async def get_flashcua_config() -> dict[str, Any]:
    return _flashcua_config_response()


class FlashCUAConfigBody(BaseModel):
    profile_id: str | None = None
    profile_name: str | None = None
    mode: str | None = None
    relay: str = ""
    key: str | None = None
    url: str = ""
    model: str = ""
    api_key: str | None = None
    bridge_port: int = 18765
    thinking: bool = True
    reasoning_effort: str = "low"
    max_turns: int = 25
    size: str = "1280x736"
    tick_ms: int = 100
    keep_pointer: bool = True
    overlay: bool = True
    prompt_file: str = ""
    save_profile: bool = True
    activate_only: bool = False


@app.post("/flashcua-config")
async def post_flashcua_config(body: FlashCUAConfigBody) -> dict[str, Any]:
    store = load_flashcua_profiles()
    profiles: list[dict[str, Any]] = store["profiles"]

    if body.activate_only:
        target = next((p for p in profiles if p.get("id") == body.profile_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"未找到 FlashCUA 预设: {body.profile_id}")
        store["active_id"] = str(target["id"])
        save_flashcua_profiles(store)
        if state.execution_engine == "flashcua":
            try:
                await _resolve_and_push_flashcua_config(push_switch=False)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        record_trace_event("flashcua_config_switch", detail=str(target.get("name")))
        await broadcast_hud_state(force=True)
        return _flashcua_config_response()

    mode = (body.mode or "native_quic").strip().lower()
    if mode not in ("native_quic", "openai_bridge"):
        raise HTTPException(status_code=400, detail="mode 必须为 native_quic 或 openai_bridge")

    existing = next((p for p in profiles if body.profile_id and p.get("id") == body.profile_id), None)
    effective_key = body.key
    if effective_key is None and existing is not None:
        effective_key = str(existing.get("key") or "")
    effective_api_key = body.api_key
    if effective_api_key is None and existing is not None:
        effective_api_key = str(existing.get("api_key") or "")

    pid = (body.profile_id or "").strip() or f"fc-{uuid.uuid4().hex[:8]}"
    default_name = (
        body.relay.strip() or "FlashCUA QUIC"
        if mode == "native_quic"
        else (body.model.strip() or body.url.strip() or "FlashCUA Bridge")
    )
    pname = (body.profile_name or "").strip() or (existing.get("name") if existing else default_name)

    new_entry = {
        "id": pid,
        "name": pname,
        "mode": mode,
        "relay": body.relay.strip() if mode == "native_quic" else "",
        "key": (effective_key or "") if mode == "native_quic" else "",
        "url": body.url.strip() if mode == "openai_bridge" else "",
        "model": body.model.strip() if mode == "openai_bridge" else "",
        "api_key": (effective_api_key or "").strip() if mode == "openai_bridge" else "",
        "bridge_port": body.bridge_port,
        "thinking": body.thinking,
        "reasoning_effort": body.reasoning_effort,
        "max_turns": body.max_turns,
        "size": body.size,
        "tick_ms": body.tick_ms,
        "keep_pointer": body.keep_pointer,
        "overlay": body.overlay,
        "prompt_file": body.prompt_file.strip(),
    }

    if body.save_profile:
        if existing is not None:
            existing.update(new_entry)
        else:
            profiles.append(new_entry)
        store["active_id"] = pid
        save_flashcua_profiles(store)

    if state.execution_engine == "flashcua":
        try:
            await _resolve_and_push_flashcua_config(push_switch=False)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    record_trace_event("flashcua_config_switch", detail=f"{mode} {pname}")
    await broadcast_hud_state(force=True)
    return _flashcua_config_response()


class FlashCUATestBody(BaseModel):
    mode: str = "native_quic"
    relay: str = ""
    key: str | None = None
    url: str = ""
    model: str = ""
    api_key: str | None = None
    profile_id: str | None = None


@app.post("/flashcua-config/test")
async def post_flashcua_config_test(body: FlashCUATestBody) -> dict[str, Any]:
    effective_key = body.key
    effective_api_key = body.api_key
    if body.profile_id:
        store = load_flashcua_profiles()
        existing = next((p for p in store["profiles"] if p.get("id") == body.profile_id), None)
        if existing is not None:
            if not effective_key:
                effective_key = str(existing.get("key") or "")
            if not effective_api_key:
                effective_api_key = str(existing.get("api_key") or "")
    mode = (body.mode or "native_quic").strip().lower()
    if mode == "openai_bridge":
        return await test_openai_bridge_target(body.url, body.model, effective_api_key)
    return await probe_native_quic_rtt(body.relay, effective_key or "")


@app.delete("/flashcua-config/profiles/{profile_id}")
async def delete_flashcua_profile(profile_id: str) -> dict[str, Any]:
    if profile_id in ("flashcua-native", "flashcua-openai-bridge"):
        raise HTTPException(status_code=400, detail="内置 FlashCUA 预设不可删除")
    store = load_flashcua_profiles()
    before = len(store["profiles"])
    store["profiles"] = [p for p in store["profiles"] if p.get("id") != profile_id]
    if len(store["profiles"]) == before:
        raise HTTPException(status_code=404, detail=f"未找到 FlashCUA 预设: {profile_id}")
    if store["active_id"] == profile_id:
        store["active_id"] = store["profiles"][0]["id"] if store["profiles"] else ""
    save_flashcua_profiles(store)
    return _flashcua_config_response()


@app.get("/settings", response_class=HTMLResponse)
async def get_settings_page() -> HTMLResponse:
    return HTMLResponse(content=SETTINGS_HTML)


@app.get("/vlm-config")
async def get_vlm_config() -> dict[str, Any]:
    return _vlm_config_response()


class VLMConfigBody(BaseModel):
    profile_id: str | None = None
    profile_name: str | None = None
    backend: str | None = None
    url: str = ""
    model: str = ""
    api_key: str | None = None
    save_profile: bool = True
    activate_only: bool = False


@app.post("/vlm-config")
async def post_vlm_config(body: VLMConfigBody) -> dict[str, Any]:
    store = load_vlm_profiles()
    profiles: list[dict[str, Any]] = store["profiles"]

    if body.activate_only:
        target = next((p for p in profiles if p.get("id") == body.profile_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"未找到预设: {body.profile_id}")
        try:
            await brain.apply_config(
                backend=str(target.get("backend") or "vllm"),
                url=str(target.get("url") or ""),
                model=str(target.get("model") or ""),
                api_key=str(target.get("api_key") or ""),
                persist_env=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        store["active_id"] = str(target["id"])
        save_vlm_profiles(store)
        record_trace_event("vlm_config_switch", detail=f"{target.get('name')} ({brain.backend})")
        asyncio.create_task(brain.aensure_loaded())
        await broadcast_hud_state(force=True)
        return _vlm_config_response()

    backend = (body.backend or "").strip().lower()
    if backend not in ("vllm", "openai", "mlx"):
        raise HTTPException(status_code=400, detail="backend 必须为 vllm、openai 或 mlx")

    existing = next((p for p in profiles if body.profile_id and p.get("id") == body.profile_id), None)
    effective_key = body.api_key
    if effective_key is None and existing is not None:
        effective_key = str(existing.get("api_key") or "")

    try:
        await brain.apply_config(
            backend=backend,
            url=body.url,
            model=body.model,
            api_key=effective_key,
            persist_env=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if body.save_profile:
        pid = (body.profile_id or "").strip() or f"vlm-{uuid.uuid4().hex[:8]}"
        default_name = "本机 MLX" if backend == "mlx" else (body.model.strip() or body.url.strip() or pid)
        pname = (body.profile_name or "").strip() or (existing.get("name") if existing else default_name)
        new_entry = {
            "id": pid,
            "name": pname,
            "backend": backend,
            "url": "" if backend == "mlx" else body.url.strip(),
            "model": "" if backend == "mlx" else body.model.strip(),
            "api_key": "" if backend == "mlx" else (effective_key or "").strip(),
        }
        if existing is not None:
            existing.update(new_entry)
        else:
            profiles.append(new_entry)
        store["active_id"] = pid
        save_vlm_profiles(store)

    record_trace_event("vlm_config_switch", detail=f"{backend} {body.url or '(local mlx)'}")
    asyncio.create_task(brain.aensure_loaded())
    await broadcast_hud_state(force=True)
    return _vlm_config_response()


class VLMTestBody(BaseModel):
    backend: str = "vllm"
    url: str = ""
    model: str = ""
    api_key: str | None = None
    profile_id: str | None = None


@app.post("/vlm-config/test")
async def post_vlm_config_test(body: VLMTestBody) -> dict[str, Any]:
    effective_key = body.api_key
    if not effective_key and body.profile_id:
        store = load_vlm_profiles()
        existing = next((p for p in store["profiles"] if p.get("id") == body.profile_id), None)
        if existing is not None:
            effective_key = str(existing.get("api_key") or "")
    return await brain.test_connection(
        backend=body.backend,
        url=body.url,
        model=body.model,
        api_key=effective_key,
    )


@app.delete("/vlm-config/profiles/{profile_id}")
async def delete_vlm_profile(profile_id: str) -> dict[str, Any]:
    if profile_id == "local-mlx":
        raise HTTPException(status_code=400, detail="内置本机 MLX 预设不可删除")
    store = load_vlm_profiles()
    before = len(store["profiles"])
    store["profiles"] = [p for p in store["profiles"] if p.get("id") != profile_id]
    if len(store["profiles"]) == before:
        raise HTTPException(status_code=404, detail=f"未找到预设: {profile_id}")
    if store["active_id"] == profile_id:
        store["active_id"] = store["profiles"][0]["id"] if store["profiles"] else ""
    save_vlm_profiles(store)
    return _vlm_config_response()


@app.get("/voiceprint")
async def get_voiceprint() -> dict[str, Any]:
    await sync_voiceprint_status()
    return {"enrolled": state.voiceprint_enrolled, "enroll_armed": state.voiceprint_armed}


@app.post("/voiceprint/arm")
async def post_voiceprint_arm() -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.post(f"{jev_http_base()}/voiceprint/arm")
        r.raise_for_status()
    state.voiceprint_armed = True
    await broadcast_hud_state(force=True)
    return {"ok": True, "enroll_armed": True}


@app.delete("/voiceprint")
async def delete_voiceprint() -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.delete(f"{jev_http_base()}/voiceprint")
        r.raise_for_status()
    state.voiceprint_enrolled = False
    state.voiceprint_armed = False
    await broadcast_hud_state(force=True)
    return {"ok": True, "enrolled": False}


@app.get("/skills")
async def get_skills() -> dict[str, Any]:
    return {"count": len(skill_cache.skills), "skills": skill_cache.skills}


@app.delete("/skills")
async def delete_skills() -> dict[str, Any]:
    skill_cache.clear()
    return {"ok": True, "count": 0}


class AppNoteBody(BaseModel):
    app: str
    note: str


@app.get("/app-notes")
async def get_app_notes() -> dict[str, Any]:
    return {"ok": True, "notes": app_notes_store.list_notes()}


@app.post("/app-notes")
async def post_app_notes(body: AppNoteBody) -> dict[str, Any]:
    try:
        notes = app_notes_store.add_note(body.app, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "app": body.app.strip(), "notes": notes}


@app.delete("/app-notes")
async def delete_app_notes(app: str | None = None, index: int | None = None) -> dict[str, Any]:
    if app is None or not app.strip():
        app_notes_store.clear()
        return {"ok": True, "notes": {}}
    notes = app_notes_store.remove_notes(app, index=index)
    return {"ok": True, "notes": notes}


@app.get("/observe")
async def get_observe(include_image: int = 0) -> dict[str, Any]:
    if state.host_ws is None:
        raise HTTPException(status_code=503, detail="SkydiveHost not connected")
    obs = await host_rpc("observe_request", {}, timeout=6.0)
    if not isinstance(obs, dict):
        raise HTTPException(status_code=502, detail="Invalid observe response from host")
    payload: dict[str, Any] = {
        "ok": True,
        "frontmost_app": obs.get("frontmost_app", ""),
        "window_title": obs.get("window_title", ""),
        "active_url": obs.get("active_url", ""),
        "capture_mode": obs.get("capture_mode", ""),
        "capture_rect": obs.get("capture_rect", []),
        "observation_epoch": obs.get("observation_epoch", 0),
        "frontmost_pid": obs.get("frontmost_pid", -1),
        "ui_elements": (obs.get("ui_elements") or [])[:40],
        "ocr_elements": (obs.get("ocr_elements") or [])[:20],
    }
    if include_image:
        payload["screenshot_b64"] = obs.get("screenshot_b64", "")
    return payload


@app.websocket("/host")
async def host_ws(ws: WebSocket) -> None:
    await ws.accept()
    state.host_ws = ws
    print("[orchestrator] macOS SkydiveHost connected.", flush=True)
    await broadcast_hud_state(force=True)
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:
                if not state.listening_paused and state.jev_ws is not None:
                    with contextlib.suppress(Exception):
                        await state.jev_ws.send(msg["bytes"])
            elif msg.get("text") is not None:
                try:
                    data = json.loads(msg["text"])
                except Exception:
                    continue
                mtype = data.get("type")
                if mtype == "hello":
                    apps = data.get("installed_apps")
                    if isinstance(apps, list):
                        state.installed_apps = [str(a) for a in apps]
                    state.host_capabilities = {str(c) for c in (data.get("capabilities") or [])}
                    if data.get("voice_engine"):
                        state.voice_engine = normalize_voice_engine(str(data["voice_engine"]))
                    if state.execution_engine == "flashcua":
                        try:
                            await _resolve_and_push_flashcua_config(push_switch=True)
                        except Exception as exc:
                            print(f"[orchestrator] FlashCUA hello push error: {exc}", flush=True)
                    else:
                        await send_host_json({"type": "set_execution_engine", "execution_engine": "classic"})
                    await broadcast_hud_state(force=True)
                elif mtype == "instant_executed":
                    inst_text = str(data.get("text", "")).strip()
                    inst_label = str(data.get("label", "")).strip()
                    elapsed_ms = data.get("elapsed_ms")
                    record_trace_event(
                        "instant",
                        detail=f"{inst_label}: {inst_text}" if inst_label else inst_text,
                        elapsed_ms=elapsed_ms if isinstance(elapsed_ms, (int, float)) else None,
                    )
                    async with state.utterance_lock:
                        state.current_utterance_text = ""
                        state.last_asr_is_final = False
                    await broadcast_hud_state(force=True)
                elif mtype == "asr":
                    if state.listening_paused:
                        continue
                    text = str(data.get("text", ""))
                    is_final = bool(data.get("is_final", False))
                    endpoint_final = bool(data.get("endpoint_final", False))
                    if data.get("engine"):
                        state.voice_engine = normalize_voice_engine(str(data["engine"]))
                    cleaned = normalize_command(text)
                    if (time.monotonic() - state.last_stop_ts) < 0.75 and cleaned not in STOP_COMMANDS:
                        continue
                    state.current_utterance_text = text
                    state.last_asr_is_final = is_final
                    state.last_asr_change_ts = time.monotonic()
                    if is_final and text.strip():
                        record_trace_event("asr_final", detail=text.strip(), extra={"endpoint_final": endpoint_final})
                    if state.running_task is not None and cleaned in STOP_COMMANDS:
                        await commit_utterance("instant_stop")
                    elif (
                        state.running_task is not None
                        and state.pending_confirmation is None
                        and is_final
                        and cleaned.lower() in MIDFLIGHT_ABANDON_PHRASES
                    ):
                        await commit_utterance("instant_abandon")
                    elif endpoint_final and text.strip():
                        await commit_utterance("local_duplex_endpoint")
                    elif (
                        state.pending_jev_turn_until > 0.0
                        and time.monotonic() <= state.pending_jev_turn_until
                        and not state.in_speech
                        and is_final
                        and text.strip()
                        and classify_utterance_regime(text, is_final=True) in ("complete", "neutral")
                    ):
                        state.pending_jev_turn_until = 0.0
                        await commit_utterance("jev_turn")
                    elif (
                        state.incomplete_hold_until > 0.0
                        and not state.in_speech
                        and text.strip()
                        and classify_utterance_regime(text, is_final=is_final) in ("complete", "neutral")
                    ):
                        state.incomplete_hold_until = 0.0
                        await commit_utterance("jev_turn_held")
                    elif state.continuous_execution and text.strip():
                        await maybe_advance_continuous_speech("asr")
                        if not is_final and state.live_session_task is None and state.running_task is None:
                            asyncio.create_task(maybe_speculative_prewarm(text))
                    elif not is_final and text.strip():
                        asyncio.create_task(maybe_speculative_prewarm(text))
                elif mtype == "manual_instruction":
                    text = str(data.get("text", "")).strip()
                    if text:
                        cleaned = normalize_command(text)
                        if state.pending_confirmation is not None and state.confirmation_future is not None and not state.confirmation_future.done():
                            if cleaned in CONFIRM_YES:
                                state.confirmation_future.set_result(True)
                                continue
                            if cleaned in CONFIRM_NO or cleaned in STOP_COMMANDS:
                                state.confirmation_future.set_result(False)
                                continue
                        await enqueue_task(text, source="hud")
                elif mtype == "toggle_voiceprint":
                    try:
                        if state.voiceprint_enrolled or state.voiceprint_armed:
                            await delete_voiceprint()
                        else:
                            await post_voiceprint_arm()
                    except Exception as exc:
                        print(f"[orchestrator] toggle_voiceprint failed: {exc}", flush=True)
                elif mtype == "emergency_stop":
                    clear_q = bool(data.get("clear_queue", True))
                    p_listen = data.get("pause_listening")
                    pause_opt = bool(p_listen) if p_listen is not None else None
                    await trigger_stop(
                        clear_queue=clear_q,
                        reason=str(data.get("reason", "hud_or_esc")),
                        pause_listening=pause_opt,
                    )
                elif mtype == "set_listening":
                    paused = bool(data.get("paused", False))
                    state.listening_paused = paused
                    if paused:
                        async with state.utterance_lock:
                            state.current_utterance_text = ""
                            state.last_asr_is_final = False
                            state.last_asr_change_ts = 0.0
                            state.incomplete_hold_until = 0.0
                        state.in_speech = False
                        state.speech_prob = 0.0
                        _reset_live_session_state()
                        if state.jev_ws is not None:
                            with contextlib.suppress(Exception):
                                await state.jev_ws.send(json.dumps({"type": "reset"}))
                    else:
                        state.last_committed_norm = ""
                        state.last_stop_ts = 0.0
                        state.incomplete_hold_until = 0.0
                        state.in_speech = False
                        state.speech_prob = 0.0
                        _reset_live_session_state()
                        if state.jev_ws is not None:
                            with contextlib.suppress(Exception):
                                await state.jev_ws.send(json.dumps({"type": "reset"}))
                        print("[orchestrator] Listening resumed (set_listening paused=False)", flush=True)
                    await broadcast_hud_state(force=True)
                elif mtype == "set_mode":
                    if data.get("cursorless") is not None:
                        state.cursorless = bool(data["cursorless"])
                    if data.get("dry_run") is not None:
                        state.dry_run = bool(data["dry_run"])
                    if data.get("continuous_execution") is not None:
                        state.continuous_execution = bool(data["continuous_execution"])
                    if data.get("voice_engine") is not None:
                        state.voice_engine = normalize_voice_engine(str(data["voice_engine"]))
                    if data.get("execution_engine") is not None:
                        try:
                            await apply_execution_engine_switch(str(data["execution_engine"]), push_to_host=True)
                        except Exception as exc:
                            print(f"[orchestrator] set_mode execution_engine failed: {exc}", flush=True)
                    await broadcast_hud_state(force=True)
                elif mtype == "flashcua_event":
                    evt_name = str(data.get("event") or "")
                    if evt_name == "state_changed":
                        state.flashcua_status["host_state"] = str(data.get("state") or "off")
                        state.flashcua_status["detail"] = str(data.get("detail") or "")
                        if data.get("rtt_ms") is not None:
                            state.flashcua_status["rtt_ms"] = float(data["rtt_ms"])
                    elif evt_name == "turn_metrics":
                        if data.get("rtt_ms") is not None:
                            state.flashcua_status["rtt_ms"] = float(data["rtt_ms"])
                        if data.get("answer_ms") is not None:
                            state.flashcua_status["answer_ms"] = float(data["answer_ms"])
                            if state.running_task is not None and "flashcua_ril" in state.running_task.accel_tags:
                                state.running_task.ttfa_ms = int(float(data["answer_ms"]))
                    elif evt_name == "action_stream":
                        ril_txt = str(data.get("ril") or "")
                        state.flashcua_status["last_ril"] = ril_txt
                        if state.running_task is not None and "flashcua_ril" in state.running_task.accel_tags:
                            state.running_task.step_text = ril_txt[:120]
                            if data.get("is_final"):
                                state.running_task.current_step += 1
                    elif evt_name == "turn_finished":
                        summary = str(data.get("summary") or "")
                        failed = bool(data.get("failed", False))
                        run_id = str(data.get("run_id") or "")
                        state.flashcua_status["last_result"] = summary
                        rt = state.running_task
                        if rt is not None and "flashcua_ril" in rt.accel_tags and (not run_id or rt.id == run_id):
                            rt.status = "failed" if failed else "completed"
                            rt.summary = summary
                            rt.elapsed_ms = int((time.time() - rt.created_at) * 1000)
                            state.completed_history.append(rt)
                            if len(state.completed_history) > 20:
                                del state.completed_history[:-20]
                            state.running_task = None
                    await broadcast_hud_state(force=(evt_name in ("state_changed", "turn_finished")))
                elif mtype in ("observe_response", "execute_result", "browser_control_result", "rpc_response"):
                    req_id = str(data.get("request_id", ""))
                    fut = state.pending_requests.get(req_id)
                    if fut is not None and not fut.done():
                        fut.set_result(data)
    except WebSocketDisconnect:
        pass
    finally:
        if state.host_ws is ws:
            state.host_ws = None
            state.host_capabilities.clear()
            state.last_browser_context.clear()
        for fut in list(state.pending_requests.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("Host disconnected"))
        state.pending_requests.clear()
        print("[orchestrator] macOS SkydiveHost disconnected.", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("SKYDIVE_ORCHESTRATOR_PORT", "18762"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
