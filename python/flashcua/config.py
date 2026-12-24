"""Independent configuration store and connectivity testers for FlashCUA engine.

Persists profiles to `.flashcua_profiles.json`, completely separate from Classic's `.vlm_profiles.json`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
from urllib.parse import urlparse

import httpx

ROOT_DIR = Path(__file__).resolve().parents[2]
FLASHCUA_PROFILES_JSON = ROOT_DIR / ".flashcua_profiles.json"


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s or s.upper() == "EMPTY":
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}***{s[-4:]}"


def has_pyav() -> bool:
    return importlib.util.find_spec("av") is not None


def validate_size(raw: str | None) -> str:
    s = (raw or "").strip().lower()
    if "x" in s:
        parts = s.split("x", 1)
        try:
            w, h = int(parts[0]), int(parts[1])
            if 32 <= w <= 65504 and 32 <= h <= 65504 and w % 32 == 0 and h % 32 == 0:
                return f"{w}x{h}"
        except ValueError:
            pass
    return "1280x736"


def validate_remote_endpoint_security(url: str, api_key: str | None) -> None:
    """Reject sending non-empty API keys over plaintext HTTP to non-loopback/non-LAN hosts."""
    clean_url = (url or "").strip()
    clean_key = (api_key or "").strip()
    if not clean_url or not clean_key or clean_key.upper() == "EMPTY":
        return
    lower = clean_url.lower()
    if lower.startswith("https://"):
        return
    parsed = urlparse(clean_url if "://" in clean_url else f"http://{clean_url}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return
    except ValueError:
        pass
    raise ValueError(
        f"拒绝通过明文 HTTP 向公网地址 ({host}) 发送 API Key，请改用 https://（本地/内网仍可用 http://）"
    )


def _read_home_endpoint_readonly() -> dict[str, str]:
    ep_path = Path.home() / "live" / "endpoint.json"
    if not ep_path.exists():
        return {}
    try:
        obj = json.loads(ep_path.read_text(encoding="utf-8"))
        if isinstance(obj, dict):
            return {
                "relay": str(obj.get("relay") or "").strip(),
                "key": str(obj.get("key") or ""),
            }
    except Exception:
        pass
    return {}


def _default_flashcua_profiles() -> dict[str, Any]:
    home_ep = _read_home_endpoint_readonly()
    relay = os.environ.get("FLASHCUA_RELAY", "").strip() or home_ep.get("relay", "")
    key = os.environ.get("FLASHCUA_KEY", "") or home_ep.get("key", "")
    size = validate_size(os.environ.get("FLASHCUA_SIZE", "1280x736"))
    try:
        tick_ms = max(16, min(2000, int(os.environ.get("FLASHCUA_TICK_MS", "100"))))
    except ValueError:
        tick_ms = 100
    keep_pointer = os.environ.get("FLASHCUA_KEEP_POINTER", "1") != "0"
    overlay = os.environ.get("FLASHCUA_OVERLAY", "1") != "0"
    prompt_file = os.environ.get("FLASHCUA_PROMPT_FILE", "").strip()

    bridge_url = os.environ.get("FLASHCUA_BRIDGE_URL", "").strip()
    bridge_model = os.environ.get("FLASHCUA_BRIDGE_MODEL", "").strip() or "qwen4-35b-a3b"
    bridge_key = os.environ.get("FLASHCUA_BRIDGE_API_KEY", "").strip()
    try:
        bridge_port = max(1024, min(65535, int(os.environ.get("FLASHCUA_BRIDGE_PORT", "18765"))))
    except ValueError:
        bridge_port = 18765

    profiles = [
        {
            "id": "flashcua-native",
            "name": "默认 FlashCUA QUIC 服务",
            "mode": "native_quic",
            "relay": relay,
            "key": key,
            "url": "",
            "model": "",
            "api_key": "",
            "bridge_port": bridge_port,
            "thinking": True,
            "reasoning_effort": "low",
            "max_turns": 25,
            "size": size,
            "tick_ms": tick_ms,
            "keep_pointer": keep_pointer,
            "overlay": overlay,
            "prompt_file": prompt_file,
        },
        {
            "id": "flashcua-openai-bridge",
            "name": "FlashCUA OpenAI 模型桥接",
            "mode": "openai_bridge",
            "relay": "",
            "key": "",
            "url": bridge_url,
            "model": bridge_model,
            "api_key": bridge_key,
            "bridge_port": bridge_port,
            "thinking": True,
            "reasoning_effort": "low",
            "max_turns": 25,
            "size": size,
            "tick_ms": tick_ms,
            "keep_pointer": keep_pointer,
            "overlay": overlay,
            "prompt_file": prompt_file,
        },
    ]
    return {"active_id": "flashcua-native", "profiles": profiles}


def normalize_profile(entry: dict[str, Any]) -> dict[str, Any]:
    mode = str(entry.get("mode") or "native_quic").strip().lower()
    if mode not in ("native_quic", "openai_bridge"):
        mode = "native_quic"
    effort = str(entry.get("reasoning_effort") or "low").strip().lower()
    if effort not in ("low", "medium", "high"):
        effort = "low"
    try:
        bridge_port = max(1024, min(65535, int(entry.get("bridge_port") or 18765)))
    except (TypeError, ValueError):
        bridge_port = 18765
    try:
        max_turns = max(1, min(100, int(entry.get("max_turns") or 25)))
    except (TypeError, ValueError):
        max_turns = 25
    try:
        tick_ms = max(16, min(2000, int(entry.get("tick_ms") or 100)))
    except (TypeError, ValueError):
        tick_ms = 100

    return {
        "id": str(entry.get("id") or "").strip(),
        "name": str(entry.get("name") or entry.get("id") or "未命名 FlashCUA 配置").strip(),
        "mode": mode,
        "relay": str(entry.get("relay") or "").strip(),
        "key": str(entry.get("key") or ""),
        "url": str(entry.get("url") or "").strip(),
        "model": str(entry.get("model") or "").strip(),
        "api_key": str(entry.get("api_key") or "").strip(),
        "bridge_port": bridge_port,
        "thinking": bool(entry.get("thinking", True)),
        "reasoning_effort": effort,
        "max_turns": max_turns,
        "size": validate_size(str(entry.get("size") or "1280x736")),
        "tick_ms": tick_ms,
        "keep_pointer": bool(entry.get("keep_pointer", True)),
        "overlay": bool(entry.get("overlay", True)),
        "prompt_file": str(entry.get("prompt_file") or "").strip(),
    }


def load_flashcua_profiles(profiles_path: Path | None = None) -> dict[str, Any]:
    path = profiles_path or FLASHCUA_PROFILES_JSON
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("profiles"), list):
                profs = [normalize_profile(p) for p in data["profiles"] if isinstance(p, dict) and p.get("id")]
                if profs:
                    active_id = str(data.get("active_id") or profs[0]["id"])
                    if not any(p["id"] == active_id for p in profs):
                        active_id = profs[0]["id"]
                    return {"active_id": active_id, "profiles": profs}
        except Exception:
            pass
    seeded = _default_flashcua_profiles()
    try:
        save_flashcua_profiles(seeded, profiles_path=path)
    except Exception:
        pass
    return seeded


def save_flashcua_profiles(data: dict[str, Any], profiles_path: Path | None = None) -> None:
    path = profiles_path or FLASHCUA_PROFILES_JSON
    payload = {
        "active_id": str(data.get("active_id") or ""),
        "profiles": [normalize_profile(p) for p in (data.get("profiles") or []) if isinstance(p, dict) and p.get("id")],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def get_active_flashcua_profile(profiles_path: Path | None = None) -> dict[str, Any]:
    store = load_flashcua_profiles(profiles_path=profiles_path)
    for p in store["profiles"]:
        if p["id"] == store["active_id"]:
            return p
    return store["profiles"][0]


def sanitize_flashcua_profiles_for_ui(data: dict[str, Any]) -> dict[str, Any]:
    sanitized: list[dict[str, Any]] = []
    for raw in data.get("profiles") or []:
        p = normalize_profile(raw)
        sanitized.append({
            "id": p["id"],
            "name": p["name"],
            "mode": p["mode"],
            "relay": p["relay"],
            "has_key": bool(p["key"]),
            "key_masked": mask_secret(p["key"]),
            "url": p["url"],
            "model": p["model"],
            "has_api_key": bool(p["api_key"] and p["api_key"].upper() != "EMPTY"),
            "api_key_masked": mask_secret(p["api_key"]),
            "bridge_port": p["bridge_port"],
            "thinking": p["thinking"],
            "reasoning_effort": p["reasoning_effort"],
            "max_turns": p["max_turns"],
            "size": p["size"],
            "tick_ms": p["tick_ms"],
            "keep_pointer": p["keep_pointer"],
            "overlay": p["overlay"],
            "prompt_file": p["prompt_file"],
        })
    return {
        "active_id": str(data.get("active_id") or ""),
        "profiles": sanitized,
    }


def _build_host_runtime_config(profile: dict[str, Any], relay: str, key: str, exact_only: bool) -> dict[str, Any]:
    return {
        "profile_name": profile["name"],
        "mode": profile["mode"],
        "relay": relay,
        "key": key,
        "size": profile["size"],
        "tick_ms": profile["tick_ms"],
        "keep_pointer": profile["keep_pointer"],
        "overlay": profile["overlay"],
        "exact_only": exact_only,
        "prompt_file": profile["prompt_file"],
    }


def _normalize_openai_base(url: str) -> str:
    clean = (url or "").strip().rstrip("/")
    if not clean:
        return ""
    if "://" not in clean:
        clean = "http://" + clean
    if not clean.endswith("/v1"):
        clean = clean + "/v1"
    return clean


async def probe_native_quic_rtt(relay: str, key: str, timeout_sec: float = 8.0) -> dict[str, Any]:
    """Run `ln_probe` in an isolated short-lived subprocess so LIVE_KEY never mutates parent env."""
    target = (relay or "").strip()
    if not target:
        return {"ok": False, "message": "请填写 relay 地址（格式：host:port）"}
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(ROOT_DIR / 'python')!r})\n"
        "from flashcua.wire import Net\n"
        "n = Net()\n"
        f"us = n.probe({target!r})\n"
        "print(json.dumps({'us': us}))\n"
    )
    env = os.environ.copy()
    env["LIVE_KEY"] = key or ""

    def _run() -> dict[str, Any]:
        try:
            proc = subprocess.run(
                [sys.executable, "-c", code],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "probe failed").strip()
                return {"ok": False, "message": f"QUIC 探测失败：{err[:200]}"}
            out = json.loads((proc.stdout or "{}").strip().splitlines()[-1])
            us = int(out.get("us", -1))
            if us < 0:
                err = (proc.stderr or "").strip()
                return {"ok": False, "message": f"直连路径未建立（请检查 relay/key/UDP 端口）{': ' + err[:120] if err else ''}"}
            rtt_ms = round(us / 1000.0, 2)
            return {"ok": True, "rtt_ms": rtt_ms, "message": f"QUIC 探测成功，直连 RTT：{rtt_ms:.2f} ms"}
        except subprocess.TimeoutExpired:
            return {"ok": False, "message": f"QUIC 探测超时（>{timeout_sec:.0f}s）"}
        except Exception as exc:
            return {"ok": False, "message": f"QUIC 探测异常：{exc}"}

    return await asyncio.to_thread(_run)


async def test_openai_bridge_target(url: str, model: str, api_key: str | None) -> dict[str, Any]:
    base_url = _normalize_openai_base(url)
    if not base_url:
        return {"ok": False, "message": "请填写 Base URL", "models": []}
    try:
        validate_remote_endpoint_security(base_url, api_key)
    except ValueError as exc:
        return {"ok": False, "message": str(exc), "models": []}

    headers: dict[str, str] = {}
    if api_key and api_key.strip() and api_key.strip().upper() != "EMPTY":
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{base_url}/models", headers=headers)
            r.raise_for_status()
            data = r.json()
            models = [
                str(m.get("id"))
                for m in (data.get("data") or [])
                if isinstance(m, dict) and m.get("id")
            ]
            hint = f"（PyAV {'已安装，支持 H.265' if has_pyav() else '未安装，自动使用 KEY1/RTD1'}）"
            if model and models and model not in models:
                return {
                    "ok": True,
                    "models": models,
                    "pyav_available": has_pyav(),
                    "message": f"连通成功，发现 {len(models)} 个模型；但未匹配到 {model} {hint}",
                }
            return {
                "ok": True,
                "models": models,
                "pyav_available": has_pyav(),
                "message": f"连通成功，发现 {len(models)} 个模型 {hint}",
            }
    except Exception as exc:
        return {"ok": False, "message": f"连接失败：{exc}", "models": []}
