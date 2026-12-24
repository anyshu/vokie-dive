"""Standalone local OpenAI-compatible QUIC bridge for FlashCUAEngine.

Adapted from FlashCUA/live/openai_bridge.py (gitbfb/main @ 0e33fe9):
- Speaks exact FlashCUA QUIC/wire protocol via `native/livenet`.
- Supports KEY1, RTD1 (pure zlib + numpy), and H265 (when optional PyAV is installed).
- Embedded default Vokie Dive RIL system prompt template (zero dependency on external repos).
- Never overwrites ~/live/endpoint.json unless `--write-home-endpoint` is explicitly passed.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
from pathlib import Path
import queue
import secrets
import sys
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Any

import httpx
import numpy as np
from PIL import Image

PKG_DIR = Path(__file__).resolve().parent
PYTHON_DIR = PKG_DIR.parent
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

from flashcua import ril, wire  # noqa: E402

DEFAULT_PROMPT_TEMPLATE = r"""You are Vokie Dive, a real-time desktop AI assistant operating {MACHINE} for a user who watches and talks to you. You get a new screenshot about ten times a second, and the screen goes on changing while you think.

Use a mouse and keyboard to interact with a computer, and take screenshots.
* This is an interface to a desktop GUI.
* Some applications may take time to start or process actions, so you may need to wait and take successive screenshots to see the results of your actions.
* The screen's resolution is {SIZE}.
* Earlier screenshots in the conversation are kept smaller, to save space; the newest one is always full size, and coordinates always refer to it.
* Whenever you intend to move the cursor to click on an element like an icon, you should consult a screenshot to determine the coordinates of the element before moving the cursor.
* If you tried clicking on a program or link but it failed to load, even after waiting, try adjusting your cursor position so that the tip of the cursor visually falls on the element that you want to click.
* Make sure to click any buttons, links, icons, etc with the cursor tip in the center of the element. Don't click boxes on their edges unless asked.

Use RIL to invoke the desktop endpoints below. Enclose the complete program in « and ».
{COORDINATES}
click!X,Y: left click. right!X,Y: right click. middle!X,Y: middle click.
double!X,Y: double click. triple!X,Y: triple click. move!X,Y: move pointer.
click! and right! without coordinates click at the current pointer position.
drag!X1,Y1,X2,Y2: drag from the first point to the second point.
keydown!KEY: press keys and keep them held down until keyup!; several at once: keydown!shift,right. keyup!KEY: let go of them; keyup! alone lets go of every held key.
mousedown!X,Y: press the left button there and keep it down; move!X,Y while it is down drags. mouseup!X,Y or mouseup!: let go of it.
Use these when something has to stay pressed, as in games. Each screenshot says what is held down. Let go when it is no longer needed.
Append a tuple of keys to any mouse event to hold those keys during that action:
click!128,128,(shift,) or scroll!-3,500,500,(ctrl,). Release the modifiers after the action.
key!ctrl,a: press keys in order and release them in reverse order; separate key names with commas.
Quote keys other than identifiers, including numeric keys and the reserved words on, off, nil: key!ctrl,"+".
type!"text": type a quoted string. answer!"text": answer using a quoted string.
In strings, escape quotes, backslashes and newlines; preserve the decoded text exactly.
Escape literal « and » inside strings as \u00ab and \u00bb. The opening « is reserved outside strings; spell it as \u00ab in Action prose.
scroll!N: signed integer wheel steps (negative down, positive up), magnitude 0–10.
scroll!N,X,Y: scroll with an explicit pointer location; zero only moves the pointer.
noop!: leave the desktop unchanged and look at the next screenshot.
done!"text": terminate successfully, when everything the user asked for is done. The text tells the user in one short sentence what you did, or what you found when they asked for something (the answer itself, with its numbers or names).
fail!"text": terminate unsuccessfully, saying why in a few words.
To show the user something rather than do it (where something is, how something is done, or when they ask you to point at, circle or write something on the screen), draw on top of the screen:
point!X,Y: point at a place. mark!X1,Y1,X2,Y2: circle the area between two corners. arrow!X1,Y1,X2,Y2: an arrow from the first point to the second.
note!X,Y,"text": a short note on the screen at that place. clear!: take all your drawings away.
Drawings are for the user only: they are not in your screenshots and need no waiting. point!, mark! and arrow! fade by themselves after 5 seconds; a note stays until the user closes it, or until clear!.
Only one event at a time: every program holds exactly one event, never several joined with >. After it you get new screenshots, and you choose the next event from them. To wait, answer «noop!»: new screenshots keep coming by themselves.
Collapsed screenshots appear as: This screenshot has been collapsed.
a.) After an action, wait until its effect shows on the screen. While it has not shown, answer «noop!» and look at the next screenshot; keep waiting for at least 1 s.
b.) Never take an action without the target visible on screen.
The user's own words come in their messages, after a screenshot. They are a raw transcript of speech."""


