import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from PIL import Image
import websockets

ROOT_DIR = Path(__file__).resolve().parent.parent
PY_DIR = ROOT_DIR / "python"
if str(PY_DIR) not in sys.path:
    sys.path.insert(0, str(PY_DIR))

from fastapi.testclient import TestClient  # noqa: E402
from browser_bridge import (  # noqa: E402
    _is_js_disabled_error,
    build_seek_url,
    canonical_browser_app,
    detect_site_from_url,
    execute_browser_js,
    execute_browser_media_action,
    execute_browser_media_action_async,
    format_dom_snapshot_line,
    format_seconds_label,
    get_active_browser_url,
    get_browser_dom_snapshot,
    is_supported_browser,
    is_youtube_watch_url,
    parse_playback_intent,
    parse_video_seek_intent,
    reset_js_disabled_cache,
    set_active_browser_url,
)
from continuous_stream import extract_closed_executable_prefix  # noqa: E402
from orchestrator import (  # noqa: E402
    DRY_RUN_INTERCEPTED_ACTIONS,
    _infer_recent_browser_app,
    _is_same_ineffective_target,
    _recent_identical_actions,
    _should_abort_batch_after_click,
    app as orch_app,
    classify_utterance_regime,
    format_step_label,
    is_actionable_voice_command,
    is_midflight_steering_command,
    state as orch_state,
)
from planner import (  # noqa: E402
    PlanStep,
    TaskPlan,
    TaskPlanner,
    extract_quoted_literals,
    resolve_and_guard_type_text,
)
from turbo_engine import (  # noqa: E402
    extract_command_template,
    parse_site_search_intent,
    try_zero_observe_preflight,
)
from vlm_brain import SYSTEM_PROMPT, VLMBrain  # noqa: E402


def test_a_voice_filter() -> None:
    apps = ["Moti", "Google Chrome", "微信"]
    accepted = [
        "在 Moti 的 A P P 里面找到打个大西瓜群，然后发一条消息，你好",
        "Moti里面开一个会议，然后这个会议的名字叫，呃MPV测试，然后进入打开。麦克风",
        "回退一个视频",
    ]
    for cmd in accepted:
        ok, res = is_actionable_voice_command(cmd, apps)
        assert ok is True, f"Expected accepted: {cmd!r}, got reason={res!r}"

    rejected = [
        # test_mvp ~2910-2915
        "现在都是强推这个东西",
        "哦哦 ，就这这个是吧 Yes可以推呀",
        "有东西的有东西下面看不见了",
        "他有少的情况应该加在那条同一条消息上就好",
        # test_mvp ~3676-3681
        "你们几个有这个东西的这个是不是啊这是这是必有的后门就有这玩意你写的还是红写的红门的。我们就",
        "这个哪个点这没有对啊没有这个安卓是没有对市委",
        "低一点点是这样我点一下",
        "但是安卓d怎么切键盘切切输入法呢",
        # test_mvp ~3979-3983
        "这块把那个OK的",
        "这里啊这个是那个呀",
        "这一个你们从上面都有手机吗对啊那个人",
        # real leaked chatter from log
        "就是，就比比如说，你要打开某一个页面才能看到那个页面全部的元素，它就炸了，它就开始思考了",
        "我操，太帅了，还不错，还不错，还不错。对对对，像在报道台，他自己连着连着电脑的呀，差不多就电脑，我最喜欢播放器了。应该还行。",
        "那我还是把电脑带回去吧。太容易了，能不能再慢点啊？",
    ]
    for chatter in rejected:
        ok, _ = is_actionable_voice_command(chatter, apps, has_recent_context=True)
        assert ok is False, f"Expected rejected: {chatter!r}"
    print("PASS: test_a_voice_filter")


def test_b_steering() -> None:
    apps = ["Moti", "Google Chrome", "微信"]
    assert is_midflight_steering_command("软件开发，这个确实是个问题，就是加的挺好，设备错了", apps)[0] is False
    assert is_midflight_steering_command("你打开的是微信，不是 Multi。你要打开 Moti 这个 A P P", apps)[0] is True
    assert is_midflight_steering_command("你的坐标好像有点不对，有点错位了", apps)[0] is True
    assert is_midflight_steering_command("不对，点第二个", apps)[0] is True
    print("PASS: test_b_steering")


def test_c_prefix_extractor() -> None:
    apps = ["Google Chrome"]
    p1, _ = extract_closed_executable_prefix(
        "打开浏",
        apps,
        in_speech=True,
        is_final=False,
        stable_ms=300.0,
        classify_regime_fn=classify_utterance_regime,
    )
    assert p1 is None, f"Expected None for '打开浏', got {p1!r}"

    p2, _ = extract_closed_executable_prefix(
        "帮我打开流",
        apps,
        in_speech=True,
        is_final=False,
        stable_ms=300.0,
        classify_regime_fn=classify_utterance_regime,
    )
    assert p2 is None, f"Expected None for '帮我打开流', got {p2!r}"

    p3, _ = extract_closed_executable_prefix(
        "打开 Chrome",
        apps,
        in_speech=True,
        is_final=False,
        stable_ms=250.0,
        classify_regime_fn=classify_utterance_regime,
    )
    assert p3 == "打开 Chrome", f"Expected dispatch '打开 Chrome', got {p3!r}"

    p4, _ = extract_closed_executable_prefix(
        "打开浏览器",
        apps,
        in_speech=True,
        is_final=False,
        stable_ms=250.0,
        classify_regime_fn=classify_utterance_regime,
    )
    assert p4 == "打开浏览器", f"Expected dispatch '打开浏览器', got {p4!r}"
    print("PASS: test_c_prefix_extractor")


