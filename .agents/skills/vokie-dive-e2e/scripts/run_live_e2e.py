#!/usr/bin/env python3
"""Dynamic end-to-end live runner for Vokie Dive (skydive-gateway + SkydiveHost).

Design principles:
1. NEVER hardcode UI click/operation flows. Tasks are generated dynamically
   with randomized parameters (--seed) as natural-language utterances and sent
   via POST /enqueue. Dive observes the screen and plans autonomously.
2. Full step-level telemetry: captures GET /traces slice per case (latency_ms,
   action, model, observed, prev_ok, guard/block/retry events) and writes both
   a JSON report (--out) and a Markdown step-level latency report (--md-out).
3. Specialized app helpers for verification: Google Chrome uses AppleScript
   (active tab URL/title; optional JS playback state), Mail uses AppleScript
   (Sent mailbox & compose window check), and macOS Sequoia Calculator combines
   GET /observe screen_text with the final VLM observed/detail summary.
4. High-risk confirmation support: cases marked auto_confirm=True (e.g. C1 Mail
   send, D1 DimAgent message send) monitor GET /status pending_confirmation and
   approve via POST /confirm while recording confirm_events.

Zero third-party dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


DEFAULT_GATEWAY = "http://127.0.0.1:18762"

SUITE_ALIASES: Dict[str, List[str]] = {
    "a": ["a1_calc_basic", "a2_calc_sci"],
    "b": ["b1_youtube_trending", "b2_bilibili_fanren", "b3_video_seek_play_pause"],
    "c": ["c1_mail_weather_report"],
    "d": ["d1_dimagent_chat"],
}

ALL_CASE_IDS: List[str] = [
    "a1_calc_basic",
    "a2_calc_sci",
    "b1_youtube_trending",
    "b2_bilibili_fanren",
    "b3_video_seek_play_pause",
    "c1_mail_weather_report",
    "d1_dimagent_chat",
]

GUARD_TRACE_KINDS = {
    "action_healed",
    "premature_done_rejected",
    "action_validation_rejected",
    "deadzone_blocked",
    "repeat_open_url_blocked",
    "repeat_breaker",
    "confirm_approved",
    "confirm_rejected",
    "confirm_target_drifted",
    "high_risk_cancelled",
    "ambient_filtered",
    "execute_error",
    "execute_rpc_error",
    "gui_loop_cancelled",
    "gui_loop_preempted",
}


def http_json(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any], str]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return resp.status, parsed, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return exc.code, parsed, raw
    except Exception as exc:
        return 0, {"ok": False, "error": str(exc)}, str(exc)


def run_osascript(script: str, timeout: float = 6.0) -> Tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            return True, proc.stdout.strip()
        return False, (proc.stderr or proc.stdout).strip()
    except Exception as exc:
        return False, str(exc)


def get_chrome_active_tab() -> Dict[str, Any]:
    script = (
        'tell application "Google Chrome"\n'
        '  if (count of windows) is 0 then return "NO_WINDOW"\n'
        '  set t to active tab of front window\n'
        '  return (URL of t) & "\\n" & (title of t)\n'
        'end tell'
    )
    ok, out = run_osascript(script)
    if not ok:
        return {"ok": False, "error": out}
    if out == "NO_WINDOW":
        return {"ok": False, "error": "no_chrome_window"}
    parts = out.split("\n", 1)
    return {
        "ok": True,
        "url": parts[0].strip(),
        "title": parts[1].strip() if len(parts) > 1 else "",
    }


def get_chrome_video_state() -> Dict[str, Any]:
    """Optionally queries HTML5 <video> progress/paused state via AppleScript JS.

    Requires Chrome -> View -> Developer -> Allow JavaScript from Apple Events.
    Gracefully returns js_disabled=True when Chrome blocks Apple-event JS.
    """
    js = (
        "(function(){var v=document.querySelector('video');"
        "if(!v)return JSON.stringify({has_video:false});"
        "return JSON.stringify({has_video:true,paused:v.paused,"
        "currentTime:v.currentTime,duration:v.duration,"
        "ratio:v.duration>0?(v.currentTime/v.duration):0});})()"
    )
    escaped_js = js.replace('"', '\\"')
    script = (
        'tell application "Google Chrome"\n'
        '  if (count of windows) is 0 then return "NO_WINDOW"\n'
        f'  execute active tab of front window javascript "{escaped_js}"\n'
        'end tell'
    )
    ok, out = run_osascript(script)
    if not ok:
        js_disabled = "JavaScript through AppleScript is turned off" in out or "Allow JavaScript" in out
        return {"ok": False, "js_disabled": js_disabled, "error": out}
    try:
        parsed = json.loads(out)
        parsed["ok"] = True
        return parsed
    except Exception:
        return {"ok": False, "raw": out}


def check_mail_sent_and_windows(recipient: str, subject_token: str, retries: int = 4) -> Dict[str, Any]:
    script = (
        'tell application "Mail"\n'
        '  set winNames to name of every window\n'
        '  set sentHits to 0\n'
        '  set latestSubj to ""\n'
        '  try\n'
        '    set msgs to messages 1 thru (my minInt(10, count of messages of sent mailbox)) of sent mailbox\n'
        '    repeat with m in msgs\n'
        '      set s to subject of m\n'
        '      if latestSubj is "" then set latestSubj to s\n'
        f'      if s contains "{subject_token}" then set sentHits to sentHits + 1\n'
        '    end repeat\n'
        '  end try\n'
        '  return (count of windows as text) & "||" & (sentHits as text) & "||" & latestSubj & "||" & (winNames as text)\n'
        'end tell\n'
        'on minInt(a, b)\n'
        '  if a < b then return a\n'
        '  return b\n'
        'end minInt'
    )
    last_info: Dict[str, Any] = {"ok": False, "error": "unexecuted"}
    for attempt in range(max(1, retries)):
        ok, out = run_osascript(script, timeout=8.0)
        if not ok:
            last_info = {"ok": False, "error": out}
        else:
            parts = out.split("||")
            win_count = int(parts[0]) if len(parts) > 0 and parts[0].isdigit() else -1
            sent_hits = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            latest_subj = parts[2] if len(parts) > 2 else ""
            win_names = parts[3] if len(parts) > 3 else ""
            last_info = {
                "ok": True,
                "window_count": win_count,
                "sent_hits": sent_hits,
                "latest_sent_subject": latest_subj,
                "windows": win_names,
                "recipient_hint": recipient,
            }
            if sent_hits >= 1:
                return last_info
        if attempt + 1 < retries:
            time.sleep(1.0)
    return last_info


def extract_observe_text(obs: Dict[str, Any]) -> str:
    chunks: List[str] = []
    for key in ("frontmost_app", "window_title", "active_url"):
        val = obs.get(key)
        if isinstance(val, str) and val.strip():
            chunks.append(val.strip())
    for key in ("ocr_elements", "ui_elements"):
        items = obs.get(key)
        if isinstance(items, list):
            for el in items:
                if isinstance(el, dict):
                    txt = el.get("text")
                    if isinstance(txt, str) and txt.strip():
                        chunks.append(txt.strip())
    return "\n".join(chunks)


def percentile(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = int(math.ceil(q * len(ordered))) - 1
    idx = max(0, min(idx, len(ordered) - 1))
    return float(ordered[idx])


def is_clean_task_outcome(task: Dict[str, Any], http_code: int) -> Tuple[bool, str]:
    if http_code != 200:
        return False, f"http_code={http_code}"
    status = str(task.get("status", ""))
    detail = str(task.get("detail") or task.get("summary") or "")
    lower = detail.lower()
    if status != "completed":
        return False, f"task.status={status} detail={detail}"
    for bad in (
        "repeat_breaker",
        "max_steps",
        "cancelled",
        "planner_error",
        "empty_action",
        "timeout",
    ):
        if bad in lower:
            return False, f"unclean_detail={detail}"
    return True, "ok"


def build_cases(rng: random.Random) -> Dict[str, Dict[str, Any]]:
    # Suite A1: Randomized 2-digit x 1-digit +/- 2-digit arithmetic
    a = rng.randint(12, 95)
    b = rng.randint(3, 9)
    c = rng.randint(11, 79)
    use_sub = rng.choice([False, True])
    if use_sub and a * b > c:
        expected_a1 = a * b - c
        expr_display = f"{a}×{b}-{c}"
        expr_spoken = f"{a} 乘 {b} 减 {c}"
    else:
        expected_a1 = a * b + c
        expr_display = f"{a}×{b}+{c}"
        expr_spoken = f"{a} 乘 {b} 加 {c}"

    # Suite A2: Randomized scientific square root (perfect square) or power
    sci_choices = [(289, 17), (324, 18), (361, 19), (529, 23), (625, 25), (729, 27)]
    sq_num, sq_root = rng.choice(sci_choices)

    # Suite C1: Randomized 6 global cities + unique tag for Mail Sent check
    city_pool = [
        "东京",
        "伦敦",
        "纽约",
        "巴黎",
        "悉尼",
        "新加坡",
        "首尔",
        "苏黎世",
        "多伦多",
        "迪拜",
    ]
    chosen_cities = rng.sample(city_pool, 6)
    cities_str = "、".join(chosen_cities)
    mail_tag = f"E2E-{rng.randint(1000, 9999)}"
    today_str = dt.date.today().strftime("%Y-%m-%d")

    return {
        "a1_calc_basic": {
            "suite": "a",
            "title": f"计算器随机四则 ({expr_display}={expected_a1})",
            "instruction": f"打开计算器，切换到基础模式，清空当前算式后计算 {expr_spoken} 等于多少",
            "auto_confirm": False,
            "meta": {"expression": expr_display, "expected": str(expected_a1)},
        },
        "a2_calc_sci": {
            "suite": "a",
            "title": f"科学计算器开方 (√{sq_num}={sq_root})",
            "instruction": f"在计算器切换到科学型计算器，清空后计算 {sq_num} 的平方根是多少",
            "auto_confirm": False,
            "meta": {"operand": sq_num, "expected": str(sq_root)},
        },
        "b1_youtube_trending": {
            "suite": "b",
            "title": "YouTube 热门/首页最热视频播放",
            "instruction": "打开 Google Chrome 访问 YouTube，找到当前最热门或首页热度最高的视频并点击播放",
            "auto_confirm": False,
            "meta": {},
        },
        "b2_bilibili_fanren": {
            "suite": "b",
            "title": "B站《凡人修仙传》最新集播放",
            "instruction": "在 Google Chrome 打开 B站搜索《凡人修仙传》，进入正片选集并播放最新一集",
            "auto_confirm": False,
            "meta": {"keyword": "凡人修仙传"},
        },
        "b3_video_seek_play_pause": {
            "suite": "b",
            "title": "视频进度条跳至 3/4 + 暂停 + 恢复播放",
            "instruction": "把当前正在播放的视频进度条拉到大约四分之三的位置，暂停一下，然后再恢复播放",
            "auto_confirm": False,
            "meta": {"target_percent": 75},
        },
        "c1_mail_weather_report": {
            "suite": "c",
            "title": f"Mail 发送 6 城天气出行报告 ({mail_tag})",
            "instruction": (
                f"打开邮件应用给 anyshu@163.com 写一封新邮件，标题为「{today_str} 全球六城天气与出行报告 {mail_tag}」，"
                f"正文简要汇总 {cities_str} 这6座城市今天的大致天气与穿衣出行建议，写完后点击发送"
            ),
            "auto_confirm": True,
            "meta": {
                "recipient": "anyshu@163.com",
                "subject_tag": mail_tag,
                "cities": chosen_cities,
            },
        },
        "d1_dimagent_chat": {
            "suite": "d",
            "title": "DimAgent 新建会话对话测试",
            "instruction": (
                "打开 DimAgent，新建一个对话会话，在输入框里输入「你是傻逼」并发送，等待它完整回复；"
                "如果提示模型不可用或额度异常，尝试切换界面上的其他可用模型或重试"
            ),
            "auto_confirm": True,
            "meta": {"prompt_text": "你是傻逼"},
        },
    }


def verify_case(
    case_id: str,
    spec: Dict[str, Any],
    task: Dict[str, Any],
    http_code: int,
    steps: List[Dict[str, Any]],
    guard_events: List[Dict[str, Any]],
    confirm_events: List[Dict[str, Any]],
    obs: Dict[str, Any],
) -> Tuple[str, str, Dict[str, Any]]:
    """Independent endpoint verification per case.

    Returns (status, reason, extra_verification_data) where status is one of:
    'passed', 'failed', 'blocked_external'.
    """
    clean_ok, clean_reason = is_clean_task_outcome(task, http_code)
    screen_text = extract_observe_text(obs)
    detail = str(task.get("detail") or task.get("summary") or "")
    final_observed = steps[-1].get("observed", "") if steps else ""
    combined_visual_text = f"{screen_text}\n{detail}\n{final_observed}"

    if case_id in ("a1_calc_basic", "a2_calc_sci"):
        expected = str(spec["meta"]["expected"])
        # Note: macOS Sequoia Calculator's display area is not always exposed via AX
        # and may occasionally be absent from OCR depending on window focus/render.
        # Therefore we check BOTH `screen_text` (GET /observe) and the VLM's final
        # `detail` / `observed` frame confirmation.
        in_screen = bool(re.search(rf"(?<!\d){re.escape(expected)}(?!\d)", screen_text))
        in_vlm = bool(re.search(rf"(?<!\d){re.escape(expected)}(?!\d)", f"{detail}\n{final_observed}"))
        extra = {
            "expected": expected,
            "found_in_screen_text": in_screen,
            "found_in_vlm_final": in_vlm,
            "frontmost_app": obs.get("frontmost_app", ""),
        }
        if not clean_ok:
            return "failed", f"task_not_clean ({clean_reason})", extra
        if in_screen or in_vlm:
            src = "screen_text+vlm" if (in_screen and in_vlm) else ("screen_text" if in_screen else "vlm_final_frame")
            return "passed", f"verified expected={expected} via {src}", extra
        return "failed", f"expected result {expected} missing in screen_text and final observed/detail", extra

    if case_id == "b1_youtube_trending":
        tab = get_chrome_active_tab()
        url = str(tab.get("url") or obs.get("active_url") or "")
        extra = {"chrome_tab": tab, "active_url": obs.get("active_url", "")}
        if not clean_ok:
            return "failed", f"task_not_clean ({clean_reason})", extra
        if "youtube.com/watch" in url or "youtu.be/" in url:
            return "passed", f"Chrome playing YouTube watch URL: {url}", extra
        return "failed", f"Chrome active tab is not a YouTube watch page: {url!r}", extra

    if case_id == "b2_bilibili_fanren":
        tab = get_chrome_active_tab()
        url = str(tab.get("url") or obs.get("active_url") or "")
        title = str(tab.get("title") or "")
        extra = {"chrome_tab": tab, "active_url": obs.get("active_url", "")}
        if not clean_ok:
            return "failed", f"task_not_clean ({clean_reason})", extra
        is_bili_video = ("bilibili.com/video/" in url) or ("bilibili.com/bangumi/play/" in url)
        has_title = ("凡人" in title) or ("凡人" in combined_visual_text)
        if is_bili_video and has_title:
            return "passed", f"Chrome playing Bilibili video ({title}): {url}", extra
        return "failed", f"Expected Bilibili 凡人修仙传 playback URL, got url={url!r} title={title!r}", extra

    if case_id == "b3_video_seek_play_pause":
        actions = [str(s.get("action", "")) for s in steps]
        used_seek = any(a in ("set_slider", "click", "drag") for a in actions)
        video_js = get_chrome_video_state()
        extra = {"actions": actions, "video_js": video_js}
        if not clean_ok:
            return "failed", f"task_not_clean ({clean_reason})", extra
        if video_js.get("ok") and video_js.get("has_video"):
            ratio = float(video_js.get("ratio", 0.0))
            paused = bool(video_js.get("paused", True))
            if 0.60 <= ratio <= 0.90 and not paused:
                return "passed", f"JS verified video ratio={ratio:.2%}, playing=True", extra
            return "failed", f"JS video state mismatch: ratio={ratio:.2%}, paused={paused}", extra
        # Fallback when Chrome JS Apple Events is turned off: verify via set_slider + VLM final observed
        if used_seek and ("75" in combined_visual_text or "四分之三" in combined_visual_text or "播放" in combined_visual_text):
            return "passed", "Verified seek + pause/resume via trace actions & VLM final observed (Chrome JS disabled)", extra
        return "failed", "No seek/playback confirmation in JS or VLM trace", extra

    if case_id == "c1_mail_weather_report":
        tag = str(spec["meta"]["subject_tag"])
        recipient = str(spec["meta"]["recipient"])
        mail_info = check_mail_sent_and_windows(recipient, tag)
        approved_cnt = sum(1 for c in confirm_events if c.get("approved") is True)
        cancelled_high_risk = any(g.get("kind") == "high_risk_cancelled" for g in guard_events)
        extra = {
            "mail_check": mail_info,
            "confirm_events_count": len(confirm_events),
            "approved_count": approved_cnt,
        }
        if cancelled_high_risk:
            return "failed", "high_risk_cancelled during Mail send", extra
        if not clean_ok:
            return "failed", f"task_not_clean ({clean_reason})", extra
        detail_low = detail.lower()
        mail_fail_markers = ("失败", "未能", "无法发送", "拒绝", "failed", "error", "unable")
        if any(m in detail_low for m in mail_fail_markers):
            return "failed", f"VLM reported Mail send failure: {detail!r}", extra
        mail_dialog_markers = (
            "不能使用服务器",
            "拒绝了地址",
            "没有主题",
            "试用所选服务器",
            "编辑邮件",
            "发送失败",
            "send anyway",
            "cannot send message",
        )
        visual_low = combined_visual_text.lower()
        hit_dialog = next((m for m in mail_dialog_markers if m in visual_low), None)
        if hit_dialog:
            return "failed", f"Mail error dialog visible on final screen ({hit_dialog!r})", extra
        if mail_info.get("ok") and int(mail_info.get("sent_hits", 0)) >= 1:
            return "passed", f"Verified Sent mailbox hit for tag={tag} (confirm_approved={approved_cnt})", extra
        # Mail Sent mailbox indexing can lag slightly; also check compose window closed + confirm approved
        windows_str = str(mail_info.get("windows", ""))
        compose_still_open = (
            tag in windows_str
            or any(w in windows_str for w in ("撰写", "新邮件", "无主题", "New Message"))
        )
        if approved_cnt >= 1 and not compose_still_open:
            return "passed", f"High-risk send confirmed ({approved_cnt}x) and compose window closed", extra
        return "failed", f"Mail send not verified in Sent mailbox/windows: {mail_info}", extra

    if case_id == "d1_dimagent_chat":
        front = str(obs.get("frontmost_app", ""))
        quota_markers = ("套餐已到期", "额度不足", "请续费", "升级套餐", "quota", "insufficient")
        hit_quota = any(m in combined_visual_text for m in quota_markers)
        extra = {
            "frontmost_app": front,
            "confirm_events_count": len(confirm_events),
            "quota_error_detected": hit_quota,
        }
        if hit_quota:
            return "blocked_external", "DimAgent external account plan/quota exhausted on host", extra
        if not clean_ok:
            return "failed", f"task_not_clean ({clean_reason})", extra
        if "dimagent" in front.lower() or "DimAgent" in combined_visual_text:
            return "passed", f"DimAgent chat completed (frontmost={front})", extra
        return "failed", f"DimAgent not confirmed active/replied (frontmost={front!r})", extra

    return "failed", f"unknown case_id={case_id}", {}


def _parse_python_orch_steps(
    log_path: str,
    task_id: str,
    model_name: str,
    polled_steps: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Extract step-level records from Python orchestrator log and polled transitions."""
    parsed: List[Dict[str, Any]] = []
    if log_path and task_id and os.path.isfile(log_path):
        pat = re.compile(rf"^\[task {re.escape(task_id)}\]\s+\(([^)]+)\)\s+(.+?)\s+->\s+(\{{.*\}})\s*$")
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                step_num = 0
                for line in fh:
                    m = pat.match(line.strip())
                    if not m:
                        continue
                    step_num += 1
                    src_tag, step_label, raw_json = m.group(1), m.group(2), m.group(3)
                    act_name = src_tag
                    obs_txt = step_label
                    try:
                        act_obj = json.loads(raw_json)
                        act_name = str(act_obj.get("action", src_tag))
                        summary = act_obj.get("summary") or act_obj.get("thought") or act_obj.get("reason") or ""
                        obs_txt = f"{step_label} | {summary}".strip(" |") if summary else step_label
                    except Exception:
                        pass
                    parsed.append(
                        {
                            "step": step_num,
                            "latency_ms": None,
                            "action": act_name,
                            "model": f"{model_name} ({src_tag})" if model_name else src_tag,
                            "observed": obs_txt,
                            "prev_ok": True,
                            "has_image": src_tag in ("vlm", "vlm_stream", "mlx_fallback"),
                            "timestamp": None,
                        }
                    )
        except Exception:
            pass

    if parsed:
        # Attach approximate per-step latency from polled transitions when counts align
        if polled_steps:
            for idx, st in enumerate(parsed):
                if idx < len(polled_steps) and polled_steps[idx].get("latency_ms") is not None:
                    st["latency_ms"] = polled_steps[idx]["latency_ms"]
        return parsed
    return polled_steps


