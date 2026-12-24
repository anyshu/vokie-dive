"""Native Model Context Protocol (MCP) stdio JSON-RPC 2.0 server for Skydive MVP."""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

import httpx

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "skydive-macos", "version": "1.0.0"}
TERMINAL_STATUSES = {"completed", "cancelled", "failed"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "skydive_status",
        "description": "Get Skydive orchestrator connection status, voice queue, scratchpad, and active execution modes (GET /status).",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "skydive_enqueue",
        "description": "Enqueue a natural-language desktop control instruction to Skydive orchestrator (POST /enqueue), optionally waiting for completion.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "instruction": {
                    "type": "string",
                    "description": "Natural-language desktop control instruction to execute.",
                },
                "wait": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether to wait until the task reaches a terminal state.",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": 30,
                    "description": "Maximum seconds to wait when wait=true.",
                },
            },
            "required": ["instruction"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skydive_stop",
        "description": "Emergency stop the currently running Skydive task and optionally clear queued tasks (POST /stop).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "clear_queue": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether to clear queued tasks as well.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "skydive_set_mode",
        "description": "Configure Skydive execution engine (classic|flashcua) and modes: cursorless, dry_run, and continuous_execution (POST /mode).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "execution_engine": {
                    "type": "string",
                    "enum": ["classic", "flashcua"],
                    "description": "Switch active desktop control engine between classic (AX/OCR/SoM) and flashcua (RIL/QUIC).",
                },
                "cursorless": {
                    "type": "boolean",
                    "description": "Enable or disable cursorless direct AX execution (classic engine).",
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "Enable or disable safe dry-run preview mode.",
                },
                "continuous_execution": {
                    "type": "boolean",
                    "description": "Enable or disable continuous live-speech execution mode (classic engine).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "skydive_metrics",
        "description": "Retrieve Doherty-threshold P50/P95 latency metrics (GET /metrics) and SkillCache statistics (GET /skills).",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "skydive_observe",
        "description": "Observe the current frontmost app, window title, active URL, and visible UI/OCR elements (GET /observe).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_image": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether to include base64 screenshot image data in the response.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "skydive_app_notes",
        "description": "Manage per-app user notes injected only when that app is active (/app-notes).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "add", "remove", "clear"],
                    "description": "Operation to perform on per-app notes.",
                },
                "app": {
                    "type": "string",
                    "description": "Target application name (required for add, optional for remove).",
                },
                "note": {
                    "type": "string",
                    "description": "Short instruction note to add for the app (required for add).",
                },
                "index": {
                    "type": "integer",
                    "description": "Optional 0-based note index to remove.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]


def _log(msg: str) -> None:
    print(f"[skydive-mcp] {msg}", file=sys.stderr, flush=True)


def _orchestrator_base_url() -> str:
    return os.environ.get("SKYDIVE_ORCHESTRATOR_HTTP", "http://127.0.0.1:18762").rstrip("/")


def _write_response(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _call_tool(client: httpx.Client, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    base = _orchestrator_base_url()

    if name == "skydive_status":
        r = client.get(f"{base}/status")
        r.raise_for_status()
        return r.json()

    if name == "skydive_enqueue":
        instruction = str(arguments.get("instruction", "")).strip()
        if not instruction:
            raise ValueError("instruction is required and cannot be empty")
        wait = bool(arguments.get("wait", False))
        timeout_sec = float(arguments.get("timeout_sec", 30))

        r = client.post(
            f"{base}/enqueue",
            json={"instruction": instruction, "source": "mcp"},
        )
        r.raise_for_status()
        enq = r.json()
        task_obj = enq.get("task") or {}
        task_id = task_obj.get("id")
        if not wait or not task_id:
            return enq

        deadline = time.monotonic() + max(0.1, timeout_sec)
        while time.monotonic() < deadline:
            st_resp = client.get(f"{base}/status")
            st_resp.raise_for_status()
            st = st_resp.json()
            for item in st.get("completed_history") or []:
                if item.get("id") == task_id and item.get("status") in TERMINAL_STATUSES:
                    return {"ok": True, "waited": True, "task": item}
            time.sleep(0.05)
        raise TimeoutError(f"Timed out after {timeout_sec}s waiting for task {task_id}")

    if name == "skydive_stop":
        clear_queue = bool(arguments.get("clear_queue", False))
        r = client.post(
            f"{base}/stop",
            json={"clear_queue": clear_queue, "reason": "mcp_stop"},
        )
        r.raise_for_status()
        return r.json()

    if name == "skydive_set_mode":
        body: dict[str, Any] = {}
        if "execution_engine" in arguments and arguments["execution_engine"] is not None:
            body["execution_engine"] = str(arguments["execution_engine"])
        if "cursorless" in arguments and arguments["cursorless"] is not None:
            body["cursorless"] = bool(arguments["cursorless"])
        if "dry_run" in arguments and arguments["dry_run"] is not None:
            body["dry_run"] = bool(arguments["dry_run"])
        if "continuous_execution" in arguments and arguments["continuous_execution"] is not None:
            body["continuous_execution"] = bool(arguments["continuous_execution"])
        r = client.post(f"{base}/mode", json=body)
        r.raise_for_status()
        return r.json()

    if name == "skydive_metrics":
        rm = client.get(f"{base}/metrics")
        rm.raise_for_status()
        rs = client.get(f"{base}/skills")
        rs.raise_for_status()
        return {"metrics": rm.json(), "skills": rs.json()}

    if name == "skydive_observe":
        include_image = 1 if bool(arguments.get("include_image", False)) else 0
        r = client.get(f"{base}/observe", params={"include_image": include_image})
        r.raise_for_status()
        return r.json()

    if name == "skydive_app_notes":
        action = str(arguments.get("action", "")).strip().lower()
        if action == "list":
            r = client.get(f"{base}/app-notes")
            r.raise_for_status()
            return r.json()
        if action == "add":
            app_name = str(arguments.get("app", "")).strip()
            note_txt = str(arguments.get("note", "")).strip()
            if not app_name or not note_txt:
                raise ValueError("app and note are required when action='add'")
            r = client.post(f"{base}/app-notes", json={"app": app_name, "note": note_txt})
            r.raise_for_status()
            return r.json()
        if action == "remove":
            params: dict[str, Any] = {}
            app_name = str(arguments.get("app", "")).strip()
            if not app_name:
                raise ValueError("app is required when action='remove'")
            params["app"] = app_name
            if arguments.get("index") is not None:
                params["index"] = int(arguments["index"])
            r = client.delete(f"{base}/app-notes", params=params)
            r.raise_for_status()
            return r.json()
        if action == "clear":
            r = client.delete(f"{base}/app-notes")
            r.raise_for_status()
            return r.json()
        raise ValueError(f"Unsupported skydive_app_notes action: {action}")

    raise ValueError(f"Unknown tool: {name}")


def handle_request(client: httpx.Client, req: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request and return a response dict or None for notifications."""
    has_id = "id" in req and req["id"] is not None
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}

    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }
        return {"jsonrpc": "2.0", "id": req_id, "result": result} if has_id else None

    if method == "notifications/initialized":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}} if has_id else None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}} if has_id else None

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}} if has_id else None

    if method == "tools/call":
        tool_name = str(params.get("name", ""))
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        try:
            tool_result = _call_tool(client, tool_name, arguments)
            mcp_result = {
                "content": [{"type": "text", "text": json.dumps(tool_result, ensure_ascii=False)}],
                "isError": False,
            }
        except Exception as exc:
            _log(f"tools/call {tool_name} failed: {exc}")
            mcp_result = {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": mcp_result} if has_id else None

    if not has_id:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    _log(f"Starting MCP stdio server -> {_orchestrator_base_url()}")
    with httpx.Client(timeout=10.0) as client:
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            raw = line.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
            except Exception as exc:
                _log(f"Invalid JSON input: {exc}")
                _write_response(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue

            if not isinstance(req, dict):
                _write_response(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"},
                    }
                )
                continue

            try:
                resp = handle_request(client, req)
            except Exception as exc:
                _log(f"Unhandled request error: {exc}")
                if "id" in req and req["id"] is not None:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "error": {"code": -32603, "message": f"Internal error: {exc}"},
                    }
                else:
                    resp = None

            if resp is not None:
                _write_response(resp)
    _log("EOF received, shutting down cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
