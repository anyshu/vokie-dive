import asyncio
import contextlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
import httpx
import numpy as np
from PIL import Image
from pydantic import BaseModel

from turbo_engine import (
    SkillCache,
    _resolve_app_name,
    find_netease_app,
    has_explicit_local_app_intent,
    headless_web_lookup,
    parse_compound_lookup_and_write,
    try_zero_observe_preflight,
)
from vlm_brain import VLMBrain

app = FastAPI(title="Skydive MVP Orchestrator")
brain = VLMBrain()
skill_cache = SkillCache()

FILLER_WORDS = {"嗯", "啊", "呃", "哦", "哎", "额", "um", "uh"}
PAUSE_LISTENING_COMMANDS = {"停止收音", "停止录音", "停止监听", "关闭麦克风", "暂停收音", "暂停监听"}
STOP_COMMANDS = {"停", "停下", "停止", "取消", "别动", "停一下", "停止执行", "全部取消", "全部停止"} | PAUSE_LISTENING_COMMANDS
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
        }


class OrchestratorState:
    def __init__(self) -> None:
        self.jev_ws: Any = None
        self.host_ws: WebSocket | None = None
        self.installed_apps: list[str] = []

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
        self.incomplete_hold_until: float = 0.0
        self.pending_jev_turn_until: float = 0.0
        self.last_scroll_state: dict[str, Any] | None = None


state = OrchestratorState()