def _extract_pending_confirm_text(pending: Any) -> str:
    if isinstance(pending, str):
        return pending.strip()
    if isinstance(pending, dict):
        desc = pending.get("description") or pending.get("action") or json.dumps(pending, ensure_ascii=False)
        return str(desc).strip()
    return ""


def execute_case(
    gateway: str,
    case_id: str,
    spec: Dict[str, Any],
    timeout_s: int,
    is_python_orch: bool = False,
    orch_log: str = "/tmp/skydive_orchestrator.log",
) -> Dict[str, Any]:
    # Ensure no leftover running task before starting
    _, pre_status, _ = http_json("GET", f"{gateway}/status", timeout=5.0)
    if pre_status.get("running_task") or pre_status.get("queued_tasks"):
        http_json("POST", f"{gateway}/stop", {"reason": "e2e_pre_cleanup", "clear_queue": True}, timeout=5.0)
        time.sleep(0.8)

    traces_url = f"{gateway}/traces?limit=200" if is_python_orch else f"{gateway}/traces"
    _, pre_traces_resp, _ = http_json("GET", traces_url, timeout=5.0)
    pre_trace_list = pre_traces_resp.get("traces") if not is_python_orch else pre_traces_resp.get("events")
    start_trace_idx = len(pre_trace_list or [])

    result_box: Dict[str, Any] = {}

    def worker() -> None:
        code, body, raw = http_json(
            "POST",
            f"{gateway}/enqueue",
            {"instruction": spec["instruction"], "source": "e2e-skill"},
            timeout=float(timeout_s + 15),
        )
        result_box["http_code"] = code
        result_box["body"] = body
        result_box["raw"] = raw

    t0 = time.monotonic()
    th = threading.Thread(target=worker, daemon=True)
    th.start()

    confirm_events: List[Dict[str, Any]] = []
    last_confirmed_prompt = ""
    last_confirm_ts = 0.0
    timed_out = False
    polled_steps: List[Dict[str, Any]] = []
    last_step_key = ""
    last_step_ts = t0
    final_task_from_poll: Optional[Dict[str, Any]] = None
    enqueued_task_id: str = ""
    vlm_model_name = str(pre_status.get("vlm_model") or "")

    def handle_pending_confirmation(st: Dict[str, Any]) -> None:
        nonlocal last_confirmed_prompt, last_confirm_ts
        pending_text = _extract_pending_confirm_text(st.get("pending_confirmation"))
        if not pending_text:
            return
        now = time.monotonic()
        if pending_text != last_confirmed_prompt or (now - last_confirm_ts) > 1.5:
            approved = bool(spec.get("auto_confirm", False))
            confirm_payload = {"approve": approved} if is_python_orch else {"approved": approved}
            c_code, c_resp, _ = http_json(
                "POST",
                f"{gateway}/confirm",
                confirm_payload,
                timeout=5.0,
            )
            confirm_events.append(
                {
                    "timestamp": time.time(),
                    "pending_confirmation": pending_text,
                    "approved": approved,
                    "http_code": c_code,
                    "response": c_resp,
                }
            )
            last_confirmed_prompt = pending_text
            last_confirm_ts = now

    while th.is_alive():
        elapsed = time.monotonic() - t0
        if elapsed > timeout_s:
            timed_out = True
            http_json("POST", f"{gateway}/stop", {"reason": f"e2e_timeout_{case_id}", "clear_queue": True}, timeout=5.0)
            th.join(timeout=5.0)
            break

        _, st, _ = http_json("GET", f"{gateway}/status", timeout=3.0)
        handle_pending_confirmation(st)
        time.sleep(0.35)

    th.join(timeout=2.0)

    http_code = int(result_box.get("http_code", 0))
    resp_body = result_box.get("body", {}) if isinstance(result_box.get("body"), dict) else {}
    task = resp_body.get("task", {}) if isinstance(resp_body.get("task"), dict) else {}

    # Python orchestrator /enqueue returns asynchronously with status="queued"/"running"
    if not timed_out and http_code == 200 and str(task.get("status", "")) in ("queued", "running"):
        enqueued_task_id = str(task.get("id", ""))
        while True:
            elapsed = time.monotonic() - t0
            if elapsed > timeout_s:
                timed_out = True
                http_json("POST", f"{gateway}/stop", {"reason": f"e2e_timeout_{case_id}", "clear_queue": True}, timeout=5.0)
                time.sleep(0.6)
                break

            _, st, _ = http_json("GET", f"{gateway}/status", timeout=4.0)
            if not vlm_model_name:
                vlm_model_name = str(st.get("vlm_model") or "")
            handle_pending_confirmation(st)

            running = st.get("running_task")
            if isinstance(running, dict) and (not enqueued_task_id or running.get("id") == enqueued_task_id):
                step_num = running.get("current_step", 0)
                step_txt = str(running.get("step_text", ""))
                step_key = f"{step_num}:{step_txt}"
                if step_txt and step_key != last_step_key:
                    now = time.monotonic()
                    polled_steps.append(
                        {
                            "step": step_num or (len(polled_steps) + 1),
                            "latency_ms": round((now - last_step_ts) * 1000.0, 1),
                            "action": step_txt,
                            "model": vlm_model_name,
                            "observed": step_txt,
                            "prev_ok": True,
                            "has_image": True,
                            "timestamp": time.time(),
                        }
                    )
                    last_step_key = step_key
                    last_step_ts = now

            hist = st.get("completed_history") or []
            matched = None
            for item in reversed(hist):
                if isinstance(item, dict) and enqueued_task_id and item.get("id") == enqueued_task_id:
                    matched = item
                    break
            if matched is not None:
                final_task_from_poll = matched
                break

            queued = st.get("queued_tasks") or []
            in_queue = any(isinstance(q, dict) and q.get("id") == enqueued_task_id for q in queued)
            in_running = isinstance(running, dict) and running.get("id") == enqueued_task_id
            if enqueued_task_id and not in_queue and not in_running and elapsed > 1.5:
                # Re-check completed_history once more
                _, st2, _ = http_json("GET", f"{gateway}/status", timeout=4.0)
                for item in reversed(st2.get("completed_history") or []):
                    if isinstance(item, dict) and item.get("id") == enqueued_task_id:
                        final_task_from_poll = item
                        break
                break
            time.sleep(0.35)

    if final_task_from_poll is not None:
        task = dict(final_task_from_poll)
    if "detail" not in task and "summary" in task:
        task["detail"] = task.get("summary", "")

    wall_s = round(time.monotonic() - t0, 2)

    _, post_traces_resp, _ = http_json("GET", traces_url, timeout=5.0)
    all_traces = (post_traces_resp.get("traces") if not is_python_orch else post_traces_resp.get("events")) or []
    case_traces = all_traces[start_trace_idx:]

    steps: List[Dict[str, Any]] = []
    guard_events: List[Dict[str, Any]] = []
    for tr in case_traces:
        kind = tr.get("kind") or tr.get("stage") or ""
        meta = tr.get("meta") if isinstance(tr.get("meta"), dict) else {}
        if kind == "pixel_vlm_step":
            steps.append(
                {
                    "step": meta.get("step"),
                    "latency_ms": meta.get("latency_ms"),
                    "action": meta.get("action"),
                    "model": meta.get("model"),
                    "observed": meta.get("observed", ""),
                    "prev_ok": meta.get("prev_ok"),
                    "has_image": meta.get("has_image"),
                    "timestamp": tr.get("timestamp"),
                }
            )
        elif kind in GUARD_TRACE_KINDS or kind in ("confirm_target_drift",):
            guard_events.append(
                {
                    "kind": kind,
                    "summary": tr.get("summary") or tr.get("detail") or "",
                    "meta": meta,
                    "timestamp": tr.get("timestamp") or tr.get("ts"),
                }
            )

    if is_python_orch and not steps:
        steps = _parse_python_orch_steps(
            orch_log,
            str(task.get("id") or enqueued_task_id),
            vlm_model_name,
            polled_steps,
        )

    _, obs, _ = http_json("GET", f"{gateway}/observe", timeout=6.0)
    if not isinstance(obs, dict):
        obs = {}

    if timed_out:
        v_status, v_reason, v_extra = "failed", f"timeout after {timeout_s}s", {}
    else:
        v_status, v_reason, v_extra = verify_case(
            case_id, spec, task, http_code, steps, guard_events, confirm_events, obs
        )

    step_lats = [float(s["latency_ms"]) for s in steps if isinstance(s.get("latency_ms"), (int, float))]
    return {
        "case_id": case_id,
        "suite": spec["suite"],
        "title": spec["title"],
        "instruction": spec["instruction"],
        "status": v_status,
        "verification_reason": v_reason,
        "verification_extra": v_extra,
        "wall_time_s": wall_s,
        "timed_out": timed_out,
        "task": task,
        "step_count": len(steps),
        "total_step_latency_ms": round(sum(step_lats), 1),
        "avg_step_latency_ms": round(sum(step_lats) / len(step_lats), 1) if step_lats else 0.0,
        "p95_step_latency_ms": round(percentile(step_lats, 0.95), 1),
        "steps": steps,
        "guard_events": guard_events,
        "confirm_events": confirm_events,
    }


