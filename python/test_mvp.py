import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import websockets
from PIL import Image, ImageDraw

ROOT_DIR = Path(__file__).resolve().parent.parent
PY_DIR = ROOT_DIR / "python"
HOST_BIN = ROOT_DIR / "macos-host" / ".build" / "release" / "SkydiveHost"

sys.path.insert(0, str(PY_DIR))


def test_1_swift_self_test() -> None:
    print("\n=== Test 1: SkydiveHost --self-test (Speech + SoM + Window Coords) ===")
    res = subprocess.run([str(HOST_BIN), "--self-test"], capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    assert data["speechTranscriberAvailable"] is True, "SpeechTranscriber not available"
    assert data.get("asrBackend") == "vokie-realtime-quic-opus", "Expected vokie-realtime-quic-opus ASR backend"
    assert data.get("vokieOpusAvailable") is True, "AudioToolbox Opus encoder unavailable"
    assert data.get("vokieAsrProtocolPassed") is True, "Vokie QUIC+Opus / VOPU / UtteranceSlicer self-test failed"
    assert data["syntheticSoMPassed"] is True, "Synthetic SoM test failed"
    assert data["windowCoordMappingPassed"] is True, "Window coordinate mapping test failed"
    assert data.get("multiChannelDownmixPassed") is True, "7-ch VPIO mono downmix test failed"
    assert data.get("audioDeviceEnumerationPassed") is True, "Audio input device enumeration failed"
    assert data.get("audioEngineBootPassed") is True, "AudioEngine boot check failed"
    assert data.get("micSwitchPipelinePassed") is True, "Mic-switch SpeechAnalyzer rebuild test failed"
    assert data.get("trueStopStartPassed") is True, "True-Stop / Resume verification failed"
    assert Path(data["somDebugImagePath"]).exists(), "SoM debug image missing"
    print("PASS: Test 1")


async def _run_jev_streaming_test(wav_path: str) -> list[dict]:
    async with websockets.connect("ws://127.0.0.1:18761/stream", max_size=4 * 1024 * 1024) as ws:
        vad_probs: list[float] = []
        turn_evals: list[dict] = []

        async def receiver() -> None:
            try:
                async for raw in ws:
                    evt = json.loads(raw)
                    if evt.get("event") == "vad":
                        vad_probs.append(float(evt["speech_prob"]))
                    elif evt.get("event") == "turn_eval":
                        turn_evals.append(evt)
            except websockets.ConnectionClosed:
                pass

        recv_task = asyncio.create_task(receiver())

        with wave.open(wav_path, "rb") as wf:
            assert (wf.getnchannels(), wf.getframerate(), wf.getsampwidth()) == (1, 16000, 2)
            while True:
                chunk = wf.readframes(2560)  # 160 ms
                if not chunk:
                    break
                if len(chunk) < 5120:
                    chunk = chunk + b"\x00" * (5120 - len(chunk))
                await ws.send(chunk)
                await asyncio.sleep(0.015)

        # Send 1.28s trailing silence (8 x 160ms)
        silence = b"\x00" * 5120
        for _ in range(8):
            await ws.send(silence)
            await asyncio.sleep(0.015)

        await ws.send(json.dumps({"type": "finish"}))
        await asyncio.sleep(1.0)
        await ws.close()
        await recv_task

        print(f"Jev VAD steps: {len(vad_probs)}, max_prob={max(vad_probs):.4f}, min_prob={min(vad_probs):.4f}")
        print(f"Jev turn_evals: {turn_evals}")
        assert len(vad_probs) >= 8, "Too few VAD steps"
        assert max(vad_probs) > 0.50, f"Expected speech detection > 0.50, got {max(vad_probs)}"
        assert min(vad_probs) < 0.45, f"Expected silence < 0.45, got {min(vad_probs)}"
        assert any(t.get("turn_complete") is True for t in turn_evals), "Expected turn_complete=True"
        return turn_evals


def test_2_jev_worker() -> None:
    print("\n=== Test 2: jev_worker.py 160ms Streaming VAD, Turn Completion & Speaker Verification ===")
    aiff_path = "/tmp/jev_test_speech.aiff"
    wav_path = "/tmp/jev_test_speech.wav"
    ref_aiff = "/tmp/jev_ref_owner.aiff"
    ref_wav = "/tmp/jev_ref_owner.wav"
    other_aiff = "/tmp/jev_other_spk.aiff"
    other_wav = "/tmp/jev_other_spk.wav"

    for voice, txt, ap, wp in [
        ("Tingting", "打开网易云音乐播放刘德华的歌", aiff_path, wav_path),
        ("Tingting", "你好我是电脑的主人请只听我的语音指令", ref_aiff, ref_wav),
        ("Daniel", "Could you please open the browser and check the weather", other_aiff, other_wav),
    ]:
        subprocess.run(["/usr/bin/say", "-v", voice, "-o", ap, txt], check=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", ap, "-ac", "1", "-ar", "16000", wp], check=True)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "jev_worker.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 90
        while time.time() < deadline:
            try:
                r = httpx.get("http://127.0.0.1:18761/health", timeout=2.0)
                if r.status_code == 200 and r.json().get("status") == "ok":
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("jev_worker failed to become healthy")

        # 2A: Base streaming VAD + turn completion
        httpx.delete("http://127.0.0.1:18761/voiceprint", timeout=5.0)
        asyncio.run(_run_jev_streaming_test(wav_path))

        # 2B: Owner voiceprint verification
        r_en = httpx.post("http://127.0.0.1:18761/voiceprint/enroll_wav", json={"audio_path": ref_wav}, timeout=10.0)
        assert r_en.status_code == 200 and r_en.json()["enrolled"] is True

        owner_evals = [e for e in asyncio.run(_run_jev_streaming_test(wav_path)) if e.get("turn_complete")]
        other_evals = [e for e in asyncio.run(_run_jev_streaming_test(other_wav)) if e.get("turn_complete")]
        print("Owner speaker check:", owner_evals[-1])
        print("Other speaker check:", other_evals[-1])
        assert owner_evals[-1]["speaker_verified"] is True and owner_evals[-1]["speaker_prob"] > 0.85
        assert other_evals[-1]["speaker_verified"] is False and other_evals[-1]["speaker_prob"] < 0.35

        r_del = httpx.delete("http://127.0.0.1:18761/voiceprint", timeout=5.0)
        assert r_del.status_code == 200 and r_del.json()["enrolled"] is False
        print("PASS: Test 2")
    finally:
        httpx.delete("http://127.0.0.1:18761/voiceprint", timeout=2.0) if False else None
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        for p in (aiff_path, wav_path, ref_aiff, ref_wav, other_aiff, other_wav):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_3_vlm_brain() -> None:
    print("\n=== Test 3: vlm_brain.py (SoM + Remote RTX 5090 vLLM Mock + Local MLX) ===")
    from orchestrator import is_actionable_voice_command
    from vlm_brain import VLMBrain

    # Voice command filter checks
    bad1 = is_actionable_voice_command("哈喽哈喽打开", ["Antigravity", "Google Chrome"])
    bad2 = is_actionable_voice_command("于涛是不是白天在家宅晚上对啊", ["Antigravity", "Google Chrome"])
    good1 = is_actionable_voice_command("打开 Antigravity 并输入你好世界", ["Antigravity", "Google Chrome"])
    good2 = is_actionable_voice_command("打开网页查找今天天气", ["Antigravity", "Google Chrome"])
    good3 = is_actionable_voice_command("打开网易播放刘德华的歌曲", ["Antigravity", "Google Chrome"])
    assert not bad1[0] and not bad2[0], "Expected chatter/incomplete utterances rejected"
    assert good1[0] and good2[0] and good3[0], "Expected valid commands accepted"

    img_path = "/tmp/skydive_som_self_test.jpg"
    if not Path(img_path).exists():
        img = Image.new("RGB", (768, 432), color=(245, 246, 250))
        img.save(img_path, quality=75)

    # 3A: Test external vLLM backend (auto /v1/models discovery + SoM ui_elements payload)
    captured_requests: list[dict] = []

    class MockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path.endswith("/models"):
                body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured_requests.append(json.loads(raw))
            resp = {
                "id": "chatcmpl-mock",
                "choices": [
                    {"message": {"role": "assistant", "content": '{"action":"type_text","id":12,"text":"你好世界","submit":true}'}}
                ],
            }
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockVLLMHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    old_env = {k: os.environ.get(k) for k in ("SKYDIVE_VLM_BACKEND", "SKYDIVE_VLM_URL", "SKYDIVE_VLM_MODEL")}
    try:
        os.environ["SKYDIVE_VLM_BACKEND"] = "vllm"
        os.environ["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{port}/v1"
        os.environ["SKYDIVE_VLM_MODEL"] = "auto"

        remote_brain = VLMBrain()
        assert remote_brain.is_remote is True
        remote_brain.ensure_loaded()  # should be no-op

        front_screen = {
            "frontmost_app": "Antigravity",
            "window_title": "Antigravity",
            "capture_mode": "window",
            "installed_apps": ["Antigravity", "Google Chrome", "Safari"],
            "ui_elements": [
                {"id": 12, "source": "ax", "role": "input", "text": "Ask anything...", "x": 380, "y": 810, "w": 300, "h": 60},
            ],
        }
        session_ctx = {
            "recent_tasks": [
                {"instruction": "查一下今天上海天气", "frontmost_app": "Google Chrome", "summary": "上海晴 22度"}
            ],
            "scratchpad": "上海晴 22度",
        }
        act_remote = remote_brain.decide_next_action(
            "把刚才查到的天气写进 Antigravity",
            2,
            [{"step": 1, "action": {"action": "open_app", "name": "Antigravity"}, "result": {"ok": True}}],
            img_path,
            front_screen,
            session_context=session_ctx,
        )
        print("Remote vLLM mock result:", json.dumps(act_remote, ensure_ascii=False))
        assert act_remote == {"action": "type_text", "id": 12, "text": "你好世界", "submit": True}
        assert len(captured_requests) == 1
        assert captured_requests[0]["model"] == "holo4-27b", "Expected auto-discovered holo4-27b"
        user_parts = captured_requests[0]["messages"][1]["content"]
        assert any(p.get("type") == "image_url" for p in user_parts), "Expected base64 image_url in vLLM request"
        assert '[12] input "Ask anything..."' in user_parts[0]["text"], "Expected SoM ui_elements in prompt"
        assert "上海晴 22度" in user_parts[0]["text"], "Expected Scratchpad / Session Memory in prompt"
    finally:
        server.shutdown()
        server.server_close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # 3B: Test local MLX fallback & fast router
    brain = VLMBrain()
    brain.ensure_loaded()
    screen_info = {
        "frontmost_app": "Finder",
        "window_title": "Desktop",
        "capture_mode": "display",
        "installed_apps": ["Antigravity", "Google Chrome", "Safari", "Calculator"],
        "ui_elements": [
            {"id": 1, "source": "ocr", "role": "text", "text": "Finder", "x": 40, "y": 25, "w": 40, "h": 18},
        ],
    }

    t0 = time.monotonic()
    act1 = brain.decide_next_action("打开 Antigravity 并输入你好世界", 1, [], img_path, screen_info)
    dt1 = time.monotonic() - t0
    print(f"Fast-routed Action 1 ({dt1:.4f}s):", json.dumps(act1, ensure_ascii=False))
    assert dt1 < 0.05 and act1.get("action") == "open_app"

    t1 = time.monotonic()
    act2 = brain.decide_next_action("打开网易播放刘德华的歌曲", 1, [], img_path, screen_info)
    dt2 = time.monotonic() - t1
    print(f"Fast-routed Action 2 ({dt2:.4f}s):", json.dumps(act2, ensure_ascii=False))
    assert dt2 < 0.05 and act2.get("action") == "open_url" and "music.163.com" in act2.get("url", "")

    t2 = time.monotonic()
    act_vlm = brain.decide_next_action(
        "打开 Antigravity 并输入你好世界",
        2,
        [{"step": 1, "action": {"action": "open_app", "name": "Antigravity"}, "result": {"ok": True}}],
        img_path,
        front_screen,
    )
    dt_vlm = time.monotonic() - t2
    print(f"Local MLX fallback step ({dt_vlm:.2f}s):", json.dumps(act_vlm, ensure_ascii=False))
    assert "action" in act_vlm
    assert dt_vlm < 6.0, f"Expected MLX VLM step <6.0s, got {dt_vlm:.2f}s"
    print("PASS: Test 3")


async def _run_orchestrator_queue_and_stop_test() -> None:
    dummy_img = "/tmp/skydive_orch_test.jpg"
    Image.new("RGB", (640, 360), color=(240, 240, 240)).save(dummy_img)

    stop_trigger = asyncio.Event()

    async def mock_host() -> None:
        async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
            await ws.send(json.dumps({"type": "hello", "installed_apps": ["Antigravity", "Google Chrome", "Safari"]}))

            async def reader() -> None:
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "observe_request":
                        await asyncio.sleep(0.25)
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "observe_response",
                                    "request_id": msg["request_id"],
                                    "screenshot_path": dummy_img,
                                    "raw_screenshot_path": dummy_img,
                                    "frontmost_app": "Finder",
                                    "window_title": "Desktop",
                                    "installed_apps": ["Antigravity", "Google Chrome", "Safari"],
                                    "ui_elements": [
                                        {"id": 5, "source": "ax", "role": "button", "text": "确认删除", "x": 500, "y": 500, "w": 80, "h": 30},
                                    ],
                                    "ocr_elements": [],
                                }
                            )
                        )
                    elif mtype == "execute_action":
                        await asyncio.sleep(0.25)
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "execute_result",
                                    "request_id": msg["request_id"],
                                    "result": {"ok": True, "settled": True},
                                }
                            )
                        )

            async def stopper() -> None:
                await stop_trigger.wait()
                await ws.send(json.dumps({"type": "asr", "text": "停下", "is_final": True}))

            await asyncio.gather(reader(), stopper())

    host_task = asyncio.create_task(mock_host())
    try:
        await asyncio.sleep(0.4)
        async with httpx.AsyncClient(timeout=10.0) as client:
            r1 = await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "打开 Antigravity 并输入你好世界"})
            r2 = await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "打开网页查找今天天气"})
            assert r1.status_code == 200 and r2.status_code == 200

            await asyncio.sleep(0.15)
            st = (await client.get("http://127.0.0.1:18762/status")).json()
            print("Status while running Task #1:", json.dumps({
                "running": st["running_task"]["instruction"] if st["running_task"] else None,
                "queued": [q["instruction"] for q in st["queued_tasks"]],
            }, ensure_ascii=False))
            assert st["running_task"] is not None, "Expected Task #1 running"
            assert len(st["queued_tasks"]) >= 1, "Expected Task #2 queued concurrently"

            # Trigger stop via the connected host's voice ASR ("停下")
            stop_trigger.set()
            await asyncio.sleep(0.8)

            st_after = (await client.get("http://127.0.0.1:18762/status")).json()
            hist = st_after["completed_history"]
            print("Completed history after stop:", json.dumps(hist, ensure_ascii=False))
            assert any(h["status"] == "cancelled" for h in hist), "Expected Task #1 to be cancelled by voice stop"
            await client.post("http://127.0.0.1:18762/stop", json={"clear_queue": True})
            await asyncio.sleep(0.5)

            # Test 4B: Safety Confirmation Gate on high-risk element ("确认删除")
            await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "清理测试项"})
            pending = None
            for _ in range(30):
                st_conf = (await client.get("http://127.0.0.1:18762/status")).json()
                if st_conf.get("pending_confirmation"):
                    pending = st_conf["pending_confirmation"]
                    break
                await asyncio.sleep(0.15)
            print("Pending confirmation:", pending)
            assert pending is not None and "确认删除" in pending["description"], "Expected safety gate prompt"

            # Reject via /confirm {"approve": false}
            rc = await client.post("http://127.0.0.1:18762/confirm", json={"approve": False})
            assert rc.status_code == 200 and rc.json()["approved"] is False
            await asyncio.sleep(0.4)
            st_final = (await client.get("http://127.0.0.1:18762/status")).json()
            assert any(
                h["instruction"] == "清理测试项" and h["status"] == "cancelled"
                for h in st_final["completed_history"]
            ), "Expected rejected high-risk task to be cancelled"
    finally:
        host_task.cancel()
        try:
            await host_task
        except asyncio.CancelledError:
            pass
        try:
            os.unlink(dummy_img)
        except OSError:
            pass


def test_4_orchestrator_queue_and_stop() -> None:
    print("\n=== Test 4: orchestrator.py Frame Diff, Continuous Multi-Task Queue & Voice Stop ===")
    from orchestrator import compute_frame_diff

    img_a = "/tmp/skydive_diff_a.jpg"
    img_b = "/tmp/skydive_diff_b.jpg"
    Image.new("RGB", (320, 180), color=(240, 240, 240)).save(img_a)
    im_b = Image.new("RGB", (320, 180), color=(30, 80, 200))
    im_b.save(img_b)
    try:
        d0, arr0 = compute_frame_diff(None, img_a)
        d_same, arr1 = compute_frame_diff(arr0, img_a)
        d_changed, _ = compute_frame_diff(arr1, img_b)
        print(f"Frame diff checks: same={d_same:.5f}, changed={d_changed:.5f}")
        assert d0 is None and d_same is not None and d_same < 0.008
        assert d_changed is not None and d_changed > 0.05
    finally:
        for p in (img_a, img_b):
            try:
                os.unlink(p)
            except OSError:
                pass

    # Start local mock vLLM so Test 4 deterministically tests safety gate + queue without waiting on MLX
    class MockOrchVLLMHandler(BaseHTTPRequestHandler):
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
            user_txt = payload["messages"][1]["content"][0]["text"]
            if "清理测试项" in user_txt:
                content = '{"action":"click_id","id":5}'
            else:
                content = '{"action":"wait","seconds":1.0}'
            resp = {"id": "mock", "choices": [{"message": {"role": "assistant", "content": content}}]}
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockOrchVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "orchestrator.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 120
        while time.time() < deadline:
            try:
                r = httpx.get("http://127.0.0.1:18762/status", timeout=2.0)
                if r.status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("orchestrator failed to start")

        asyncio.run(_run_orchestrator_queue_and_stop_test())
        print("PASS: Test 4")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()


