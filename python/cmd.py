#!/usr/bin/env python3
"""Direct CLI & interactive REPL for Vokie Dive orchestrator."""

from __future__ import annotations

import argparse
import importlib.util as _importlib_util
import json
import os
from pathlib import Path as _Path
import sys
import time
from typing import Any

# Preserve stdlib `cmd.Cmd` when `PYTHONPATH=python` causes stdlib callers
# (e.g. `pdb` inside pytest) to resolve `import cmd` to `python/cmd.py`.
_STDLIB_CMD_PATH = _Path(os.__file__).resolve().parent / "cmd.py"
if _STDLIB_CMD_PATH.is_file() and _STDLIB_CMD_PATH != _Path(__file__).resolve():
    _stdlib_spec = _importlib_util.spec_from_file_location("_stdlib_cmd", _STDLIB_CMD_PATH)
    if _stdlib_spec is not None and _stdlib_spec.loader is not None:
        _stdlib_cmd = _importlib_util.module_from_spec(_stdlib_spec)
        _stdlib_spec.loader.exec_module(_stdlib_cmd)
        Cmd = _stdlib_cmd.Cmd
        PROMPT = _stdlib_cmd.PROMPT
        IDENTCHARS = _stdlib_cmd.IDENTCHARS

import httpx


def orchestrator_base_url() -> str:
    return os.environ.get("SKYDIVE_ORCHESTRATOR_HTTP", "http://127.0.0.1:18762").rstrip("/")


def format_coreai_status(coreai_cfg: dict[str, Any] | None) -> str:
    ca = coreai_cfg if isinstance(coreai_cfg, dict) else {}
    if not ca:
        return "unknown"
    if not ca.get("enabled"):
        return f"disabled (available={bool(ca.get('available'))})"
    if ca.get("loaded"):
        return f"ready ({ca.get('load_ms', 0)} ms)"
    if ca.get("available"):
        return "available (lazy)"
    return "missing runtime/model"


def format_status_summary(
    status_data: dict[str, Any],
    vlm_cfg: dict[str, Any] | None = None,
) -> str:
    cfg = vlm_cfg if isinstance(vlm_cfg, dict) else {}
    backend = status_data.get("vlm_backend") or cfg.get("backend") or "unknown"
    model = status_data.get("vlm_model") or cfg.get("model") or cfg.get("cached_remote_model") or "auto"
    url = status_data.get("vlm_url") or cfg.get("url") or "(local)"
    cooldown = cfg.get("remote_in_cooldown", False)
    coreai_str = format_coreai_status(cfg.get("coreai"))
    host_ok = bool(status_data.get("host_connected"))
    jev_ok = bool(status_data.get("jev_connected"))

    lines = [
        f"VLM: {backend} | model={model} | url={url}" + (" [COOLDOWN]" if cooldown else ""),
        f"CoreAI ANE: {coreai_str} | Host={'connected' if host_ok else 'disconnected'} | JEV={'connected' if jev_ok else 'disconnected'}",
    ]
    rt = status_data.get("running_task")
    if isinstance(rt, dict):
        lines.append(
            f"Running [{rt.get('id', '')}]: {rt.get('instruction', '')} -> {rt.get('step_text', '')} ({rt.get('elapsed_ms', 0)} ms)"
        )
    else:
        lines.append("Running: (idle)")
    queued = status_data.get("queued_tasks") or []
    if queued:
        lines.append(f"Queued ({len(queued)}): " + ", ".join(str(q.get("instruction", "")) for q in queued[:3]))
    return "\n".join(lines)


def format_task_result(task: dict[str, Any]) -> str:
    status = str(task.get("status", "unknown"))
    tags = task.get("accel_tags") or []
    tags_str = ",".join(str(t) for t in tags) if tags else "none"
    elapsed_ms = task.get("elapsed_ms", 0)
    vlm_calls = task.get("vlm_calls", 0)
    fast_hits = task.get("fast_hits", 0)
    summary = str(task.get("summary") or task.get("step_text") or "")
    return (
        f"status={status} | tags=[{tags_str}] | elapsed_ms={elapsed_ms} | "
        f"vlm_calls={vlm_calls} | fast_hits={fast_hits} | summary={summary}"
    )


def find_task_in_status(
    status_data: dict[str, Any],
    task_id: str,
) -> tuple[str, dict[str, Any] | None]:
    for item in reversed(status_data.get("completed_history") or []):
        if isinstance(item, dict) and item.get("id") == task_id:
            return "completed", item
    rt = status_data.get("running_task")
    if isinstance(rt, dict) and rt.get("id") == task_id:
        return "running", rt
    for item in status_data.get("queued_tasks") or []:
        if isinstance(item, dict) and item.get("id") == task_id:
            return "queued", item
    return "unknown", None


def _fetch_status_and_config(client: httpx.Client, base_url: str) -> tuple[dict[str, Any], dict[str, Any]]:
    st = client.get(f"{base_url}/status")
    st.raise_for_status()
    cfg_data: dict[str, Any] = {}
    try:
        cfg_resp = client.get(f"{base_url}/vlm-config")
        if cfg_resp.status_code == 200:
            cfg_data = cfg_resp.json().get("config") or {}
    except Exception:
        pass
    return st.json(), cfg_data


