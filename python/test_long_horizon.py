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

import httpx
from PIL import Image
import websockets

ROOT_DIR = Path(__file__).resolve().parent.parent
PY_DIR = ROOT_DIR / "python"
if str(PY_DIR) not in sys.path:
    sys.path.insert(0, str(PY_DIR))

from continuous_stream import extract_closed_executable_prefix  # noqa: E402
from orchestrator import (  # noqa: E402
    _is_same_ineffective_target,
    _recent_identical_actions,
    _should_abort_batch_after_click,
    classify_utterance_regime,
    is_actionable_voice_command,
    is_midflight_steering_command,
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
    print("ALL LONG HORIZON TESTS PASSED")