def test_5_turbo_engine_100x() -> None:
    print("\n=== Test 5: 100x Turbo Engine (AX Fast Ground, Micro-Batch Skill Replay & Speculative Prewarm) ===")
    from turbo_engine import parse_compound_lookup_and_write
    from vlm_brain import VLMBrain

    # 5A: Zero-VLM AX Fast Grounding (< 5ms) + compound lookup parser
    brain = VLMBrain()
    t0 = time.monotonic()
    actions, tag = brain.decide_next_actions(
        "点击播放",
        1,
        [],
        None,
        {
            "frontmost_app": "Google Chrome",
            "installed_apps": ["Antigravity", "Google Chrome"],
            "ui_elements": [
                {"id": 6, "source": "ocr", "role": "text", "text": "刘德华", "x": 200, "y": 300, "w": 80, "h": 24},
                {"id": 7, "source": "ax", "role": "button", "text": "播放", "x": 350, "y": 300, "w": 44, "h": 26},
            ],
        },
    )
    dt_ax = (time.monotonic() - t0) * 1000.0
    print(f"5A Zero-VLM AX ground ({dt_ax:.2f}ms, tag={tag}):", actions)
    assert tag == "ax_fast_ground" and dt_ax < 20.0
    assert actions[0]["action"] == "click_id" and actions[0]["id"] == 7

    parsed_compound = parse_compound_lookup_and_write(
        "查一下今天上海天气然后写进 Antigravity",
        ["Antigravity", "Google Chrome"],
    )
    assert parsed_compound == ("今天上海天气", "Antigravity"), f"Unexpected compound parse: {parsed_compound}"

    # 5B & 5C: Micro-batch learning -> 100x skill cache replay + speculative prewarm
    skill_path = Path("/tmp/skydive_test_skills.json")
    if skill_path.exists():
        skill_path.unlink()

    dummy_img = "/tmp/skydive_turbo_test.jpg"
    Image.new("RGB", (640, 360), color=(240, 240, 240)).save(dummy_img)

    class SlowMockVLLMHandler(BaseHTTPRequestHandler):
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
            _ = self.rfile.read(length)
            time.sleep(1.0)  # Simulate 1.0s remote VLM GPU call
            content = json.dumps(
                {
                    "actions": [
                        {"action": "type_text", "id": 12, "text": "第一次慢学习", "submit": True},
                        {"action": "done", "summary": "已通过微批次输入"},
                    ]
                },
                ensure_ascii=False,
            )
            resp = {"id": "mock", "choices": [{"message": {"role": "assistant", "content": content}}]}
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), SlowMockVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["SKYDIVE_FAST_GROUND"] = "0"  # Force Run #1 to learn via VLM micro-batch, then Run #2 replays from SkillCache
    env["SKYDIVE_SKILL_CACHE"] = "1"
    env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path)

    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "orchestrator.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    async def _run_turbo() -> None:
        observed_prewarm_open = False
        typed_texts: list[str] = []

        async def mock_host() -> None:
            nonlocal observed_prewarm_open
            async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                await ws.send(json.dumps({"type": "hello", "installed_apps": ["Antigravity", "Google Chrome"]}))
                # Store WS on outer scope via attribute
                mock_host.ws = ws  # type: ignore[attr-defined]
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "observe_request":
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "observe_response",
                                    "request_id": msg["request_id"],
                                    "screenshot_path": dummy_img,
                                    "raw_screenshot_path": dummy_img,
                                    "frontmost_app": "Antigravity",
                                    "window_title": "Antigravity",
                                    "installed_apps": ["Antigravity", "Google Chrome"],
                                    "ui_elements": [
                                        {"id": 12, "source": "ax", "role": "input", "text": "Ask anything", "x": 400, "y": 820, "w": 300, "h": 50},
                                    ],
                                    "ocr_elements": [],
                                }
                            )
                        )
                    elif mtype == "execute_action":
                        act = msg.get("action") or {}
                        if act.get("action") == "open_app" and act.get("name") == "Antigravity":
                            observed_prewarm_open = True
                        if act.get("action") == "type_text":
                            typed_texts.append(str(act.get("text", "")))
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "execute_result",
                                    "request_id": msg["request_id"],
                                    "result": {"ok": True, "settled": True},
                                }
                            )
                        )

        mock_host.ws = None  # type: ignore[attr-defined]
        host_task = asyncio.create_task(mock_host())
        try:
            for _ in range(30):
                if mock_host.ws is not None:  # type: ignore[attr-defined]
                    break
                await asyncio.sleep(0.05)

            async with httpx.AsyncClient(timeout=10.0) as client:
                # 5B Run #1: Slow VLM micro-batch (learns skill)
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "在 Antigravity 输入第一次慢学习"})
                for _ in range(40):
                    st = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st["completed_history"]) >= 1:
                        break
                    await asyncio.sleep(0.1)
                t1 = st["completed_history"][0]
                print(f"5B Run #1 (VLM learn): elapsed={t1['elapsed_ms']}ms, vlm_calls={t1['vlm_calls']}, skills={st['skill_cache_count']}")
                assert t1["vlm_calls"] == 1 and t1["elapsed_ms"] >= 950
                assert st["skill_cache_count"] >= 1

                # 5B Run #2: Instant SkillCache replay (0 VLM calls)
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "在 Antigravity 输入第二次极速回放"})
                for _ in range(30):
                    st2 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st2["completed_history"]) >= 2:
                        break
                    await asyncio.sleep(0.05)
                t2 = st2["completed_history"][1]
                print(f"5B Run #2 (SkillCache replay): elapsed={t2['elapsed_ms']}ms, vlm_calls={t2['vlm_calls']}, tags={t2['accel_tags']}")
                assert t2["vlm_calls"] == 0 and "skill_cache" in t2["accel_tags"]
                assert t2["elapsed_ms"] < 200, f"Expected replay <200ms, got {t2['elapsed_ms']}ms"
                assert "第二次极速回放" in typed_texts

                # 5C: Speculative pre-execution while user is still speaking (volatile ASR)
                await mock_host.ws.send(json.dumps({"type": "asr", "text": "打开 Antigravity 并输入", "is_final": False}))  # type: ignore[attr-defined]
                prefetched = None
                for _ in range(20):
                    st3 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if st3.get("prefetched_app"):
                        prefetched = st3["prefetched_app"]
                        break
                    await asyncio.sleep(0.05)
                print(f"5C Speculative prewarm: open_app_sent={observed_prewarm_open}, prefetched_app={prefetched}")
                assert observed_prewarm_open is True and prefetched == "Antigravity"
        finally:
            host_task.cancel()
            try:
                await host_task
            except asyncio.CancelledError:
                pass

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
            raise RuntimeError("orchestrator failed to start for Test 5")

        asyncio.run(_run_turbo())
        print("PASS: Test 5")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_6_continuous_streaming_and_hardening() -> None:
    print("\n=== Test 6: Continuous SSE Action Streaming, Instant Cancel (<400ms) & Live Steering ===")
    skill_path = Path("/tmp/skydive_test6_skills.json")
    if skill_path.exists():
        skill_path.unlink()

    dummy_img = "/tmp/skydive_stream_test.jpg"
    Image.new("RGB", (640, 360), color=(235, 235, 235)).save(dummy_img)

    sse_mode = {"mode": "stream", "hover_time": None, "stream_end_time": None}
    typed_texts: list[str] = []
    executed_actions: list[dict[str, Any]] = []

    class StreamMockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse_delta(self, text_piece: str) -> None:
            chunk = {"choices": [{"delta": {"content": text_piece}}]}
            line = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            user_txt = payload["messages"][1]["content"][0]["text"]
            mode = sse_mode["mode"]

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            if mode == "hang_cancel":
                # Simulate an 8s hanging stream to test instant async HTTP cancellation
                self._send_sse_delta('{"actions": [')
                for _ in range(40):
                    try:
                        time.sleep(0.2)
                        self._send_sse_delta(" ")
                    except (BrokenPipeError, ConnectionResetError):
                        return
                return

            if "实时变轨成功" in user_txt:
                self._send_sse_delta('{"actions": [{"action": "type_text", "id": 12, "text": "实时变轨成功", "submit": true}, {"action": "done", "summary": "实时纠偏完成"}]}')
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            if "旧内容" in user_txt:
                # Slow enough for user to steer mid-flight during hover/wait
                self._send_sse_delta('{"actions": [{"action": "hover", "id": 12, "duration_ms": 600}, ')
                time.sleep(2.2)
                try:
                    self._send_sse_delta('{"action": "type_text", "id": 12, "text": "旧内容"}, {"action": "done", "summary": "done"}]}')
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return

            # Mode 6A: True pipelined streaming (emit action 1, pause 500ms, emit actions 2 & 3)
            self._send_sse_delta('{"actions": [{"action": "hover", "id": 12}, ')
            time.sleep(0.55)
            self._send_sse_delta('{"action": "type_text", "id": 12, "text": "流式边吐边做", "submit": true}, ')
            self._send_sse_delta('{"action": "done", "summary": "流式完成"}]}')
            sse_mode["stream_end_time"] = time.monotonic()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), StreamMockVLLMHandler)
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

    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "orchestrator.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    async def _run_test6() -> None:
        host_ws_ref: dict[str, Any] = {"ws": None}

        async def mock_host() -> None:
            async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                host_ws_ref["ws"] = ws
                await ws.send(json.dumps({"type": "hello", "installed_apps": ["Antigravity", "Google Chrome"]}))
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "observe_request":
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "observe_response",
                                    "request_id": msg["request_id"],
                                    "screenshot_path": dummy_img,
                                    "raw_screenshot_path": dummy_img,
                                    "screenshot_b64": "",
                                    "stream_active": True,
                                    "frame_age_ms": 12,
                                    "frontmost_app": "Antigravity",
                                    "window_title": "Antigravity",
                                    "installed_apps": ["Antigravity", "Google Chrome"],
                                    "ui_elements": [
                                        {"id": 12, "source": "ax", "role": "input", "text": "Ask anything", "x": 400, "y": 820, "w": 300, "h": 50},
                                    ],
                                    "ocr_elements": [],
                                }
                            )
                        )
                    elif mtype == "execute_action":
                        act = msg.get("action") or {}
                        executed_actions.append(act)
                        if act.get("action") == "hover" and sse_mode["hover_time"] is None:
                            sse_mode["hover_time"] = time.monotonic()
                        if act.get("action") == "type_text":
                            typed_texts.append(str(act.get("text", "")))
                        await asyncio.sleep(0.03)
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
            for _ in range(40):
                if host_ws_ref["ws"] is not None:
                    break
                await asyncio.sleep(0.05)

            async with httpx.AsyncClient(timeout=10.0) as client:
                # 6A: Pipelined SSE streaming (action 1 executes BEFORE stream completes)
                sse_mode["mode"] = "stream"
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "在 Antigravity 演示流式边吐边做"})
                for _ in range(40):
                    st = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st["completed_history"]) >= 1:
                        break
                    await asyncio.sleep(0.08)
                t_stream = st["completed_history"][0]
                assert t_stream["status"] == "completed", f"6A failed: {t_stream}"
                assert "vlm_stream" in t_stream["accel_tags"], f"Expected vlm_stream tag, got {t_stream['accel_tags']}"
                assert "流式边吐边做" in typed_texts
                hover_t = sse_mode["hover_time"]
                end_t = sse_mode["stream_end_time"]
                assert hover_t is not None and end_t is not None
                lead_ms = (end_t - hover_t) * 1000.0
                print(f"6A SSE pipelined lead time: hover executed {lead_ms:.1f}ms BEFORE SSE stream ended!")
                assert lead_ms >= 200.0, f"Expected hover to execute >=200ms before stream end, got {lead_ms:.1f}ms"

                # 6B: Instant Async HTTP Cancellation (<400ms even while server hangs 8s)
                sse_mode["mode"] = "hang_cancel"
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "测试挂起瞬间打断"})
                await asyncio.sleep(0.20)
                t_stop0 = time.monotonic()
                await client.post("http://127.0.0.1:18762/stop", json={"clear_queue": False})
                cancelled_ok = False
                for _ in range(25):
                    st_c = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st_c["completed_history"]) >= 2 and st_c["completed_history"][1]["status"] == "cancelled":
                        cancelled_ok = True
                        break
                    await asyncio.sleep(0.02)
                cancel_ms = (time.monotonic() - t_stop0) * 1000.0
                print(f"6B Async HTTP stream cancelled in {cancel_ms:.1f}ms")
                assert cancelled_ok and cancel_ms < 450.0, f"Cancel too slow or missing: {cancel_ms:.1f}ms"

                # 6C: Mid-Flight Voice Steering (live_steer without queuing a second task)
                sse_mode["mode"] = "steer"
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "在 Antigravity 输入旧内容"})
                await asyncio.sleep(0.25)
                ws = host_ws_ref["ws"]
                await ws.send(json.dumps({"type": "asr", "text": "不对，改成输入实时变轨成功", "is_final": True}))
                # Wait for asr_final_timeout (1.2s) to commit utterance while task is still in-flight
                steered_done = False
                for _ in range(45):
                    st_s = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st_s["completed_history"]) >= 3:
                        steered_done = True
                        break
                    await asyncio.sleep(0.1)
                assert steered_done, "Steered task did not finish"
                t_steer = st_s["completed_history"][2]
                print(f"6C Mid-flight steer result: status={t_steer['status']}, tags={t_steer['accel_tags']}, queued={len(st_s['queued_tasks'])}")
                assert "live_steer" in t_steer["accel_tags"], f"Expected live_steer tag, got {t_steer['accel_tags']}"
                assert len(st_s["queued_tasks"]) == 0, "Steer should modify running task instead of queuing a second task"
                assert "实时变轨成功" in typed_texts and "旧内容" not in typed_texts
        finally:
            host_task.cancel()
            try:
                await host_task
            except asyncio.CancelledError:
                pass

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
            raise RuntimeError("orchestrator failed to start for Test 6")

        asyncio.run(_run_test6())
        print("PASS: Test 6")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_7_skydive_parity_and_self_healing() -> None:
    print("\n=== Test 7: Multi-Turn Prefix KV Cache, Visual Guard, Skill Self-Healing, Annotate & Mouse Takeover ===")
    from turbo_engine import SkillCache
    from vlm_brain import VLMBrain

    # 7A: Multi-Turn Prefix KV Cache & 2-Image Limit
    dummy_img = "/tmp/skydive_test7.jpg"
    Image.new("RGB", (640, 360), color=(220, 230, 240)).save(dummy_img)

    captured_payloads: list[dict[str, Any]] = []

    class MultiTurnMockVLLM(BaseHTTPRequestHandler):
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
            captured_payloads.append(payload)
            idx = len(captured_payloads)
            if idx < 3:
                content = json.dumps({"action": "click_id", "id": idx})
            else:
                content = json.dumps({"action": "done", "summary": "3步完成"})
            resp = {"id": f"m-{idx}", "choices": [{"message": {"role": "assistant", "content": content}}]}
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv_a = ThreadingHTTPServer(("127.0.0.1", 0), MultiTurnMockVLLM)
    port_a = srv_a.server_address[1]
    threading.Thread(target=srv_a.serve_forever, daemon=True).start()

    old_env = {k: os.environ.get(k) for k in ("SKYDIVE_VLM_BACKEND", "SKYDIVE_VLM_URL", "SKYDIVE_VLM_MODEL", "SKYDIVE_FAST_GROUND", "SKYDIVE_VLM_HISTORY_MODE")}
    try:
        os.environ["SKYDIVE_VLM_BACKEND"] = "vllm"
        os.environ["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{port_a}/v1"
        os.environ["SKYDIVE_VLM_MODEL"] = "holo4-27b"
        os.environ["SKYDIVE_FAST_GROUND"] = "0"
        os.environ["SKYDIVE_VLM_HISTORY_MODE"] = "multiturn"

        brain = VLMBrain()
        vlm_turns: list[dict[str, Any]] = []
        screen_7a = {
            "frontmost_app": "Google Chrome",
            "window_title": "Music",
            "capture_mode": "window",
            "installed_apps": ["Antigravity", "Google Chrome"],
            "ui_elements": [{"id": 1, "source": "ax", "role": "button", "text": "Play", "x": 100, "y": 200}],
        }
        hist_7a: list[dict[str, Any]] = []
        for step in (1, 2, 3):
            acts, _ = brain.decide_next_actions(
                "在网页上依次点击播放按钮",
                step,
                hist_7a,
                dummy_img,
                screen_7a,
                session_context={"vlm_turns": vlm_turns},
                skill_cache=None,
            )
            hist_7a.append({"step": step, "action": acts[0], "result": {"ok": True}})

        assert len(captured_payloads) == 3
        m1, m2, m3 = [p["messages"] for p in captured_payloads]
        assert m2[0] == m1[0] and m2[1] == m1[1], "Expected byte-identical prefix in Call #2 for vLLM prefix cache"
        assert len(m2) == 4 and len(m3) == 6
        img_count_m3 = sum(
            1
            for msg in m3
            if isinstance(msg.get("content"), list)
            for part in msg["content"]
            if isinstance(part, dict) and part.get("type") == "image_url"
        )
        assert img_count_m3 == 2, f"Expected <=2 images in Call #3, got {img_count_m3}"
        print(f"7A Multi-turn KV prefix match=True, Call#3 messages={len(m3)}, images={img_count_m3}")
    finally:
        srv_a.shutdown()
        srv_a.server_close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # 7B, 7C, 7D: Visual Guard + Poisoned SkillCache Self-Healing + Annotate + Mouse Takeover
    skill_path = Path("/tmp/skydive_test7_skills.json")
    sc = SkillCache(cache_path=skill_path)
    sc.skills["app_type:antigravity"] = {
        "app": "Antigravity",
        "role": "input",
        "text_hint": "已失效的输入框",
        "approx_x": 111,
        "approx_y": 222,
        "action_type": "type_text",
        "submit": True,
        "hits": 1,
        "updated_at": time.time(),
    }
    sc._save()

    executed_log: list[dict[str, Any]] = []
    voice_events: list[str] = []

    class ParityMockVLLM(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, txt: str) -> None:
            line = f"data: {json.dumps({'choices': [{'delta': {'content': txt}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload["messages"]
            last_text = msgs[-1]["content"][0]["text"]
            full_text = "\n".join(
                p["text"]
                for m in msgs
                if isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            if "User Task: 弹窗突变" in full_text:
                if "Current Step: 1" in last_text:
                    # Emit click #3 -> stale click #99; modal popup after #3 should guard and abort #99!
                    self._send_sse('{"actions": [{"action": "click_id", "id": 3}, {"action": "click_id", "id": 99}, {"action": "done", "summary": "done"}]}')
                else:
                    self._send_sse('{"actions": [{"action": "done", "summary": "弹窗突变后重新观察完成"}]}')
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            if "User Task: 导出按钮在哪" in full_text:
                self._send_sse('{"actions": [{"action": "annotate", "id": 12, "label": "点这里导出"}, {"action": "done", "summary": "已标出导出按钮"}]}')
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            if "User Task: 慢慢接管测试" in full_text:
                self._send_sse('{"actions": [')
                for _ in range(30):
                    try:
                        time.sleep(0.2)
                        self._send_sse(" ")
                    except (BrokenPipeError, ConnectionResetError):
                        return
                return

            # Fallback for 7C evicted SkillCache -> succeeds with id 12
            self._send_sse('{"actions": [{"action": "type_text", "id": 12, "text": "自愈输入成功", "submit": true}, {"action": "done", "summary": "自愈完成"}]}')
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    srv_b = ThreadingHTTPServer(("127.0.0.1", 0), ParityMockVLLM)
    port_b = srv_b.server_address[1]
    threading.Thread(target=srv_b.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{port_b}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["SKYDIVE_FAST_GROUND"] = "0"
    env["SKYDIVE_SKILL_CACHE"] = "1"
    env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path)

    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "orchestrator.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    async def _run_test7() -> None:
        host_ws_ref: dict[str, Any] = {"ws": None}
        step_mode = {"fail_888": True}

        async def mock_host() -> None:
            async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                host_ws_ref["ws"] = ws
                await ws.send(json.dumps({"type": "hello", "installed_apps": ["Antigravity", "Google Chrome"]}))
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "voice_say":
                        voice_events.append(str(msg.get("text", "")))
                    elif mtype == "observe_request":
                        elems = [
                            {"id": 3, "source": "ax", "role": "button", "text": "打开弹窗", "x": 200, "y": 200, "w": 80, "h": 30},
                            {"id": 12, "source": "ax", "role": "input", "text": "Ask anything", "x": 400, "y": 820, "w": 300, "h": 50},
                        ]
                        if step_mode["fail_888"]:
                            elems.insert(0, {"id": 888, "source": "ax", "role": "input", "text": "已失效的输入框", "x": 111, "y": 222, "w": 80, "h": 30})
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "observe_response",
                                    "request_id": msg["request_id"],
                                    "screenshot_path": dummy_img,
                                    "raw_screenshot_path": dummy_img,
                                    "screenshot_b64": "",
                                    "stream_active": True,
                                    "frontmost_app": "Antigravity",
                                    "window_title": "Antigravity",
                                    "installed_apps": ["Antigravity", "Google Chrome"],
                                    "ui_elements": elems,
                                    "ocr_elements": [],
                                }
                            )
                        )
                    elif mtype == "execute_action":
                        act = msg.get("action") or {}
                        executed_log.append(act)
                        if act.get("action") == "type_text" and act.get("id") == 888:
                            res = {"ok": False, "error": "UI element id 888 not found", "active_tiles": 0}
                        elif act.get("action") == "click_id" and act.get("id") == 3:
                            res = {"ok": True, "settled": True, "active_tiles": 10}
                        else:
                            res = {"ok": True, "settled": True, "active_tiles": 1}
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "execute_result",
                                    "request_id": msg["request_id"],
                                    "result": res,
                                }
                            )
                        )

        host_task = asyncio.create_task(mock_host())
        try:
            for _ in range(40):
                if host_ws_ref["ws"] is not None:
                    break
                await asyncio.sleep(0.05)

            async with httpx.AsyncClient(timeout=10.0) as client:
                # 7B: Visual Guard aborts stale click #99 after popup active_tiles=10
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "弹窗突变测试"})
                for _ in range(40):
                    st = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st["completed_history"]) >= 1:
                        break
                    await asyncio.sleep(0.06)
                t_7b = st["completed_history"][0]
                assert t_7b["status"] == "completed" and "visual_guard" in t_7b["accel_tags"], f"7B failed: {t_7b}"
                assert not any(a.get("action") == "click_id" and a.get("id") == 99 for a in executed_log), "Stale #99 should be guarded!"
                print(f"7B Visual guard aborted stale batch: tags={t_7b['accel_tags']}")

                # 7C: Poisoned SkillCache self-heals via invalidation & VLM fallback
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "在 Antigravity 输入自愈输入成功"})
                for _ in range(40):
                    st_c = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st_c["completed_history"]) >= 2:
                        break
                    await asyncio.sleep(0.06)
                t_7c = st_c["completed_history"][1]
                assert t_7c["status"] == "completed" and "skill_evicted" in t_7c["accel_tags"], f"7C failed: {t_7c}"
                assert any(a.get("action") == "type_text" and a.get("id") == 12 for a in executed_log)
                print(f"7C SkillCache self-healing succeeded: tags={t_7c['accel_tags']}")

                # 7D: Guide Annotate Mode + Human Physical Mouse Takeover
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "导出按钮在哪"})
                for _ in range(40):
                    st_d1 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st_d1["completed_history"]) >= 3:
                        break
                    await asyncio.sleep(0.06)
                t_ann = st_d1["completed_history"][2]
                assert t_ann["status"] == "completed" and any(a.get("action") == "annotate" for a in executed_log)
                assert any("导出" in v for v in voice_events), f"Expected voice backchannel for annotate, got {voice_events}"

                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "慢慢接管测试"})
                await asyncio.sleep(0.20)
                t0_take = time.monotonic()
                await host_ws_ref["ws"].send(json.dumps({"type": "emergency_stop", "reason": "human_mouse_takeover"}))
                takeover_ok = False
                for _ in range(25):
                    st_d2 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st_d2["completed_history"]) >= 4 and st_d2["completed_history"][3]["status"] == "cancelled":
                        takeover_ok = True
                        break
                    await asyncio.sleep(0.02)
                dt_take = (time.monotonic() - t0_take) * 1000.0
                t_take = st_d2["completed_history"][3]
                assert takeover_ok and "human_mouse_takeover" in t_take["summary"] and dt_take < 300.0
                print(f"7D Guide annotate + Mouse takeover cancelled in {dt_take:.1f}ms: {t_take['summary']}")
        finally:
            host_task.cancel()
            try:
                await host_task
            except asyncio.CancelledError:
                pass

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
            raise RuntimeError("orchestrator failed to start for Test 7")

        asyncio.run(_run_test7())
        print("PASS: Test 7")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        srv_b.shutdown()
        srv_b.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_8_round1_system_fast_route_and_abort() -> None:
    print("\n=== Test 8: Round 1 Blink-Style System Fast Route (<2ms, 0-VLM) & Atomic Abort Execution ===")
    from turbo_engine import fast_system_shortcut_action
    from vlm_brain import VLMBrain

    dummy_img = "/tmp/skydive_test8.jpg"
    skill_path = Path("/tmp/skydive_test8_skills.json")
    if skill_path.exists():
        skill_path.unlink()
    Image.new("RGB", (640, 360), color=(230, 235, 240)).save(dummy_img)

    vlm_counter = {"calls": 0}

    class Round1MockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, txt: str) -> None:
            line = f"data: {json.dumps({'choices': [{'delta': {'content': txt}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            vlm_counter["calls"] += 1
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload.get("messages", [])
            full_text = "\n".join(
                p["text"]
                for m in msgs
                if isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )
            if payload.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if "测试原子中断指令" in full_text:
                    self._send_sse('{"actions": [')
                    for _ in range(30):
                        try:
                            time.sleep(0.2)
                            self._send_sse(" ")
                        except (BrokenPipeError, ConnectionResetError):
                            return
                    return
                self._send_sse('{"actions": [{"action": "done", "summary": "vlm_fallback"}]}')
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            resp = {
                "id": "mock-r1",
                "choices": [{"message": {"role": "assistant", "content": '{"action":"done","summary":"vlm_fallback"}'}}],
            }
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), Round1MockVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    old_env = {k: os.environ.get(k) for k in ("SKYDIVE_VLM_BACKEND", "SKYDIVE_VLM_URL", "SKYDIVE_VLM_MODEL")}
    proc: subprocess.Popen[str] | None = None
    try:
        os.environ["SKYDIVE_VLM_BACKEND"] = "vllm"
        os.environ["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
        os.environ["SKYDIVE_VLM_MODEL"] = "holo4-27b"

        brain = VLMBrain()
        screen_stub = {
            "frontmost_app": "Google Chrome",
            "window_title": "Test",
            "capture_mode": "window",
            "installed_apps": ["Google Chrome", "Antigravity"],
            "ui_elements": [],
        }

        # 8A: 8 distinct categories via decide_next_actions & decide_next_actions_stream (< 2ms, 0 VLM)
        cases = [
            ("刷新页面", "hotkey", {"keys": ["cmd", "r"]}),
            ("新建标签页", "hotkey", {"keys": ["cmd", "t"]}),
            ("往下滚", "scroll", {"dy": -480}),
            ("暂停播放", "hotkey", {"keys": ["space"]}),
            ("调大音量", "system_volume", {"delta": 15}),
            ("回到顶部", "hotkey", {"keys": ["cmd", "up"]}),
            ("系统静音", "system_volume", {"mute": True}),
            ("全屏", "hotkey", {"keys": ["ctrl", "cmd", "f"]}),
        ]

        async def _check_stream_routes() -> None:
            for inst, exp_action, exp_fields in cases:
                t0 = time.perf_counter()
                acts, tag = brain.decide_next_actions(inst, 1, [], None, screen_stub)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                assert tag == "sys_fast_route", f"{inst} expected sys_fast_route, got {tag}"
                assert dt_ms < 2.0, f"{inst} decide_next_actions too slow: {dt_ms:.3f}ms"
                assert acts[0]["action"] == exp_action and acts[-1]["action"] == "done"
                for k, v in exp_fields.items():
                    assert acts[0].get(k) == v, f"{inst} mismatch for {k}: {acts[0]}"

                t1 = time.perf_counter()
                streamed: list[tuple[dict, str]] = []
                async for a, s_tag in brain.decide_next_actions_stream(inst, 1, [], None, screen_stub):
                    streamed.append((a, s_tag))
                dt_stream_ms = (time.perf_counter() - t1) * 1000.0
                assert dt_stream_ms < 2.0, f"{inst} stream route too slow: {dt_stream_ms:.3f}ms"
                assert len(streamed) == 2 and all(t == "sys_fast_route" for _, t in streamed)
                assert streamed[0][0]["action"] == exp_action and streamed[1][0]["action"] == "done"

        asyncio.run(_check_stream_routes())
        assert vlm_counter["calls"] == 0, f"Expected 0 VLM calls for sys_fast_route, got {vlm_counter['calls']}"
        print(f"8A Tested {len(cases)} system fast-route categories (<2ms each, VLM calls=0)")

        # 8B: Compound & Guide instructions must return None (not falsely intercepted)
        for non_fast in ("刷新后点击导出", "导出按钮在哪", "刷新页面然后关闭", "如果往下滚会怎样", "取消"):
            assert fast_system_shortcut_action(non_fast) is None, f"Should not intercept {non_fast!r}"
        for fallback_inst in ("刷新后点击导出", "导出按钮在哪"):
            _, tag_fb = brain.decide_next_actions(fallback_inst, 1, [], dummy_img, screen_stub)
            assert tag_fb == "vlm", f"Expected {fallback_inst!r} to fall through to vlm, got {tag_fb}"
        assert vlm_counter["calls"] == 2
        print("8B Compound/guide guardrails verified (not falsely intercepted)")

        # 8C: Orchestrator end-to-end sys_fast_route + /stop -> abort_execution
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PY_DIR)
        env["SKYDIVE_VLM_BACKEND"] = "vllm"
        env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
        env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
        env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path)

        proc = subprocess.Popen(
            [sys.executable, str(PY_DIR / "orchestrator.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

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
            raise RuntimeError("orchestrator failed to start for Test 8")

        async def _run_orch_test8() -> None:
            host_ws_ready = asyncio.Event()
            abort_received = asyncio.Event()
            executed_actions: list[dict] = []

            async def mock_host() -> None:
                async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["Google Chrome", "Antigravity"]}))
                    host_ws_ready.set()
                    while True:
                        raw = await ws.recv()
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "abort_execution":
                            abort_received.set()
                        elif mtype == "observe_request":
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "observe_response",
                                        "request_id": msg["request_id"],
                                        "screenshot_path": dummy_img,
                                        "raw_screenshot_path": dummy_img,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "Google Chrome",
                                        "window_title": "Test",
                                        "installed_apps": ["Google Chrome", "Antigravity"],
                                        "ui_elements": [],
                                        "ocr_elements": [],
                                    }
                                )
                            )
                        elif mtype == "execute_action":
                            act = msg.get("action") or {}
                            executed_actions.append(act)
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
                await asyncio.wait_for(host_ws_ready.wait(), timeout=5.0)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    # Run 1: sys_fast_route via orchestrator
                    vlm_before = vlm_counter["calls"]
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "调大音量"})
                    st1 = {}
                    for _ in range(40):
                        st1 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st1["completed_history"]) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    t_sys = st1["completed_history"][0]
                    assert t_sys["status"] == "completed" and t_sys["vlm_calls"] == 0
                    assert "sys_fast_route" in t_sys["accel_tags"]
                    assert vlm_counter["calls"] == vlm_before
                    assert any(a.get("action") == "system_volume" and a.get("delta") == 15 for a in executed_actions)

                    # Run 2: /stop emits abort_execution to host WS and cancels quickly
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "测试原子中断指令"})
                    await asyncio.sleep(0.20)
                    t_stop0 = time.monotonic()
                    await client.post("http://127.0.0.1:18762/stop", json={"clear_queue": False})
                    await asyncio.wait_for(abort_received.wait(), timeout=1.0)
                    cancelled_ok = False
                    for _ in range(30):
                        st2 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st2["completed_history"]) >= 2 and st2["completed_history"][1]["status"] == "cancelled":
                            cancelled_ok = True
                            break
                        await asyncio.sleep(0.02)
                    abort_ms = (time.monotonic() - t_stop0) * 1000.0
                    assert cancelled_ok and abort_ms < 450.0, f"Abort too slow or missing: {abort_ms:.1f}ms"
                    print(f"8C Orchestrator /stop sent abort_execution and cancelled in {abort_ms:.1f}ms")
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_orch_test8())
        print("PASS: Test 8")
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_9_round2_deixis_cursorless_and_multistep_skill() -> None:
    print("\n=== Test 9: Round 2 Deixis Guide->Act (<5ms, 0-VLM), Cursorless Mode & Multi-Step SkillCache Macro ===")
    from orchestrator import is_actionable_voice_command

    assert is_actionable_voice_command("帮我点一下", ["Antigravity"], has_active_annotation=True)[0] is True
    assert is_actionable_voice_command("开启", ["Antigravity"], has_recent_context=True)[0] is True
    assert is_actionable_voice_command("开启", ["Antigravity"], has_recent_context=False, has_active_annotation=False)[0] is False

    dummy_img = "/tmp/skydive_test9.jpg"
    skill_path = Path("/tmp/skydive_test9_skills.json")
    if skill_path.exists():
        skill_path.unlink()
    Image.new("RGB", (640, 360), color=(235, 240, 245)).save(dummy_img)

    vlm_counter = {"calls": 0}

    class Round2MockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, txt: str) -> None:
            line = f"data: {json.dumps({'choices': [{'delta': {'content': txt}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            vlm_counter["calls"] += 1
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload.get("messages", [])
            full_text = "\n".join(
                p["text"]
                for m in msgs
                if isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            if "User Task: 导出按钮在哪" in full_text:
                self._send_sse('{"actions": [{"action": "annotate", "id": 12, "label": "点这里导出"}, {"action": "done", "summary": "已标出导出按钮"}]}')
            elif "User Task: 双击播放刘德华" in full_text:
                self._send_sse('{"actions": [{"action": "hover", "id": 6}, {"action": "click_id", "id": 6, "count": 2}, {"action": "done", "summary": "已双击播放"}]}')
            else:
                self._send_sse('{"actions": [{"action": "done", "summary": "unexpected_vlm_fallback"}]}')
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), Round2MockVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["SKYDIVE_FAST_GROUND"] = "0"
    env["SKYDIVE_SKILL_CACHE"] = "1"
    env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path)

    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "orchestrator.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    async def _run_test9() -> None:
        host_ws_ready = asyncio.Event()
        clear_ann_received = asyncio.Event()
        executed_actions: list[dict] = []
        hud_states: list[dict] = []

        async def mock_host() -> None:
            async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                await ws.send(json.dumps({"type": "hello", "installed_apps": ["QQMusic", "Antigravity"]}))
                host_ws_ready.set()
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "clear_annotations":
                        clear_ann_received.set()
                    elif mtype == "hud_state":
                        hud_states.append(msg)
                    elif mtype == "observe_request":
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "observe_response",
                                    "request_id": msg["request_id"],
                                    "screenshot_path": dummy_img,
                                    "raw_screenshot_path": dummy_img,
                                    "screenshot_b64": "",
                                    "stream_active": True,
                                    "frontmost_app": "QQMusic",
                                    "window_title": "QQMusic",
                                    "installed_apps": ["QQMusic", "Antigravity"],
                                    "ui_elements": [
                                        {"id": 6, "source": "ax", "role": "button", "text": "刘德华 - 忘情水", "x": 300, "y": 300, "w": 220, "h": 34},
                                        {"id": 12, "source": "ax", "role": "button", "text": "导出", "x": 520, "y": 140, "w": 70, "h": 30},
                                    ],
                                    "ocr_elements": [],
                                }
                            )
                        )
                    elif mtype == "execute_action":
                        act = msg.get("action") or {}
                        executed_actions.append(act)
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "execute_result",
                                    "request_id": msg["request_id"],
                                    "result": {"ok": True, "settled": True, "active_tiles": 1},
                                }
                            )
                        )

        host_task = asyncio.create_task(mock_host())
        try:
            await asyncio.wait_for(host_ws_ready.wait(), timeout=5.0)
            async with httpx.AsyncClient(timeout=10.0) as client:
                # 9A: Guide -> Act Deixis Follow-Up
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "导出按钮在哪"})
                for _ in range(40):
                    st1 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st1["completed_history"]) >= 1:
                        break
                    await asyncio.sleep(0.05)
                assert st1["completed_history"][0]["status"] == "completed"
                assert any(a.get("action") == "annotate" and a.get("id") == 12 for a in executed_actions)

                vlm_before_deixis = vlm_counter["calls"]
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "帮我点一下"})
                await asyncio.wait_for(clear_ann_received.wait(), timeout=3.0)
                for _ in range(40):
                    st2 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st2["completed_history"]) >= 2:
                        break
                    await asyncio.sleep(0.05)
                t_deixis = st2["completed_history"][1]
                print(f"9A Deixis follow-up: elapsed={t_deixis['elapsed_ms']}ms, vlm_calls={t_deixis['vlm_calls']}, tags={t_deixis['accel_tags']}")
                assert t_deixis["status"] == "completed"
                assert t_deixis["vlm_calls"] == 0 and vlm_counter["calls"] == vlm_before_deixis
                assert "deixis_followup" in t_deixis["accel_tags"]
                assert any(a.get("action") == "click_id" and a.get("id") == 12 for a in executed_actions)

                # 9B: Enable Cursorless Mode + Multi-Step 2-Step SkillCache Macro
                r_mode = await client.post("http://127.0.0.1:18762/mode", json={"cursorless": True})
                assert r_mode.status_code == 200 and r_mode.json()["cursorless"] is True
                st_mode = (await client.get("http://127.0.0.1:18762/status")).json()
                assert st_mode["cursorless"] is True
                assert any(h.get("cursorless") is True for h in hud_states), "Expected hud_state broadcast with cursorless=True"

                # Run #1: VLM teaches 2-step macro (hover #6 -> click_id #6 count=2 -> done)
                vlm_before_macro = vlm_counter["calls"]
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "双击播放刘德华"})
                for _ in range(40):
                    st3 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st3["completed_history"]) >= 3:
                        break
                    await asyncio.sleep(0.05)
                t_macro1 = st3["completed_history"][2]
                assert t_macro1["status"] == "completed" and t_macro1["vlm_calls"] == 1
                assert vlm_counter["calls"] == vlm_before_macro + 1

                skills_resp = (await client.get("http://127.0.0.1:18762/skills")).json()
                play_skill = skills_resp["skills"].get("play_media:qqmusic:刘德华")
                print(f"9B Run #1 compiled skill: {play_skill}")
                assert play_skill is not None and len(play_skill.get("steps", [])) == 2

                # Run #2: Instant 2-step replay with 0 VLM calls + cursorless=True forwarded
                executed_before_r2 = len(executed_actions)
                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "双击播放刘德华"})
                for _ in range(40):
                    st4 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st4["completed_history"]) >= 4:
                        break
                    await asyncio.sleep(0.05)
                t_macro2 = st4["completed_history"][3]
                r2_actions = executed_actions[executed_before_r2:]
                print(f"9B Run #2 replay: elapsed={t_macro2['elapsed_ms']}ms, vlm_calls={t_macro2['vlm_calls']}, tags={t_macro2['accel_tags']}, actions={r2_actions}")
                assert t_macro2["status"] == "completed"
                assert t_macro2["vlm_calls"] == 0 and vlm_counter["calls"] == vlm_before_macro + 1
                assert "skill_cache" in t_macro2["accel_tags"]
                assert t_macro2["elapsed_ms"] < 200, f"Expected replay <200ms, got {t_macro2['elapsed_ms']}ms"
                assert any(a.get("action") == "hover" and a.get("id") == 6 for a in r2_actions)
                assert any(
                    a.get("action") == "click_id"
                    and a.get("id") == 6
                    and a.get("count") == 2
                    and a.get("cursorless") is True
                    for a in r2_actions
                ), f"Expected cursorless click_id in replay, got {r2_actions}"
        finally:
            host_task.cancel()
            try:
                await host_task
            except asyncio.CancelledError:
                pass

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
            raise RuntimeError("orchestrator failed to start for Test 9")

        asyncio.run(_run_test9())

        # 9C: Multi-step SkillCache unit checks (partial-match abort + type_text slot injection + invalidate)
        from turbo_engine import SkillCache

        sc_unit = SkillCache(cache_path=Path("/tmp/skydive_test9_unit_skills.json"))
        sc_unit.clear()
        elems_r1 = [
            {"id": 1, "source": "ax", "role": "button", "text": "输入区", "x": 100, "y": 100},
            {"id": 2, "source": "ax", "role": "input", "text": "Search...", "x": 300, "y": 100},
        ]
        saved = sc_unit.record_success(
            "在 Antigravity 输入hello",
            ["Antigravity"],
            "Antigravity",
            [
                {"step": 1, "action": {"action": "hover", "id": 1}, "result": {"ok": True}, "ui_elements": elems_r1},
                {"step": 2, "action": {"action": "type_text", "id": 2, "text": "hello", "submit": True}, "result": {"ok": True}, "ui_elements": elems_r1},
            ],
        )
        assert saved is True and len(sc_unit.skills["app_type:antigravity"]["steps"]) == 2
        # Missing step 1 element must abort replay (return None)
        missing_replay = sc_unit.try_replay(
            "在 Antigravity 输入world",
            {"installed_apps": ["Antigravity"], "frontmost_app": "Antigravity", "ui_elements": [elems_r1[1]]},
        )
        assert missing_replay is None, "Expected partial-match multi-step replay to abort"
        # Full match replays both steps and injects dynamic slots['text'] = 'world'
        full_replay = sc_unit.try_replay(
            "在 Antigravity 输入world",
            {"installed_apps": ["Antigravity"], "frontmost_app": "Antigravity", "ui_elements": elems_r1},
        )
        assert full_replay is not None and len(full_replay) == 3
        assert full_replay[0]["action"] == "hover" and full_replay[1]["action"] == "type_text" and full_replay[1]["text"] == "world"
        assert sc_unit.invalidate("在 Antigravity 输入world", ["Antigravity"], "Antigravity") is True
        assert "app_type:antigravity" not in sc_unit.skills
        sc_unit.clear()
        print("PASS: Test 9")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_10_round3_dry_run_telemetry_and_mcp() -> None:
    print("\n=== Test 10: Round 3 Dry-Run Preview & Cache Guard, Doherty /metrics, and Native MCP Stdio Server ===")
    dummy_img = "/tmp/skydive_test10.jpg"
    skill_path = Path("/tmp/skydive_test10_skills.json")
    if skill_path.exists():
        skill_path.unlink()
    Image.new("RGB", (640, 360), color=(235, 240, 245)).save(dummy_img)

    vlm_counter = {"calls": 0}

    class Round3MockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, txt: str) -> None:
            line = f"data: {json.dumps({'choices': [{'delta': {'content': txt}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            vlm_counter["calls"] += 1
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload.get("messages", [])
            full_text = "\n".join(
                p["text"]
                for m in msgs
                if isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            if "User Task: 预览点击导出" in full_text:
                self._send_sse(
                    '{"actions": ['
                    '{"action": "hover", "id": 12}, '
                    '{"action": "click_id", "id": 12}, '
                    '{"action": "click", "x": 320, "y": 220}, '
                    '{"action": "done", "summary": "dry_run_preview_done"}'
                    ']}'
                )
            elif "User Task: 单chunk五动作上限测试" in full_text:
                self._send_sse(
                    '{"actions": ['
                    '{"action": "hover", "id": 12}, '
                    '{"action": "hover", "id": 12}, '
                    '{"action": "type_text", "id": 12, "text": "batch4"}, '
                    '{"action": "done", "summary": "batch4_done"}, '
                    '{"action": "click_id", "id": 99}'
                    ']}'
                )
            else:
                self._send_sse('{"actions": [{"action": "done", "summary": "unexpected_vlm_fallback"}]}')
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), Round3MockVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["SKYDIVE_FAST_GROUND"] = "0"
    env["SKYDIVE_SKILL_CACHE"] = "1"
    env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path)

    proc = subprocess.Popen(
        [sys.executable, str(PY_DIR / "orchestrator.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    async def _run_test10() -> None:
        host_ws_ready = asyncio.Event()
        preview_boxes: list[dict] = []
        executed_actions: list[dict] = []

        async def mock_host() -> None:
            async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                await ws.send(json.dumps({"type": "hello", "installed_apps": ["Google Chrome", "Antigravity"]}))
                host_ws_ready.set()
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "preview_box":
                        preview_boxes.append(msg)
                    elif mtype == "observe_request":
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "observe_response",
                                    "request_id": msg["request_id"],
                                    "screenshot_path": dummy_img,
                                    "raw_screenshot_path": dummy_img,
                                    "screenshot_b64": "",
                                    "stream_active": True,
                                    "frontmost_app": "Google Chrome",
                                    "window_title": "Test",
                                    "installed_apps": ["Google Chrome", "Antigravity"],
                                    "ui_elements": [
                                        {"id": 12, "source": "ax", "role": "button", "text": "导出", "x": 520, "y": 140, "w": 70, "h": 30},
                                    ],
                                    "ocr_elements": [],
                                }
                            )
                        )
                    elif mtype == "execute_action":
                        act = msg.get("action") or {}
                        executed_actions.append(act)
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "execute_result",
                                    "request_id": msg["request_id"],
                                    "result": {"ok": True, "settled": True, "active_tiles": 1},
                                }
                            )
                        )

        host_task = asyncio.create_task(mock_host())
        mcp_proc: subprocess.Popen[str] | None = None
        try:
            await asyncio.wait_for(host_ws_ready.wait(), timeout=5.0)
            async with httpx.AsyncClient(timeout=10.0) as client:
                # 10A: Dry-Run Preview + No SkillCache Pollution + Doherty /metrics
                r_dry = await client.post("http://127.0.0.1:18762/mode", json={"dry_run": True})
                assert r_dry.status_code == 200 and r_dry.json()["dry_run"] is True

                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "预览点击导出"})
                st1: dict = {}
                for _ in range(40):
                    st1 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st1["completed_history"]) >= 1:
                        break
                    await asyncio.sleep(0.05)

                t_dry = st1["completed_history"][0]
                print(
                    f"10A Dry-Run task: status={t_dry['status']}, ttfa_ms={t_dry['ttfa_ms']}, "
                    f"observe_ms={t_dry['observe_ms']}, exec_ms={t_dry['exec_ms']}, tags={t_dry['accel_tags']}, "
                    f"previews={len(preview_boxes)}, executed={len(executed_actions)}"
                )
                assert t_dry["status"] == "completed"
                assert t_dry["vlm_calls"] == 1
                assert "dry_run" in t_dry["accel_tags"]
                assert t_dry["ttfa_ms"] >= 0 and t_dry["observe_ms"] >= 0 and t_dry["exec_ms"] == 0
                assert len(executed_actions) == 0, f"Expected 0 execute_action in dry_run, got {executed_actions}"
                assert len(preview_boxes) >= 3, f"Expected >=3 preview_box events, got {len(preview_boxes)}"
                assert all(p.get("color") == "cyan" and p.get("duration") == 0.9 for p in preview_boxes)
                assert any((p.get("element") or {}).get("id") == 12 for p in preview_boxes)
                assert any(
                    (p.get("element") or {}).get("source") == "dry_run"
                    and (p.get("element") or {}).get("x") == 320
                    and (p.get("element") or {}).get("y") == 220
                    for p in preview_boxes
                ), f"Expected coordinate dry_run preview box in {preview_boxes}"

                from orchestrator import _resolve_dry_run_preview_element
                sample_elems = [{"id": 12, "source": "ax", "role": "button", "text": "导出", "x": 520, "y": 140, "w": 70, "h": 30}]
                el_ct = _resolve_dry_run_preview_element("click_text", {"action": "click_text", "text": "导出"}, sample_elems)
                assert el_ct is not None and el_ct["id"] == 12
                el_tt = _resolve_dry_run_preview_element("type_text", {"action": "type_text", "text": "hi"}, sample_elems)
                assert el_tt is not None and el_tt["source"] == "dry_run" and el_tt["x"] == 500 and el_tt["y"] == 500

                skills_after_dry = (await client.get("http://127.0.0.1:18762/skills")).json()
                assert skills_after_dry["count"] == 0, f"Dry-run polluted SkillCache: {skills_after_dry}"

                # Disable dry_run and run a zero-VLM sys_fast_route task
                r_live = await client.post("http://127.0.0.1:18762/mode", json={"dry_run": False})
                assert r_live.status_code == 200 and r_live.json()["dry_run"] is False

                await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "调大音量"})
                st2: dict = {}
                for _ in range(40):
                    st2 = (await client.get("http://127.0.0.1:18762/status")).json()
                    if len(st2["completed_history"]) >= 2:
                        break
                    await asyncio.sleep(0.05)
                t_fast = st2["completed_history"][1]
                assert t_fast["status"] == "completed" and t_fast["vlm_calls"] == 0
                assert "sys_fast_route" in t_fast["accel_tags"]
                assert len(executed_actions) == 1 and executed_actions[0].get("action") == "system_volume"

                metrics_10a = (await client.get("http://127.0.0.1:18762/metrics")).json()
                print(f"10A GET /metrics: {metrics_10a}")
                assert metrics_10a["completed_count"] == 2
                assert metrics_10a["zero_vlm_count"] == 1
                assert metrics_10a["zero_vlm_ratio"] == 0.5
                for key in ("ttfa_p50_ms", "ttfa_p95_ms", "elapsed_p50_ms", "elapsed_p95_ms", "observe_p50_ms", "exec_p50_ms"):
                    assert isinstance(metrics_10a[key], int) and metrics_10a[key] >= 0
                assert metrics_10a["skill_cache_count"] == 0
                assert metrics_10a["cursorless"] is False and metrics_10a["dry_run"] is False

            # 10B: Native MCP Stdio Server Handshake & Tool Execution
            mcp_py = "/opt/homebrew/anaconda3/envs/skydive-mvp/bin/python"
            if not Path(mcp_py).exists():
                mcp_py = sys.executable
            mcp_env = os.environ.copy()
            mcp_env["SKYDIVE_ORCHESTRATOR_HTTP"] = "http://127.0.0.1:18762"
            mcp_proc = subprocess.Popen(
                [mcp_py, str(PY_DIR / "mcp_server.py")],
                env=mcp_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            assert mcp_proc.stdin is not None and mcp_proc.stdout is not None

            def mcp_rpc(req_obj: dict) -> dict | None:
                assert mcp_proc is not None and mcp_proc.stdin is not None and mcp_proc.stdout is not None
                mcp_proc.stdin.write(json.dumps(req_obj, ensure_ascii=False) + "\n")
                mcp_proc.stdin.flush()
                if "id" not in req_obj:
                    return None
                line = mcp_proc.stdout.readline()
                assert line, "MCP server closed stdout unexpectedly"
                resp = json.loads(line)
                assert resp.get("jsonrpc") == "2.0"
                assert resp.get("id") == req_obj["id"]
                assert "error" not in resp, f"Unexpected MCP JSON-RPC error: {resp}"
                return resp

            # 1. initialize
            r_init = await asyncio.to_thread(
                mcp_rpc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test10-client", "version": "1.0"},
                    },
                },
            )
            assert r_init is not None
            assert r_init["result"]["protocolVersion"] == "2024-11-05"
            assert r_init["result"]["serverInfo"]["name"] == "skydive-macos"

            # 2. notifications/initialized (no id -> no response)
            assert await asyncio.to_thread(mcp_rpc, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

            # 3. tools/list
            r_tools = await asyncio.to_thread(mcp_rpc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert r_tools is not None
            tool_names = {t["name"] for t in r_tools["result"]["tools"]}
            assert tool_names == {
                "skydive_status",
                "skydive_enqueue",
                "skydive_stop",
                "skydive_set_mode",
                "skydive_metrics",
                "skydive_observe",
                "skydive_app_notes",
            }, f"Unexpected MCP tools: {tool_names}"

            # 4. skydive_set_mode(cursorless=True, dry_run=False)
            r_mode = await asyncio.to_thread(
                mcp_rpc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "skydive_set_mode",
                        "arguments": {"cursorless": True, "dry_run": False},
                    },
                },
            )
            assert r_mode is not None and r_mode["result"]["isError"] is False, f"Unexpected mode error: {r_mode}"
            mode_data = json.loads(r_mode["result"]["content"][0]["text"])
            assert mode_data["cursorless"] is True and mode_data["dry_run"] is False

            # 5. skydive_enqueue(instruction="刷新页面", wait=True, timeout_sec=10)
            vlm_before_mcp = vlm_counter["calls"]
            r_enq = await asyncio.to_thread(
                mcp_rpc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "skydive_enqueue",
                        "arguments": {"instruction": "刷新页面", "wait": True, "timeout_sec": 10},
                    },
                },
            )
            assert r_enq is not None and r_enq["result"]["isError"] is False, f"Unexpected enqueue error: {r_enq}"
            enq_data = json.loads(r_enq["result"]["content"][0]["text"])
            mcp_task = enq_data["task"]
            print(f"10B MCP skydive_enqueue result: {mcp_task}")
            assert mcp_task["status"] == "completed"
            assert mcp_task["vlm_calls"] == 0 and vlm_counter["calls"] == vlm_before_mcp
            assert "sys_fast_route" in mcp_task["accel_tags"]

            # 6. skydive_metrics()
            r_metrics = await asyncio.to_thread(
                mcp_rpc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "skydive_metrics", "arguments": {}},
                },
            )
            assert r_metrics is not None and r_metrics["result"]["isError"] is False, f"Unexpected metrics error: {r_metrics}"
            metrics_payload = json.loads(r_metrics["result"]["content"][0]["text"])
            print(f"10B MCP skydive_metrics result: {metrics_payload}")
            assert metrics_payload["metrics"]["completed_count"] == 3
            assert metrics_payload["metrics"]["zero_vlm_count"] == 2
            assert metrics_payload["metrics"]["cursorless"] is True
            assert metrics_payload["metrics"]["dry_run"] is False
            assert metrics_payload["skills"]["count"] == 0

            mcp_proc.stdin.close()
            rc = mcp_proc.wait(timeout=5)
            assert rc == 0, f"MCP server exited with code {rc}"
        finally:
            if mcp_proc is not None and mcp_proc.poll() is None:
                mcp_proc.terminate()
                try:
                    mcp_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    mcp_proc.kill()
            host_task.cancel()
            try:
                await host_task
            except asyncio.CancelledError:
                pass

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
            raise RuntimeError("orchestrator failed to start for Test 10")

        asyncio.run(_run_test10())

        # 10C: Single-chunk SSE stream with >=4 actions must yield all 4 in order without dropping 2..4
        from vlm_brain import VLMBrain

        old_vlm_env = {k: os.environ.get(k) for k in ("SKYDIVE_VLM_BACKEND", "SKYDIVE_VLM_URL", "SKYDIVE_VLM_MODEL", "SKYDIVE_FAST_GROUND")}
        try:
            os.environ["SKYDIVE_VLM_BACKEND"] = "vllm"
            os.environ["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
            os.environ["SKYDIVE_VLM_MODEL"] = "holo4-27b"
            os.environ["SKYDIVE_FAST_GROUND"] = "0"
            test_brain = VLMBrain()

            async def _run_10c() -> list[dict]:
                out: list[dict] = []
                async for act, _tag in test_brain.decide_next_actions_stream(
                    "单chunk五动作上限测试",
                    1,
                    [],
                    dummy_img,
                    {
                        "frontmost_app": "Google Chrome",
                        "window_title": "Test",
                        "installed_apps": ["Google Chrome"],
                        "ui_elements": [{"id": 12, "source": "ax", "role": "button", "text": "导出", "x": 520, "y": 140}],
                    },
                ):
                    out.append(act)
                return out

            streamed_acts = asyncio.run(_run_10c())
            act_names = [a.get("action") for a in streamed_acts]
            print(f"10C Single-chunk >=4 actions stream result: {act_names}")
            assert act_names == ["hover", "hover", "type_text", "done"], f"Expected 4 actions in order, got {streamed_acts}"
        finally:
            for k, v in old_vlm_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        print("PASS: Test 10")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_11_round4_zero_observe_preflight_and_hot_fallback() -> None:
    print("\n=== Test 11: Round 4 Zero-Observe Pre-Flight, window_tile & 5090->MLX Hot Fallback ===")
    from turbo_engine import try_zero_observe_preflight
    from vlm_brain import VLMBrain

    apps = ["Google Chrome", "Antigravity"]
    pf_tile = try_zero_observe_preflight("窗口放左边", apps)
    assert pf_tile is not None and pf_tile[1] == "sys_fast_route"
    assert pf_tile[0][0] == {"action": "window_tile", "layout": "left_half"}
    assert try_zero_observe_preflight("窗口放右边", apps)[0][0]["layout"] == "right_half"  # type: ignore[index]
    assert try_zero_observe_preflight("最大化窗口", apps)[0][0]["layout"] == "maximize"  # type: ignore[index]
    assert try_zero_observe_preflight("窗口居中", apps)[0][0]["layout"] == "center"  # type: ignore[index]
    assert try_zero_observe_preflight("下一个标签页", apps)[0][0] == {"action": "hotkey", "keys": ["ctrl", "tab"]}  # type: ignore[index]
    assert try_zero_observe_preflight("上一个标签页", apps)[0][0] == {"action": "hotkey", "keys": ["ctrl", "shift", "tab"]}  # type: ignore[index]
    assert try_zero_observe_preflight("恢复关闭的标签页", apps)[0][0] == {"action": "hotkey", "keys": ["cmd", "shift", "t"]}  # type: ignore[index]
    pf_search = try_zero_observe_preflight("搜索量子计算", apps)
    assert pf_search is not None and pf_search[1] == "zero_obs_launch"
    assert pf_search[0][0]["action"] == "open_url" and "bing.com/search" in pf_search[0][0]["url"]
    pf_bili = try_zero_observe_preflight("打开B站搜索量子计算", apps)
    assert pf_bili is not None and pf_bili[1] == "zero_obs_launch"
    assert pf_bili[0][0]["action"] == "open_url" and "search.bilibili.com" in pf_bili[0][0]["url"]
    pf_app = try_zero_observe_preflight("打开 Antigravity", apps)
    assert pf_app is not None and pf_app[1] == "zero_obs_launch"
    assert pf_app[0][0] == {"action": "open_app", "name": "Antigravity"}
    assert try_zero_observe_preflight("打开 Antigravity 并输入你好世界", apps) is None
    assert try_zero_observe_preflight("打开 Antigravity", []) is None
    assert try_zero_observe_preflight("打开网易播放刘德华的歌曲", apps) is None
    assert try_zero_observe_preflight("搜索刚才查到的内容", apps) is None

    dummy_img = "/tmp/skydive_test11.jpg"
    skill_path = Path("/tmp/skydive_test11_skills.json")
    if skill_path.exists():
        skill_path.unlink()
    Image.new("RGB", (640, 360), color=(235, 240, 245)).save(dummy_img)

    vlm_counter = {"calls": 0}

    class Round4MockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, txt: str) -> None:
            line = f"data: {json.dumps({'choices': [{'delta': {'content': txt}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            vlm_counter["calls"] += 1
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload.get("messages", [])
            full_text = "\n".join(
                p["text"]
                for m in msgs
                if isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if "User Task: 打开 Antigravity 并输入测试" in full_text:
                self._send_sse('{"actions": [{"action": "type_text", "id": 12, "text": "测试", "submit": true}, {"action": "done", "summary": "compound_done"}]}')
            elif "User Task: 恢复远端测试" in full_text:
                self._send_sse('{"actions": [{"action": "done", "summary": "remote_recovered_ok"}]}')
            else:
                self._send_sse('{"actions": [{"action": "done", "summary": "mock_remote_ok"}]}')
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), Round4MockVLLMHandler)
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
            raise RuntimeError("orchestrator failed to start for Test 11")

        async def _run_11a() -> None:
            host_ws_ready = asyncio.Event()
            observe_requests: list[dict] = []
            executed_actions: list[dict] = []

            async def mock_host() -> None:
                async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["Google Chrome", "Antigravity"]}))
                    host_ws_ready.set()
                    while True:
                        raw = await ws.recv()
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "observe_request":
                            observe_requests.append(msg)
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "observe_response",
                                        "request_id": msg["request_id"],
                                        "screenshot_path": dummy_img,
                                        "raw_screenshot_path": dummy_img,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "Antigravity" if len(observe_requests) >= 2 else "Finder",
                                        "window_title": "Test",
                                        "installed_apps": ["Google Chrome", "Antigravity"],
                                        "ui_elements": [
                                            {"id": 12, "source": "ax", "role": "input", "text": "Ask", "x": 500, "y": 500, "w": 200, "h": 40},
                                        ],
                                        "ocr_elements": [],
                                    }
                                )
                            )
                        elif mtype == "execute_action":
                            act = msg.get("action") or {}
                            executed_actions.append(act)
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
                await asyncio.wait_for(host_ws_ready.wait(), timeout=5.0)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    # 11A-1: window_tile via zero-observe preflight
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "窗口放左边"})
                    st1: dict = {}
                    for _ in range(40):
                        st1 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st1["completed_history"]) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    t1 = st1["completed_history"][0]
                    print(f"11A-1 window_tile preflight: {t1}, obs_count={len(observe_requests)}, exec={executed_actions}")
                    assert len(observe_requests) == 0, f"Expected 0 observe_request for 窗口放左边, got {observe_requests}"
                    assert t1["status"] == "completed" and t1["observe_ms"] == 0 and t1["vlm_calls"] == 0
                    assert "zero_observe" in t1["accel_tags"] and "sys_fast_route" in t1["accel_tags"]
                    assert executed_actions[-1].get("action") == "window_tile" and executed_actions[-1].get("layout") == "left_half"

                    # 11A-2: web search via zero-observe preflight
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "搜索量子计算"})
                    st2: dict = {}
                    for _ in range(40):
                        st2 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st2["completed_history"]) >= 2:
                            break
                        await asyncio.sleep(0.05)
                    t2 = st2["completed_history"][1]
                    print(f"11A-2 search preflight: {t2}, obs_count={len(observe_requests)}, exec={executed_actions}")
                    assert len(observe_requests) == 0, f"Expected 0 observe_request for 搜索量子计算, got {observe_requests}"
                    assert t2["status"] == "completed" and t2["observe_ms"] == 0 and t2["vlm_calls"] == 0
                    assert "zero_observe" in t2["accel_tags"] and "zero_obs_launch" in t2["accel_tags"]
                    assert executed_actions[-1].get("action") == "open_url" and "bing.com/search" in executed_actions[-1].get("url", "")

                    # 11A-3: compound task must NOT skip observe_request
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "打开 Antigravity 并输入测试"})
                    st3: dict = {}
                    for _ in range(60):
                        st3 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st3["completed_history"]) >= 3:
                            break
                        await asyncio.sleep(0.05)
                    t3 = st3["completed_history"][2]
                    print(f"11A-3 compound task: {t3}, obs_count={len(observe_requests)}")
                    assert len(observe_requests) >= 1, "Compound task must trigger normal observe_request flow"
                    assert "zero_observe" not in t3["accel_tags"]
                    assert t3["status"] == "completed"
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_11a())

        # 11B: Remote 5090 -> Local MLX Hot Fallback & Recovery
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()

        old_env = {
            k: os.environ.get(k)
            for k in (
                "SKYDIVE_VLM_BACKEND",
                "SKYDIVE_VLM_URL",
                "SKYDIVE_VLM_MODEL",
                "SKYDIVE_AUTO_FALLBACK_MLX",
                "SKYDIVE_REMOTE_RETRY_SEC",
                "SKYDIVE_FAST_GROUND",
            )
        }
        try:
            os.environ["SKYDIVE_VLM_BACKEND"] = "vllm"
            os.environ["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{dead_port}/v1"
            os.environ["SKYDIVE_VLM_MODEL"] = "holo4-27b"
            os.environ["SKYDIVE_AUTO_FALLBACK_MLX"] = "1"
            os.environ["SKYDIVE_REMOTE_RETRY_SEC"] = "15.0"
            os.environ["SKYDIVE_FAST_GROUND"] = "0"

            fb_brain = VLMBrain()
            mlx_calls = {"count": 0}

            def _fake_mlx_batch(user_prompt: str, screenshot_path: str | None) -> list[dict]:
                mlx_calls["count"] += 1
                return [{"action": "done", "summary": "mlx_hot_fallback_ok"}]

            fb_brain._decide_mlx_batch = _fake_mlx_batch  # type: ignore[method-assign]
            screen_stub = {
                "frontmost_app": "Google Chrome",
                "window_title": "Test",
                "installed_apps": ["Google Chrome", "Antigravity"],
                "ui_elements": [],
            }

            async def _run_11b_step(inst: str) -> list[tuple[dict, str]]:
                out: list[tuple[dict, str]] = []
                async for act, tag in fb_brain.decide_next_actions_stream(inst, 1, [], dummy_img, screen_stub):
                    out.append((act, tag))
                return out

            out1 = asyncio.run(_run_11b_step("复杂视觉任务一"))
            print(f"11B-1 dead port fallback: {out1}, cooldown={fb_brain._remote_cooldown_until:.2f}")
            assert len(out1) == 1 and out1[0][1] == "mlx_fallback"
            assert out1[0][0].get("summary") == "mlx_hot_fallback_ok"
            assert fb_brain._remote_cooldown_until > time.monotonic()
            assert mlx_calls["count"] == 1

            out2 = asyncio.run(_run_11b_step("复杂视觉任务二"))
            print(f"11B-2 during cooldown: {out2}")
            assert len(out2) == 1 and out2[0][1] == "mlx_fallback"
            assert mlx_calls["count"] == 2

            # Recover remote endpoint and clear cooldown -> must resume vlm_stream
            os.environ["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
            fb_brain._remote_cooldown_until = 0.0
            out3 = asyncio.run(_run_11b_step("恢复远端测试"))
            print(f"11B-3 remote recovered: {out3}")
            assert len(out3) == 1 and out3[0][1] == "vlm_stream"
            assert out3[0][0].get("summary") == "remote_recovered_ok"
            assert mlx_calls["count"] == 2
            assert fb_brain._remote_cooldown_until == 0.0
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        print("PASS: Test 11")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_12_round5_context_routing_viewport_som_and_bench() -> None:
    print("\n=== Test 12: Round 5 Context Routing, 80-Elem Viewport SoM, Out-of-Bounds Heal & bench_vlm ===")
    from urllib.parse import quote
    from turbo_engine import try_zero_observe_preflight
    from vlm_brain import VLMBrain

    apps = ["Google Chrome", "Safari", "Antigravity"]
    fanren_url = f"https://search.bilibili.com/all?keyword={quote('凡人修仙传')}"
    quantum_bing = f"https://www.bing.com/search?q={quote('量子计算')}"

    # 12A: Bilibili homepage, context-aware search, clean keyword extraction & compound guard
    pf_home = try_zero_observe_preflight("打开哔哩哔哩网页", apps)
    assert pf_home is not None and pf_home[1] == "zero_obs_launch"
    assert pf_home[0][0] == {"action": "open_url", "url": "https://www.bilibili.com"}

    bili_mem = [
        {
            "instruction": "打开哔哩哔哩网页",
            "frontmost_app": "",
            "summary": "已打开哔哩哔哩首页",
            "ts": time.monotonic(),
        }
    ]
    pf_ctx = try_zero_observe_preflight("搜索《凡人修仙传》", apps, recent_memory=bili_mem)
    assert pf_ctx is not None and pf_ctx[1] == "context_site_search"
    assert pf_ctx[0][0] == {"action": "open_url", "url": fanren_url}

    pf_clean = try_zero_observe_preflight("在哔哩哔哩搜索凡人修仙传", apps)
    assert pf_clean is not None and pf_clean[1] == "zero_obs_launch"
    assert pf_clean[0][0] == {"action": "open_url", "url": fanren_url}

    compound_inst = "在哔哩哔哩搜索凡人修仙传并点击播放最新一集"
    assert try_zero_observe_preflight(compound_inst, apps) is None
    brain = VLMBrain()
    fr_step1 = brain._try_fast_route(
        compound_inst,
        1,
        [],
        {"installed_apps": apps, "frontmost_app": "Google Chrome", "window_title": ""},
    )
    assert fr_step1 == {"action": "open_url", "url": fanren_url}
    fr_step2 = brain._try_fast_route(
        compound_inst,
        2,
        [{"step": 1, "action": fr_step1, "result": {"ok": True}}],
        {"installed_apps": apps, "frontmost_app": "Google Chrome", "window_title": "Bilibili"},
    )
    assert fr_step2 is None, f"Expected Step 2 fast_route to yield to VLM, got {fr_step2}"

    pf_cold = try_zero_observe_preflight("搜索量子计算", apps, recent_memory=[])
    assert pf_cold is not None and pf_cold[1] == "zero_obs_launch"
    assert pf_cold[0][0] == {"action": "open_url", "url": quantum_bing}

    elems_80 = [
        {"id": i, "source": "ax", "role": "button", "text": f"B{i}", "x": 100, "y": 200}
        for i in range(1, 81)
    ]
    formatted_80 = brain._format_ui_elements(elems_80)
    assert "[80]" in formatted_80, "Expected _format_ui_elements default limit >= 80"

    # 12B: SkydiveHost --self-test viewportQuotaPassed
    res_host = subprocess.run([str(HOST_BIN), "--self-test"], capture_output=True, text=True, check=True)
    host_data = json.loads(res_host.stdout)
    assert host_data.get("viewportQuotaPassed") is True, f"Expected viewportQuotaPassed=True, got {host_data}"

    # 12C: bench_vlm.py --offline --json
    res_bench = subprocess.run(
        [sys.executable, str(PY_DIR / "bench_vlm.py"), "--offline", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bench.returncode == 0, f"bench_vlm offline failed ({res_bench.returncode}): {res_bench.stdout} {res_bench.stderr}"
    bench_data = json.loads(res_bench.stdout)
    print("12C bench_vlm --offline:", json.dumps({k: bench_data[k] for k in ("routing_passed", "routing_total", "viewport_quota_passed", "sse_passed", "all_passed")}))
    assert bench_data.get("all_passed") is True

    # 12D: Step-1 micro-batch [click, wait] must wait and continue to Step 2 instead of ending early
    dummy_img_12d = "/tmp/skydive_test12d.jpg"
    skill_path_12d = Path("/tmp/skydive_test12d_skills.json")
    if skill_path_12d.exists():
        skill_path_12d.unlink()
    Image.new("RGB", (640, 360), color=(240, 242, 246)).save(dummy_img_12d)

    class WaitBatchMockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, txt: str) -> None:
            line = f"data: {json.dumps({'choices': [{'delta': {'content': txt}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload.get("messages", [])
            last_user_txt = ""
            if msgs and isinstance(msgs[-1].get("content"), list):
                last_user_txt = "\n".join(
                    p.get("text", "")
                    for p in msgs[-1]["content"]
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if "慢速测试任务A" in last_user_txt:
                time.sleep(0.6)
                self._send_sse('{"actions": [{"action": "done", "summary": "slow_a_done"}]}')
            elif "Current Step: 1" in last_user_txt:
                self._send_sse('{"actions": [{"action": "click", "x": 400, "y": 500, "count": 1}, {"action": "wait", "seconds": 0.05}]}')
            else:
                self._send_sse('{"actions": [{"action": "done", "summary": "after_wait_ok"}]}')
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), WaitBatchMockVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    vp_state = {"enrolled": False, "armed": False, "delete_calls": 0}

    class MockJevVoiceprintHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"enrolled": vp_state["enrolled"], "enroll_armed": vp_state["armed"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path.endswith("/voiceprint/arm"):
                vp_state["armed"] = True
                body = json.dumps({"ok": True, "enroll_armed": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self):
            if self.path.endswith("/voiceprint"):
                vp_state["enrolled"] = False
                vp_state["armed"] = False
                vp_state["delete_calls"] += 1
                body = json.dumps({"ok": True, "enrolled": False}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    jev_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockJevVoiceprintHandler)
    jev_port = jev_srv.server_address[1]
    threading.Thread(target=jev_srv.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["JEV_HTTP_URL"] = f"http://127.0.0.1:{jev_port}"
    env["SKYDIVE_FAST_GROUND"] = "0"
    env["SKYDIVE_SKILL_CACHE"] = "0"
    env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path_12d)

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
            raise RuntimeError("orchestrator failed to start for Test 12D")

        async def _run_12d() -> None:
            host_ready = asyncio.Event()
            executed_actions: list[dict] = []
            host_ws_holder: dict[str, Any] = {"ws": None}

            async def mock_host() -> None:
                async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                    host_ws_holder["ws"] = ws
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["Google Chrome"]}))
                    host_ready.set()
                    while True:
                        raw = await ws.recv()
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "observe_request":
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "observe_response",
                                        "request_id": msg["request_id"],
                                        "screenshot_path": dummy_img_12d,
                                        "raw_screenshot_path": dummy_img_12d,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "Google Chrome",
                                        "window_title": "Bilibili",
                                        "installed_apps": ["Google Chrome"],
                                        "ui_elements": [
                                            {"id": 13, "source": "ax", "role": "button", "text": "...", "x": 400, "y": 500, "w": 40, "h": 30},
                                        ],
                                        "ocr_elements": [],
                                    }
                                )
                            )
                        elif mtype == "execute_action":
                            act = msg.get("action") or {}
                            executed_actions.append(act)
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
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "展开选集并播放最新一集"})
                    st: dict = {}
                    for _ in range(60):
                        st = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st["completed_history"]) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    assert len(st.get("completed_history", [])) >= 1, f"12D task did not finish: {st}"
                    t = st["completed_history"][0]
                    print(f"12D Step-1 [click, wait] -> Step-2 result: {t}, executed={executed_actions}")
                    assert t["status"] == "completed"
                    assert t["summary"] == "after_wait_ok", f"Expected summary 'after_wait_ok', got {t['summary']!r}"
                    assert t["current_step"] == 2 and t["vlm_calls"] == 2
                    assert [a.get("action") for a in executed_actions] == ["click", "wait"]

                    # 12E: toggle_voiceprint while armed cancels/disarms voiceprint cleanly
                    ws_conn = host_ws_holder["ws"]
                    assert ws_conn is not None
                    await ws_conn.send(json.dumps({"type": "toggle_voiceprint"}))
                    armed_st: dict = {}
                    for _ in range(30):
                        armed_st = (await client.get("http://127.0.0.1:18762/status")).json()
                        if armed_st.get("voiceprint_armed") is True:
                            break
                        await asyncio.sleep(0.05)
                    assert armed_st.get("voiceprint_armed") is True, f"Expected voiceprint_armed=True, got {armed_st}"

                    await ws_conn.send(json.dumps({"type": "toggle_voiceprint"}))
                    disarmed_st: dict = {}
                    for _ in range(30):
                        disarmed_st = (await client.get("http://127.0.0.1:18762/status")).json()
                        if disarmed_st.get("voiceprint_armed") is False:
                            break
                        await asyncio.sleep(0.05)
                    print(f"12E toggle_voiceprint arm->disarm: armed={armed_st.get('voiceprint_armed')} -> disarmed={disarmed_st.get('voiceprint_armed')}, deletes={vp_state['delete_calls']}")
                    assert disarmed_st.get("voiceprint_armed") is False, f"Expected voiceprint_armed=False, got {disarmed_st}"
                    assert vp_state["delete_calls"] >= 1

                    # 12F: True-Stop pause listening, queue clear, ASR rejection while paused, resume & repeat deduplication
                    from orchestrator import is_actionable_voice_command

                    for chatter in (
                        "现在都是强推这个东西",
                        "哦哦 ，就这这个是吧 Yes可以推呀",
                        "有东西的有东西下面看不见了",
                        "他有少的情况应该加在那条同一条消息上就好",
                    ):
                        assert is_actionable_voice_command(chatter, ["Google Chrome"], has_recent_context=True)[0] is False, (
                            f"Expected office chatter rejected: {chatter!r}"
                        )
                    for cmd in ("点这个", "把刚才查到的写进去", "播放下一首", "点击第一个"):
                        assert is_actionable_voice_command(cmd, ["Google Chrome"], has_recent_context=True)[0] is True, (
                            f"Expected actionable command accepted: {cmd!r}"
                        )

                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "慢速测试任务A"})
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "排队测试任务B"})
                    for _ in range(30):
                        st_run = (await client.get("http://127.0.0.1:18762/status")).json()
                        if st_run.get("running_task") and st_run["running_task"]["instruction"] == "慢速测试任务A":
                            break
                        await asyncio.sleep(0.03)

                    await ws_conn.send(json.dumps({
                        "type": "emergency_stop",
                        "reason": "hud_stop",
                        "clear_queue": True,
                        "pause_listening": True,
                    }))
                    st_stopped: dict = {}
                    for _ in range(40):
                        st_stopped = (await client.get("http://127.0.0.1:18762/status")).json()
                        if (
                            st_stopped.get("listening_paused") is True
                            and st_stopped.get("running_task") is None
                            and len(st_stopped.get("queued_tasks", [])) == 0
                            and any(
                                h.get("instruction") == "慢速测试任务A" and h.get("status") == "cancelled"
                                for h in st_stopped.get("completed_history", [])
                            )
                        ):
                            break
                        await asyncio.sleep(0.05)
                    assert st_stopped.get("listening_paused") is True, f"Expected listening_paused=True, got {st_stopped}"
                    assert len(st_stopped.get("queued_tasks", [])) == 0
                    assert st_stopped.get("running_task") is None
                    assert any(
                        h.get("instruction") == "慢速测试任务A" and h.get("status") == "cancelled"
                        for h in st_stopped.get("completed_history", [])
                    )

                    await ws_conn.send(json.dumps({"type": "asr", "text": "打开计算器", "is_final": True}))
                    await asyncio.sleep(0.2)
                    st_while_paused = (await client.get("http://127.0.0.1:18762/status")).json()
                    assert st_while_paused.get("live_transcript") == ""
                    assert st_while_paused.get("running_task") is None
                    assert not any(
                        h.get("instruction") == "打开计算器"
                        for h in st_while_paused.get("completed_history", [])
                    )

                    await ws_conn.send(json.dumps({"type": "set_listening", "paused": False}))
                    for _ in range(30):
                        st_resumed = (await client.get("http://127.0.0.1:18762/status")).json()
                        if st_resumed.get("listening_paused") is False:
                            break
                        await asyncio.sleep(0.03)
                    assert st_resumed.get("listening_paused") is False

                    # Commit "刷新页面" twice within < 2.8s -> deduplication must enqueue only 1 task
                    before_refresh = sum(
                        1 for h in (await client.get("http://127.0.0.1:18762/status")).json().get("completed_history", [])
                        if h.get("instruction") == "刷新页面"
                    )
                    await ws_conn.send(json.dumps({"type": "asr", "text": "刷新页面", "is_final": True}))
                    for _ in range(45):
                        cur_hist = (await client.get("http://127.0.0.1:18762/status")).json().get("completed_history", [])
                        if sum(1 for h in cur_hist if h.get("instruction") == "刷新页面") == before_refresh + 1:
                            break
                        await asyncio.sleep(0.06)
                    await ws_conn.send(json.dumps({"type": "asr", "text": "刷新页面", "is_final": True}))
                    await asyncio.sleep(1.55)
                    after_hist = (await client.get("http://127.0.0.1:18762/status")).json().get("completed_history", [])
                    refresh_count = sum(1 for h in after_hist if h.get("instruction") == "刷新页面")
                    print(f"12F True-Stop + Dedup verified: refresh_count={refresh_count - before_refresh}")
                    assert refresh_count == before_refresh + 1, f"Expected deduplicated single task, got {refresh_count - before_refresh}"
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_12d())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        jev_srv.shutdown()
        jev_srv.server_close()
        for p in (dummy_img_12d, str(skill_path_12d)):
            try:
                os.unlink(p)
            except OSError:
                pass

    # 12G: Local NetEase app routing vs explicit web fallback & prompt Installed Apps prioritization
    apps_with_netease = ["Antigravity", "Google Chrome", "Safari", "NeteaseMusic", "网易云音乐"]
    pf_ne_local = try_zero_observe_preflight("打开本地的网易云音乐", apps_with_netease)
    assert pf_ne_local is not None and pf_ne_local[1] == "zero_obs_launch"
    assert pf_ne_local[0][0] == {"action": "open_app", "name": "NeteaseMusic"}

    pf_ne_plain = try_zero_observe_preflight("打开网易云音乐", apps_with_netease)
    assert pf_ne_plain is not None and pf_ne_plain[1] == "zero_obs_launch"
    assert pf_ne_plain[0][0] == {"action": "open_app", "name": "NeteaseMusic"}

    pf_ag_local = try_zero_observe_preflight("打开本地的 Antigravity", apps_with_netease)
    assert pf_ag_local is not None and pf_ag_local[1] == "zero_obs_launch"
    assert pf_ag_local[0][0] == {"action": "open_app", "name": "Antigravity"}

    assert try_zero_observe_preflight("打开网易播放刘德华的歌曲", apps_with_netease) is None

    fr_ne_play = brain._try_fast_route(
        "打开网易播放刘德华的歌曲",
        1,
        [],
        {"frontmost_app": "Finder", "installed_apps": apps_with_netease},
    )
    assert fr_ne_play == {"action": "open_app", "name": "NeteaseMusic"}, f"Expected open_app NeteaseMusic, got {fr_ne_play}"

    fr_ne_web = brain._try_fast_route(
        "打开网页版网易云音乐播放刘德华",
        1,
        [],
        {"frontmost_app": "Finder", "installed_apps": apps_with_netease},
    )
    assert fr_ne_web is not None and fr_ne_web.get("action") == "open_url" and "music.163.com" in fr_ne_web.get("url", ""), (
        f"Expected web music.163.com fallback, got {fr_ne_web}"
    )

    long_apps = [f"App_{i:03d}" for i in range(65)] + ["NeteaseMusic", "网易云音乐"] + [f"ZApp_{i:02d}" for i in range(33)]
    prompt_long = brain._build_user_prompt(
        "打开本地的网易云音乐",
        1,
        [],
        {"frontmost_app": "Finder", "installed_apps": long_apps},
    )
    installed_line = next((ln for ln in prompt_long.splitlines() if ln.startswith("Installed Apps:")), "")
    assert "NeteaseMusic" in installed_line, f"Expected NeteaseMusic prioritized in prompt line: {installed_line}"

    fr_ne_no_app = brain._try_fast_route(
        "打开网易播放刘德华的歌曲",
        1,
        [],
        {"frontmost_app": "Finder", "installed_apps": ["Antigravity", "Google Chrome"]},
    )
    assert fr_ne_no_app is not None and fr_ne_no_app.get("action") == "open_url" and "music.163.com" in fr_ne_no_app.get("url", ""), (
        f"Expected web fallback when NeteaseMusic not installed, got {fr_ne_no_app}"
    )
    print("12G Local NetEase app routing & prompt prioritization verified")

    print("PASS: Test 12")