def now_ms() -> float:
    return time.monotonic() * 1000.0


def build_system_prompt(width: int = 1280, height: int = 720, template: str | None = None) -> str:
    tpl = (template or DEFAULT_PROMPT_TEMPLATE).strip()
    return (
        tpl.replace("{MACHINE}", "macOS")
        .replace("{SIZE}", f"{width}x{height}")
        .replace("{FORM}", "")
        .replace("{TIME}", "")
        .replace(
            "{COORDINATES}",
            f"Coordinates are in pixels on the {width}x{height} screen (0..{width - 1}, 0..{height - 1}).",
        )
        + "\nOutput ONLY one RIL program enclosed in « and », with no prose before or after."
    )


def apply_rtd1(body: memoryview | bytes, prev: bytearray, w: int, h: int) -> bytearray:
    """Decode FlashCUA RTD1 changed-tile delta frame into a new RGB buffer."""
    if len(body) < 12 or bytes(body[:4]) != b"RTD1":
        raise wire.OutOfStep("invalid RTD1 header")
    t = body[4] | (body[5] << 8)
    compressed = body[6] | (body[7] << 8)
    count = (body[8] | (body[9] << 8)) | ((body[10] | (body[11] << 8)) << 16)
    if not t or w % t or h % t:
        raise wire.OutOfStep(f"RTD1 tile size {t} does not divide {w}x{h}")
    tw, th = w // t, h // t
    mask_len = (tw * th + 7) // 8
    data_off = 12 + mask_len
    if len(body) < data_off:
        raise wire.OutOfStep("incomplete RTD1 mask")
    mask = np.unpackbits(np.frombuffer(body, np.uint8, mask_len, 12), bitorder="little")[: tw * th]
    idxs = np.flatnonzero(mask)
    if len(idxs) != count:
        raise wire.OutOfStep(f"RTD1 tile count {count} != mask bits {len(idxs)}")
    raw_tiles = zlib.decompress(bytes(body[data_off:])) if compressed else bytes(body[data_off:])
    expected = count * t * t * 3
    if len(raw_tiles) != expected:
        raise wire.OutOfStep(f"RTD1 payload len {len(raw_tiles)} != expected {expected}")
    out = bytearray(prev)
    dst = np.frombuffer(out, np.uint8).reshape((h, w, 3))
    tiles = np.frombuffer(raw_tiles, np.uint8).reshape((count, t, t, 3))
    for k, idx in enumerate(idxs):
        ty, tx = divmod(int(idx), tw)
        dst[ty * t : (ty + 1) * t, tx * t : (tx + 1) * t] = tiles[k]
    return out