def snapshot_dict() -> dict[str, Any]:
    return {
        "jev_connected": state.jev_ws is not None,
        "host_connected": state.host_ws is not None,
        "vlm_backend": brain.backend,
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


DRY_RUN_INTERCEPTED_ACTIONS = (
    "click_id", "click", "click_text", "right_click", "drag", "hover",
    "type_text", "hotkey", "open_app", "open_url", "system_volume", "scroll",
    "window_tile",
)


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


async def enqueue_task(instruction: str, source: str = "voice") -> TaskItem:
    state.last_stop_ts = 0.0
    item = TaskItem(
        id=uuid.uuid4().hex[:8],
        instruction=instruction.strip(),
        source=source,
    )
    state.queued_items.append(item)
    await state.task_queue.put(item)
    print(f"[orchestrator] Enqueued task {item.id} ({source}): {item.instruction}", flush=True)
    await send_host_json({"type": "feedback_sound", "kind": "enqueued"})
    await broadcast_hud_state(force=True)
    return item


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
    state.in_speech = False
    state.speech_prob = 0.0
    state.steer_instruction = None
    state.steer_event.clear()

    if state.confirmation_future is not None and not state.confirmation_future.done():
        state.confirmation_future.set_result(False)
    if state.running_task is not None:
        state.running_task.status = "cancelled"
        if reason == "human_mouse_takeover":
            state.running_task.summary = "已手动接管鼠标 (human_mouse_takeover)"
        else:
            state.running_task.summary = f"Stopped ({reason})"
        state.cancel_current_event.set()
        asyncio.create_task(send_host_json({"type": "abort_execution"}))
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
    "继续", "确认", "取消", "大声", "小声", "全屏", "最大化", "最小化",
    "分屏", "左半屏", "右半屏", "居中",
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
    "滚动", "往下", "往上", "翻页", "放大", "缩小", "返回", "刷新",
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
        if len(cleaned) > 22:
            return False, "疑似环境闲聊（过长且非指令开头）"
    if speaker_verified and len(cleaned) <= 24 and not is_chatter_opener and not is_chatter_discussion:
        return True, cleaned
    lower_for_kw = lower.replace("输入法", "")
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


def is_midflight_steering_command(text: str) -> tuple[bool, str]:
    cleaned = normalize_command(text)
    if not cleaned or len(cleaned) <= 1:
        return False, cleaned
    if cleaned.lower() in MIDFLIGHT_ABANDON_PHRASES:
        return False, cleaned
    steer_markers = (
        "不对", "不是", "错了", "换成", "改成", "改为",
        "不要这个", "别点这个", "点第", "选第", "下面那", "上面那", "旁边那",
        "等一下", "等等", "说错了", "我说错了", "其实", "重来", "重新来", "不是这个",
    )
    if any(m in cleaned for m in steer_markers):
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

    if not cleaned or cleaned in FILLER_WORDS or len(cleaned) <= 1:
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


def format_step_label(step_idx: int, action_obj: dict[str, Any]) -> str:
    act = action_obj.get("action", "?")
    if act == "open_app":
        return f"Step {step_idx}: 打开 {action_obj.get('name', '')}"
    if act == "open_url":
        return f"Step {step_idx}: 打开网页"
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


def requires_safety_confirmation(
    action_obj: dict[str, Any],
    ui_elements: list[dict[str, Any]],
    instruction: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    if os.environ.get("SKYDIVE_SAFETY_GATE", "1") == "0":
        return False, "", None

    act = action_obj.get("action")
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
        for kw in HIGH_RISK_KEYWORDS:
            if kw in target_text.lower():
                if f"确认{kw}" in instruction:
                    return False, "", None
                return True, f"点击高危控件「{target_text[:24]}」", target_el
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
    diff = float(np.mean(np.abs(curr - prev_arr)) / 255.0)
    return diff, curr


async def interruptible_sleep(seconds: float) -> bool:
    try:
        await asyncio.wait_for(state.cancel_current_event.wait(), timeout=seconds)
        return True  # interrupted
    except asyncio.TimeoutError:
        return False


async def maybe_speculative_prewarm(partial_text: str) -> None:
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
    age = time.monotonic() - state.speech_onset_ts
    if age > 0.9:
        return
    deadline = time.monotonic() + 0.55
    while state.in_speech and not state.cancel_current_event.is_set() and not state.steer_event.is_set():
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        await asyncio.sleep(min(0.05, rem))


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
    "发送", "提交", "发布", "付款", "支付", "转账", "确认",
    "send", "submit", "post",
)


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
            if abs(p1[0] - p2[0]) <= 18 and abs(p1[1] - p2[1]) <= 18:
                return True
        return False
    if act1 == "click_text" and act2 == "click_text":
        t1 = str(action_obj.get("text", "")).strip().lower()
        t2 = str(prev_action.get("text", "")).strip().lower()
        idx1 = int(action_obj.get("index", 0) or 0)
        idx2 = int(prev_action.get("index", 0) or 0)
        return bool(t1 and t1 == t2 and idx1 == idx2)
    if act1 == "open_app" and act2 == "open_app":
        n1 = str(action_obj.get("name", "")).strip().lower()
        n2 = str(prev_action.get("name", "")).strip().lower()
        return bool(n1 and n1 == n2)
    return False


async def task_runner_loop() -> None:
    base_max_steps = int(os.environ.get("SKYDIVE_MAX_STEPS", "8"))
    action_timeout = float(os.environ.get("SKYDIVE_ACTION_TIMEOUT", "20.0"))
    while True:
        task = await state.task_queue.get()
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
            consecutive_waits = 0
            prev_raw_frame: np.ndarray | None = None
            last_frontmost_app = ""
            last_ui_elements: list[dict[str, Any]] = []
            finished = False
            ttfa_recorded = False
            task_write_uncertain = False
            stale_reobserve_count = 0
            uncertain_reobserve_used = False
            consecutive_blocked_repeats = 0
            consecutive_no_change_clicks = 0
            max_steps = base_max_steps
            step_idx = 1

            is_deixis_followup = bool(
                state.last_annotated_target is not None
                and (time.monotonic() - float(state.last_annotated_target.get("ts", 0.0))) <= 60.0
                and _normalize_deixis_phrase(working_instruction) in DEIXIS_ACT_PHRASES
            )
            preflight = (
                try_zero_observe_preflight(
                    working_instruction,
                    state.installed_apps,
                    recent_memory=state.session_memory,
                    recent_scroll=state.last_scroll_state,
                )
                if (not state.dry_run and not is_deixis_followup)
                else None
            )
            if preflight is not None:
                state.prefetched_obs = None
                preflight_actions, preflight_tag = preflight
                for tag in ("zero_observe", preflight_tag):
                    if tag not in task.accel_tags:
                        task.accel_tags.append(tag)
                task.current_step = 1
                task.observe_ms = 0
                for action_obj in preflight_actions:
                    if state.cancel_current_event.is_set():
                        task.status = "cancelled"
                        break
                    act_name = action_obj.get("action")
                    task.fast_hits += 1
                    task.step_text = format_step_label(1, action_obj)
                    await broadcast_hud_state(force=True)
                    print(
                        f"[task {task.id}] ({preflight_tag}+zero_observe) {task.step_text} -> {json.dumps(action_obj, ensure_ascii=False)}",
                        flush=True,
                    )
                    if act_name == "done":
                        task.status = "completed"
                        task.summary = str(action_obj.get("summary", "done"))
                        task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
                        task.step_text = f"完成 ({task.elapsed_ms}ms · VLM×0)"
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
                        await send_host_json({"type": "feedback_sound", "kind": "done"})
                        finished = True
                        break

                    if not ttfa_recorded:
                        task.ttfa_ms = max(0, int((time.monotonic() - t_task_start) * 1000))
                        ttfa_recorded = True
                    exec_payload = dict(action_obj)
                    exec_payload["wait_settle"] = False if act_name in ("hover", "annotate") else True
                    t_exec0 = time.monotonic()
                    try:
                        exec_resp = await host_rpc("execute_action", {"action": exec_payload}, timeout=action_timeout)
                        result_obj = exec_resp.get("result", exec_resp)
                    except Exception as exc:
                        result_obj = {"ok": False, "error": str(exc)}
                    finally:
                        task.exec_ms += max(0, int((time.monotonic() - t_exec0) * 1000))
                    if act_name == "scroll" and not (isinstance(result_obj, dict) and result_obj.get("ok") is False):
                        state.last_scroll_state = {
                            "dy": int(action_obj.get("dy", -480)),
                            "ts": time.monotonic(),
                        }
                    if isinstance(result_obj, dict) and result_obj.get("ok") is False:
                        task.status = "failed"
                        task.summary = str(result_obj.get("error", "Preflight execute failed"))
                        finished = True
                        break
                if task.status == "running":
                    task.status = "cancelled" if state.cancel_current_event.is_set() else "completed"
                finished = True

            while step_idx <= max_steps and not finished:
                if state.cancel_current_event.is_set() or finished:
                    if state.cancel_current_event.is_set():
                        task.status = "cancelled"
                    break

                if state.steer_event.is_set():
                    steer_txt = (state.steer_instruction or "").strip()
                    state.steer_event.clear()
                    state.steer_instruction = None
                    if steer_txt:
                        working_instruction = f"{task.instruction}（实时纠偏：{steer_txt}）"
                        task.step_text = f"⚡ 实时纠偏: {steer_txt}"
                        if "live_steer" not in task.accel_tags:
                            task.accel_tags.append("live_steer")
                        max_steps = max(max_steps, step_idx + 2)
                        await broadcast_hud_state(force=True)

                if step_idx == 1 and state.prewarm_lock.locked():
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(state.prewarm_lock.acquire(), timeout=2.5)
                        state.prewarm_lock.release()

                obs_extra: dict[str, Any] = {}
                if step_idx > 1 and history:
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
                if step_idx == 1 and state.prefetched_obs is not None and (time.monotonic() - state.prefetched_ts) <= 3.5:
                    obs = state.prefetched_obs
                    state.prefetched_obs = None
                    if "speculative_prewarm" not in task.accel_tags:
                        task.accel_tags.append("speculative_prewarm")
                else:
                    state.prefetched_obs = None
                    t_obs0 = time.monotonic()
                    try:
                        obs = await host_rpc("observe_request", extra=obs_extra or None, timeout=15.0)
                    except Exception as exc:
                        task.observe_ms += max(0, int((time.monotonic() - t_obs0) * 1000))
                        task.status = "failed"
                        task.summary = f"Observe failed: {exc}"
                        break
                    task.observe_ms += max(0, int((time.monotonic() - t_obs0) * 1000))

                if state.cancel_current_event.is_set():
                    task.status = "cancelled"
                    break

                if obs.get("installed_apps"):
                    state.installed_apps = [str(a) for a in obs["installed_apps"]]

                last_frontmost_app = str(obs.get("frontmost_app", "Unknown"))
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
                session_context = {
                    "recent_tasks": state.session_memory[-3:],
                    "scratchpad": state.scratchpad,
                    "vlm_turns": vlm_turns,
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
                        working_instruction,
                        step_idx,
                        history,
                        screenshot_path,
                        screen_info,
                        session_context=session_context,
                        skill_cache=skill_cache_for_attempt,
                        cancel_event=state.cancel_current_event,
                    ):
                        yield act_item, tag_item

                try:
                    for attempt in range(2):
                        executed_in_step = 0
                        prev_exec_result: dict[str, Any] | None = None
                        need_skill_fallback = False

                        async for action_obj, source_tag in _iter_step_actions(attempt):
                            if state.cancel_current_event.is_set():
                                task.status = "cancelled"
                                finished = True
                                break

                            if state.steer_event.is_set():
                                break

                            act_name = action_obj.get("action")
                            if (
                                executed_in_step >= 1
                                and act_name in ("click_id", "click", "click_text", "right_click")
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
                                        f"(active_tiles={changed_tiles}, app_switched={app_switched})",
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

                                task.status = "completed"
                                task.summary = str(action_obj.get("summary", "done"))
                                task.step_text = f"完成 ({task.elapsed_ms}ms · VLM×{task.vlm_calls})"
                                if action_obj.get("note"):
                                    state.scratchpad = str(action_obj["note"]).strip()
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
                                if (
                                    task.vlm_calls > 0
                                    and not state.dry_run
                                    and not task_write_uncertain
                                    and "dry_run" not in task.accel_tags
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
                                consecutive_waits += 1
                                if (step_idx == 1 and executed_in_step == 0 and not history) or consecutive_waits >= 2:
                                    task.status = "completed"
                                    task.summary = "无需额外操作"
                                    task.elapsed_ms = int((time.monotonic() - t_task_start) * 1000)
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
                                    if consecutive_blocked_repeats >= 2 or consecutive_no_change_clicks >= 3:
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

                            need_confirm, confirm_desc, target_el = requires_safety_confirmation(
                                action_obj, ui_elements, task.instruction
                            )
                            if need_confirm:
                                loop = asyncio.get_running_loop()
                                state.confirmation_future = loop.create_future()
                                state.pending_confirmation = {
                                    "task_id": task.id,
                                    "description": confirm_desc,
                                    "action": action_obj,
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
                                    exec_payload = dict(action_obj)
                                    exec_payload["wait_settle"] = False if act_name in ("hover", "annotate") else True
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

                            if isinstance(result_obj, dict) and result_obj.get("ok") is False:
                                if source_tag == "skill_cache" and attempt == 0 and not task_write_uncertain:
                                    skill_cache.invalidate(working_instruction, state.installed_apps, last_frontmost_app)
                                    if "skill_evicted" not in task.accel_tags:
                                        task.accel_tags.append("skill_evicted")
                                    skill_cache_for_attempt = None
                                    need_skill_fallback = True
                                break

                        if not need_skill_fallback or finished or state.cancel_current_event.is_set() or state.steer_event.is_set():
                            break
                except Exception as exc:
                    if state.cancel_current_event.is_set():
                        task.status = "cancelled"
                        finished = True
                    else:
                        task.status = "failed"
                        task.summary = f"Brain error: {exc}"
                        finished = True

                if finished:
                    break

                if state.steer_event.is_set():
                    step_idx += 1
                    continue

                if step_idx == max_steps:
                    task.status = "completed"
                    task.summary = f"Reached max steps ({max_steps})"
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
                    break

                step_idx += 1
                sleep_dur = 0.02 if (last_result_settled or stream_active) else 0.15
                if await interruptible_sleep(sleep_dur):
                    task.status = "cancelled"
                    break
        finally:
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
                            state.speech_onset_ts = time.monotonic()
                            state.incomplete_hold_until = 0.0
                            state.pending_jev_turn_until = 0.0
                            await send_host_json({"type": "voice_stop"})
                            if state.running_task is not None and state.pending_confirmation is None:
                                state.running_task.step_text = "👂 检测到开口，准备实时调整..."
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
                            forced = bool(evt.get("forced", False))
                            cur_txt = state.current_utterance_text.strip()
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
    app.state.bg_tasks = [
        asyncio.create_task(jev_client_loop()),
        asyncio.create_task(task_runner_loop()),
        asyncio.create_task(asr_watchdog_loop()),
    ]


@app.on_event("shutdown")
async def on_shutdown() -> None:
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


@app.post("/mode")
async def post_mode(body: ModeBody) -> dict[str, Any]:
    if body.cursorless is not None:
        state.cursorless = bool(body.cursorless)
    if body.dry_run is not None:
        state.dry_run = bool(body.dry_run)
    await broadcast_hud_state(force=True)
    return {"ok": True, "cursorless": state.cursorless, "dry_run": state.dry_run}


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
                    await broadcast_hud_state(force=True)
                elif mtype == "asr":
                    if state.listening_paused:
                        continue
                    text = str(data.get("text", ""))
                    is_final = bool(data.get("is_final", False))
                    cleaned = normalize_command(text)
                    if (time.monotonic() - state.last_stop_ts) < 0.75 and cleaned not in STOP_COMMANDS:
                        continue
                    state.current_utterance_text = text
                    state.last_asr_is_final = is_final
                    state.last_asr_change_ts = time.monotonic()
                    if state.running_task is not None and cleaned in STOP_COMMANDS:
                        await commit_utterance("instant_stop")
                    elif (
                        state.running_task is not None
                        and state.pending_confirmation is None
                        and is_final
                        and cleaned.lower() in MIDFLIGHT_ABANDON_PHRASES
                    ):
                        await commit_utterance("instant_abandon")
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
                        if state.jev_ws is not None:
                            with contextlib.suppress(Exception):
                                await state.jev_ws.send(json.dumps({"type": "reset"}))
                    else:
                        state.last_committed_norm = ""
                        state.last_stop_ts = 0.0
                        state.incomplete_hold_until = 0.0
                        state.in_speech = False
                        state.speech_prob = 0.0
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
                    await broadcast_hud_state(force=True)
                elif mtype in ("observe_response", "execute_result"):
                    req_id = str(data.get("request_id", ""))
                    fut = state.pending_requests.get(req_id)
                    if fut is not None and not fut.done():
                        fut.set_result(data)
    except WebSocketDisconnect:
        pass
    finally:
        if state.host_ws is ws:
            state.host_ws = None
        for fut in list(state.pending_requests.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("Host disconnected"))
        state.pending_requests.clear()
        print("[orchestrator] macOS SkydiveHost disconnected.", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("SKYDIVE_ORCHESTRATOR_PORT", "18762"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