def test_13_round6_bestway_parity() -> None:
    print("\n=== Test 13: Round 6 BestWay Parity (Tri-Regime Endpointing, 15s Repeat Scroll, Stale Reobserve, Abandon & Write Guard) ===")
    from orchestrator import (
        classify_utterance_regime,
        is_actionable_voice_command,
        is_midflight_steering_command,
    )
    from turbo_engine import fast_system_shortcut_action, try_zero_observe_preflight
    from vlm_brain import VLMBrain

    # 13A-1: classify_utterance_regime unit matrix
    complete_cases = [
        "打开 Chrome",
        "刷新页面",
        "停止",
        "把窗口关闭",
        "打开 Chrome。",
        "帮我搜索量子计算",
        "翻页",
        "重做",
        "Open Safari.",
        "播放第205集",
        "暂停播放",
        "打开网页",
        "打开浏览器",
    ]
    for s in complete_cases:
        r = classify_utterance_regime(s)
        assert r == "complete", f"Expected complete for {s!r}, got {r!r}"

    incomplete_cases = [
        "打开 Chrome 然后",
        "打开",
        "帮我",
        "那个啥",
        "打开 github.",
        "www.",
        "192.168.",
        "打开「设置",
        "点击（按钮",
        "打开“备忘录",
        "打开 Chrome，",
        "open",
        "search and",
        "点一下",
        "播放第",
        "播放",
        "点播",
        "放一首",
    ]
    for s in incomplete_cases:
        r = classify_utterance_regime(s)
        assert r == "incomplete", f"Expected incomplete for {s!r}, got {r!r}"

    for s in ("", "   ", "今天天气不错", "第三排第二个"):
        r = classify_utterance_regime(s)
        assert r == "neutral", f"Expected neutral for {s!r}, got {r!r}"

    # 13B: fast_system_shortcut_action new shortcuts & 15s repeat-scroll memory
    assert fast_system_shortcut_action("翻页")[0] == {"action": "scroll", "dy": -960}  # type: ignore[index]
    assert fast_system_shortcut_action("往上翻页")[0] == {"action": "scroll", "dy": 960}  # type: ignore[index]
    assert fast_system_shortcut_action("page down")[0] == {"action": "scroll", "dy": -960}  # type: ignore[index]
    assert fast_system_shortcut_action("page up")[0] == {"action": "scroll", "dy": 960}  # type: ignore[index]
    assert fast_system_shortcut_action("重做")[0] == {"action": "hotkey", "keys": ["cmd", "shift", "z"]}  # type: ignore[index]
    assert fast_system_shortcut_action("页内查找")[0] == {"action": "hotkey", "keys": ["cmd", "f"]}  # type: ignore[index]
    assert fast_system_shortcut_action("放大页面")[0] == {"action": "hotkey", "keys": ["cmd", "="]}  # type: ignore[index]
    assert fast_system_shortcut_action("缩小页面")[0] == {"action": "hotkey", "keys": ["cmd", "-"]}  # type: ignore[index]
    assert fast_system_shortcut_action("上一页")[0] == {"action": "hotkey", "keys": ["cmd", "["]}  # type: ignore[index]
    assert fast_system_shortcut_action("下一页")[0] == {"action": "hotkey", "keys": ["cmd", "]"]}  # type: ignore[index]

    t_now = time.monotonic()
    assert fast_system_shortcut_action("再滑一点", recent_scroll={"dy": -480, "ts": t_now - 4.0}, now=t_now)[0] == {"action": "scroll", "dy": -480}  # type: ignore[index]
    assert fast_system_shortcut_action("继续滚", recent_scroll={"dy": 480, "ts": t_now - 4.0}, now=t_now)[0] == {"action": "scroll", "dy": 480}  # type: ignore[index]
    assert fast_system_shortcut_action("再滑一点", recent_scroll={"dy": -480, "ts": t_now - 16.0}, now=t_now) is None
    assert fast_system_shortcut_action("再来一次", recent_scroll=None, now=t_now) is None
    assert fast_system_shortcut_action("再往下一点", recent_scroll=None, now=t_now)[0] == {"action": "scroll", "dy": -480}  # type: ignore[index]
    assert fast_system_shortcut_action("再往上一点", recent_scroll=None, now=t_now)[0] == {"action": "scroll", "dy": 480}  # type: ignore[index]
    assert fast_system_shortcut_action("再滑一点然后点击登录", recent_scroll={"dy": -480, "ts": t_now - 1.0}, now=t_now) is None
    assert try_zero_observe_preflight("再滑一点", ["Google Chrome"], recent_scroll={"dy": -480, "ts": time.monotonic() - 2.0}) is not None
    assert try_zero_observe_preflight("再滑一点", ["Google Chrome"], recent_scroll={"dy": -480, "ts": time.monotonic() - 20.0}) is None

    for cmd in ("翻页", "重做", "页内查找", "放大页面", "再滑一点", "打开网页", "打开浏览器"):
        assert is_actionable_voice_command(cmd, ["Google Chrome"])[0] is True, f"Command rejected: {cmd!r}"
    for steer_txt in ("等一下点第二个", "说错了改成微信", "重新来", "不是这个"):
        assert is_midflight_steering_command(steer_txt)[0] is True, f"Steer rejected: {steer_txt!r}"
    assert is_midflight_steering_command("算了")[0] is False

    # 13D-unit: Spoken filler stripping, browser/webpage launch, fuzzy app match, local NetEase guard
    pf_bili_filler = try_zero_observe_preflight("嗯 ，打开哔哩哔哩", ["Google Chrome"])
    assert pf_bili_filler is not None and pf_bili_filler[0][0] == {"action": "open_url", "url": "https://www.bilibili.com"}, pf_bili_filler
    pf_ref_filler = try_zero_observe_preflight("嗯，刷新页面", ["Google Chrome"])
    assert pf_ref_filler is not None and pf_ref_filler[0][0] == {"action": "hotkey", "keys": ["cmd", "r"]}, pf_ref_filler
    pf_scr_filler = try_zero_observe_preflight("那个，往下滑", ["Google Chrome"])
    assert pf_scr_filler is not None and pf_scr_filler[0][0] == {"action": "scroll", "dy": -480}, pf_scr_filler

    pf_chrome_alias = try_zero_observe_preflight("打开谷歌浏览器", ["Google Chrome"])
    assert pf_chrome_alias is not None and pf_chrome_alias[0][0] == {"action": "open_app", "name": "Google Chrome"}, pf_chrome_alias
    pf_web_open = try_zero_observe_preflight("打开网页", ["Google Chrome"])
    assert pf_web_open is not None and pf_web_open[0][0] == {"action": "open_app", "name": "Google Chrome"}, pf_web_open
    pf_browser_open = try_zero_observe_preflight("打开浏览器", ["Google Chrome"])
    assert pf_browser_open is not None and pf_browser_open[0][0] == {"action": "open_app", "name": "Google Chrome"}, pf_browser_open

    pf_dm = try_zero_observe_preflight("打开 Dmagent", ["Google Chrome", "DimAgent", "Xcode"])
    assert pf_dm is not None and pf_dm[1] == "zero_obs_launch" and pf_dm[0][0] == {"action": "open_app", "name": "DimAgent"}, pf_dm

    test_brain_13d = VLMBrain()
    assert try_zero_observe_preflight("打开本机上的网易云音乐", ["Google Chrome"]) is None
    assert test_brain_13d._try_fast_route(
        "打开本机上的网易云音乐", 1, [], {"installed_apps": ["Google Chrome"], "frontmost_app": "Finder"}
    ) is None
    assert test_brain_13d._try_fast_route(
        "我说的是本地的网易云音乐 App", 1, [], {"installed_apps": ["Google Chrome"], "frontmost_app": "Finder"}
    ) is None
    pf_local_netease = try_zero_observe_preflight("打开本机上的网易云音乐", ["Google Chrome", "NeteaseMusic"])
    assert pf_local_netease is not None and pf_local_netease[0][0] == {"action": "open_app", "name": "NeteaseMusic"}, pf_local_netease

    # 13A-2 & 13C: Orchestrator end-to-end with mock VLLM + mock Jev WS + mock Host WS
    dummy_img = "/tmp/skydive_test13.jpg"
    skill_path = Path("/tmp/skydive_test13_skills.json")
    if skill_path.exists():
        skill_path.unlink()
    Image.new("RGB", (640, 360), color=(238, 240, 244)).save(dummy_img)

    seen_prompts: list[str] = []

    class Round6MockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, txt: str) -> None:
            line = f"data: {json.dumps({'choices': [{'delta': {'content': txt}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload.get("messages", [])
            all_user_txt = "\n".join(
                p.get("text", "")
                for m in msgs
                if m.get("role") == "user" and isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )
            last_user_txt = ""
            if msgs and isinstance(msgs[-1].get("content"), list):
                last_user_txt = "\n".join(
                    p.get("text", "")
                    for p in msgs[-1]["content"]
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            seen_prompts.append(last_user_txt)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            if "User Task: 测试口头放弃任务" in all_user_txt:
                self._send_sse('{"actions": [')
                for _ in range(30):
                    try:
                        time.sleep(0.15)
                        self._send_sse(" ")
                    except (BrokenPipeError, ConnectionResetError):
                        return
                return
            if "User Task: 陈旧窗口自愈测试" in all_user_txt:
                if "stale_observation" in last_user_txt:
                    self._send_sse('{"actions": [{"action": "click_id", "id": 15, "count": 1}, {"action": "done", "summary": "stale_reobserved_ok"}]}')
                else:
                    self._send_sse('{"actions": [{"action": "click_id", "id": 12, "count": 1}, {"action": "type_text", "id": 12, "text": "should_skip", "submit": true}]}')
            elif "User Task: 提交订单护栏测试" in all_user_txt:
                if "uncertain_write" in last_user_txt:
                    self._send_sse('{"actions": [{"action": "done", "summary": "uncertain_checked_ok"}]}')
                else:
                    self._send_sse('{"actions": [{"action": "type_text", "id": 12, "text": "order", "submit": true}, {"action": "click_id", "id": 15, "count": 1}]}')
            else:
                self._send_sse('{"actions": [{"action": "done", "summary": "round6_ok"}]}')
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), Round6MockVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    # Mock Jev WS server in a background thread
    jev_ws_ready = threading.Event()
    jev_port_box: dict[str, int] = {}
    jev_loop_box: dict[str, asyncio.AbstractEventLoop] = {}
    jev_conn_box: dict[str, Any] = {"ws": None}
    jev_stop_evt_holder: dict[str, asyncio.Event] = {}
    jev_received_msgs: list[dict[str, Any]] = []

    def _run_mock_jev() -> None:
        async def _serve() -> None:
            stop_evt = asyncio.Event()
            jev_stop_evt_holder["evt"] = stop_evt

            async def _handler(ws: Any) -> None:
                jev_conn_box["ws"] = ws
                try:
                    async for raw_msg in ws:
                        if isinstance(raw_msg, str):
                            try:
                                jev_received_msgs.append(json.loads(raw_msg))
                            except Exception:
                                pass
                except Exception:
                    pass

            async with websockets.serve(_handler, "127.0.0.1", 0) as srv:
                jev_port_box["port"] = srv.sockets[0].getsockname()[1]
                jev_loop_box["loop"] = asyncio.get_running_loop()
                jev_ws_ready.set()
                await stop_evt.wait()

        asyncio.run(_serve())

    jev_thread = threading.Thread(target=_run_mock_jev, daemon=True)
    jev_thread.start()
    assert jev_ws_ready.wait(timeout=5.0), "Mock Jev WS failed to start"

    async def _send_jev_evt(payload: dict[str, Any]) -> None:
        for _ in range(40):
            if jev_conn_box["ws"] is not None:
                break
            await asyncio.sleep(0.05)
        ws = jev_conn_box["ws"]
        assert ws is not None, "Orchestrator never connected to mock Jev WS"
        fut = asyncio.run_coroutine_threadsafe(ws.send(json.dumps(payload)), jev_loop_box["loop"])
        await asyncio.wrap_future(fut)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["JEV_WS_URL"] = f"ws://127.0.0.1:{jev_port_box['port']}/stream"
    env["SKYDIVE_FAST_GROUND"] = "0"
    env["SKYDIVE_SKILL_CACHE"] = "0"
    env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path)
    env["SKYDIVE_ACTION_TIMEOUT"] = "0.45"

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
            raise RuntimeError("orchestrator failed to start for Test 13")

        async def _run_13() -> None:
            host_ready = asyncio.Event()
            prepare_count = {"count": 0}
            obs_count = {"count": 0}
            executed_actions: list[dict[str, Any]] = []
            host_behavior = {"stale_once": False, "drop_submit_once": False}
            host_ws_holder: dict[str, Any] = {"ws": None}

            async def mock_host() -> None:
                async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                    host_ws_holder["ws"] = ws
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["Google Chrome", "Antigravity"]}))
                    host_ready.set()
                    while True:
                        raw = await ws.recv()
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "prepare_utterance":
                            prepare_count["count"] += 1
                        elif mtype == "observe_request":
                            obs_count["count"] += 1
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "observe_response",
                                        "request_id": msg["request_id"],
                                        "screenshot_path": dummy_img,
                                        "raw_screenshot_path": dummy_img,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "Google Chrome",
                                        "window_title": "Test13",
                                        "installed_apps": ["Google Chrome", "Antigravity"],
                                        "ui_elements": [
                                            {"id": 12, "source": "ax", "role": "input", "text": "Search", "x": 400, "y": 400, "w": 200, "h": 40},
                                            {"id": 15, "source": "ax", "role": "button", "text": "Next", "x": 520, "y": 400, "w": 80, "h": 40},
                                        ],
                                        "ocr_elements": [],
                                    }
                                )
                            )
                        elif mtype == "execute_action":
                            act = msg.get("action") or {}
                            executed_actions.append(act)
                            if host_behavior["stale_once"] and act.get("action") == "click_id" and act.get("id") == 12:
                                host_behavior["stale_once"] = False
                                await ws.send(
                                    json.dumps(
                                        {
                                            "type": "execute_result",
                                            "request_id": msg["request_id"],
                                            "result": {"ok": False, "stale_observation": True, "error": "stale_observation"},
                                        }
                                    )
                                )
                                continue
                            if host_behavior["drop_submit_once"] and act.get("action") == "type_text" and act.get("submit") is True:
                                host_behavior["drop_submit_once"] = False
                                # Intentionally withhold response to trigger SKYDIVE_ACTION_TIMEOUT (0.45s)
                                continue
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
                ws_conn = host_ws_holder["ws"]
                assert ws_conn is not None
                async with httpx.AsyncClient(timeout=10.0) as client:
                    # 13A-2: VAD pause triggers prepare_utterance & non-forced incomplete turn_eval holds ~650ms
                    await ws_conn.send(json.dumps({"type": "asr", "text": "打开 Chrome 然后", "is_final": False}))
                    await asyncio.sleep(0.05)
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.18, "in_speech": False})
                    for _ in range(20):
                        if prepare_count["count"] >= 1:
                            break
                        await asyncio.sleep(0.03)
                    assert prepare_count["count"] >= 1, "Expected VAD pause to emit prepare_utterance"

                    prep_before = prepare_count["count"]
                    await _send_jev_evt({"event": "turn_eval", "turn_complete": True, "forced": False})
                    await asyncio.sleep(0.25)
                    st_held = (await client.get("http://127.0.0.1:18762/status")).json()
                    assert prepare_count["count"] > prep_before, "Expected incomplete turn_eval to emit prepare_utterance"
                    assert st_held.get("running_task") is None and len(st_held.get("completed_history", [])) == 0, (
                        f"Incomplete utterance should be held for ~650ms, got {st_held}"
                    )

                    # After ~650ms hold window expires, watchdog commits via jev_turn_held
                    st_after_hold: dict[str, Any] = {}
                    for _ in range(30):
                        st_after_hold = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st_after_hold.get("completed_history", [])) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    assert len(st_after_hold.get("completed_history", [])) == 1, f"Held utterance did not commit: {st_after_hold}"
                    t_held = st_after_hold["completed_history"][0]
                    assert t_held["source"] == "voice:jev_turn_held", f"Expected voice:jev_turn_held, got {t_held}"
                    print(f"13A Tri-regime hold + prepare_utterance verified: prepare_count={prepare_count['count']}, source={t_held['source']}")

                    # 13C-1: stale_observation aborts remaining micro-batch and re-observes cleanly
                    host_behavior["stale_once"] = True
                    exec_start_idx = len(executed_actions)
                    obs_before_stale = obs_count["count"]
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "陈旧窗口自愈测试"})
                    st_stale: dict[str, Any] = {}
                    for _ in range(50):
                        st_stale = (await client.get("http://127.0.0.1:18762/status")).json()
                        if any(h.get("instruction") == "陈旧窗口自愈测试" for h in st_stale.get("completed_history", [])):
                            break
                        await asyncio.sleep(0.05)
                    t_stale = next(h for h in st_stale["completed_history"] if h.get("instruction") == "陈旧窗口自愈测试")
                    stale_execs = executed_actions[exec_start_idx:]
                    assert t_stale["status"] == "completed" and t_stale["summary"] == "stale_reobserved_ok", t_stale
                    assert "stale_reobserve" in t_stale["accel_tags"], f"Missing stale_reobserve tag: {t_stale}"
                    assert obs_count["count"] >= obs_before_stale + 2, f"Expected re-observe after stale, obs={obs_count['count']}"
                    assert not any(a.get("action") == "type_text" and a.get("text") == "should_skip" for a in stale_execs), (
                        f"Stale micro-batch tail should NOT execute: {stale_execs}"
                    )
                    print(f"13C-1 stale_reobserve verified: tags={t_stale['accel_tags']}, execs={stale_execs}")

                    # 13C-2: mid-flight verbal abandon ("算了") cancels running task immediately
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "测试口头放弃任务"})
                    for _ in range(30):
                        st_run = (await client.get("http://127.0.0.1:18762/status")).json()
                        if st_run.get("running_task") and st_run["running_task"]["instruction"] == "测试口头放弃任务":
                            break
                        await asyncio.sleep(0.03)
                    await ws_conn.send(json.dumps({"type": "asr", "text": "算了", "is_final": True}))
                    st_abandoned: dict[str, Any] = {}
                    for _ in range(30):
                        st_abandoned = (await client.get("http://127.0.0.1:18762/status")).json()
                        if any(h.get("instruction") == "测试口头放弃任务" for h in st_abandoned.get("completed_history", [])):
                            break
                        await asyncio.sleep(0.04)
                    t_ab = next(h for h in st_abandoned["completed_history"] if h.get("instruction") == "测试口头放弃任务")
                    assert t_ab["status"] == "cancelled" and "voice_abandon" in t_ab["summary"], t_ab
                    assert len(st_abandoned.get("queued_tasks", [])) == 0
                    print(f"13C-2 mid-flight abandon verified: {t_ab['summary']}")

                    # 13C-3: Sticky Write-Uncertainty Guard on commit/submit timeout
                    host_behavior["drop_submit_once"] = True
                    exec_start_guard = len(executed_actions)
                    obs_before_guard = obs_count["count"]
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "提交订单护栏测试"})
                    st_guard: dict[str, Any] = {}
                    for _ in range(60):
                        st_guard = (await client.get("http://127.0.0.1:18762/status")).json()
                        if any(h.get("instruction") == "提交订单护栏测试" for h in st_guard.get("completed_history", [])):
                            break
                        await asyncio.sleep(0.05)
                    t_guard = next(h for h in st_guard["completed_history"] if h.get("instruction") == "提交订单护栏测试")
                    guard_execs = executed_actions[exec_start_guard:]
                    assert t_guard["status"] == "completed" and t_guard["summary"] == "uncertain_checked_ok", t_guard
                    assert "uncertain_write_guard" in t_guard["accel_tags"], f"Missing uncertain_write_guard tag: {t_guard}"
                    assert obs_count["count"] >= obs_before_guard + 2
                    assert not any(a.get("action") == "click_id" and a.get("id") == 15 for a in guard_execs), (
                        f"Uncertain write should truncate batch: {guard_execs}"
                    )
                    assert any("CRITICAL: Submit/send receipt is UNKNOWN" in p for p in seen_prompts), (
                        "Expected CRITICAL uncertain write warning injected into VLM prompt"
                    )
                    print(f"13C-3 uncertain_write_guard verified: tags={t_guard['accel_tags']}")

                    # 13C-4: End-to-end 15s repeat scroll ("往下滑" -> "再滑一点")
                    exec_start_scroll = len(executed_actions)
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "往下滑"})
                    for _ in range(30):
                        st_s1 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if any(h.get("instruction") == "往下滑" for h in st_s1.get("completed_history", [])):
                            break
                        await asyncio.sleep(0.04)
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "再滑一点"})
                    st_s2: dict[str, Any] = {}
                    for _ in range(30):
                        st_s2 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if any(h.get("instruction") == "再滑一点" for h in st_s2.get("completed_history", [])):
                            break
                        await asyncio.sleep(0.04)
                    t_rep = next(h for h in st_s2["completed_history"] if h.get("instruction") == "再滑一点")
                    scroll_execs = executed_actions[exec_start_scroll:]
                    assert t_rep["status"] == "completed" and t_rep["vlm_calls"] == 0
                    assert "sys_fast_route" in t_rep["accel_tags"]
                    assert [a.get("dy") for a in scroll_execs if a.get("action") == "scroll"] == [-480, -480]
                    print(f"13C-4 E2E 15s repeat scroll verified: tags={t_rep['accel_tags']}")

                    # 13D: set_listening(paused=False) resets Jev VAD & resumes voice execution
                    await ws_conn.send(json.dumps({"type": "set_listening", "paused": True}))
                    for _ in range(30):
                        st_p = (await client.get("http://127.0.0.1:18762/status")).json()
                        if st_p.get("listening_paused") is True:
                            break
                        await asyncio.sleep(0.03)
                    assert st_p.get("listening_paused") is True

                    resets_before = sum(1 for m in jev_received_msgs if m.get("type") == "reset")
                    await ws_conn.send(json.dumps({"type": "set_listening", "paused": False}))
                    for _ in range(30):
                        st_r = (await client.get("http://127.0.0.1:18762/status")).json()
                        resets_now = sum(1 for m in jev_received_msgs if m.get("type") == "reset")
                        if st_r.get("listening_paused") is False and resets_now > resets_before:
                            break
                        await asyncio.sleep(0.03)
                    assert st_r.get("listening_paused") is False
                    assert sum(1 for m in jev_received_msgs if m.get("type") == "reset") > resets_before, (
                        f"Expected set_listening(paused=False) to send reset to Jev WS, msgs={jev_received_msgs}"
                    )

                    await ws_conn.send(json.dumps({"type": "asr", "text": "嗯 ，打开哔哩哔哩", "is_final": True}))
                    st_after_resume: dict[str, Any] = {}
                    for _ in range(40):
                        st_after_resume = (await client.get("http://127.0.0.1:18762/status")).json()
                        if any("打开哔哩哔哩" in h.get("instruction", "") for h in st_after_resume.get("completed_history", [])):
                            break
                        await asyncio.sleep(0.05)
                    t_resumed_bili = next(
                        (h for h in st_after_resume.get("completed_history", []) if "打开哔哩哔哩" in h.get("instruction", "")),
                        None,
                    )
                    assert t_resumed_bili is not None, f"Voice command after resume did not execute: {st_after_resume}"
                    assert t_resumed_bili["status"] == "completed" and t_resumed_bili["vlm_calls"] == 0, t_resumed_bili
                    print(f"13D set_listening resume reset + spoken filler preflight verified: {t_resumed_bili}")
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_13())
    finally:
        if "evt" in jev_stop_evt_holder and "loop" in jev_loop_box:
            jev_loop_box["loop"].call_soon_threadsafe(jev_stop_evt_holder["evt"].set)
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass

    print("PASS: Test 13")