def test_d_stateless_builder() -> None:
    old_mode = os.environ.get("SKYDIVE_VLM_HISTORY_MODE")
    os.environ["SKYDIVE_VLM_HISTORY_MODE"] = "stateless"
    try:
        brain = VLMBrain()
        buf = io.BytesIO()
        Image.new("RGB", (320, 180), color=(220, 220, 230)).save(buf, format="JPEG")
        img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        els = [
            {
                "id": i,
                "source": "ax",
                "role": "AXButton",
                "text": f"按钮{i}",
                "x": (i * 11) % 1000,
                "y": (i * 7) % 1000,
            }
            for i in range(1, 81)
        ]
        screen = {
            "frontmost_app": "Google Chrome",
            "window_title": "Bilibili",
            "capture_mode": "window",
            "installed_apps": ["Google Chrome", "Antigravity"],
            "ui_elements": els,
            "ocr_elements": [],
            "screenshot_b64": img_b64,
        }
        vlm_turns: list[dict[str, Any]] = []
        history: list[dict[str, Any]] = []
        step2_text_len = 0
        step30_text_len = 0
        step30_prompt = ""

        for step in range(1, 31):
            memos = [f"进度备忘_{step - 1}"] if step > 1 else []
            up = brain._build_user_prompt(
                "打开B站搜索凡人修仙传并播放第一集",
                step,
                history,
                screen,
                session_context={"vlm_turns": vlm_turns, "memos": memos},
            )
            msgs, curr = brain._build_remote_messages(
                step,
                history,
                up,
                None,
                screenshot_b64=img_b64,
                screen_info=screen,
                vlm_turns=vlm_turns,
                instruction="打开B站搜索凡人修仙传并播放第一集",
            )
            assert len(msgs) == 2, f"Step {step}: expected 2 messages, got {len(msgs)}"
            img_count = sum(
                1
                for m in msgs
                if isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "image_url"
            )
            assert img_count <= 2, f"Step {step}: expected <=2 images, got {img_count}"
            txt_len = sum(
                len(p.get("text", ""))
                for p in msgs[-1]["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )
            if step == 2:
                step2_text_len = txt_len
            if step == 30:
                step30_text_len = txt_len
                step30_prompt = up
                assert "进度备忘_29" in up, f"Expected memo in step 30 prompt: {up}"
            vlm_turns.append(brain._turn_record("打开B站搜索凡人修仙传并播放第一集", curr, '{"action":"click_id","id":1}'))
            history.append({
                "step": step,
                "action": {"action": "click_id", "id": ((step - 1) % 80) + 1},
                "result": {"ok": True},
                "ui_elements": els,
            })

        assert step30_text_len <= int(step2_text_len * 1.3), (
            f"Step 30 text length {step30_text_len} exceeded 1.3x step 2 ({step2_text_len})"
        )
        assert "earlier steps omitted" in step30_prompt, step30_prompt
    finally:
        if old_mode is None:
            os.environ.pop("SKYDIVE_VLM_HISTORY_MODE", None)
        else:
            os.environ["SKYDIVE_VLM_HISTORY_MODE"] = old_mode
    print("PASS: test_d_stateless_builder")


def test_e_extract_memo() -> None:
    assert VLMBrain._extract_memo('{"actions":[{"action":"click","x":1,"y":2}],"memo":"已进入搜索页"}') == "已进入搜索页"
    assert VLMBrain._extract_memo('{"action":"click","x":1,"y":2}') == ""
    print("PASS: test_e_extract_memo")


def test_f_recent_identical_actions() -> None:
    hist = [
        {"step": 1, "action": {"action": "drag", "x1": 100, "y1": 200, "x2": 300, "y2": 200}, "result": {"ok": True}},
        {"step": 2, "action": {"action": "drag", "x1": 100, "y1": 200, "x2": 300, "y2": 200}, "result": {"ok": True}},
        {"step": 3, "action": {"action": "click", "x": 400, "y": 500, "count": 1}, "result": {"ok": True, "screen_changed": False}},
    ]
    t1, _ = _recent_identical_actions(hist, {"action": "drag", "x1": 100, "y1": 200, "x2": 300, "y2": 200})
    assert t1 == 2, f"Expected 2 identical drags, got {t1}"
    _, ineff = _recent_identical_actions(hist, {"action": "click", "x": 400, "y": 500, "count": 1})
    assert ineff == 1, f"Expected 1 ineffective click, got {ineff}"
    t3, ineff3 = _recent_identical_actions(hist, {"action": "click", "x": 410, "y": 510, "count": 1})
    assert t3 == 0 and ineff3 == 0, (t3, ineff3)
    print("PASS: test_f_recent_identical_actions")


def test_g_site_preflight() -> None:
    res = try_zero_observe_preflight("查找上B站", ["Google Chrome"])
    assert res is not None, "Expected preflight result for 查找上B站"
    actions, tag = res
    assert tag == "zero_obs_launch", tag
    assert actions[0] == {"action": "open_url", "url": "https://www.bilibili.com"}, actions
    print("PASS: test_g_site_preflight")


def test_h_integration_15_steps() -> None:
    skill_path = Path("/tmp/skydive_long_horizon_skills.json")
    if skill_path.exists():
        skill_path.unlink()

    img_paths: list[str] = []
    for i in range(20):
        p = f"/tmp/skydive_lh_frame_{i}.jpg"
        color = ((i * 37) % 256, (i * 73 + 60) % 256, (i * 113 + 120) % 256)
        Image.new("RGB", (640, 360), color=color).save(p)
        img_paths.append(p)

    req_stats: list[dict[str, Any]] = []
    req_lock = threading.Lock()

    class Mock15StepVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload.get("messages", [])
            last_text = ""
            if msgs and isinstance(msgs[-1].get("content"), list):
                last_text = "\n".join(
                    p.get("text", "")
                    for p in msgs[-1]["content"]
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            with req_lock:
                idx = len(req_stats) + 1
                req_stats.append({
                    "idx": idx,
                    "msg_count": len(msgs),
                    "text_chars": len(last_text),
                    "last_text": last_text,
                })
            if idx <= 14:
                content = json.dumps(
                    {
                        "actions": [{"action": "click", "x": 100 + idx * 40, "y": 300, "count": 1}],
                        "memo": f"进度{idx}",
                    },
                    ensure_ascii=False,
                )
            else:
                content = json.dumps({"action": "done", "summary": "全部完成"}, ensure_ascii=False)

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk1 = f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            chunk2 = f"data: {json.dumps({'choices': [], 'usage': {'prompt_tokens': 4500}})}\n\n".encode("utf-8")
            self.wfile.write(chunk1)
            self.wfile.write(chunk2)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), Mock15StepVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["SKYDIVE_FAST_GROUND"] = "0"
    env["SKYDIVE_SKILL_CACHE"] = "0"
    env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path)
    env["SKYDIVE_HEADLESS_WEB"] = "0"

    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "orchestrator.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                r = httpx.get("http://127.0.0.1:18762/status", timeout=2.0)
                if r.status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.3)
        else:
            raise RuntimeError("orchestrator failed to start for test_h_integration_15_steps")

        async def _run_15() -> None:
            host_ready = asyncio.Event()
            obs_idx = 0

            async def mock_host() -> None:
                nonlocal obs_idx
                async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["TestApp"]}))
                    host_ready.set()
                    while True:
                        msg = json.loads(await ws.recv())
                        mtype = msg.get("type")
                        if mtype == "observe_request":
                            img_p = img_paths[obs_idx % len(img_paths)]
                            obs_idx += 1
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "observe_response",
                                        "request_id": msg["request_id"],
                                        "screenshot_path": img_p,
                                        "raw_screenshot_path": img_p,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "TestApp",
                                        "window_title": "TestWin",
                                        "installed_apps": ["TestApp"],
                                        "ui_elements": [
                                            {
                                                "id": j,
                                                "source": "ax",
                                                "role": "AXButton",
                                                "text": f"测试按钮{j}",
                                                "x": 100 + (j % 10) * 80,
                                                "y": 150 + (j // 10) * 60,
                                                "w": 60,
                                                "h": 28,
                                            }
                                            for j in range(1, 31)
                                        ],
                                        "ocr_elements": [],
                                    }
                                )
                            )
                        elif mtype == "execute_action":
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "execute_result",
                                        "request_id": msg["request_id"],
                                        "result": {"ok": True, "settled": True},
                                    }
                                )
                            )

            host_task = asyncio.create_task(mock_host())
            try:
                await asyncio.wait_for(host_ready.wait(), timeout=5.0)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "在测试应用里依次完成十五个步骤"})
                    st_done: dict[str, Any] = {}
                    for _ in range(200):
                        st_done = (await client.get("http://127.0.0.1:18762/status")).json()
                        if st_done.get("completed_history"):
                            break
                        await asyncio.sleep(0.05)
                    hist = st_done.get("completed_history") or []
                    assert hist, f"Task did not finish: {st_done}"
                    t_res = hist[0]
                    assert t_res["status"] == "completed", t_res
                    assert t_res["current_step"] >= 15, t_res
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_15())
        assert len(req_stats) == 15, f"Expected 15 POSTs, got {len(req_stats)}"
        assert all(s["msg_count"] == 2 for s in req_stats), [s["msg_count"] for s in req_stats]
        chars = [s["text_chars"] for s in req_stats]
        assert max(chars) <= 1.5 * min(chars), f"Prompt chars grew too much: min={min(chars)}, max={max(chars)}"
        assert any("进度2" in s["last_text"] for s in req_stats[3:]), "Expected '进度2' memo in prompt after request 3"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in [*img_paths, str(skill_path)]:
            try:
                os.unlink(p)
            except OSError:
                pass
    print("PASS: test_h_integration_15_steps")


