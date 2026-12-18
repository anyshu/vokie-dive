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
    _recent_identical_actions,
    classify_utterance_regime,
    is_actionable_voice_command,
    is_midflight_steering_command,
)
from turbo_engine import try_zero_observe_preflight  # noqa: E402
from vlm_brain import VLMBrain  # noqa: E402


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


if __name__ == "__main__":
    test_a_voice_filter()
    test_b_steering()
    test_c_prefix_extractor()
    test_d_stateless_builder()
    test_e_extract_memo()
    test_f_recent_identical_actions()
    test_g_site_preflight()
    test_h_integration_15_steps()
    print("ALL LONG HORIZON TESTS PASSED")