def test_14_round7_perception_separation_and_guards() -> None:
    print("\n=== Test 14: Round 7 OCR/AX Separation, Repeat-Click Circuit Breaker & Voice Chatter Filter ===")
    from orchestrator import _is_same_ineffective_target, is_actionable_voice_command
    from turbo_engine import fast_ground_ui_action
    from vlm_brain import VLMBrain

    # 14A: fast_ground_ui_action must NEVER blind-click OCR/text elements, only AX interactive controls
    ocr_only_screen = {
        "frontmost_app": "NeteaseMusic",
        "installed_apps": ["NeteaseMusic"],
        "ui_elements": [
            {"id": 6, "source": "ocr", "role": "text", "text": "播放", "x": 415, "y": 949, "w": 30, "h": 20},
        ],
    }
    assert fast_ground_ui_action("点击播放", 1, ocr_only_screen) is None, "Must not auto-click OCR text"

    ax_button_screen = {
        "frontmost_app": "NeteaseMusic",
        "installed_apps": ["NeteaseMusic"],
        "ui_elements": [
            {"id": 6, "source": "ocr", "role": "text", "text": "播放", "x": 200, "y": 300, "w": 30, "h": 20},
            {"id": 7, "source": "ax", "role": "button", "text": "播放", "x": 500, "y": 945, "w": 44, "h": 44},
        ],
    }
    grounded = fast_ground_ui_action("点击播放", 1, ax_button_screen)
    assert grounded is not None and grounded[0]["action"] == "click_id" and grounded[0]["id"] == 7, grounded

    # 14B: VLMBrain._build_user_prompt separates sparse AX UI Elements and read-only Screen Text Context
    brain = VLMBrain()
    sparse_prompt = brain._build_user_prompt(
        "播放音乐",
        1,
        [],
        {
            "frontmost_app": "NeteaseMusic",
            "window_title": "网易云音乐",
            "capture_mode": "window",
            "installed_apps": ["NeteaseMusic"],
            "ui_elements": [
                {"id": 1, "source": "ax", "role": "search", "text": "搜索", "x": 200, "y": 50, "w": 180, "h": 28},
            ],
            "ocr_elements": [
                {"id": 0, "source": "ocr", "role": "text", "text": "播放", "x": 500, "y": 940, "w": 30, "h": 20},
            ],
        },
    )
    assert "Screen Text Context (read-only OCR" in sparse_prompt, sparse_prompt
    assert '- "播放" @(500, 940)' in sparse_prompt, sparse_prompt
    assert "[0]" not in sparse_prompt, f"OCR context must not have [id] brackets: {sparse_prompt}"

    abundant_ax = [
        {"id": i + 1, "source": "ax", "role": "button", "text": f"Btn{i + 1}", "x": 100 + i * 30, "y": 100, "w": 24, "h": 24}
        for i in range(12)
    ]
    abundant_prompt = brain._build_user_prompt(
        "点击 Btn1",
        1,
        [],
        {
            "frontmost_app": "NeteaseMusic",
            "window_title": "网易云音乐",
            "capture_mode": "window",
            "installed_apps": ["NeteaseMusic"],
            "ui_elements": abundant_ax,
            "ocr_elements": [
                {"id": 0, "source": "ocr", "role": "text", "text": "无关歌词", "x": 500, "y": 600, "w": 80, "h": 20},
            ],
        },
    )
    assert "Screen Text Context" not in abundant_prompt, abundant_prompt

    # 14C: Voice chatter filter rejects real leaked office chatter while accepting real commands
    leaked_chatter = (
        "你们几个有这个东西的这个是不是啊这是这是必有的后门就有这玩意你写的还是红写的红门的。我们就",
        "这个哪个点这没有对啊没有这个安卓是没有对市委",
        "低一点点是这样我点一下",
        "但是安卓d怎么切键盘切切输入法呢",
    )
    for txt in leaked_chatter:
        assert is_actionable_voice_command(txt, ["NeteaseMusic", "Google Chrome"], has_recent_context=True, speaker_verified=False)[0] is False, (
            f"Expected chatter rejected (unverified): {txt!r}"
        )
        assert is_actionable_voice_command(txt, ["NeteaseMusic", "Google Chrome"], has_recent_context=True, speaker_verified=True)[0] is False, (
            f"Expected chatter rejected (verified): {txt!r}"
        )

    assert is_actionable_voice_command("网易云音乐并播放音乐", ["NeteaseMusic", "Google Chrome"])[0] is True
    assert is_actionable_voice_command("点这个", ["Google Chrome"], has_recent_context=True)[0] is True
    assert is_actionable_voice_command("把刚才查到的写进去", ["Google Chrome"], has_recent_context=True)[0] is True
    assert is_actionable_voice_command("切换输入法", ["Google Chrome"])[0] is True
    assert is_actionable_voice_command("打开 Antigravity 并输入你好世界", ["Antigravity", "Google Chrome"])[0] is True
    assert is_actionable_voice_command("帮我点一下", ["Google Chrome"], has_active_annotation=True)[0] is True
    assert is_actionable_voice_command("翻页", ["Google Chrome"])[0] is True
    assert is_actionable_voice_command("再滑一点", ["Google Chrome"])[0] is True

    # 14D: Repeated-click helper + live orchestrator circuit breaker
    assert _is_same_ineffective_target(
        {"action": "click", "x": 845, "y": 67},
        {"action": "click", "x": 845, "y": 67},
        [],
    ) is True
    assert _is_same_ineffective_target(
        {"action": "click", "x": 850, "y": 72},
        {"action": "click_id", "id": 3},
        [{"id": 3, "source": "ax", "role": "button", "text": "X", "x": 845, "y": 67}],
    ) is True
    assert _is_same_ineffective_target(
        {"action": "click", "x": 500, "y": 940},
        {"action": "click", "x": 845, "y": 67},
        [],
    ) is False

    dummy_img = "/tmp/skydive_test14.jpg"
    skill_path = Path("/tmp/skydive_test14_skills.json")
    if skill_path.exists():
        skill_path.unlink()
    Image.new("RGB", (640, 360), color=(236, 238, 242)).save(dummy_img)

    seen_prompts: list[str] = []

    class RepeatLoopMockVLLMHandler(BaseHTTPRequestHandler):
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
            if msgs and isinstance(msgs[-1].get("content"), list):
                seen_prompts.append(
                    "\n".join(
                        p.get("text", "")
                        for p in msgs[-1]["content"]
                        if isinstance(p, dict) and p.get("type") == "text"
                    )
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            line = f"data: {json.dumps({'choices': [{'delta': {'content': '{\"action\": \"click\", \"x\": 845, \"y\": 67, \"count\": 1}'}}]})}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), RepeatLoopMockVLLMHandler)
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
            raise RuntimeError("orchestrator failed to start for Test 14")

        async def _run_14() -> None:
            host_ready = asyncio.Event()
            executed_actions: list[dict[str, Any]] = []
            roi_requests: list[Any] = []

            async def mock_host() -> None:
                async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["NeteaseMusic"]}))
                    host_ready.set()
                    while True:
                        msg = json.loads(await ws.recv())
                        mtype = msg.get("type")
                        if mtype == "observe_request":
                            roi_requests.append(msg.get("roi_focus"))
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "observe_response",
                                        "request_id": msg["request_id"],
                                        "screenshot_path": dummy_img,
                                        "raw_screenshot_path": dummy_img,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "NeteaseMusic",
                                        "window_title": "网易云音乐",
                                        "installed_apps": ["NeteaseMusic"],
                                        "ui_elements": [
                                            {"id": 1, "source": "ax", "role": "search", "text": "搜索", "x": 200, "y": 50, "w": 180, "h": 28},
                                        ],
                                        "ocr_elements": [
                                            {"id": 0, "source": "ocr", "role": "text", "text": "播放", "x": 500, "y": 940, "w": 30, "h": 20},
                                        ],
                                    }
                                )
                            )
                        elif mtype == "execute_action":
                            executed_actions.append(msg.get("action") or {})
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
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "点击播放按钮"})
                    st_done: dict[str, Any] = {}
                    for _ in range(50):
                        st_done = (await client.get("http://127.0.0.1:18762/status")).json()
                        hist = st_done.get("completed_history", [])
                        if hist:
                            break
                        await asyncio.sleep(0.05)
                    assert st_done.get("completed_history"), f"Task did not finish: {st_done}"
                    t_res = st_done["completed_history"][0]
                    assert t_res["status"] == "failed", t_res
                    assert t_res["current_step"] <= 3, t_res
                    assert "repeat_guard" in t_res["accel_tags"], t_res
                    assert "repeat_circuit_breaker" in t_res["accel_tags"], t_res
                    assert len(executed_actions) == 1, f"Expected only 1 host click before circuit breaker, got {executed_actions}"
                    assert any(r == [845, 67] for r in roi_requests), f"Expected roi_focus=[845, 67] after blocked repeat: {roi_requests}"
                    assert any("Screen Text Context (read-only OCR" in p for p in seen_prompts), seen_prompts
                    print(f"14D Circuit breaker verified: steps={t_res['current_step']}, execs={len(executed_actions)}, tags={t_res['accel_tags']}")
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_14())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass

    print("PASS: Test 14")