def test_i_site_search_and_app_alias() -> None:
    res = try_zero_observe_preflight(
        "打开 Google Chrome 新建标签页访问 GitHub 并搜索 vllm",
        ["Google Chrome"],
    )
    assert res is not None, "Expected preflight result for GitHub search"
    actions, tag = res
    assert tag == "zero_obs_launch", tag
    assert actions[0] == {"action": "open_url", "url": "https://github.com/search?q=vllm"}, actions

    parsed = parse_site_search_intent("在知乎搜索大模型并点击第一条")
    assert parsed is not None, parsed
    site_name, url, clean_q, has_followup = parsed
    assert site_name == "知乎" and clean_q == "大模型" and has_followup is True, parsed
    assert "zhihu.com/search" in url and "%E5%A4%A7%E6%A8%A1%E5%9E%8B" in url, url
    assert try_zero_observe_preflight("在知乎搜索大模型并点击第一条", ["Google Chrome"]) is None

    brain = VLMBrain()
    step1 = brain._try_fast_route(
        "在知乎搜索大模型并点击第一条",
        1,
        [],
        {"installed_apps": ["Google Chrome"], "frontmost_app": "Finder"},
    )
    assert step1 == {"action": "open_url", "url": url}, step1
    step2 = brain._try_fast_route(
        "在知乎搜索大模型并点击第一条",
        2,
        [{"step": 1, "action": step1, "result": {"ok": True}}],
        {"installed_apps": ["Google Chrome"], "frontmost_app": "Google Chrome"},
    )
    assert step2 is None, f"Expected step 2 fast_route to yield to VLM on follow-up, got {step2}"

    assert _is_same_ineffective_target(
        {"action": "open_app", "name": "网易云音乐"},
        {"action": "open_app", "name": "NeteaseMusic"},
        [],
    ) is True
    print("PASS: test_i_site_search_and_app_alias")


def test_j_planner_slots_and_verbatim_guard() -> None:
    lits1 = extract_quoted_literals('打开 Multi，找到“打个大西瓜”群，发送一条：“大家好，我是 Vokie Dive。”')
    assert lits1 == ["打个大西瓜", "大家好，我是 Vokie Dive。"], lits1
    lits2 = extract_quoted_literals("打开 Dimcode，新建 session 或 conversation，并输入‘今天上海的天气如何？’ and 'hello'")
    assert lits2 == ["今天上海的天气如何？", "hello"], lits2

    plan_moti = TaskPlan(
        instruction='打开 Multi，找到“打个大西瓜”群，发送一条：“大家好，我是 Vokie Dive。”',
        resolved_app="Moti",
        slots={"$T1": "打个大西瓜", "$T2": "大家好，我是 Vokie Dive。"},
        steps=[
            PlanStep(id=1, kind="open_app", goal="打开 Moti", app="Moti"),
            PlanStep(id=2, kind="navigate", goal="进入 $T1 群聊", text_slot="$T1"),
            PlanStep(id=3, kind="input_and_send", goal="发送 $T2", text_slot="$T2", submit=True),
        ],
    )
    assert resolve_and_guard_type_text("$T2", plan_moti, plan_moti.instruction) == (
        "大家好，我是 Vokie Dive。",
        "slot_expand",
    )
    assert resolve_and_guard_type_text("$T1", None, plan_moti.instruction) == (
        "大家好，我是 Vokie Dive。",
        "slot_fallback_expand",
    )
    assert resolve_and_guard_type_text("你好，我是 Vokie Dive。", plan_moti, plan_moti.instruction) == (
        "大家好，我是 Vokie Dive。",
        "verbatim_guard",
    )
    assert resolve_and_guard_type_text("“大家好，我是 Vokie Dive。”", plan_moti, plan_moti.instruction) == (
        "大家好，我是 Vokie Dive。",
        "strip_outer_quotes",
    )
    assert resolve_and_guard_type_text("打个大西瓜", plan_moti, plan_moti.instruction) == (
        "打个大西瓜",
        None,
    )

    plan_dim = TaskPlan(
        instruction="打开 Dimcode，新建 session 或 conversation，并输入‘今天上海的天气如何？’",
        resolved_app="DimAgent",
        slots={"$T1": "今天上海的天气如何？"},
        steps=[
            PlanStep(id=1, kind="open_app", goal="打开 DimAgent", app="DimAgent"),
            PlanStep(id=2, kind="create_new", goal="新建 session 或 conversation"),
            PlanStep(id=3, kind="input_and_send", goal="输入 $T1", text_slot="$T1", submit=True),
        ],
    )
    assert resolve_and_guard_type_text("今天台灣的天气如何？", plan_dim, plan_dim.instruction) == (
        "今天上海的天气如何？",
        "verbatim_guard",
    )

    # Pattern 3 regression guard
    assert extract_command_template(
        "打开 DimAgent，新建 session 或 conversation，并输入‘今天上海的天气如何？’",
        ["DimAgent", "Antigravity"],
    ) is None
    tpl_ok = extract_command_template("打开 Antigravity 并输入你好", ["Antigravity"])
    assert tpl_ok is not None and tpl_ok[0] == "app_type:antigravity" and tpl_ok[1]["text"] == "你好", tpl_ok

    prompt_open = TaskPlanner.format_plan_for_prompt(plan_moti, "Moti", set())
    assert "[✓] 1. [open_app]" in prompt_open and "[→] 2. [navigate]" in prompt_open, prompt_open
    prompt_sent = TaskPlanner.format_plan_for_prompt(plan_moti, "Moti", {"$T2"})
    assert "[✓] 3. [input_and_send]" in prompt_sent, prompt_sent
    print("PASS: test_j_planner_slots_and_verbatim_guard")