def rgb_bytes_to_jpeg_b64(raw: bytearray | bytes, w: int, h: int, quality: int = 80) -> str:
    arr = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3))
    img = Image.fromarray(arr, mode="RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def normalize_ril_reply(raw: str) -> str:
    """Extract only the «...» RIL program and fix minor slips (CJK brackets, unquoted type!, keydown!)."""
    s = (raw or "").strip()
    if "</think>" in s:
        s = s.split("</think>", 1)[1].strip()
    if not s:
        return "«noop!»"
    if "«" not in s and "「" in s and "」" in s:
        s = s.replace("「", "«", 1).replace("」", "»", 1)
    if "«" in s:
        start = s.find("«")
        end = s.find("»", start + 1)
        s = s[start : end + 1] if end != -1 else (s[start:] + "»")
    elif "!" in s:
        for line in reversed(s.splitlines()):
            line = line.strip("<>[]` ")
            if "!" in line:
                s = f"«{line}»"
                break
        else:
            return "«noop!»"
    else:
        return "«noop!»"

    body = s[1:-1].strip()
    if body.startswith("type!") and len(body) > 5 and not body[5:].lstrip().startswith('"'):
        arg = body[5:].strip().replace("\\", "\\\\").replace('"', '\\"')
        s = f'«type!"{arg}"»'
    elif body.startswith("keydown!"):
        arg = body[8:].strip()
        if any(k in arg.lower() for k in ("cmd", "meta", "command", "return", "enter", "space", "tab")):
            s = f"«key!{arg}»"
    return s


def is_terminal_ril(text: str) -> bool:
    reader = ril.Reader()
    for step in reader.feed(text):
        if step[0] == "event" and step[1] in ("done", "fail", "answer"):
            return True
    return False


@dataclass
class Frame:
    n: int
    t_cap: float
    w: int
    h: int
    acted: int
    raw: bytearray
    t_recv: float
    pointer: tuple[int, int] | None


class BridgeSession:
    def __init__(
        self,
        link: wire.Link,
        client: httpx.AsyncClient,
        base_url: str,
        api_key: str,
        model: str,
        width: int = 1280,
        height: int = 736,
    ) -> None:
        self.link = link
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()
        self.closed = False

        self.film: wire.Film | None = None
        self.pix: bytearray | None = None
        self.have: int = wire.NONE
        self.lost = False
        self.latest: Frame | None = None

        self.said: list[str] = []
        self.errors: list[str] = []
        self.resting = True
        self.act_num = 0
        self.need_acted = 0
        self.cancel_event = asyncio.Event()

        self.turns: list[tuple[str, str | None, str]] = []
        self.goal: str = ""
        self.goal_turns: int = 0
        self.max_turns: int = int(os.environ.get("BRIDGE_MAX_TURNS", "25"))
        self.sys_prompt = build_system_prompt(width, height)
        self.units = [max(1, width - 1), max(1, height - 1)]

    def _recv_thread(self) -> None:
        while not self.closed:
            try:
                msg = self.link.recv(50)
            except ConnectionError:
                self.closed = True
                self.loop.call_soon_threadsafe(self.wake.set)
                return
            if msg is None:
                continue
            kind, data = msg
            t = now_ms()
            if kind == wire.FRAME:
                self._on_frame(t, data)
            elif kind == wire.SAY:
                _t_mac, text = wire.parse_say(data)
                text = text.strip()
                if text:
                    self.loop.call_soon_threadsafe(self._on_say, text)
            elif kind == wire.CTRL:
                try:
                    obj = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                if "ping" in obj:
                    self.link.send(wire.LOG, wire.ctrl(pong=obj["ping"], at=now_ms()))
                elif isinstance(obj.get("options"), dict) and isinstance(obj["options"].get("system"), str):
                    sys_opt = obj["options"]["system"].strip()
                    if sys_opt:
                        self.sys_prompt = build_system_prompt(self.units[0] + 1, self.units[1] + 1, template=sys_opt)
                elif obj.get("stop"):
                    self.loop.call_soon_threadsafe(self._on_stop)
                elif "error" in obj:
                    self.loop.call_soon_threadsafe(self._on_error, str(obj["error"]))
                elif "did" in obj:
                    self.loop.call_soon_threadsafe(self.wake.set)

    def _on_say(self, text: str) -> None:
        self.said.append(text)
        self.goal = text if self.resting or not self.goal else f"{self.goal}; {text}"
        self.goal_turns = 0
        self.resting = False
        self.cancel_event.clear()
        self.wake.set()

    def _on_stop(self) -> None:
        self.resting = True
        self.said.clear()
        self.goal = ""
        self.goal_turns = 0
        self.turns.clear()
        self.cancel_event.set()
        self.wake.set()

    def _on_error(self, err: str) -> None:
        self.errors.append(err)
        self.wake.set()

    def _on_frame(self, t: float, b: bytes) -> None:
        n, t_cap, base, w, h, acted, px, py, body = wire.parse_frame(b)
        header = bytes(body[:4])
        whole = header == b"KEY1" or (header == b"H265" and len(body) > 4 and body[4] and base == wire.NONE)
        if self.lost and not whole:
            return
        try:
            if header == b"H265":
                if len(body) < 5:
                    raise wire.OutOfStep("incomplete H265 header")
                if self.film is None or body[4]:
                    self.film = wire.Film()
                raw = bytearray(w * h * 3)
                prev = self.pix if (not whole and self.pix is not None and len(self.pix) == w * h * 3) else None
                self.film.apply(body, prev, w, h, raw)
            elif whole:
                pixels = zlib.decompress(body[4:])
                if len(pixels) != w * h * 3:
                    raise wire.OutOfStep(f"wrong RGB size {len(pixels)} for {w}x{h}")
                raw = bytearray(pixels)
            elif not body:
                if self.pix is None or len(self.pix) != w * h * 3:
                    raise wire.OutOfStep("empty frame with no base")
                raw = self.pix
            elif header == b"RTD1":
                if self.pix is None or len(self.pix) != w * h * 3:
                    raise wire.OutOfStep(f"frame {n}: RTD1 with no matching base")
                raw = apply_rtd1(body, self.pix, w, h)
            else:
                raise wire.OutOfStep(f"unsupported frame delta format {header!r}")
            if base not in (wire.NONE, self.have):
                raise wire.OutOfStep(f"frame {n} base {base} != have {self.have}")
        except (wire.OutOfStep, ValueError, zlib.error, ImportError) as exc:
            self.lost = True
            self.film = None
            self.link.send(wire.LOG, wire.ctrl(resync=n, why=str(exc)))
            return

        self.lost = False
        self.have = n
        self.pix = raw
        if self.units != [w - 1, h - 1]:
            self.units = [w - 1, h - 1]
            self.link.send(wire.LOG, wire.ctrl(units=self.units))
        frame = Frame(
            n=n,
            t_cap=t_cap,
            w=w,
            h=h,
            acted=acted,
            raw=raw,
            t_recv=t,
            pointer=None if px == wire.OFF else (px, py),
        )
        self.loop.call_soon_threadsafe(self._set_latest_frame, frame)

    def _set_latest_frame(self, f: Frame) -> None:
        self.latest = f
        self.wake.set()

    def _build_messages(self, user_text: str, jpeg_b64: str) -> list[dict[str, Any]]:
        sys_text = self.sys_prompt
        if self.goal:
            sys_text += f"\n\nCurrent User Goal (NEVER forget this goal): {self.goal}"
        msgs: list[dict[str, Any]] = [{"role": "system", "content": sys_text}]
        recent = self.turns[-8:]
        for idx, (u_txt, u_img, a_ril) in enumerate(recent):
            keep_img = u_img is not None and idx == len(recent) - 1
            if keep_img:
                u_content: Any = [
                    {"type": "text", "text": u_txt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{u_img}"}},
                ]
            else:
                u_content = f"{u_txt}\n[Earlier screenshot collapsed.]"
            msgs.append({"role": "user", "content": u_content})
            msgs.append({"role": "assistant", "content": a_ril})

        msgs.append({
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{jpeg_b64}"}},
            ],
        })
        return msgs

    async def _run_turn(self, frame: Frame, spoken: list[str], errs: list[str]) -> None:
        self.act_num += 1
        act_id = self.act_num
        t0 = now_ms()

        jpeg_b64 = await asyncio.to_thread(rgb_bytes_to_jpeg_b64, frame.raw, frame.w, frame.h)
        parts: list[str] = []
        if spoken:
            parts.append("User: " + " ".join(spoken))
        if errs:
            parts.append("Previous action error: " + "; ".join(errs))
        if frame.pointer is not None:
            parts.append(f"Pointer is at ({frame.pointer[0]}, {frame.pointer[1]}).")
        if not parts:
            parts.append('Here is the next screenshot. Continue the task or finish with done!"...".')
        user_text = "\n".join(parts)

        messages = self._build_messages(user_text, jpeg_b64)
        thinking_on = os.environ.get("BRIDGE_THINKING", "1").strip() != "0"
        effort = os.environ.get("BRIDGE_REASONING_EFFORT", "low").strip().lower()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.7,
            "top_p": 0.95,
            "max_tokens": 1024 if thinking_on else 96,
            "stream": True,
        }
        if thinking_on:
            if effort in ("low", "medium", "high"):
                payload["reasoning_effort"] = effort
        else:
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        headers: dict[str, str] = {}
        if self.api_key and self.api_key.upper() != "EMPTY":
            headers["Authorization"] = f"Bearer {self.api_key}"

        acc = ""
        first_ms: float | None = None
        last_sent = ""
        try:
            async with self.client.stream(
                "POST",
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=45.0,
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if self.cancel_event.is_set() or self.closed:
                        return
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content")
                    if not piece:
                        continue
                    if first_ms is None:
                        first_ms = now_ms() - t0
                    acc += str(piece)
                    if "«" in acc:
                        stream_txt = acc[acc.find("«") :]
                        if stream_txt != last_sent:
                            self.link.send(
                                wire.TOKENS,
                                wire.tokens([(act_id, frame.n, False, stream_txt.encode("utf-8"))]),
                            )
                            last_sent = stream_txt
        except Exception as exc:
            err_ril = f'«fail!"API error: {str(exc)[:60]}"»'
            self.link.send(wire.TOKENS, wire.tokens([(act_id, frame.n, True, err_ril.encode("utf-8"))]))
            self.resting = True
            return

        if self.cancel_event.is_set() or self.closed:
            return

        final_ril = normalize_ril_reply(acc)
        total_ms = now_ms() - t0
        self.link.send(wire.TOKENS, wire.tokens([(act_id, frame.n, True, final_ril.encode("utf-8"))]))
        self.link.send(wire.LOG, wire.ctrl(turn={"act": act_id, "got": t0, "first": t0 + (first_ms or total_ms)}))
        self.need_acted = act_id
        self.goal_turns += 1
        self.turns.append((user_text, jpeg_b64, final_ril))
        if is_terminal_ril(final_ril) or self.goal_turns >= self.max_turns:
            self.resting = True
            self.goal = ""
            self.goal_turns = 0
            self.turns.clear()

    async def run(self) -> None:
        self.link.send(wire.LOG, wire.ctrl(units=self.units))
        threading.Thread(target=self._recv_thread, daemon=True).start()
        last_used_frame = -1
        last_turn_end = 0.0

        while not self.closed:
            if self.resting and not self.said:
                self.wake.clear()
                await self.wake.wait()
                continue

            frame = self.latest
            if frame is None:
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
                continue

            if not self.said and not self.errors:
                waited = (now_ms() - last_turn_end) / 1000.0
                if (frame.acted < self.need_acted and waited < 1.5) or frame.n == last_used_frame:
                    self.wake.clear()
                    try:
                        await asyncio.wait_for(self.wake.wait(), timeout=0.12)
                    except asyncio.TimeoutError:
                        pass
                    continue

            spoken = list(self.said)
            self.said.clear()
            errs = list(self.errors)
            self.errors.clear()
            last_used_frame = frame.n
            await self._run_turn(frame, spoken, errs)
            last_turn_end = now_ms()


def _parse_size(raw: str) -> tuple[int, int]:
    parts = raw.lower().split("x", 1)
    if len(parts) == 2:
        try:
            w, h = int(parts[0]), int(parts[1])
            if 32 <= w <= 65504 and 32 <= h <= 65504 and w % 32 == 0 and h % 32 == 0:
                return w, h
        except ValueError:
            pass
    return 1280, 736


def _write_home_endpoint_json(port: int, key: str) -> Path:
    ep_dir = Path.home() / "live"
    ep_dir.mkdir(parents=True, exist_ok=True)
    ep_path = ep_dir / "endpoint.json"
    ep_path.write_text(
        json.dumps({"relay": f"127.0.0.1:{port}", "key": key, "asr": "0"}, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(ep_path, 0o600)
    return ep_path


async def main() -> None:
    parser = argparse.ArgumentParser(description="FlashCUA OpenAI-compatible local QUIC bridge")
    parser.add_argument("--write-home-endpoint", action="store_true", help="Explicitly overwrite ~/live/endpoint.json")
    args = parser.parse_args()

    base_url = os.environ.get("OPENAI_BASE_URL", "").strip()
    if base_url and not base_url.rstrip("/").endswith("/v1"):
        base_url = base_url.rstrip("/") + "/v1"
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    model = os.environ.get("OPENAI_MODEL", "").strip() or "qwen4-35b-a3b"
    port = int(os.environ.get("FLASHCUA_BRIDGE_PORT") or os.environ.get("LIVE_PORT", "18765"))
    width, height = _parse_size(os.environ.get("BRIDGE_SIZE", "1280x736"))

    if not base_url:
        raise SystemExit("Set OPENAI_BASE_URL before starting flashcua openai_bridge.py")

    key = os.environ.get("LIVE_KEY", "").strip() or secrets.token_hex(16)
    os.environ["LIVE_KEY"] = key
    if args.write_home_endpoint:
        ep_path = _write_home_endpoint_json(port, key)
        print(f"[flashcua-bridge] Endpoint written to {ep_path}", flush=True)

    net = wire.Net()
    listener = net.listen(port)
    links: queue.Queue[wire.Link] = queue.Queue()

    def accept_loop() -> None:
        while True:
            lnk = net.accept(listener, 1000)
            if lnk is not None:
                links.put(lnk)

    threading.Thread(target=accept_loop, daemon=True).start()
    print(f"[flashcua-bridge] listening on 127.0.0.1:{port} -> {base_url} model={model}", flush=True)

    async with httpx.AsyncClient() as client:
        sess_idx = 0
        while True:
            try:
                link = links.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.05)
                continue
            sess_idx += 1
            sess = BridgeSession(link, client, base_url, api_key, model, width=width, height=height)

            async def supersede_watch() -> None:
                while links.empty() and not sess.closed:
                    await asyncio.sleep(0.05)
                if not sess.closed:
                    sess.closed = True
                    sess.cancel_event.set()
                    sess.wake.set()

            watcher = asyncio.create_task(supersede_watch())
            try:
                await sess.run()
            except Exception as exc:
                print(f"[flashcua-bridge] Session #{sess_idx} error: {exc}", flush=True)
            finally:
                watcher.cancel()
                link.close()


if __name__ == "__main__":
    asyncio.run(main())
