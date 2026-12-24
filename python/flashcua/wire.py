"""Wire framing and ctypes wrapper for native/livenet (ported from FlashCUA/live/wire.py)."""

from __future__ import annotations

import ctypes as C
import json
import os
from pathlib import Path
import struct
import threading
import zlib

# up
FRAME, AUDIO, SAY, CTRL = 1, 130, 131, 132
# down
LOG, TOKENS = 133, 193

_frame = struct.Struct("<IdIHHIHH")
NONE, OFF = 0xFFFFFFFF, 0xFFFF
_act = struct.Struct("<IIBH")

ROOT_DIR = Path(__file__).resolve().parents[2]


def find_livenet_dylib() -> str:
    env_path = os.environ.get("FLASHCUA_LIVENET", "").strip() or os.environ.get("LIVENET", "").strip()
    if env_path and Path(env_path).exists():
        return env_path
    candidates = [
        ROOT_DIR / "native/livenet/target/release/liblivenet_mac.dylib",
        ROOT_DIR / "native/livenet/target/release/liblivenet.dylib",
        ROOT_DIR / "native/livenet/target/release/liblivenet.so",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    raise FileNotFoundError(f"liblivenet not found in {[str(c) for c in candidates]}")


def frame(n: int, t: float, base: int, w: int, h: int, acted: int, payload: bytes, x: int = OFF, y: int = OFF) -> bytes:
    return _frame.pack(n, t, base, w, h, acted, x, y) + payload


def parse_frame(b: bytes):
    return (*_frame.unpack_from(b), memoryview(b)[_frame.size:])


def whole(pixels: bytes | bytearray) -> bytes:
    return b"KEY1" + zlib.compress(pixels, 1)


class OutOfStep(Exception):
    """The two ends do not share the same base picture; a fresh keyframe is needed."""


class Film:
    """H.265 decoder for one session (requires optional PyAV package)."""

    def __init__(self) -> None:
        import av

        self.c = av.CodecContext.create("hevc", "r")
        self.c.thread_count = 4
        self.c.thread_type = "SLICE"
        self.av = av
        self.next = 0

    def apply(self, body, prev, w: int, h: int, out) -> None:
        import numpy as np

        if len(body) < 8:
            raise OutOfStep("incomplete video header")
        T = body[5]
        if not T or w % T or h % T:
            raise OutOfStep("video tiles do not cover the frame")
        n = body[6] | (body[7] << 8)
        th, tw = h // T, w // T
        k = 8 + (th * tw + 7) // 8
        if len(body) <= k:
            raise OutOfStep("incomplete video payload")
        m = np.unpackbits(np.frombuffer(body, np.uint8, k - 8, 8), bitorder="little")[: th * tw].astype(bool).reshape(th, tw)
        if n != self.next:
            raise OutOfStep(f"picture {n} came, {self.next} was due")
        self.next = (n + 1) & 0xFFFF
        try:
            f = self.c.decode(self.av.Packet(bytes(body[k:])))
        except Exception as e:
            raise OutOfStep(f"decode error: {e!r}"[:120]) from e
        if len(f) != 1 or f[0].is_corrupt or (f[0].width, f[0].height) != (w, h):
            raise OutOfStep(f"{len(f)} pictures came out" + (", damaged" if f and f[0].is_corrupt else ""))
        new = f[-1].reformat(
            format="rgb24",
            src_colorspace="ITU709",
            dst_colorspace="ITU709",
            src_color_range="MPEG",
            dst_color_range="JPEG",
        ).to_ndarray()
        o = np.frombuffer(out, np.uint8).reshape((h, w, 3))
        if prev is None or m.all():
            o[:] = new
            return
        o[:] = np.frombuffer(prev, np.uint8).reshape((h, w, 3))
        for y in np.flatnonzero(m.any(1)):
            x = np.flatnonzero(m[y])
            a, b = x[0], x[-1] + 1
            s = slice(y * T, (y + 1) * T)
            if m[y, a:b].all():
                o[s, a * T : b * T] = new[s, a * T : b * T]
            else:
                for i in x:
                    o[s, i * T : (i + 1) * T] = new[s, i * T : (i + 1) * T]


def say(t: float, text: str) -> bytes:
    return struct.pack("<d", t) + text.encode("utf-8")


def parse_say(b: bytes) -> tuple[float, str]:
    return struct.unpack_from("<d", b)[0], bytes(b[8:]).decode("utf-8")


def tokens(acts: list[tuple[int, int, bool, bytes]]) -> bytes:
    return b"".join([bytes([len(acts)])] + [_act.pack(n, f, fin, len(t)) + t for n, f, fin, t in acts])


def parse_tokens(b: bytes) -> list[tuple[int, int, bool, str]]:
    out = []
    i = 1
    for _ in range(b[0]):
        n, f, fin, k = _act.unpack_from(b, i)
        i += _act.size
        out.append((n, f, bool(fin), bytes(b[i : i + k]).decode("utf-8")))
        i += k
    return out


def ctrl(**k) -> bytes:
    return json.dumps(k).encode("utf-8")


class Info(C.Structure):
    _fields_ = [
        ("kind", C.c_uint32),
        ("id", C.c_uint32),
        ("len", C.c_uint64),
        ("took_us", C.c_uint64),
    ]


class Net:
    def __init__(self, lib: str | None = None) -> None:
        lib_path = lib or find_livenet_dylib()
        l = self.l = C.CDLL(lib_path)
        for f, res, args in (
            ("ln_connect", C.c_void_p, [C.c_char_p]),
            ("ln_probe", C.c_int64, [C.c_char_p]),
            ("ln_listen", C.c_void_p, [C.c_uint16]),
            ("ln_accept", C.c_void_p, [C.c_void_p, C.c_uint64]),
            ("ln_send", C.c_uint32, [C.c_void_p, C.c_uint32, C.c_char_p, C.c_uint64]),
            ("ln_recv", C.c_int32, [C.c_void_p, C.c_void_p, C.c_uint64, C.c_uint64, C.POINTER(Info)]),
            ("ln_waiting", C.c_uint64, [C.c_void_p]),
            ("ln_rtt_us", C.c_uint64, [C.c_void_p]),
            ("ln_close", None, [C.c_void_p]),
        ):
            x = getattr(l, f)
            x.restype, x.argtypes = res, args

    def probe(self, relay: str) -> int:
        return int(self.l.ln_probe(relay.encode("utf-8")))

    def connect(self, relay: str) -> Link:
        p = self.l.ln_connect(relay.encode("utf-8"))
        if not p:
            raise ConnectionError("could not connect")
        return Link(self.l, p)

    def listen(self, port: int):
        return self.l.ln_listen(port)

    def accept(self, listener, ms: int) -> Link | None:
        p = self.l.ln_accept(listener, ms)
        return Link(self.l, p) if p else None


class Link:
    def __init__(self, l, p) -> None:
        self.l = l
        self.p = p
        self.buf = C.create_string_buffer(8 << 20)
        self.info = l.ln_recv.argtypes[4]._type_()
        self._sending = threading.Lock()
        self._receiving = threading.Lock()

    def _ptr(self):
        if self.p is None:
            raise ConnectionError("closed")
        return self.p

    def send(self, kind: int, data: bytes) -> int:
        with self._sending:
            return int(self.l.ln_send(self._ptr(), kind, bytes(data), len(data)))

    def waiting(self) -> int:
        with self._sending:
            return int(self.l.ln_waiting(self._ptr()))

    def rtt(self) -> float:
        with self._sending:
            return float(self.l.ln_rtt_us(self._ptr())) / 1e3

    def recv(self, ms: float) -> tuple[int, bytes] | None:
        with self._receiving:
            r = self.l.ln_recv(self._ptr(), self.buf, len(self.buf), int(ms * 1e3), C.byref(self.info))
            if r == -1:
                raise ConnectionError("closed")
            if r == 1:
                return int(self.info.kind), C.string_at(self.buf, self.info.len)
            return None

    def close(self) -> None:
        with self._receiving, self._sending:
            if self.p is not None:
                self.l.ln_close(self.p)
                self.p = None