def test_15_round8_multistep_roi_ocr_steer_and_latency() -> None:
    print("\n=== Test 15: Round 8 Multi-Step OCR/ROI/Steer, Cache Stability, Chatter Guard & Spoken Done ===")
    import base64
    from orchestrator import is_actionable_voice_command
    from vlm_brain import VLMBrain

    # 15A: _build_incremental_step_prompt includes OCR when AX < 12 and omits when AX >= 12
    brain = VLMBrain()
    sparse_screen = {
        "frontmost_app": "NeteaseMusic",
        "window_title": "网易云音乐",
        "capture_mode": "window",
        "installed_apps": ["NeteaseMusic"],
        "ui_elements": [
            {"id": 1, "source": "ax", "role": "search", "text": "搜索", "x": 200, "y": 50, "w": 180, "h": 28},
        ],
        "ocr_elements": [
            {"id": 0, "source": "ocr", "role": "text", "text": "刘德华", "x": 310, "y": 210, "w": 50, "h": 20},
        ],
    }
    inc_sparse = brain._build_incremental_step_prompt(2, [], sparse_screen)
    assert "Screen Text Context (read-only OCR" in inc_sparse, inc_sparse
    assert '- "刘德华" @(310, 210)' in inc_sparse, inc_sparse

    abundant_screen = {
        "frontmost_app": "Google Chrome",
        "window_title": "Chrome",
        "capture_mode": "window",
        "installed_apps": ["Google Chrome"],
        "ui_elements": [
            {"id": i + 1, "source": "ax", "role": "button", "text": f"B{i + 1}", "x": 100 + i * 20, "y": 100, "w": 20, "h": 20}
            for i in range(12)
        ],
        "ocr_elements": [
            {"id": 0, "source": "ocr", "role": "text", "text": "IgnoredOCR", "x": 500, "y": 500, "w": 60, "h": 20},
        ],
    }
    inc_abundant = brain._build_incremental_step_prompt(2, [], abundant_screen)
    assert "Screen Text Context" not in inc_abundant, inc_abundant

    # 15B: _build_remote_messages on Step >= 2 includes roi_b64 (<= 2 images total) and live steer instruction
    dummy_img = "/tmp/skydive_test15.jpg"
    skill_path = Path("/tmp/skydive_test15_skills.json")
    if skill_path.exists():
        skill_path.unlink()
    Image.new("RGB", (640, 360), color=(240, 240, 244)).save(dummy_img)
    roi_b64 = base64.b64encode(Path(dummy_img).read_bytes()).decode("ascii")

    vlm_turns = [
        {
            "instruction": "打开网易播放刘德华",
            "user_content": [
                {"type": "text", "text": "Turn 1 prompt"},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{roi_b64}"}},
            ],
            "assistant": '{"action": "click", "x": 500, "y": 940, "count": 1}',
        }
    ]
    old_hist_mode = os.environ.get("SKYDIVE_VLM_HISTORY_MODE")
    os.environ["SKYDIVE_VLM_HISTORY_MODE"] = "multiturn"
    try:
        msgs_roi, _ = brain._build_remote_messages(
            2,
            [{"step": 1, "action": {"action": "click", "x": 500, "y": 940}, "result": {"ok": True, "screen_changed": False}}],
            "full prompt unused on step 2",
            dummy_img,
            screenshot_b64=roi_b64,
            roi_b64=roi_b64,
            screen_info=sparse_screen,
            vlm_turns=vlm_turns,
            instruction="打开网易播放刘德华（实时纠偏：点第二个）",
        )
    finally:
        if old_hist_mode is None:
            os.environ.pop("SKYDIVE_VLM_HISTORY_MODE", None)
        else:
            os.environ["SKYDIVE_VLM_HISTORY_MODE"] = old_hist_mode
    img_parts = [
        p
        for m in msgs_roi
        if isinstance(m.get("content"), list)
        for p in m["content"]
        if isinstance(p, dict) and p.get("type") == "image_url"
    ]
    assert len(img_parts) == 2, f"Expected 2 images (current + ROI), got {len(img_parts)}"
    last_text = "\n".join(
        p.get("text", "")
        for p in msgs_roi[-1]["content"]
        if isinstance(p, dict) and p.get("type") == "text"
    )
    assert "Zoomed 1:1 ROI" in last_text, last_text
    assert "Updated User Task (Live Steer" in last_text and "点第二个" in last_text, last_text

    # 15C: _select_prompt_installed_apps deterministic order when <= limit
    apps_50 = [f"ZApp_{i}" for i in range(25)] + ["NeteaseMusic", "Antigravity"] + [f"AApp_{i}" for i in range(23)]
    order_a = brain._select_prompt_installed_apps("打开网易云音乐", apps_50)
    order_b = brain._select_prompt_installed_apps("打开谷歌浏览器", apps_50)
    assert order_a == order_b, "Expected deterministic Installed Apps order when count <= 120"

    # 15D: Voice command filter accepts natural song switching and rejects bare 这/那 chatter
    for good_cmd in ("帮我切一下笨小孩这首歌", "帮我换首歌", "放这首歌"):
        assert is_actionable_voice_command(good_cmd, ["NeteaseMusic", "Google Chrome"])[0] is True, (
            f"Expected valid media command accepted: {good_cmd!r}"
        )
    for bad_chatter in (
        "这块把那个OK的",
        "这里啊这个是那个呀",
        "这一个你们从上面都有手机吗对啊那个人",
    ):
        assert is_actionable_voice_command(bad_chatter, ["NeteaseMusic", "Google Chrome"], has_recent_context=True)[0] is False, (
            f"Expected bare 这/那 chatter rejected: {bad_chatter!r}"
        )

    # 15D2: fast_ground_ui_action rejects descriptive substring hijacks & _is_same_ineffective_target catches 25px drift
    from orchestrator import _is_same_ineffective_target
    from turbo_engine import fast_ground_ui_action

    yt_tab_screen = {
        "frontmost_app": "Google Chrome",
        "installed_apps": ["Google Chrome"],
        "ui_elements": [
            {"id": 37, "source": "ax", "role": "radio", "text": "YouTube", "x": 799, "y": 21, "w": 80, "h": 24},
        ],
    }
    assert fast_ground_ui_action("点击三次一个YouTube上的一条新闻", 1, yt_tab_screen) is None
    direct_yt = fast_ground_ui_action("点击YouTube", 1, yt_tab_screen)
    assert direct_yt is not None and direct_yt[0]["action"] == "click_id" and direct_yt[0]["id"] == 37, direct_yt
    assert _is_same_ineffective_target(
        {"action": "click", "x": 299, "y": 700},
        {"action": "click", "x": 299, "y": 725},
        [],
    ) is True

    # 15E: Orchestrator end-to-end for done(ignored=True) and done(speak=True)
    class Round8MockVLLMHandler(BaseHTTPRequestHandler):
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
            user_txt = "\n".join(
                p.get("text", "")
                for m in msgs
                if m.get("role") == "user" and isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if "现在是在暂停吗" in user_txt:
                ans = json.dumps({"action": "done", "summary": "当前正在播放《世界第一等》", "speak": True}, ensure_ascii=False)
            else:
                ans = json.dumps({"action": "done", "summary": "ignored_chatter", "ignored": True}, ensure_ascii=False)
            line = f"data: {json.dumps({'choices': [{'delta': {'content': ans}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), Round8MockVLLMHandler)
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
            raise RuntimeError("orchestrator failed to start for Test 15")

        async def _run_15() -> None:
            host_ready = asyncio.Event()
            spoken_texts: list[str] = []

            async def mock_host() -> None:
                async with websockets.connect("ws://127.0.0.1:18762/host") as ws:
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["NeteaseMusic"]}))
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
                                        "screenshot_path": dummy_img,
                                        "raw_screenshot_path": dummy_img,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "NeteaseMusic",
                                        "window_title": "网易云音乐",
                                        "installed_apps": ["NeteaseMusic"],
                                        "ui_elements": [],
                                        "ocr_elements": [],
                                    }
                                )
                            )
                        elif mtype == "voice_say":
                            spoken_texts.append(str(msg.get("text", "")))

            host_task = asyncio.create_task(mock_host())
            try:
                await asyncio.wait_for(host_ready.wait(), timeout=5.0)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "无关闲聊测试"})
                    for _ in range(40):
                        st1 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st1.get("completed_history", [])) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    st1 = (await client.get("http://127.0.0.1:18762/status")).json()
                    assert st1["recent_memory_count"] == 0, f"Ignored chatter should not pollute session_memory: {st1}"
                    assert st1["completed_history"][0]["summary"] == "已忽略非操控闲聊", st1

                    await client.post("http://127.0.0.1:18762/enqueue", json={"instruction": "现在是在暂停吗"})
                    for _ in range(40):
                        st2 = (await client.get("http://127.0.0.1:18762/status")).json()
                        if len(st2.get("completed_history", [])) >= 2:
                            break
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.05)
                    st2 = (await client.get("http://127.0.0.1:18762/status")).json()
                    assert st2["recent_memory_count"] == 1, st2
                    assert any("世界第一等" in t for t in spoken_texts), f"Expected voice_say for Q&A done, got {spoken_texts}"
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_15())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass

    print("PASS: Test 15")