def test_k_freefall_streaming_and_app_promotion() -> None:
    many_apps = [f"DummyApp_{i:03d}" for i in range(135)] + ["Moti", "DimAgent", "Antigravity"]
    promoted_moti = VLMBrain._select_prompt_installed_apps(
        "打开 Multi，找到“黄诚”，发送一条：“大家好，我是 Vokie Dive。”",
        many_apps,
        limit=120,
    )
    assert "Moti" in promoted_moti, f"Expected Moti promoted into top 120, got {promoted_moti[:15]}"

    promoted_dim = VLMBrain._select_prompt_installed_apps(
        "打开 Dimcode，新建 session 或 conversation",
        many_apps,
        limit=120,
    )
    assert "DimAgent" in promoted_dim, f"Expected DimAgent promoted into top 120, got {promoted_dim[:15]}"

    semi_ax_screen = {
        "frontmost_app": "Moti",
        "window_title": "Moti",
        "capture_mode": "window",
        "installed_apps": ["Moti"],
        "ui_elements": [
            {"id": i, "source": "ax", "role": "button", "text": "", "x": 40, "y": 100 + i * 25}
            for i in range(1, 21)
        ],
        "ocr_elements": [
            {"source": "ocr", "role": "text", "text": "黄诚", "x": 180, "y": 600},
            {"source": "ocr", "role": "text", "text": "俞涛", "x": 180, "y": 650},
        ],
    }
    brain = VLMBrain()
    prompt = brain._build_user_prompt(
        "找到黄诚并发送消息",
        1,
        [],
        semi_ax_screen,
    )
    assert "Screen Text Context" in prompt and "黄诚" in prompt, prompt

    hint_multi = VLMBrain._detect_phonetic_app_hint(
        "打开 Multi，找到“黄诚”，发送一条：“大家好，我是 Vokie Dive。”",
        many_apps,
    )
    assert hint_multi is not None and hint_multi[0] == "Multi" and hint_multi[1][0] == "Moti", hint_multi

    hint_dim = VLMBrain._detect_phonetic_app_hint(
        "打开 Dimcode，新建 session 或 conversation",
        many_apps,
    )
    assert hint_dim is not None and hint_dim[0] == "Dimcode" and hint_dim[1][0] == "DimAgent", hint_dim

    assert VLMBrain._detect_phonetic_app_hint("打开 Moti，找到黄诚", many_apps) is None
    assert VLMBrain._detect_phonetic_app_hint("打开 B站", many_apps) is None

    multi_prompt = brain._build_user_prompt(
        "打开 Multi，找到“黄诚”，发送一条：“大家好，我是 Vokie Dive。”",
        1,
        [],
        {
            "frontmost_app": "Finder",
            "window_title": "Desktop",
            "capture_mode": "display",
            "installed_apps": many_apps,
            "ui_elements": [],
            "ocr_elements": [],
        },
    )
    assert "App Name Hint:" in multi_prompt and 'open_app("Moti")' in multi_prompt, multi_prompt
    print("PASS: test_k_freefall_streaming_and_app_promotion")


def test_l_generic_prompt_and_batch_barrier() -> None:
    for forbidden in ("$T1", "$T2", "黄诚", "打个大西瓜", "WeChat", "给 XXX 发消息"):
        assert forbidden not in SYSTEM_PROMPT, f"Found {forbidden!r} in SYSTEM_PROMPT"

    brain = VLMBrain()
    hint_prompt = brain._build_user_prompt(
        "打开 Multi",
        1,
        [],
        {
            "frontmost_app": "Finder",
            "window_title": "Desktop",
            "capture_mode": "display",
            "installed_apps": ["Moti", "Finder"],
            "ui_elements": [],
            "ocr_elements": [],
        },
    )
    assert "App Name Hint:" in hint_prompt and "WeChat" not in hint_prompt, hint_prompt

    assert _should_abort_batch_after_click("click_id", 45, "button", {"action": "type_text", "id": 40, "submit": True}) is True
    assert _should_abort_batch_after_click("click_id", 30, "row", {"action": "type_text", "text": "hi", "submit": True}) is True
    assert _should_abort_batch_after_click("click_id", 12, "input", {"action": "type_text", "id": 12, "submit": True}) is False
    assert _should_abort_batch_after_click("click", None, "", {"action": "type_text", "text": "hi", "submit": True}) is False
    assert _should_abort_batch_after_click("click_id", 5, "button", {"action": "done", "summary": "ok"}) is False
    print("PASS: test_l_generic_prompt_and_batch_barrier")