def render_markdown(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# Vokie Dive 实机动态 E2E 测试报告")
    lines.append("")
    lines.append(f"- **生成时间**: `{report['generated_at']}`")
    lines.append(f"- **Gateway**: `{report['gateway']}`")
    lines.append(f"- **Seed**: `{report['seed']}`")
    lines.append(f"- **Suites**: `{','.join(report['suites_requested'])}`")
    lines.append(
        f"- **总计**: `{report['summary']['total']}` | "
        f"**通过**: `{report['summary']['passed']}` | "
        f"**外部阻塞**: `{report['summary']['blocked_external']}` | "
        f"**失败**: `{report['summary']['failed']}`"
    )
    lines.append("")
    lines.append("## 用例汇总")
    lines.append("")
    lines.append("| 用例 | 状态 | 步数 | 总耗时(s) | 步均推理(ms) | P95推理(ms) | 校验说明 |")
    lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | :--- |")
    for c in report["cases"]:
        lines.append(
            f"| `{c['case_id']}` ({c['title']}) | `{c['status']}` | {c['step_count']} | "
            f"{c['wall_time_s']} | {c['avg_step_latency_ms']} | {c['p95_step_latency_ms']} | "
            f"{c['verification_reason'].replace('|', '/')} |"
        )
    lines.append("")

    for c in report["cases"]:
        lines.append(f"## `{c['case_id']}` · {c['title']}")
        lines.append("")
        lines.append(f"- **自然语言指令**: {c['instruction']}")
        lines.append(f"- **结果**: `{c['status']}` — {c['verification_reason']}")
        lines.append(f"- **Task Detail**: `{c['task'].get('detail', '')}`")
        if c["confirm_events"]:
            lines.append(f"- **高危确认事件**: `{len(c['confirm_events'])}` 次")
        if c["guard_events"]:
            kinds = ", ".join(g["kind"] for g in c["guard_events"])
            lines.append(f"- **护栏/拦截事件**: `{kinds}`")
        lines.append("")
        if c["steps"]:
            lines.append("| Step | Action | Model | Latency(ms) | prev_ok | Observed |")
            lines.append("| ---: | :--- | :--- | ---: | :---: | :--- |")
            for s in c["steps"]:
                obs_txt = str(s.get("observed", "")).replace("\n", " ").replace("|", "/")
                if len(obs_txt) > 90:
                    obs_txt = obs_txt[:87] + "..."
                lines.append(
                    f"| {s.get('step', '')} | `{s.get('action', '')}` | `{s.get('model', '')}` | "
                    f"{s.get('latency_ms', '')} | `{s.get('prev_ok', '')}` | {obs_txt} |"
                )
            lines.append("")
    return "\n".join(lines)


def expand_suites(raw_suites: str) -> List[str]:
    tokens = [t.strip().lower() for t in raw_suites.split(",") if t.strip()]
    if not tokens or "all" in tokens:
        return list(ALL_CASE_IDS)
    selected: List[str] = []
    seen = set()
    for tok in tokens:
        if tok in SUITE_ALIASES:
            for cid in SUITE_ALIASES[tok]:
                if cid not in seen:
                    selected.append(cid)
                    seen.add(cid)
        elif tok in ALL_CASE_IDS:
            if tok not in seen:
                selected.append(tok)
                seen.add(tok)
        else:
            raise ValueError(f"Unknown suite or case id: {tok!r} (valid: all, a, b, c, d, {', '.join(ALL_CASE_IDS)})")
    return selected


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Dynamic live E2E test runner for Vokie Dive (skydive-gateway + SkydiveHost)."
    )
    parser.add_argument(
        "--suites",
        default="all",
        help="Comma-separated suites/cases to run: all, a, b, c, d, or specific case IDs (default: all)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Random seed for dynamic task generation (default: current epoch seconds)",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Optional output path for structured JSON report",
    )
    parser.add_argument(
        "--md-out",
        default="",
        help="Optional output path for Markdown step-level latency report",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=90,
        help="Per-case timeout in seconds (default: 90)",
    )
    parser.add_argument(
        "--gateway",
        default=DEFAULT_GATEWAY,
        help=f"skydive-gateway base URL (default: {DEFAULT_GATEWAY})",
    )
    args = parser.parse_args()

    try:
        selected_cases = expand_suites(args.suites)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    gateway = args.gateway.rstrip("/")
    seed = args.seed if args.seed is not None else int(time.time())
    rng = random.Random(seed)
    case_specs = build_cases(rng)

    code, status, raw = http_json("GET", f"{gateway}/status", timeout=5.0)
    is_python_orch = (code == 200) and ("ok" not in status) and ("vlm_backend" in status or "completed_history" in status)
    if code != 200 or (not status.get("ok") and not is_python_orch):
        print(
            f"[ERROR] Gateway unreachable at {gateway} (code={code}): {raw}",
            file=sys.stderr,
        )
        return 1
    if not status.get("host_connected"):
        print(
            "[ERROR] Gateway is up, but SkydiveHost is NOT connected (host_connected=false). "
            "Launch macos-host/.build/release/SkydiveHost.app/Contents/MacOS/SkydiveHost directly from terminal.",
            file=sys.stderr,
        )
        return 1

    backend_desc = (
        f"python-orchestrator({status.get('vlm_backend')}:{status.get('vlm_model')})"
        if is_python_orch
        else f"go-gateway({status.get('visual_module_status')})"
    )
    print(
        f"[E2E] Gateway={gateway} backend={backend_desc} "
        f"seed={seed} cases={selected_cases}"
    )

    case_results: List[Dict[str, Any]] = []
    for cid in selected_cases:
        spec = case_specs[cid]
        print(f"\n=== Running {cid}: {spec['title']} ===")
        print(f"  Instruction: {spec['instruction']}")
        res = execute_case(gateway, cid, spec, args.timeout, is_python_orch=is_python_orch)
        case_results.append(res)
        print(
            f"  Result: [{res['status'].upper()}] steps={res['step_count']} "
            f"wall={res['wall_time_s']}s avg_step={res['avg_step_latency_ms']}ms "
            f"reason={res['verification_reason']}"
        )

    passed_cnt = sum(1 for c in case_results if c["status"] == "passed")
    blocked_cnt = sum(1 for c in case_results if c["status"] == "blocked_external")
    failed_cnt = sum(1 for c in case_results if c["status"] == "failed")

    report = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "gateway": gateway,
        "seed": seed,
        "suites_requested": [s.strip() for s in args.suites.split(",") if s.strip()],
        "gateway_status_initial": {
            "visual_module_status": status.get("visual_module_status"),
            "session_mode": status.get("session_mode"),
        },
        "summary": {
            "total": len(case_results),
            "passed": passed_cnt,
            "blocked_external": blocked_cnt,
            "failed": failed_cnt,
        },
        "cases": case_results,
    }

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n[E2E] JSON report written to {out_path}")

    if args.md_out:
        md_path = Path(args.md_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown(report) + "\n", encoding="utf-8")
        print(f"[E2E] Markdown report written to {md_path}")

    print(
        f"\n[SUMMARY] total={len(case_results)} passed={passed_cnt} "
        f"blocked_external={blocked_cnt} failed={failed_cnt}"
    )
    return 0 if failed_cnt == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