def test_16_continuous_streaming_execution() -> None:
    print("\n=== Test 16: Continuous Streaming Execution (Mid-Speech Execution, Safety Gate, Continuous Merge & Mode Toggle) ===")
    from continuous_stream import (
        classify_action_stream_safety,
        compute_unexecuted_delta,
        extract_closed_executable_prefix,
        has_open_parameter_tail,
        is_possible_interrupt_prefix,
        merge_session_instruction,
        split_spoken_clauses,
    )
    from orchestrator import classify_utterance_regime

    # 16A: Pure unit checks for continuous_stream.py
    assert split_spoken_clauses("打开 B 站并搜索凡人修仙传，然后往下滑") == [
        "打开 B 站",
        "搜索凡人修仙传",
        "往下滑",
    ]
    assert split_spoken_clauses("再滑一点") == ["再滑一点"]
    assert split_spoken_clauses("打开 Chrome 然后") == ["打开 Chrome", ""]

    assert has_open_parameter_tail("搜索凡人") is True
    assert has_open_parameter_tail("在 Antigravity 输入你") is True
    assert has_open_parameter_tail("打开哔哩哔哩") is False
    assert has_open_parameter_tail("暂停播放") is False
    assert has_open_parameter_tail("搜索量子计算。") is False

    p1, is_part1 = extract_closed_executable_prefix(
        "打开哔哩哔哩，搜索凡",
        ["Google Chrome"],
        in_speech=True,
        is_final=False,
        stable_ms=0.0,
        classify_regime_fn=classify_utterance_regime,
    )
    assert p1 == "打开哔哩哔哩" and is_part1 is True, (p1, is_part1)

    p2, is_part2 = extract_closed_executable_prefix(
        "打开 Chrome",
        ["Google Chrome"],
        in_speech=True,
        is_final=False,
        stable_ms=250.0,
        classify_regime_fn=classify_utterance_regime,
    )
    assert p2 == "打开 Chrome" and is_part2 is False, (p2, is_part2)

    p3, _ = extract_closed_executable_prefix(
        "搜索凡人",
        ["Google Chrome"],
        in_speech=True,
        is_final=False,
        stable_ms=100.0,
        classify_regime_fn=classify_utterance_regime,
    )
    assert p3 is None, f"Open search tail should wait for stability, got {p3!r}"

    # Regression guards for Test 13A-2 and Test 5C when in_speech=False
    assert extract_closed_executable_prefix(
        "打开 Chrome 然后",
        ["Google Chrome"],
        in_speech=False,
        is_final=False,
        stable_ms=500.0,
        classify_regime_fn=classify_utterance_regime,
    ) == (None, False)
    assert extract_closed_executable_prefix(
        "打开 Antigravity 并输入",
        ["Antigravity"],
        in_speech=False,
        is_final=False,
        stable_ms=500.0,
        classify_regime_fn=classify_utterance_regime,
    ) == (None, False)

    assert compute_unexecuted_delta("打开哔哩哔哩，搜索凡人修仙传，然后往下滑", "打开哔哩哔哩") == "搜索凡人修仙传，然后往下滑"
    assert compute_unexecuted_delta("打开哔哩哔哩，搜索凡人修仙传，然后往下滑", "打开哔哩哔哩，搜索凡人修仙传") == "往下滑"
    assert compute_unexecuted_delta("打开哔哩哔哩，再滑一点", "打开哔哩哔哩") == "再滑一点"

    assert classify_action_stream_safety({"action": "open_app", "name": "Antigravity"}, [], "打开 Antigravity") == "immediate"
    assert classify_action_stream_safety({"action": "scroll", "dy": -480}, [], "往下滑") == "immediate"
    assert classify_action_stream_safety({"action": "type_text", "id": 12, "text": "你", "submit": True}, [], "输入你") == "stabilize"
    assert classify_action_stream_safety(
        {"action": "click_id", "id": 5},
        [{"id": 5, "text": "确认删除"}],
        "点击删除",
        is_high_risk=True,
    ) == "commit_gate"
    assert classify_action_stream_safety({"action": "hotkey", "keys": ["cmd", "w"]}, [], "关闭标签") == "commit_gate"
    assert is_possible_interrupt_prefix("停下") is True
    assert is_possible_interrupt_prefix("不对改成第二个") is True
    assert is_possible_interrupt_prefix("搜索凡人修仙传") is False
    assert merge_session_instruction(["打开哔哩哔哩"], "搜索凡人修仙传", []) == "打开哔哩哔哩，搜索凡人修仙传"

    # 16B, 16C, 16D: End-to-end tests with mock VLLM + mock Jev WS + mock Host WS
    dummy_img = "/tmp/skydive_test16.jpg"
    skill_path = Path("/tmp/skydive_test16_skills.json")
    if skill_path.exists():
        skill_path.unlink()
    Image.new("RGB", (640, 360), color=(238, 242, 246)).save(dummy_img)

    seen_prompts: list[str] = []

    class ContinuousMockVLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = json.dumps({"object": "list", "data": [{"id": "holo4-27b", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, txt: str) -> None:
            line = f"data: {json.dumps({'choices': [{'delta': {'content': txt}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            msgs = payload.get("messages", [])
            last_user_txt = ""
            if msgs and isinstance(msgs[-1].get("content"), list):
                last_user_txt = "\n".join(
                    p.get("text", "")
                    for p in msgs[-1]["content"]
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            all_user_txt = "\n".join(
                p.get("text", "")
                for m in msgs
                if m.get("role") == "user" and isinstance(m.get("content"), list)
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            )
            seen_prompts.append(last_user_txt)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            if "慢速连续合流测试" in last_user_txt and "点击下一步" not in last_user_txt:
                self._send_sse('{"actions": [{"action": "hover", "id": 12}, ')
                time.sleep(0.55)
                self._send_sse('{"action": "done", "summary": "第一步完成"}]}')
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return
            elif "点击下一步" in last_user_txt:
                ans = json.dumps(
                    {"actions": [{"action": "click_id", "id": 15, "count": 1}, {"action": "done", "summary": "已点击下一步"}]},
                    ensure_ascii=False,
                )
            elif "输入你好世界" in last_user_txt or ("输入你好世界" in all_user_txt and "慢速连续合流测试" not in all_user_txt and "点击下一步" not in all_user_txt):
                ans = json.dumps(
                    {"actions": [{"action": "type_text", "id": 12, "text": "你好世界", "submit": True}, {"action": "done", "summary": "已输入你好世界"}]},
                    ensure_ascii=False,
                )
            elif "输入你" in last_user_txt:
                ans = json.dumps(
                    {"actions": [{"action": "type_text", "id": 12, "text": "你", "submit": True}, {"action": "done", "summary": "已输入你"}]},
                    ensure_ascii=False,
                )
            else:
                ans = json.dumps({"actions": [{"action": "done", "summary": "continuous_ok"}]}, ensure_ascii=False)

            self._send_sse(ans)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), ContinuousMockVLLMHandler)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    jev_ws_ready = threading.Event()
    jev_port_box: dict[str, int] = {}
    jev_loop_box: dict[str, asyncio.AbstractEventLoop] = {}
    jev_conn_box: dict[str, Any] = {"ws": None}
    jev_stop_evt_holder: dict[str, asyncio.Event] = {}

    def _run_mock_jev() -> None:
        async def _serve() -> None:
            stop_evt = asyncio.Event()
            jev_stop_evt_holder["evt"] = stop_evt

            async def _handler(ws: Any) -> None:
                jev_conn_box["ws"] = ws
                try:
                    async for _ in ws:
                        pass
                except Exception:
                    pass

            async with websockets.serve(_handler, "127.0.0.1", 0) as srv:
                jev_port_box["port"] = srv.sockets[0].getsockname()[1]
                jev_loop_box["loop"] = asyncio.get_running_loop()
                jev_ws_ready.set()
                await stop_evt.wait()

        asyncio.run(_serve())

    jev_thread = threading.Thread(target=_run_mock_jev, daemon=True)
    jev_thread.start()
    assert jev_ws_ready.wait(timeout=5.0), "Mock Jev WS failed to start"

    async def _send_jev_evt(payload: dict[str, Any]) -> None:
        for _ in range(40):
            if jev_conn_box["ws"] is not None:
                break
            await asyncio.sleep(0.05)
        ws = jev_conn_box["ws"]
        assert ws is not None, "Orchestrator never connected to mock Jev WS"
        fut = asyncio.run_coroutine_threadsafe(ws.send(json.dumps(payload)), jev_loop_box["loop"])
        await asyncio.wrap_future(fut)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_orch:
        s_orch.bind(("127.0.0.1", 0))
        orch_port = s_orch.getsockname()[1]

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PY_DIR)
    env["SKYDIVE_ORCHESTRATOR_PORT"] = str(orch_port)
    env["SKYDIVE_VLM_BACKEND"] = "vllm"
    env["SKYDIVE_VLM_URL"] = f"http://127.0.0.1:{mock_port}/v1"
    env["SKYDIVE_VLM_MODEL"] = "holo4-27b"
    env["JEV_WS_URL"] = f"ws://127.0.0.1:{jev_port_box['port']}/stream"
    env["SKYDIVE_FAST_GROUND"] = "0"
    env["SKYDIVE_SKILL_CACHE"] = "0"
    env["SKYDIVE_SKILL_CACHE_PATH"] = str(skill_path)
    env["SKYDIVE_CONTINUOUS_EXECUTION"] = "1"
    env["SKYDIVE_BROWSER_BRIDGE"] = "0"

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
                r = httpx.get(f"http://127.0.0.1:{orch_port}/status", timeout=2.0)
                if r.status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.3)
        else:
            raise RuntimeError("orchestrator failed to start for Test 16")

        async def _run_16() -> None:
            host_ready = asyncio.Event()
            executed_actions: list[dict[str, Any]] = []
            host_ws_holder: dict[str, Any] = {"ws": None}

            async def mock_host() -> None:
                async with websockets.connect(f"ws://127.0.0.1:{orch_port}/host") as ws:
                    host_ws_holder["ws"] = ws
                    await ws.send(json.dumps({"type": "hello", "installed_apps": ["Google Chrome", "Antigravity"]}))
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
                                        "screenshot_path": dummy_img,
                                        "raw_screenshot_path": dummy_img,
                                        "screenshot_b64": "",
                                        "stream_active": True,
                                        "frontmost_app": "Antigravity",
                                        "window_title": "Antigravity",
                                        "installed_apps": ["Google Chrome", "Antigravity"],
                                        "ui_elements": [
                                            {"id": 12, "source": "ax", "role": "input", "text": "Ask anything", "x": 400, "y": 820, "w": 300, "h": 50},
                                            {"id": 15, "source": "ax", "role": "button", "text": "下一步", "x": 540, "y": 420, "w": 80, "h": 36},
                                        ],
                                        "ocr_elements": [],
                                    }
                                )
                            )
                        elif mtype == "execute_action":
                            executed_actions.append(msg.get("action") or {})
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
                ws_conn = host_ws_holder["ws"]
                assert ws_conn is not None
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{orch_port}", timeout=10.0) as client:
                    st_init = (await client.get("/status")).json()
                    assert st_init.get("continuous_execution") is True, st_init

                    # 16B: Execute while speaking BEFORE turn_eval!
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.92, "in_speech": True, "speech_onset": True})
                    await ws_conn.send(json.dumps({"type": "asr", "text": "打开哔哩哔哩", "is_final": False}))
                    for _ in range(25):
                        if any(a.get("action") == "open_url" and "bilibili.com" in a.get("url", "") for a in executed_actions):
                            break
                        await asyncio.sleep(0.04)
                    assert any(
                        a.get("action") == "open_url" and "bilibili.com" in a.get("url", "")
                        for a in executed_actions
                    ), f"16B expected bilibili homepage open WHILE still speaking: {executed_actions}"

                    # Still speaking: append search clause + trailing incomplete scroll clause
                    await ws_conn.send(json.dumps({"type": "asr", "text": "打开哔哩哔哩，搜索凡人修仙传，然后往下", "is_final": False}))
                    for _ in range(25):
                        if any(a.get("action") == "open_url" and "search.bilibili.com" in a.get("url", "") for a in executed_actions):
                            break
                        await asyncio.sleep(0.04)
                    assert any(
                        a.get("action") == "open_url" and "search.bilibili.com" in a.get("url", "")
                        for a in executed_actions
                    ), f"16B expected bilibili search WHILE still speaking: {executed_actions}"

                    # Finish the scroll clause and complete the turn
                    await ws_conn.send(json.dumps({"type": "asr", "text": "打开哔哩哔哩，搜索凡人修仙传，然后往下滑", "is_final": True}))
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.08, "in_speech": False})
                    await _send_jev_evt({"event": "turn_eval", "turn_complete": True, "forced": False})
                    st_16b: dict[str, Any] = {}
                    for _ in range(40):
                        st_16b = (await client.get("/status")).json()
                        if len(st_16b.get("completed_history", [])) >= 1 and st_16b.get("running_task") is None:
                            break
                        await asyncio.sleep(0.05)

                    assert len(st_16b.get("completed_history", [])) == 1, st_16b
                    t_16b = st_16b["completed_history"][0]
                    assert t_16b["status"] == "completed", t_16b
                    assert t_16b.get("is_continuous_session") is True, t_16b
                    assert "continuous_stream" in t_16b["accel_tags"], t_16b
                    assert len(st_16b.get("queued_tasks", [])) == 0, st_16b
                    bili_home_count = sum(1 for a in executed_actions if a.get("url") == "https://www.bilibili.com")
                    bili_search_count = sum(1 for a in executed_actions if "search.bilibili.com" in str(a.get("url", "")))
                    scroll_count = sum(1 for a in executed_actions if a.get("action") == "scroll")
                    assert bili_home_count == 1 and bili_search_count == 1 and scroll_count == 1, executed_actions
                    print(f"16B Mid-speech multi-clause execution verified: actions={executed_actions}")

                    # 16C: Safety-graded stabilization & replan for half-spoken type_text(submit=True)
                    exec_start_16c = len(executed_actions)
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.90, "in_speech": True, "speech_onset": True})
                    await ws_conn.send(json.dumps({"type": "asr", "text": "在 Antigravity 输入你", "is_final": False}))
                    await asyncio.sleep(0.50)
                    await ws_conn.send(json.dumps({"type": "asr", "text": "在 Antigravity 输入你好世界", "is_final": False}))
                    await asyncio.sleep(0.15)
                    await ws_conn.send(json.dumps({"type": "asr", "text": "在 Antigravity 输入你好世界", "is_final": True}))
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.05, "in_speech": False})
                    await _send_jev_evt({"event": "turn_eval", "turn_complete": True, "forced": False})
                    st_16c: dict[str, Any] = {}
                    for _ in range(50):
                        st_16c = (await client.get("/status")).json()
                        if len(st_16c.get("completed_history", [])) >= 2 and st_16c.get("running_task") is None:
                            break
                        await asyncio.sleep(0.05)
                    execs_16c = executed_actions[exec_start_16c:]
                    typed_16c = [a.get("text") for a in execs_16c if a.get("action") == "type_text"]
                    assert "你" not in typed_16c, f"Half-spoken '你' should NOT be submitted: {typed_16c}"
                    assert typed_16c == ["你好世界"], f"Expected single replanned submit ['你好世界'], got {typed_16c}"
                    t_16c = st_16c["completed_history"][1]
                    assert t_16c["status"] == "completed", t_16c
                    print(f"16C Safety-graded deferral & replan verified: typed={typed_16c}, tags={t_16c['accel_tags']}")

                    # 16D: Mid-flight non-steer follow-up merges into running session + /mode toggle back to discrete
                    exec_start_16d = len(executed_actions)
                    await ws_conn.send(json.dumps({"type": "asr", "text": "点击慢速连续合流测试", "is_final": True}))
                    await _send_jev_evt({"event": "turn_eval", "turn_complete": True, "forced": False})
                    for _ in range(30):
                        st_mid = (await client.get("/status")).json()
                        if st_mid.get("running_task") is not None:
                            break
                        await asyncio.sleep(0.03)
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.90, "in_speech": True, "speech_onset": True})
                    await ws_conn.send(json.dumps({"type": "asr", "text": "点击下一步", "is_final": True}))
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.05, "in_speech": False})
                    await _send_jev_evt({"event": "turn_eval", "turn_complete": True, "forced": False})
                    st_16d: dict[str, Any] = {}
                    for _ in range(50):
                        st_16d = (await client.get("/status")).json()
                        if len(st_16d.get("completed_history", [])) >= 3 and st_16d.get("running_task") is None:
                            break
                        await asyncio.sleep(0.05)
                    assert len(st_16d.get("completed_history", [])) == 3, st_16d
                    t_16d = st_16d["completed_history"][2]
                    execs_16d = executed_actions[exec_start_16d:]
                    assert t_16d["status"] == "completed", t_16d
                    assert "continuous_append" in t_16d["accel_tags"], t_16d
                    assert any(a.get("action") == "click_id" and a.get("id") == 15 for a in execs_16d), execs_16d

                    # Mode toggle to discrete (continuous_execution=false)
                    r_mode = await client.post("/mode", json={"continuous_execution": False})
                    assert r_mode.status_code == 200 and r_mode.json()["continuous_execution"] is False
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.90, "in_speech": True, "speech_onset": True})
                    await ws_conn.send(json.dumps({"type": "asr", "text": "打开 Chrome", "is_final": False}))
                    await asyncio.sleep(0.35)
                    st_disc = (await client.get("/status")).json()
                    assert st_disc.get("continuous_execution") is False
                    assert st_disc.get("running_task") is None, f"Discrete mode should NOT start mid-speech: {st_disc}"
                    assert (await client.get("/metrics")).json().get("continuous_execution") is False
                    print("16D Continuous merge & /mode toggle verified!")

                    # 16E: Regression checks (MCP skydive_set_mode, 13A-2 hold, 5C prewarm, 12F dedup) with continuous_execution=True
                    await _send_jev_evt({"event": "vad", "speech_prob": 0.05, "in_speech": False})
                    import mcp_server

                    old_mcp_url = os.environ.get("SKYDIVE_ORCHESTRATOR_HTTP")
                    os.environ["SKYDIVE_ORCHESTRATOR_HTTP"] = f"http://127.0.0.1:{orch_port}"
                    try:
                        with httpx.Client(timeout=5.0) as sync_mcp_client:
                            mcp_resp = mcp_server.handle_request(
                                sync_mcp_client,
                                {
                                    "jsonrpc": "2.0",
                                    "id": 99,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "skydive_set_mode",
                                        "arguments": {"continuous_execution": True},
                                    },
                                },
                            )
                            assert mcp_resp is not None and mcp_resp["result"]["isError"] is False, mcp_resp
                            mcp_payload = json.loads(mcp_resp["result"]["content"][0]["text"])
                            assert mcp_payload.get("continuous_execution") is True, mcp_payload
                    finally:
                        if old_mcp_url is None:
                            os.environ.pop("SKYDIVE_ORCHESTRATOR_HTTP", None)
                        else:
                            os.environ["SKYDIVE_ORCHESTRATOR_HTTP"] = old_mcp_url

                    # 13A-2 incomplete hold (in_speech=False)
                    hist_before_13a = len((await client.get("/status")).json().get("completed_history", []))
                    await ws_conn.send(json.dumps({"type": "asr", "text": "打开 Chrome 然后", "is_final": False}))
                    await asyncio.sleep(0.05)
                    await _send_jev_evt({"event": "turn_eval", "turn_complete": True, "forced": False})
                    await asyncio.sleep(0.25)
                    st_hold = (await client.get("/status")).json()
                    assert st_hold.get("running_task") is None and len(st_hold.get("completed_history", [])) == hist_before_13a, st_hold
                    for _ in range(30):
                        st_hold_done = (await client.get("/status")).json()
                        if len(st_hold_done.get("completed_history", [])) > hist_before_13a:
                            break
                        await asyncio.sleep(0.05)
                    t_hold = st_hold_done["completed_history"][hist_before_13a]
                    assert t_hold["source"] == "voice:jev_turn_held", t_hold

                    # 5C speculative prewarm (in_speech=False, is_final=False)
                    await ws_conn.send(json.dumps({"type": "asr", "text": "打开 Antigravity 并输入", "is_final": False}))
                    prefetched_16e = None
                    for _ in range(20):
                        st_pw = (await client.get("/status")).json()
                        if st_pw.get("prefetched_app"):
                            prefetched_16e = st_pw["prefetched_app"]
                            break
                        await asyncio.sleep(0.04)
                    st_pw_after = (await client.get("/status")).json()
                    assert prefetched_16e == "Antigravity" and st_pw_after.get("running_task") is None, st_pw_after

                    # 12F deduplication: clear pending ASR first, then send "刷新页面" twice within < 2.8s
                    await ws_conn.send(json.dumps({"type": "emergency_stop", "clear_queue": True, "reason": "test_16e_reset"}))
                    await asyncio.sleep(0.85)
                    refresh_before = sum(1 for a in executed_actions if a.get("action") == "hotkey" and a.get("keys") == ["cmd", "r"])
                    await ws_conn.send(json.dumps({"type": "asr", "text": "刷新页面", "is_final": True}))
                    for _ in range(30):
                        if sum(1 for a in executed_actions if a.get("action") == "hotkey" and a.get("keys") == ["cmd", "r"]) >= refresh_before + 1:
                            break
                        await asyncio.sleep(0.05)
                    await ws_conn.send(json.dumps({"type": "asr", "text": "刷新页面", "is_final": True}))
                    await asyncio.sleep(0.65)
                    refresh_after = sum(1 for a in executed_actions if a.get("action") == "hotkey" and a.get("keys") == ["cmd", "r"])
                    assert refresh_after == refresh_before + 1, f"Expected deduplicated single refresh, got {refresh_after - refresh_before}"
                    print("16E Regression checks (MCP set_mode, 13A-2 hold, 5C prewarm, 12F dedup) verified!")
            finally:
                host_task.cancel()
                try:
                    await host_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_run_16())
    finally:
        if "evt" in jev_stop_evt_holder and "loop" in jev_loop_box:
            jev_loop_box["loop"].call_soon_threadsafe(jev_stop_evt_holder["evt"].set)
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock_srv.shutdown()
        mock_srv.server_close()
        for p in (dummy_img, str(skill_path)):
            try:
                os.unlink(p)
            except OSError:
                pass

    print("PASS: Test 16")


if __name__ == "__main__":
    test_1_swift_self_test()
    test_2_jev_worker()
    test_3_vlm_brain()
    test_4_orchestrator_queue_and_stop()
    test_5_turbo_engine_100x()
    test_6_continuous_streaming_and_hardening()
    test_7_skydive_parity_and_self_healing()
    test_8_round1_system_fast_route_and_abort()
    test_9_round2_deixis_cursorless_and_multistep_skill()
    test_10_round3_dry_run_telemetry_and_mcp()
    test_11_round4_zero_observe_preflight_and_hot_fallback()
    test_12_round5_context_routing_viewport_som_and_bench()
    test_13_round6_bestway_parity()
    test_14_round7_perception_separation_and_guards()
    test_15_round8_multistep_roi_ocr_steer_and_latency()
    test_16_continuous_streaming_execution()
    print("\nALL 16 TESTS PASSED!")