def test_m_browser_bridge_and_site_search() -> None:
    from urllib.parse import quote

    # 1) Comma-separated 6-step YouTube prompt in parse_site_search_intent
    six_step = "打开 YouTube，搜索“特朗普”，播放第一条视频，跳转至第 5 分钟，暂停，继续播放"
    parsed_six = parse_site_search_intent(six_step)
    assert parsed_six == (
        "YouTube",
        f"https://www.youtube.com/results?search_query={quote('特朗普')}",
        "特朗普",
        True,
    ), parsed_six

    # 2) Site-aware bare search via active_url (YouTube, Bilibili, GitHub) & recent_memory
    apps = ["Google Chrome", "Safari"]
    pf_yt_url = try_zero_observe_preflight("搜索“特朗普”", apps, active_url="https://www.youtube.com/watch?v=abc123")
    assert pf_yt_url is not None and pf_yt_url[1] == "context_site_search", pf_yt_url
    assert pf_yt_url[0][0] == {"action": "open_url", "url": f"https://www.youtube.com/results?search_query={quote('特朗普')}"}

    pf_bili_url = try_zero_observe_preflight("搜索凡人修仙传", apps, active_url="https://www.bilibili.com/video/BV1xx411c7mD")
    assert pf_bili_url is not None and pf_bili_url[1] == "context_site_search", pf_bili_url
    assert pf_bili_url[0][0] == {"action": "open_url", "url": f"https://search.bilibili.com/all?keyword={quote('凡人修仙传')}"}

    pf_gh_url = try_zero_observe_preflight("搜索 playwright", apps, active_url="https://github.com/trending")
    assert pf_gh_url is not None and pf_gh_url[1] == "context_site_search", pf_gh_url
    assert pf_gh_url[0][0] == {"action": "open_url", "url": "https://github.com/search?q=playwright"}

    yt_mem = [{"instruction": "打开 YouTube", "frontmost_app": "", "summary": "已打开YouTube", "ts": time.monotonic()}]
    pf_yt_mem = try_zero_observe_preflight("搜索“特朗普”", apps, recent_memory=yt_mem)
    assert pf_yt_mem is not None and pf_yt_mem[1] == "context_site_search", pf_yt_mem
    assert pf_yt_mem[0][0] == {"action": "open_url", "url": f"https://www.youtube.com/results?search_query={quote('特朗普')}"}

    # Cold bare search still routes to Bing zero_obs_launch
    pf_cold = try_zero_observe_preflight("搜索量子计算", apps, recent_memory=[], active_url="")
    assert pf_cold is not None and pf_cold[1] == "zero_obs_launch", pf_cold
    assert "bing.com/search" in pf_cold[0][0]["url"], pf_cold

    # _infer_recent_browser_app must return "" on unrelated window_tile history (11A-2 guard)
    assert _infer_recent_browser_app("", [{"instruction": "窗口放左边", "frontmost_app": "", "summary": "已将窗口贴靠左半屏", "ts": time.monotonic()}], apps) == ""
    assert _infer_recent_browser_app("", yt_mem, apps) == "Google Chrome"
    assert canonical_browser_app("arc") == "Arc"
    assert is_supported_browser("Safari") is True
    assert is_supported_browser("Finder") is False

    # 3) parse_video_seek_intent & parse_playback_intent
    assert parse_video_seek_intent("跳转至第 5 分钟") == {"mode": "abs", "seconds": 300}
    assert parse_video_seek_intent("跳到第5分钟") == {"mode": "abs", "seconds": 300}
    assert parse_video_seek_intent("跳到五分钟") == {"mode": "abs", "seconds": 300}
    assert parse_video_seek_intent("跳到十五分三十秒") == {"mode": "abs", "seconds": 930}
    assert parse_video_seek_intent("跳到5分30秒") == {"mode": "abs", "seconds": 330}
    assert parse_video_seek_intent("跳转到 05:00") == {"mode": "abs", "seconds": 300}
    assert parse_video_seek_intent("跳至 1:02:03") == {"mode": "abs", "seconds": 3723}
    assert parse_video_seek_intent("进度条拖到30秒") == {"mode": "abs", "seconds": 30}
    assert parse_video_seek_intent("快进30秒") == {"mode": "rel", "delta": 30}
    assert parse_video_seek_intent("前进1分钟") == {"mode": "rel", "delta": 60}
    assert parse_video_seek_intent("后退15秒") == {"mode": "rel", "delta": -15}
    assert parse_video_seek_intent("快退两分钟") == {"mode": "rel", "delta": -120}
    assert parse_video_seek_intent(six_step) is None
    assert parse_video_seek_intent("跳到第5分钟然后暂停") is None

    assert parse_playback_intent("请帮我暂停播放。") == "pause"
    assert parse_playback_intent("停一下") == "pause"
    assert parse_playback_intent("继续播放") == "play"
    assert parse_playback_intent("播放暂停") == "toggle"
    assert parse_playback_intent("暂停然后打开YouTube") is None

    # 4) build_seek_url & is_youtube_watch_url & format_seconds_label
    assert format_seconds_label(300) == "5:00"
    assert format_seconds_label(3661) == "1:01:01"
    assert is_youtube_watch_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is True
    assert is_youtube_watch_url("https://youtu.be/dQw4w9WgXcQ") is True
    assert is_youtube_watch_url("https://www.youtube.com/results?search_query=test") is False
    assert is_youtube_watch_url("https://www.youtube.com/@channel") is False
    assert build_seek_url("https://www.youtube.com/watch?v=abc123", 300) == "https://www.youtube.com/watch?v=abc123&t=300s"
    assert build_seek_url("https://www.youtube.com/watch?v=abc123&t=45s", 300) == "https://www.youtube.com/watch?v=abc123&t=300s"
    assert build_seek_url("https://youtu.be/abc123", 90) == "https://youtu.be/abc123?t=90s"
    assert build_seek_url("https://www.bilibili.com/video/BV1xx411c7mD?p=1", 120) == "https://www.bilibili.com/video/BV1xx411c7mD?p=1&t=120"
    assert build_seek_url("https://www.youtube.com/results?search_query=trump", 300) is None
    assert build_seek_url("https://www.youtube.com/@channel", 300) is None
    assert detect_site_from_url("https://m.youtube.com/watch?v=1")[0] == "youtube"  # type: ignore[index]
    print("PASS: test_m_browser_bridge_and_site_search")


