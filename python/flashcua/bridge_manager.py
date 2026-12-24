"""Lifecycle manager for the optional local FlashCUA OpenAI-compatible QUIC bridge."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import secrets
import socket
import sys
from typing import Any

from flashcua.config import _build_host_runtime_config, _normalize_openai_base, has_pyav, validate_remote_endpoint_security

BRIDGE_SCRIPT = Path(__file__).resolve().parent / "openai_bridge.py"


def _is_tcp_listening(host: str, port: int, timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class FlashCUABridgeManager:
    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._port: int = 0
        self._key: str = ""
        self._signature: tuple[Any, ...] | None = None
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def status_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "port": self._port if self.running else None,
            "pyav_available": has_pyav(),
        }

    async def resolve_host_config(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Ensure bridge subprocess matches profile (if `openai_bridge`) and return runtime config for SkydiveHost."""
        mode = profile.get("mode", "native_quic")
        if mode != "openai_bridge":
            await self.stop()
            return _build_host_runtime_config(
                profile,
                relay=str(profile.get("relay") or "").strip(),
                key=str(profile.get("key") or ""),
                exact_only=False,
            )

        base_url = _normalize_openai_base(str(profile.get("url") or ""))
        api_key = str(profile.get("api_key") or "").strip()
        model = str(profile.get("model") or "qwen4-35b-a3b").strip()
        port = int(profile.get("bridge_port") or 18765)
        thinking = bool(profile.get("thinking", True))
        effort = str(profile.get("reasoning_effort") or "low").strip().lower()
        max_turns = int(profile.get("max_turns") or 25)
        size = str(profile.get("size") or "1280x736")

        if not base_url:
            await self.stop()
            return _build_host_runtime_config(profile, relay="", key="", exact_only=not has_pyav())

        validate_remote_endpoint_security(base_url, api_key)

        sig = (base_url, api_key, model, port, thinking, effort, max_turns, size)
        async with self._lock:
            if self.running and self._signature == sig and self._port == port:
                return _build_host_runtime_config(
                    profile,
                    relay=f"127.0.0.1:{self._port}",
                    key=self._key,
                    exact_only=not has_pyav(),
                )
            await self._stop_unlocked()
            key = secrets.token_hex(16)
            env = os.environ.copy()
            env.update({
                "OPENAI_BASE_URL": base_url,
                "OPENAI_API_KEY": api_key,
                "OPENAI_MODEL": model,
                "FLASHCUA_BRIDGE_PORT": str(port),
                "LIVE_KEY": key,
                "BRIDGE_THINKING": "1" if thinking else "0",
                "BRIDGE_REASONING_EFFORT": effort,
                "BRIDGE_MAX_TURNS": str(max_turns),
                "BRIDGE_SIZE": size,
            })
            self._proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-u",
                str(BRIDGE_SCRIPT),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._port = port
            self._key = key
            self._signature = sig

            for _ in range(40):
                if self._proc.returncode is not None:
                    err = (await self._proc.stderr.read()).decode("utf-8", errors="ignore").strip() if self._proc.stderr else ""
                    await self._stop_unlocked()
                    raise RuntimeError(f"FlashCUA OpenAI bridge failed to start: {err[:240]}")
                if _is_tcp_listening("127.0.0.1", port):
                    break
                await asyncio.sleep(0.1)

        return _build_host_runtime_config(
            profile,
            relay=f"127.0.0.1:{port}",
            key=key,
            exact_only=not has_pyav(),
        )

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()

    async def _stop_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        self._signature = None
        self._port = 0
        self._key = ""
        if proc is None:
            return
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
