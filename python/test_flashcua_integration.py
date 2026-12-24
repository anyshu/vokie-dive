"""Isolated integration & equivalence tests for the independent FlashCUA engine.

Pure stdlib unittest (no pytest required). Zero external network calls.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import zlib

import numpy as np

PYTHON_DIR = Path(__file__).resolve().parent
ROOT_DIR = PYTHON_DIR.parent
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

from flashcua import config as fc_config
from flashcua import openai_bridge as fc_bridge
from flashcua import ril as fc_ril
from flashcua import wire as fc_wire
import doctor
import mcp_server
import orchestrator


def _parse_py_chunks(chunks: list[str]) -> list[list]:
    reader = fc_ril.Reader()
    out: list[list] = []
    for c in chunks:
        out.extend([list(step) for step in reader.feed(c)])
    return out


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _ril_equivalence_examples() -> list[list[str]]:
    programs = [
        '«click!511,413>type!"ok">done!»',
        '«type!"list [[12,34]]">key!cmd,t»',
        '«drag!0,0,999,999>scroll!-2,640,310»',
        '«click!81,24,(shift,cmd,)>right!11,99»',
        '«keydown!cmd>key!t>keyup!cmd»',
        '«noop!»',
        '«done!"line 1\\nline 2"»',
        '«fail!"can’t find it"»',
        r'«type!"a \" quote \\ slash \u00abtag\u00bb"»',
        '«note!42,23,"A > B">arrow!1,2,300,400»',
        'text «type!"é🙂 abc 中文"» more text «noop!»',
        '«type!"incomplete',
        '«?»«noop!»',
        '«no bang»',
        '«click!1,',
    ]
    rng = random.Random(42)
    for _ in range(40):
        x, y = rng.randrange(1280), rng.randrange(736)
        action = rng.choice(["move", "click", "double", "right", "point"])
        programs.append(f'«{action}!{x},{y}>type!"{x} & {y}">done!»')

    batches: list[list[str]] = []
    for p in programs:
        batches.append([p])
        batches.append(list(p))
        chunks, pos = [], 0
        while pos < len(p):
            end = pos + rng.randint(1, 7)
            chunks.append(p[pos:end])
            pos = end
        batches.append(chunks)
    return batches


SWIFT_EQUIV_HARNESS = r"""
import Foundation
let data = FileHandle.standardInput.readDataToEndOfFile()
let batches = try JSONDecoder().decode([[String]].self, from: data)
var results: [[[Any]]] = []
for batch in batches {
    var reader = FlashRilReader()
    var steps: [[Any]] = []
    for part in batch {
        for step in reader.feed(Substring(part)) {
            switch step {
            case let .event(name, args, keys): steps.append(["event", name, args, keys])
            case let .text(text): steps.append(["text", text])
            case let .bad(text): steps.append(["bad", text])
            }
        }
    }
    results.append(steps)
}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: results))
"""


class FlashCUAIntegrationTests(unittest.TestCase):
    def test_swift_python_ril_streaming_equivalence(self) -> None:
        if not shutil.which("swiftc"):
            self.skipTest("swiftc not available")
        batches = _ril_equivalence_examples()
        swift_ril = ROOT_DIR / "macos-host/Sources/FlashCUAEngine/FlashRil.swift"
        with tempfile.TemporaryDirectory() as tmp:
            main_swift = Path(tmp) / "main.swift"
            main_swift.write_text(SWIFT_EQUIV_HARNESS, encoding="utf-8")
            binary = Path(tmp) / "ril_equiv"
            subprocess.run(["swiftc", str(swift_ril), str(main_swift), "-o", str(binary)], check=True)
            proc = subprocess.run(
                [str(binary)],
                input=json.dumps(batches).encode("utf-8"),
                stdout=subprocess.PIPE,
                check=True,
            )
        swift_out = json.loads(proc.stdout)
        self.assertEqual(len(swift_out), len(batches))
        for chunks, sw in zip(batches, swift_out):
            self.assertEqual(_parse_py_chunks(chunks), sw, msg=f"Mismatch for {chunks!r}")

    def test_key1_rtd1_roundtrip_and_normalize_ril(self) -> None:
        w, h, t = 64, 64, 32
        base = np.full((h, w, 3), 20, dtype=np.uint8)
        key_payload = fc_wire.whole(base.tobytes())
        raw_base = bytearray(zlib.decompress(key_payload[4:]))
        self.assertEqual(len(raw_base), w * h * 3)

        # Build an RTD1 delta modifying tile index 3 (bottom-right 32x32)
        tile_rgb = np.full((t, t, 3), 200, dtype=np.uint8)
        mask_bytes = bytes([0b00001000])
        comp = zlib.compress(tile_rgb.tobytes(), 1)
        count = 1
        rtd_body = b"RTD1" + t.to_bytes(2, "little") + (1).to_bytes(2, "little") + count.to_bytes(4, "little") + mask_bytes + comp
        updated = fc_bridge.apply_rtd1(rtd_body, raw_base, w, h)
        arr = np.frombuffer(updated, dtype=np.uint8).reshape((h, w, 3))
        self.assertEqual(int(arr[0, 0, 0]), 20)
        self.assertEqual(int(arr[40, 40, 0]), 200)

        self.assertEqual(fc_bridge.normalize_ril_reply("<think>x</think>«click!10,20»"), "«click!10,20»")
        self.assertEqual(fc_bridge.normalize_ril_reply("「noop!」"), "«noop!»")
        self.assertEqual(fc_bridge.normalize_ril_reply("«type!你好»"), '«type!"你好"»')
        self.assertEqual(fc_bridge.normalize_ril_reply("«keydown!cmd,t»"), "«key!cmd,t»")
        self.assertEqual(fc_bridge.normalize_ril_reply(""), "«noop!»")

    def test_livenet_loopback_quic_and_probe(self) -> None:
        port = _free_tcp_port()
        key = "test-loopback-key-123"
        old_key = os.environ.get("LIVE_KEY")
        os.environ["LIVE_KEY"] = key
        server_link_box: list[fc_wire.Link] = []
        server_done = threading.Event()
        received: list[tuple[int, bytes]] = []
        try:
            net = fc_wire.Net()
            listener = net.listen(port)

            def accept_and_serve() -> None:
                lnk = net.accept(listener, 5000)
                if lnk is None:
                    server_done.set()
                    return
                server_link_box.append(lnk)
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and len(received) < 2:
                    msg = lnk.recv(100)
                    if msg is not None:
                        received.append(msg)
                        if msg[0] == fc_wire.SAY:
                            lnk.send(fc_wire.TOKENS, fc_wire.tokens([(1, 0, True, '«done!"ok"»'.encode("utf-8"))]))
                server_done.set()

            probe_rtt = [None]
            def run_probe_server() -> None:
                # Listener answers probes inside accept()
                _ = net.accept(listener, 1200)

            t_probe = threading.Thread(target=run_probe_server, daemon=True)
            t_probe.start()
            probe_us = net.probe(f"127.0.0.1:{port}")
            t_probe.join(timeout=2.0)
            self.assertGreaterEqual(probe_us, 0)

            t_srv = threading.Thread(target=accept_and_serve, daemon=True)
            t_srv.start()
            cli = net.connect(f"127.0.0.1:{port}")
            try:
                cli.send(fc_wire.FRAME, fc_wire.frame(0, 1.0, fc_wire.NONE, 32, 32, 0, fc_wire.whole(b"\x00" * (32 * 32 * 3))))
                cli.send(fc_wire.SAY, fc_wire.say(2.0, "hello flash"))
                got_tok = None
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    msg = cli.recv(100)
                    if msg and msg[0] == fc_wire.TOKENS:
                        got_tok = fc_wire.parse_tokens(msg[1])
                        break
                self.assertIsNotNone(got_tok)
                self.assertEqual(got_tok[0][3], '«done!"ok"»')
            finally:
                cli.close()
            server_done.wait(timeout=3.0)
            for s in server_link_box:
                s.close()
            self.assertTrue(any(k == fc_wire.FRAME for k, _ in received))
            self.assertTrue(any(k == fc_wire.SAY for k, _ in received))
        finally:
            if old_key is None:
                os.environ.pop("LIVE_KEY", None)
            else:
                os.environ["LIVE_KEY"] = old_key

    def test_profile_isolation_and_secret_masking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            fc_path = tmp_dir / ".flashcua_profiles.json"
            vlm_path = tmp_dir / ".vlm_profiles.json"
            skill_path = tmp_dir / ".skill_cache.json"

            vlm_sentinel = '{"active_id":"s","profiles":[{"id":"s","name":"keep"}]}\n'
            skill_sentinel = '{"keep_skill": true}\n'
            vlm_path.write_text(vlm_sentinel, encoding="utf-8")
            skill_path.write_text(skill_sentinel, encoding="utf-8")

            store = {
                "active_id": "fc-1",
                "profiles": [{
                    "id": "fc-1",
                    "name": "Test Secret",
                    "mode": "openai_bridge",
                    "relay": "",
                    "key": "supersecretkey1234",
                    "url": "https://example.com/v1",
                    "model": "qwen4-35b-a3b",
                    "api_key": "sk-secretvalue9876",
                    "bridge_port": 18765,
                    "thinking": True,
                    "reasoning_effort": "low",
                    "max_turns": 20,
                    "size": "1280x736",
                    "tick_ms": 100,
                    "keep_pointer": True,
                    "overlay": True,
                    "prompt_file": "",
                }],
            }
            fc_config.save_flashcua_profiles(store, profiles_path=fc_path)
            ui_view = fc_config.sanitize_flashcua_profiles_for_ui(fc_config.load_flashcua_profiles(profiles_path=fc_path))
            dumped = json.dumps(ui_view)
            self.assertNotIn("supersecretkey1234", dumped)
            self.assertNotIn("sk-secretvalue9876", dumped)
            self.assertTrue(ui_view["profiles"][0]["has_key"])
            self.assertTrue(ui_view["profiles"][0]["has_api_key"])
            self.assertEqual(vlm_path.read_text(encoding="utf-8"), vlm_sentinel)
            self.assertEqual(skill_path.read_text(encoding="utf-8"), skill_sentinel)

        # Public plaintext HTTP API key rejection
        with self.assertRaises(ValueError):
            fc_config.validate_remote_endpoint_security("http://8.8.8.8/v1", "sk-real-key")

        # Doctor offline redacted check includes flashcua fields
        rep = doctor.run_diagnostics(
            jev_url="http://127.0.0.1:19991",
            orch_url="http://127.0.0.1:19992",
            timeout_sec=0.2,
        )
        self.assertIn("flashcua", rep)
        self.assertTrue(rep["flashcua"]["livenet_static_exists"])
        self.assertTrue(rep["flashcua"]["livenet_dylib_exists"])

    def test_orchestrator_dual_engine_switch_and_routing(self) -> None:
        async def _run() -> None:
            sent: list[dict] = []

            async def fake_send(payload: dict) -> bool:
                sent.append(payload)
                return True

            orig_engine = orchestrator.state.execution_engine
            orig_running = orchestrator.state.running_task
            orig_hist = list(orchestrator.state.completed_history)
            orig_q = orchestrator.state.queued_items[:]
            orig_paused = orchestrator.state.listening_paused

            try:
                orchestrator.state.listening_paused = False
                orchestrator.state.running_task = None
                orchestrator.state.queued_items.clear()

                with (
                    patch.object(orchestrator, "send_host_json", side_effect=fake_send),
                    patch.object(orchestrator.flashcua_bridge, "resolve_host_config", new=AsyncMock(return_value={
                        "profile_name": "test",
                        "mode": "native_quic",
                        "relay": "127.0.0.1:9000",
                        "key": "k",
                        "size": "1280x736",
                        "tick_ms": 100,
                        "keep_pointer": True,
                        "overlay": True,
                        "exact_only": False,
                        "prompt_file": "",
                    })),
                    patch.object(orchestrator.flashcua_bridge, "stop", new=AsyncMock()),
                    patch.object(orchestrator.brain, "decide_next_actions_stream", side_effect=AssertionError("Classic brain must not run in flashcua mode")),
                    patch.object(orchestrator.brain, "decide_next_actions", side_effect=AssertionError("Classic brain must not run in flashcua mode")),
                ):
                    await orchestrator.post_mode(orchestrator.ModeBody(execution_engine="flashcua"))
                    self.assertEqual(orchestrator.state.execution_engine, "flashcua")
                    self.assertTrue(any(m.get("type") == "set_execution_engine" and m.get("execution_engine") == "flashcua" for m in sent))

                    # Enqueue routes to flashcua_say, not Classic queue
                    res = await orchestrator.post_enqueue(orchestrator.EnqueueBody(instruction="打开计算器", source="api"))
                    self.assertTrue(res["ok"])
                    task_id = res["task"]["id"]
                    self.assertEqual(len(orchestrator.state.queued_items), 0)
                    say_msgs = [m for m in sent if m.get("type") == "flashcua_say"]
                    self.assertEqual(len(say_msgs), 1)
                    self.assertEqual(say_msgs[0]["run_id"], task_id)
                    self.assertEqual(say_msgs[0]["text"], "打开计算器")

                    # Unified voice commit routes to flashcua_say
                    orchestrator.state.current_utterance_text = "点一下右上角"
                    await orchestrator.commit_utterance("jev_turn")
                    say_msgs = [m for m in sent if m.get("type") == "flashcua_say"]
                    self.assertEqual(len(say_msgs), 2)
                    self.assertEqual(say_msgs[1]["text"], "点一下右上角")

                    # Stop sends flashcua_stop
                    await orchestrator.post_stop(orchestrator.StopBody(clear_queue=True, reason="test_stop"))
                    await asyncio.sleep(0.02)
                    self.assertTrue(any(m.get("type") == "flashcua_stop" for m in sent))
                    self.assertIsNone(orchestrator.state.running_task)

                    # Speculative prewarm & continuous speech are no-ops in flashcua mode
                    sent_before = len(sent)
                    await orchestrator.maybe_speculative_prewarm("打开浏览器")
                    await orchestrator.maybe_advance_continuous_speech("asr")
                    self.assertEqual(len(sent), sent_before)

                    # Switch back to classic restores state cleanly
                    await orchestrator.post_mode(orchestrator.ModeBody(execution_engine="classic"))
                    self.assertEqual(orchestrator.state.execution_engine, "classic")
                    self.assertTrue(any(m.get("type") == "set_execution_engine" and m.get("execution_engine") == "classic" for m in sent))
            finally:
                orchestrator.state.execution_engine = orig_engine
                orchestrator.state.running_task = orig_running
                orchestrator.state.completed_history = orig_hist
                orchestrator.state.queued_items = orig_q
                orchestrator.state.listening_paused = orig_paused

        asyncio.run(_run())

    def test_mcp_set_mode_supports_execution_engine(self) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True, "execution_engine": "flashcua"}
        mock_resp.raise_for_status.return_value = None
        mock_client = MagicMock()
        mock_client.post.return_value = mock_resp

        out = mcp_server._call_tool(mock_client, "skydive_set_mode", {"execution_engine": "flashcua", "dry_run": True})
        self.assertEqual(out["execution_engine"], "flashcua")
        called_url, = mock_client.post.call_args.args
        self.assertTrue(called_url.endswith("/mode"))
        self.assertEqual(mock_client.post.call_args.kwargs["json"], {"execution_engine": "flashcua", "dry_run": True})

        schema = next(t["inputSchema"] for t in mcp_server.TOOLS if t["name"] == "skydive_set_mode")
        self.assertIn("execution_engine", schema["properties"])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(FlashCUAIntegrationTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.wasSuccessful():
        print("ALL FLASHCUA INTEGRATION TESTS PASSED")
        raise SystemExit(0)
    raise SystemExit(1)