def test_n_browser_media_tiers() -> None:
    assert _is_js_disabled_error("line 12 syntax error") is False
    assert _is_js_disabled_error("... (12)") is True
    assert _is_js_disabled_error("Apple Events JavaScript disabled") is True
    reset_js_disabled_cache()

    class _Proc:
        def __init__(self, rc: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    # Tier 1: DOM JS success for seek, pause, play & DOM snapshot
    with patch("browser_bridge.subprocess.run") as mock_run:
        mock_run.return_value = _Proc(0, stdout="OK:300")
        res_seek = execute_browser_media_action("Google Chrome", "https://www.youtube.com/watch?v=abc", "seek", seconds=300)
        assert res_seek["ok"] is True and res_seek["method"] == "browser_dom_js" and "5:00" in res_seek["summary"], res_seek

        mock_run.return_value = _Proc(0, stdout="PAUSED")
        res_pause = execute_browser_media_action("Google Chrome", "https://www.youtube.com/watch?v=abc", "pause")
        assert res_pause["ok"] is True and res_pause["method"] == "browser_dom_js" and res_pause["state"] == "paused", res_pause

        mock_run.return_value = _Proc(0, stdout="PLAYING")
        res_play = execute_browser_media_action("Google Chrome", "https://www.youtube.com/watch?v=abc", "play")
        assert res_play["ok"] is True and res_play["method"] == "browser_dom_js" and res_play["state"] == "playing", res_play

        mock_run.return_value = _Proc(
            0,
            stdout=json.dumps({"url": "https://www.youtube.com/watch?v=abc", "title": "Test", "videos": [{"paused": False, "currentTime": 12, "duration": 887}]}),
        )
        snap = get_browser_dom_snapshot("Google Chrome")
        assert snap is not None and format_dom_snapshot_line(snap) == "video[0]: paused=false time=12s/887s", snap

    # Tier 2: JS disabled cached -> skips osascript on subsequent JS calls, falls back to URL seek & YouTube 'k' hotkey
    reset_js_disabled_cache()
    with patch("browser_bridge.subprocess.run") as mock_run:
        def _side_effect(cmd: list[str], **kwargs: Any) -> _Proc:
            script = cmd[2]
            if "execute active tab" in script:
                return _Proc(1, stderr="execution error: Google Chrome got an error: Executing JavaScript through AppleScript is turned off. (12)")
            if "set URL" in script:
                return _Proc(0, stdout="")
            return _Proc(0, stdout="https://www.youtube.com/watch?v=abc")

        mock_run.side_effect = _side_effect
        res_t2_seek = execute_browser_media_action("Google Chrome", "https://www.youtube.com/watch?v=abc", "seek", seconds=300)
        assert res_t2_seek["ok"] is True and res_t2_seek["method"] == "browser_url_seek", res_t2_seek
        assert res_t2_seek["url"] == "https://www.youtube.com/watch?v=abc&t=300s", res_t2_seek
        assert res_t2_seek["needs_reload_settle"] is True

        # Subsequent call hits 60s disabled cache (zero subprocess calls for JS)
        calls_before = mock_run.call_count
        assert get_browser_dom_snapshot("Google Chrome") is None
        assert mock_run.call_count == calls_before
        cached_js = execute_browser_js("Google Chrome", "1+1")
        assert cached_js["ok"] is False and cached_js["js_disabled"] is True and cached_js["error"] == "js_disabled_cached"
        assert mock_run.call_count == calls_before

        # YouTube watch pause falls back to hotkey ['k']
        res_t2_pause = execute_browser_media_action("Google Chrome", "https://www.youtube.com/watch?v=abc", "pause")
        assert res_t2_pause["ok"] is True and res_t2_pause["method"] == "browser_hotkey_fallback" and res_t2_pause["hotkey"] == ["k"], res_t2_pause

        # Tier 3: non-watch / unsupported URL falls back to VLM
        res_t3_seek = execute_browser_media_action("Google Chrome", "https://www.youtube.com/results?search_query=test", "seek", seconds=300)
        assert res_t3_seek["ok"] is False and res_t3_seek["fallback_vlm"] is True, res_t3_seek

        res_t3_pause = execute_browser_media_action("Google Chrome", "https://example.com/player", "pause")
        assert res_t3_pause["ok"] is False and res_t3_pause["fallback_vlm"] is True and res_t3_pause["hotkey"] == ["space"], res_t3_pause

    # Env toggle SKYDIVE_BROWSER_BRIDGE=0 disables AppleScript calls
    reset_js_disabled_cache()
    with patch.dict(os.environ, {"SKYDIVE_BROWSER_BRIDGE": "0"}):
        with patch("browser_bridge.subprocess.run") as mock_run:
            assert get_active_browser_url("Google Chrome") == ""
            assert set_active_browser_url("Google Chrome", "https://example.com")["ok"] is False
            assert get_browser_dom_snapshot("Google Chrome") is None
            assert mock_run.call_count == 0
    reset_js_disabled_cache()
    print("PASS: test_n_browser_media_tiers")


def test_o_step1_wait_and_vlm_browser_context() -> None:
    # 1) Static + VLM prompt verification
    orch_src = (PY_DIR / "orchestrator.py").read_text(encoding="utf-8")
    assert "无需额外操作" not in orch_src, "Premature Step 1 wait termination must be removed from orchestrator.py"
    assert "browser_media" in DRY_RUN_INTERCEPTED_ACTIONS
    assert "浏览器视频跳转" in format_step_label(1, {"action": "browser_media", "op": "seek", "seconds": 300})
    assert "browser_media" in SYSTEM_PROMPT

    brain = VLMBrain()
    screen_yt = {
        "frontmost_app": "Google Chrome",
        "window_title": "YouTube",
        "active_url": "https://www.youtube.com/watch?v=abc123",
        "browser_dom": {"url": "https://www.youtube.com/watch?v=abc123", "title": "Test", "videos": [{"paused": False, "currentTime": 12, "duration": 887}]},
        "capture_mode": "window",
        "installed_apps": ["Google Chrome"],
        "ui_elements": [],
        "ocr_elements": [],
    }
    full_prompt = brain._build_user_prompt("暂停播放", 1, [], screen_yt)
    assert "Active URL: https://www.youtube.com/watch?v=abc123" in full_prompt, full_prompt
    assert "Browser DOM: video[0]: paused=false time=12s/887s" in full_prompt, full_prompt
    inc_prompt = brain._build_incremental_step_prompt(2, [], screen_yt)
    assert "Active URL: https://www.youtube.com/watch?v=abc123" in inc_prompt, inc_prompt
    assert "Browser DOM: video[0]: paused=false time=12s/887s" in inc_prompt, inc_prompt

    # _try_fast_route uses active_url first, then generalized win_title sites
    fr_yt = brain._try_fast_route("搜索特朗普", 1, [], {"installed_apps": ["Google Chrome"], "frontmost_app": "Google Chrome", "window_title": "Google Chrome", "active_url": "https://www.youtube.com/"})
    assert fr_yt is not None and "youtube.com/results" in fr_yt["url"], fr_yt
    fr_gh = brain._try_fast_route("搜索 fastapi", 1, [], {"installed_apps": ["Google Chrome"], "frontmost_app": "Google Chrome", "window_title": "GitHub - Trending", "active_url": ""})
    assert fr_gh is not None and fr_gh["url"] == "https://github.com/search?q=fastapi", fr_gh

    # 2) Live orchestrator verification: Step 1 `wait` must NOT terminate as "无需额外操作"; must continue to Step 2
    img = Image.new("RGB", (640, 360), color=(40, 40, 40))
    img_path = "/tmp/test_step1_wait_frame.jpg"
    img.save(img_path, format="JPEG", quality=75)

    class MockStep1WaitVLLMHandler(BaseHTTPRequestHandler):
        call_num = 0

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.endswith("/models"):
                body = json.dumps({"data": [{"id": "holo4-27b"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            MockStep1WaitVLLMHandler.call_num += 1
            if MockStep1WaitVLLMHandler.call_num == 1:
                content = json.dumps({"action": "wait", "seconds": 5.0}, ensure_ascii=False)
            else:
                content = json.dumps({"action": "done", "summary": "页面加载并完成"}, ensure_ascii=False)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk1 = f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(chunk1)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockStep1WaitVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["SKYDIVE_FAST_GROUND"] = "0"
    env["SKYDIVE_SKILL_CACHE"] = "0"
    env["SKYDIVE_HEADLESS_WEB"] = "0"

    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "orchestrator.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get("http://127.0.0.1:18762/status", timeout=1.5).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("orchestrator failed to start for test_o_step1_wait_and_vlm_browser_context")

        async def _run_wait_test() -> None:
            host_ready = asyncio.Event()
            executed_acts: list[dict[str, Any]] = []

            async def mock_host() -> None:
                async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["TestApp"]}))
                    host_ready.set()
                    while True:
                        msg = json.loads(await ws.recv())
                        mtype = msg.get("type")
                        if mtype == "observe_request":
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "observe_response",
                                        "request_id": msg["request_id"],
                                        "screenshot_path": img_path,
                                        "raw_screenshot_path": img_path,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "TestApp",
                                        "window_title": "TestWin",
                                        "installed_apps": ["TestApp"],
                                        "ui_elements": [],
                                        "ocr_elements": [],
                                    }
                                )
                            )
                        elif mtype == "execute_action":
                            executed_acts.append(msg.get("action") or {})
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "execute_result",
                                        "request_id": msg["request_id"],
                                        "result": {"ok": True, "settled": True},
                                    }
                                )
                            )

            host_task = asyncio.create_task(mock_host())
            try:
                await asyncio.wait_for(host_ready.wait(), timeout=5.0)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "等待测试页面加载完成后结束"})
                    st_done: dict[str, Any] = {}
                    for _ in range(120):
                        st_done = (await client.get("http://127.0.0.1:18762/status")).json()
                        if st_done.get("completed_history"):
                            break
                        await asyncio.sleep(0.05)
                    hist = st_done.get("completed_history") or []
                    assert hist, f"Task did not finish: {st_done}"
                    t_res = hist[0]
                    assert t_res["status"] == "completed", t_res
                    assert t_res["summary"] == "页面加载并完成", t_res
                    assert t_res["current_step"] >= 2, t_res
                    assert executed_acts and executed_acts[0]["action"] == "wait", executed_acts
                    assert executed_acts[0]["seconds"] == 1.5, f"Expected clamped wait=1.5s, got {executed_acts[0]}"
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_wait_test())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
    print("PASS: test_o_step1_wait_and_vlm_browser_context")