def _post_stop(client: httpx.Client, base_url: str, reason: str = "cli_stop") -> bool:
    try:
        resp = client.post(
            f"{base_url}/stop",
            json={"clear_queue": False, "reason": reason},
            timeout=5.0,
        )
        return resp.status_code == 200
    except Exception:
        return False


def run_once(
    instruction: str,
    *,
    base_url: str,
    source: str = "cli_direct",
    poll_interval: float = 0.25,
    client: httpx.Client | None = None,
) -> int:
    text = instruction.strip()
    if not text:
        print("Instruction cannot be empty.", file=sys.stderr)
        return 1

    owns_client = client is None
    cli = client or httpx.Client(timeout=10.0)
    try:
        resp = cli.post(
            f"{base_url}/enqueue",
            json={"instruction": text, "source": source},
        )
        resp.raise_for_status()
        payload = resp.json()
        task = payload.get("task") or {}
        task_id = str(task.get("id") or "")
        if not task_id:
            print(f"Unexpected /enqueue response: {payload}", file=sys.stderr)
            return 1

        last_step_text: str | None = None
        missing_polls = 0
        while True:
            st_resp = cli.get(f"{base_url}/status")
            st_resp.raise_for_status()
            st_data = st_resp.json()
            loc, found = find_task_in_status(st_data, task_id)
            if loc == "completed" and found is not None:
                cur_step = str(found.get("step_text") or "")
                if cur_step and cur_step != last_step_text:
                    print(f"[step] {cur_step}", flush=True)
                print(format_task_result(found), flush=True)
                return 0 if found.get("status") == "completed" else 1
            if loc in ("running", "queued") and found is not None:
                missing_polls = 0
                cur_step = str(found.get("step_text") or loc)
                if cur_step != last_step_text:
                    print(f"[step] {cur_step}", flush=True)
                    last_step_text = cur_step
            else:
                missing_polls += 1
                if missing_polls >= 8:
                    print(f"Task {task_id} no longer visible in /status.", file=sys.stderr)
                    return 1
            time.sleep(poll_interval)
    finally:
        if owns_client:
            cli.close()


def run_repl(base_url: str) -> int:
    with httpx.Client(timeout=10.0) as client:
        try:
            st_data, cfg_data = _fetch_status_and_config(client, base_url)
            print(format_status_summary(st_data, cfg_data), flush=True)
        except Exception as exc:
            print(f"[warn] Cannot reach orchestrator at {base_url}: {exc}", file=sys.stderr)

        print("Enter an instruction to run immediately (/stop, /status, /metrics, /quit).", flush=True)
        while True:
            try:
                line = input("vokie> ").strip()
            except EOFError:
                print()
                return 0
            except KeyboardInterrupt:
                print()
                continue

            if not line:
                continue
            low = line.lower()
            if low in ("/quit", "/exit", "quit", "exit"):
                return 0
            if low == "/stop":
                ok = _post_stop(client, base_url, reason="cli_stop")
                print("Stopped current task." if ok else "Failed to send /stop.", flush=True)
                continue
            if low == "/status":
                try:
                    st_data, cfg_data = _fetch_status_and_config(client, base_url)
                    print(format_status_summary(st_data, cfg_data), flush=True)
                except Exception as exc:
                    print(f"Error querying /status: {exc}", file=sys.stderr)
                continue
            if low == "/metrics":
                try:
                    m = client.get(f"{base_url}/metrics")
                    m.raise_for_status()
                    print(json.dumps(m.json(), ensure_ascii=False, indent=2), flush=True)
                except Exception as exc:
                    print(f"Error querying /metrics: {exc}", file=sys.stderr)
                continue

            try:
                run_once(line, base_url=base_url, source="cli_direct", client=client)
            except KeyboardInterrupt:
                print("\n[interrupt] Sending /stop ...", flush=True)
                _post_stop(client, base_url, reason="cli_interrupt")
            except Exception as exc:
                print(f"Error: {exc}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cmd.py",
        description="Vokie Dive direct CLI / REPL for orchestrator (default: http://127.0.0.1:18762).",
    )
    parser.add_argument(
        "instruction",
        nargs="*",
        help="Optional instruction to execute immediately. Omit to enter interactive REPL.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print current VLM backend, CoreAI ANE status, and running task, then exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base_url = orchestrator_base_url()
    if args.status:
        with httpx.Client(timeout=5.0) as client:
            try:
                st_data, cfg_data = _fetch_status_and_config(client, base_url)
                print(format_status_summary(st_data, cfg_data), flush=True)
                return 0
            except Exception as exc:
                print(f"Cannot reach orchestrator at {base_url}: {exc}", file=sys.stderr)
                return 1

    if args.instruction:
        return run_once(" ".join(args.instruction), base_url=base_url, source="cli_direct")

    return run_repl(base_url)


if __name__ == "__main__":
    raise SystemExit(main())
