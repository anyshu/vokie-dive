"""Vokie Dive environment and runtime diagnostics CLI (redacted, safe to share)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import httpx
import importlib.util

from redact import redact_obj, redact_text

ROOT_DIR = Path(__file__).resolve().parent.parent
HOST_APP = ROOT_DIR / "macos-host" / ".build" / "release" / "SkydiveHost.app"
LIVENET_A = ROOT_DIR / "native" / "livenet" / "target" / "release" / "liblivenet.a"
LIVENET_DYLIB = ROOT_DIR / "native" / "livenet" / "target" / "release" / "liblivenet_mac.dylib"
if not LIVENET_DYLIB.exists():
    LIVENET_DYLIB = ROOT_DIR / "native" / "livenet" / "target" / "release" / "liblivenet.dylib"
DEFAULT_JEV_URL = os.environ.get("SKYDIVE_JEV_HTTP", "http://127.0.0.1:18761").rstrip("/")
DEFAULT_ORCH_URL = os.environ.get("SKYDIVE_ORCHESTRATOR_HTTP", "http://127.0.0.1:18762").rstrip("/")


def _check_codesign(app_path: Path) -> dict[str, Any]:
    if not app_path.exists():
        return {
            "exists": False,
            "signed": False,
            "summary": "missing",
            "hint": "Run ./build.sh to compile and package SkydiveHost.app",
        }
    try:
        proc = subprocess.run(
            ["codesign", "-dv", str(app_path)],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        raw = (proc.stderr or proc.stdout or "").strip()
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        authority = next((ln for ln in lines if ln.startswith("Authority=") or ln.startswith("Signature=")), "")
        return {
            "exists": True,
            "signed": proc.returncode == 0,
            "summary": redact_text(authority or (lines[0] if lines else "unknown")),
            "hint": "" if proc.returncode == 0 else "Re-sign via ./build.sh",
        }
    except Exception as exc:
        return {
            "exists": True,
            "signed": False,
            "summary": redact_text(str(exc)),
            "hint": "Ensure macOS codesign tool is available",
        }


def run_diagnostics(
    jev_url: str = DEFAULT_JEV_URL,
    orch_url: str = DEFAULT_ORCH_URL,
    timeout_sec: float = 2.5,
) -> dict[str, Any]:
    """Collect redacted runtime diagnostics without raising if services are offline."""
    venv_py = ROOT_DIR / ".venv" / "bin" / "python"
    host_info = _check_codesign(HOST_APP)

    jev_info: dict[str, Any] = {"ok": False, "url": jev_url, "error": "", "hint": ""}
    orch_info: dict[str, Any] = {"ok": False, "url": orch_url, "error": "", "hint": ""}
    vlm_info: dict[str, Any] = {"ok": False, "config": {}}
    flashcua_info: dict[str, Any] = {
        "ok": False,
        "livenet_static_exists": LIVENET_A.exists(),
        "livenet_dylib_exists": LIVENET_DYLIB.exists(),
        "pyav_available": importlib.util.find_spec("av") is not None,
        "config": {},
    }
    notes_info: dict[str, Any] = {"ok": False, "apps_count": 0}

    with httpx.Client(timeout=timeout_sec) as client:
        try:
            rj = client.get(f"{jev_url}/health")
            rj.raise_for_status()
            jev_info["ok"] = True
            jev_info["detail"] = redact_obj(rj.json())
        except Exception as exc:
            jev_info["error"] = redact_text(str(exc))
            jev_info["hint"] = "Start jev_worker via ./run.sh (expected on 127.0.0.1:18761)"

        try:
            ro = client.get(f"{orch_url}/status")
            ro.raise_for_status()
            st = redact_obj(ro.json())
            orch_info["ok"] = True
            orch_info["host_connected"] = bool(st.get("host_connected"))
            orch_info["jev_connected"] = bool(st.get("jev_connected"))
            orch_info["vlm_backend"] = st.get("vlm_backend", "")
            orch_info["vlm_model"] = st.get("vlm_model", "")
            orch_info["voice_engine"] = st.get("voice_engine", "")
            orch_info["execution_engine"] = st.get("execution_engine", "classic")
            orch_info["flashcua_status"] = st.get("flashcua_status", {})
            orch_info["modes"] = {
                "cursorless": bool(st.get("cursorless")),
                "dry_run": bool(st.get("dry_run")),
                "continuous_execution": bool(st.get("continuous_execution")),
            }
            orch_info["skill_cache_count"] = int(st.get("skill_cache_count", 0) or 0)
            if not orch_info["host_connected"]:
                orch_info["hint"] = "Launch SkydiveHost.app so it connects to /host WebSocket"
        except Exception as exc:
            orch_info["error"] = redact_text(str(exc))
            orch_info["hint"] = "Start orchestrator via ./run.sh (expected on 127.0.0.1:18762)"

        if orch_info["ok"]:
            try:
                rv = client.get(f"{orch_url}/vlm-config")
                if rv.status_code == 200:
                    vlm_info["ok"] = True
                    vlm_info["config"] = redact_obj(rv.json())
            except Exception as exc:
                vlm_info["error"] = redact_text(str(exc))

            try:
                rf = client.get(f"{orch_url}/flashcua-config")
                if rf.status_code == 200:
                    flashcua_info["ok"] = True
                    flashcua_info["config"] = redact_obj(rf.json())
            except Exception as exc:
                flashcua_info["error"] = redact_text(str(exc))

            try:
                rn = client.get(f"{orch_url}/app-notes")
                if rn.status_code == 200:
                    data = rn.json()
                    notes_map = data.get("notes") if isinstance(data, dict) else {}
                    notes_info["ok"] = True
                    notes_info["apps_count"] = len(notes_map) if isinstance(notes_map, dict) else 0
            except Exception as exc:
                notes_info["error"] = redact_text(str(exc))

    hints: list[str] = []
    if not venv_py.exists():
        hints.append("Local .venv not found; create it or set SKYDIVE_PYTHON.")
    for item in (host_info, jev_info, orch_info):
        h = item.get("hint")
        if h:
            hints.append(str(h))

    report: dict[str, Any] = {
        "python": {
            "executable": sys.executable,
            "version": sys.version.split()[0],
            "venv_exists": venv_py.exists(),
        },
        "host_app": host_info,
        "jev_worker": jev_info,
        "orchestrator": orch_info,
        "vlm_config": vlm_info,
        "flashcua": flashcua_info,
        "app_notes": notes_info,
        "hints": hints,
    }
    return redact_obj(report)


def _format_human(report: dict[str, Any]) -> str:
    py = report["python"]
    host = report["host_app"]
    jev = report["jev_worker"]
    orch = report["orchestrator"]
    notes = report["app_notes"]

    lines = [
        "=== Vokie Dive Doctor ===",
        f"[OK] Python: {py['version']} ({py['executable']})",
        f"[{'OK' if py['venv_exists'] else 'WARN'}] .venv present: {py['venv_exists']}",
        f"[{'OK' if host['exists'] and host['signed'] else 'WARN'}] SkydiveHost.app: {host['summary']}",
        f"[{'OK' if jev['ok'] else 'DOWN'}] jev_worker ({jev['url']}): {'healthy' if jev['ok'] else jev.get('error', 'unreachable')}",
    ]
    fc = report.get("flashcua") or {}
    lines.append(
        f"[{'OK' if fc.get('livenet_static_exists') and fc.get('livenet_dylib_exists') else 'WARN'}] "
        f"FlashCUA livenet: static={fc.get('livenet_static_exists')}, dylib={fc.get('livenet_dylib_exists')}, "
        f"pyav={fc.get('pyav_available')}"
    )
    if orch["ok"]:
        lines.append(
            f"[OK] orchestrator ({orch['url']}): host={'connected' if orch['host_connected'] else 'disconnected'}, "
            f"jev={'connected' if orch['jev_connected'] else 'disconnected'}, "
            f"engine={orch.get('execution_engine', 'classic')}, "
            f"vlm={orch['vlm_backend']}/{orch['vlm_model']}, "
            f"voice={orch['voice_engine']}, skills={orch['skill_cache_count']}"
        )
        lines.append(
            f"[OK] modes: cursorless={orch['modes']['cursorless']}, "
            f"dry_run={orch['modes']['dry_run']}, "
            f"continuous={orch['modes']['continuous_execution']}"
        )
        lines.append(f"[{'OK' if notes['ok'] else 'WARN'}] app-notes apps: {notes['apps_count']}")
    else:
        lines.append(f"[DOWN] orchestrator ({orch['url']}): {orch.get('error', 'unreachable')}")

    if report.get("hints"):
        lines.append("\nNext steps:")
        for h in report["hints"]:
            lines.append(f"  - {h}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Vokie Dive runtime diagnostics")
    parser.add_argument("--json", action="store_true", help="Output redacted JSON report")
    parser.add_argument("--jev-url", default=DEFAULT_JEV_URL, help="jev_worker base URL")
    parser.add_argument("--orch-url", default=DEFAULT_ORCH_URL, help="orchestrator base URL")
    args = parser.parse_args(argv)

    report = run_diagnostics(jev_url=args.jev_url, orch_url=args.orch_url)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_human(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