def test_p_async_browser_media_and_host_rpc_wiring() -> None:
    # 1) Async browser media action across Tier 1 -> Tier 2 -> Tier 3
    async def _run_async_media_cases() -> None:
        js_calls: list[tuple[str, str]] = []
        url_calls: list[tuple[str, str]] = []

        # Tier 1: DOM JS seek, pause, play
        async def _js_tier1(app: str, js: str) -> dict[str, Any]:
            js_calls.append((app, js))
            if "v.currentTime = tgt" in js:
                return {"ok": True, "result": "OK:300"}
            if "v.pause()" in js and "if (v.paused)" not in js:
                return {"ok": True, "result": "PAUSED"}
            if "v.play()" in js:
                return {"ok": True, "result": "PLAYING"}
            return {"ok": False, "error": "unexpected"}

        async def _url_unused(app: str, url: str) -> dict[str, Any]:
            url_calls.append((app, url))
            return {"ok": True, "url": url, "method": "browser_url"}

        r_seek = await execute_browser_media_action_async(
            "Google Chrome",
            "https://www.youtube.com/watch?v=abc",
            "seek",
            seconds=300,
            js_executor_async=_js_tier1,
            url_setter_async=_url_unused,
        )
        assert r_seek["ok"] is True and r_seek["method"] == "browser_dom_js" and "5:00" in r_seek["summary"], r_seek

        r_pause = await execute_browser_media_action_async(
            "Google Chrome",
            "https://www.youtube.com/watch?v=abc",
            "pause",
            js_executor_async=_js_tier1,
            url_setter_async=_url_unused,
        )
        assert r_pause["ok"] is True and r_pause["method"] == "browser_dom_js" and r_pause["state"] == "paused", r_pause

        r_play = await execute_browser_media_action_async(
            "Google Chrome",
            "https://www.youtube.com/watch?v=abc",
            "play",
            js_executor_async=_js_tier1,
            url_setter_async=_url_unused,
        )
        assert r_play["ok"] is True and r_play["method"] == "browser_dom_js" and r_play["state"] == "playing", r_play
        assert len(js_calls) == 3 and len(url_calls) == 0

        # Tier 2: JS disabled -> YouTube URL seek & YouTube 'k' hotkey
        async def _js_disabled(app: str, js: str) -> dict[str, Any]:
            return {"ok": False, "js_disabled": True, "error": "js_disabled_cached"}

        async def _url_ok(app: str, url: str) -> dict[str, Any]:
            url_calls.append((app, url))
            return {"ok": True, "url": url, "method": "browser_url"}

        r_t2_seek = await execute_browser_media_action_async(
            "Google Chrome",
            "https://www.youtube.com/watch?v=abc",
            "seek",
            seconds=300,
            js_executor_async=_js_disabled,
            url_setter_async=_url_ok,
        )
        assert r_t2_seek["ok"] is True and r_t2_seek["method"] == "browser_url_seek", r_t2_seek
        assert r_t2_seek["url"] == "https://www.youtube.com/watch?v=abc&t=300s", r_t2_seek
        assert r_t2_seek["needs_reload_settle"] is True
        assert url_calls == [("Google Chrome", "https://www.youtube.com/watch?v=abc&t=300s")]

        r_t2_pause = await execute_browser_media_action_async(
            "Google Chrome",
            "https://www.youtube.com/watch?v=abc",
            "pause",
            js_executor_async=_js_disabled,
            url_setter_async=_url_ok,
        )
        assert r_t2_pause["ok"] is True and r_t2_pause["method"] == "browser_hotkey_fallback", r_t2_pause
        assert r_t2_pause["hotkey"] == ["k"], r_t2_pause

        # Tier 3: non-watch / unsupported URL falls back to VLM
        r_t3_seek = await execute_browser_media_action_async(
            "Google Chrome",
            "https://www.youtube.com/results?search_query=test",
            "seek",
            seconds=300,
            js_executor_async=_js_disabled,
            url_setter_async=_url_ok,
        )
        assert r_t3_seek["ok"] is False and r_t3_seek["fallback_vlm"] is True, r_t3_seek

        r_t3_pause = await execute_browser_media_action_async(
            "Google Chrome",
            "https://example.com/player",
            "pause",
            js_executor_async=_js_disabled,
            url_setter_async=_url_ok,
        )
        assert r_t3_pause["ok"] is False and r_t3_pause["fallback_vlm"] is True and r_t3_pause["hotkey"] == ["space"], r_t3_pause

    asyncio.run(_run_async_media_cases())

    # 2) Orchestrator WebSocket capabilities from "hello", "browser_control_result", and disconnect cleanup
    orch_state.host_capabilities.clear()
    orch_state.pending_requests.clear()
    client = TestClient(orch_app)
    with client.websocket_connect("/host") as ws:
        init_msg = ws.receive_json()
        assert init_msg["type"] == "hud_state", init_msg

        ws.send_json({
            "type": "hello",
            "installed_apps": ["Google Chrome", "Safari"],
            "capabilities": ["browser_control"],
        })
        hello_hud = ws.receive_json()
        assert hello_hud["type"] == "hud_state", hello_hud
        assert "browser_control" in orch_state.host_capabilities, orch_state.host_capabilities

        loop = ws.portal.call(asyncio.get_running_loop)
        fut = loop.create_future()
        req_id = "test-bc-rpc-1"
        orch_state.pending_requests[req_id] = fut
        try:
            ws.send_json({
                "type": "browser_control_result",
                "request_id": req_id,
                "result": {"ok": True, "url": "https://www.youtube.com/watch?v=abc", "pid": 1234},
            })
            # Synchronize via a follow-up set_mode round-trip before inspecting fut
            ws.send_json({"type": "set_mode"})
            sync_hud = ws.receive_json()
            assert sync_hud["type"] == "hud_state", sync_hud
            assert fut.done(), "Expected browser_control_result to resolve pending_requests future"
            resolved = fut.result()
            assert resolved["result"]["ok"] is True and resolved["result"]["url"] == "https://www.youtube.com/watch?v=abc"
        finally:
            orch_state.pending_requests.pop(req_id, None)

    assert len(orch_state.host_capabilities) == 0, f"Expected host_capabilities cleared on disconnect, got {orch_state.host_capabilities}"
    print("PASS: test_p_async_browser_media_and_host_rpc_wiring")


def test_q_generic_link_href_and_site_home_preflight() -> None:
    # 1) VLMBrain._format_ui_elements renders compact hrefs and omits -> when absent
    formatted = VLMBrain._format_ui_elements([
        {
            "id": 42,
            "role": "link",
            "text": "重磅：习近平刚走特朗普就...",
            "x": 540,
            "y": 415,
            "href": "/watch?v=NNYKbNUXZPA",
        },
        {
            "id": 38,
            "role": "link",
            "text": "Donald J Trump",
            "x": 480,
            "y": 290,
            "href": "/@DonaldJTrumpforPresident",
        },
        {
            "id": 5,
            "role": "button",
            "text": "Search",
            "x": 700,
            "y": 72,
        },
        {
            "id": 6,
            "role": "link",
            "text": "Empty Href",
            "x": 200,
            "y": 300,
            "href": "",
        },
    ])
    lines = formatted.splitlines()
    assert len(lines) == 4, lines
    assert lines[0].endswith("@(540,415) -> /watch?v=NNYKbNUXZPA"), lines[0]
    assert lines[1].endswith("@(480,290) -> /@DonaldJTrumpforPresident"), lines[1]
    assert "->" not in lines[2], lines[2]
    assert "->" not in lines[3], lines[3]

    # 2) try_zero_observe_preflight standalone site_home_url & empty installed_apps guard
    pf_yt = try_zero_observe_preflight("打开 YouTube", ["Google Chrome"])
    assert pf_yt is not None and pf_yt[1] == "zero_obs_launch", pf_yt
    assert pf_yt[0][0] == {"action": "open_url", "url": "https://www.youtube.com"}, pf_yt

    pf_yt_empty = try_zero_observe_preflight("打开 YouTube", [])
    assert pf_yt_empty is not None and pf_yt_empty[1] == "zero_obs_launch", pf_yt_empty
    assert pf_yt_empty[0][0] == {"action": "open_url", "url": "https://www.youtube.com"}, pf_yt_empty

    assert try_zero_observe_preflight("打开 Antigravity", []) is None
    print("PASS: test_q_generic_link_href_and_site_home_preflight")


def test_r_voice_engine_switch_scroll_until_and_traces() -> None:
    import orchestrator
    from fastapi.testclient import TestClient

    # 1) normalize_voice_engine
    assert orchestrator.normalize_voice_engine("vokie") == "vokie"
    assert orchestrator.normalize_voice_engine("local") == "local_duplex"
    assert orchestrator.normalize_voice_engine("local_duplex") == "local_duplex"
    assert orchestrator.normalize_voice_engine("apple") == "local_duplex"
    assert orchestrator.normalize_voice_engine(None) == "vokie"

    # 2) scroll_until formatting & stale observation collapsing in VLMBrain._format_progress_log
    hist = [
        {
            "step": 1,
            "action": {"action": "click_id", "id": 10},
            "ui_elements": [{"id": 10, "text": "旧步骤按钮"}],
            "result": {"ok": True},
        },
        {
            "step": 2,
            "action": {"action": "scroll_until", "query": "第10集", "direction": "down"},
            "ui_elements": [],
            "result": {"ok": True, "detail": "scroll_until found '第10集' as #22 after 2 scroll(s)"},
        },
        {
            "step": 3,
            "action": {"action": "click_id", "id": 22},
            "ui_elements": [{"id": 22, "text": "第10集"}],
            "result": {"ok": True},
        },
    ]
    log = VLMBrain._format_progress_log(hist)
    assert 'scroll_until "第10集" (down)' in log, log
    assert '"第10集"' in log, log
    # Step 1 (>2 turns behind last) is collapsed without looking up verbose ui_elements
    assert "旧步骤按钮" not in log, log

    # 3) /mode switches voice_engine, /status & /traces reflect it
    prev_engine = orchestrator.state.voice_engine
    try:
        client = TestClient(orchestrator.app)
        resp = client.post("/mode", json={"voice_engine": "local_duplex"})
        assert resp.status_code == 200 and resp.json()["voice_engine"] == "local_duplex", resp.text
        st = client.get("/status").json()
        assert st["voice_engine"] == "local_duplex", st
        tr = client.get("/traces?limit=10").json()
        assert tr["voice_engine"] == "local_duplex"
        assert any(e.get("stage") == "voice_engine_switch" for e in tr["events"]), tr
        resp2 = client.post("/mode", json={"voice_engine": "vokie"})
        assert resp2.status_code == 200 and resp2.json()["voice_engine"] == "vokie"
    finally:
        orchestrator.state.voice_engine = prev_engine

    print("PASS: test_r_voice_engine_switch_scroll_until_and_traces")


if __name__ == "__main__":
    test_a_voice_filter()
    test_b_steering()
    test_c_prefix_extractor()
    test_d_stateless_builder()
    test_e_extract_memo()
    test_f_recent_identical_actions()
    test_g_site_preflight()
    test_h_integration_15_steps()
    test_i_site_search_and_app_alias()
    test_j_planner_slots_and_verbatim_guard()
    test_k_freefall_streaming_and_app_promotion()
    test_l_generic_prompt_and_batch_barrier()
    test_m_browser_bridge_and_site_search()
    test_n_browser_media_tiers()
    test_o_step1_wait_and_vlm_browser_context()
    test_p_async_browser_media_and_host_rpc_wiring()
    test_q_generic_link_href_and_site_home_preflight()
    test_r_voice_engine_switch_scroll_until_and_traces()
    print("ALL LONG HORIZON TESTS PASSED")
