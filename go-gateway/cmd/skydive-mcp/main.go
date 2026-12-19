package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

const ProtocolVersion = "2024-11-05"

var Tools = []map[string]any{
	{
		"name":        "skydive_status",
		"description": "Get Skydive gateway connection status, session state, and active execution modes (GET /status).",
		"inputSchema": map[string]any{"type": "object", "properties": map[string]any{}, "additionalProperties": false},
	},
	{
		"name":        "skydive_enqueue",
		"description": "Enqueue a natural-language desktop control instruction (POST /enqueue).",
		"inputSchema": map[string]any{
			"type": "object",
			"properties": map[string]any{
				"instruction": map[string]any{"type": "string"},
				"wait":        map[string]any{"type": "boolean", "default": false},
				"timeout_sec": map[string]any{"type": "number", "default": 30},
			},
			"required":             []string{"instruction"},
			"additionalProperties": false,
		},
	},
	{
		"name":        "skydive_stop",
		"description": "Emergency stop active execution and bump epoch (POST /stop).",
		"inputSchema": map[string]any{
			"type": "object",
			"properties": map[string]any{
				"clear_queue": map[string]any{"type": "boolean", "default": false},
			},
			"additionalProperties": false,
		},
	},
	{
		"name":        "skydive_set_mode",
		"description": "Configure cursorless, dry_run, continuous_execution, speed_profile, or voice_engine (POST /mode).",
		"inputSchema": map[string]any{
			"type": "object",
			"properties": map[string]any{
				"cursorless":           map[string]any{"type": "boolean"},
				"dry_run":              map[string]any{"type": "boolean"},
				"continuous_execution": map[string]any{"type": "boolean"},
				"speed_profile":        map[string]any{"type": "string"},
				"voice_engine":         map[string]any{"type": "string"},
			},
			"additionalProperties": false,
		},
	},
	{
		"name":        "skydive_metrics",
		"description": "Retrieve Doherty-threshold P50/P95 latency metrics and SkillCache statistics.",
		"inputSchema": map[string]any{"type": "object", "properties": map[string]any{}, "additionalProperties": false},
	},
	{
		"name":        "skydive_observe",
		"description": "Observe current frontmost app, window title, active URL, and UI/OCR elements (GET /observe).",
		"inputSchema": map[string]any{
			"type": "object",
			"properties": map[string]any{
				"include_image": map[string]any{"type": "boolean", "default": false},
			},
			"additionalProperties": false,
		},
	},
	{
		"name":        "skydive_app_notes",
		"description": "Manage per-app user notes injected only when that app is active (/app-notes).",
		"inputSchema": map[string]any{
			"type": "object",
			"properties": map[string]any{
				"action": map[string]any{"type": "string", "enum": []string{"list", "add", "remove", "clear"}},
				"app":    map[string]any{"type": "string"},
				"note":   map[string]any{"type": "string"},
				"index":  map[string]any{"type": "integer"},
			},
			"required":             []string{"action"},
			"additionalProperties": false,
		},
	},
}

func baseURL() string {
	u := os.Getenv("SKYDIVE_ORCHESTRATOR_HTTP")
	if u == "" {
		u = "http://127.0.0.1:18762"
	}
	return strings.TrimRight(u, "/")
}

func httpJSON(client *http.Client, method, endpoint string, body any) (any, error) {
	var r io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		r = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, endpoint, r)
	if err != nil {
		return nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode >= 400 {
		return nil, fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(data)))
	}
	var out any
	if err := json.Unmarshal(data, &out); err != nil {
		return nil, err
	}
	return out, nil
}

func callTool(client *http.Client, name string, args map[string]any) (any, error) {
	base := baseURL()
	switch name {
	case "skydive_status":
		return httpJSON(client, http.MethodGet, base+"/status", nil)
	case "skydive_enqueue":
		inst, _ := args["instruction"].(string)
		if strings.TrimSpace(inst) == "" {
			return nil, fmt.Errorf("instruction is required")
		}
		return httpJSON(client, http.MethodPost, base+"/enqueue", map[string]any{"instruction": inst, "source": "mcp"})
	case "skydive_stop":
		cq, _ := args["clear_queue"].(bool)
		return httpJSON(client, http.MethodPost, base+"/stop", map[string]any{"clear_queue": cq, "reason": "mcp_stop"})
	case "skydive_set_mode":
		return httpJSON(client, http.MethodPost, base+"/mode", args)
	case "skydive_metrics":
		m, err := httpJSON(client, http.MethodGet, base+"/metrics", nil)
		if err != nil {
			return nil, err
		}
		sk, err := httpJSON(client, http.MethodGet, base+"/skills", nil)
		if err != nil {
			return nil, err
		}
		return map[string]any{"metrics": m, "skills": sk}, nil
	case "skydive_observe":
		inc := "0"
		if b, _ := args["include_image"].(bool); b {
			inc = "1"
		}
		return httpJSON(client, http.MethodGet, base+"/observe?include_image="+inc, nil)
	case "skydive_app_notes":
		action, _ := args["action"].(string)
		switch strings.ToLower(strings.TrimSpace(action)) {
		case "list":
			return httpJSON(client, http.MethodGet, base+"/app-notes", nil)
		case "add":
			app, _ := args["app"].(string)
			note, _ := args["note"].(string)
			return httpJSON(client, http.MethodPost, base+"/app-notes", map[string]any{"app": app, "note": note})
		case "remove":
			app, _ := args["app"].(string)
			q := url.Values{"app": {app}}
			if idx, ok := args["index"].(float64); ok {
				q.Set("index", strconv.Itoa(int(idx)))
			}
			return httpJSON(client, http.MethodDelete, base+"/app-notes?"+q.Encode(), nil)
		case "clear":
			return httpJSON(client, http.MethodDelete, base+"/app-notes", nil)
		default:
			return nil, fmt.Errorf("unsupported action: %s", action)
		}
	default:
		return nil, fmt.Errorf("unknown tool: %s", name)
	}
}

func handleRequest(client *http.Client, req map[string]any) map[string]any {
	id, hasID := req["id"]
	method, _ := req["method"].(string)
	params, _ := req["params"].(map[string]any)
	reply := func(res any) map[string]any {
		if !hasID || id == nil {
			return nil
		}
		return map[string]any{"jsonrpc": "2.0", "id": id, "result": res}
	}
	switch method {
	case "initialize":
		return reply(map[string]any{
			"protocolVersion": ProtocolVersion,
			"capabilities":    map[string]any{"tools": map[string]any{}},
			"serverInfo":      map[string]any{"name": "skydive-macos-go", "version": "3.0.0"},
		})
	case "notifications/initialized", "ping":
		return reply(map[string]any{})
	case "tools/list":
		return reply(map[string]any{"tools": Tools})
	case "tools/call":
		name, _ := params["name"].(string)
		args, _ := params["arguments"].(map[string]any)
		if args == nil {
			args = map[string]any{}
		}
		out, err := callTool(client, name, args)
		if err != nil {
			return reply(map[string]any{
				"content": []map[string]any{{"type": "text", "text": "Error: " + err.Error()}},
				"isError": true,
			})
		}
		txt, _ := json.Marshal(out)
		return reply(map[string]any{
			"content": []map[string]any{{"type": "text", "text": string(txt)}},
			"isError": false,
		})
	default:
		if !hasID || id == nil {
			return nil
		}
		return map[string]any{
			"jsonrpc": "2.0",
			"id":      id,
			"error":   map[string]any{"code": -32601, "message": "method not found: " + method},
		}
	}
}

func main() {
	client := &http.Client{Timeout: 35 * time.Second}
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	enc := json.NewEncoder(os.Stdout)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var req map[string]any
		if err := json.Unmarshal([]byte(line), &req); err != nil {
			continue
		}
		if resp := handleRequest(client, req); resp != nil {
			_ = enc.Encode(resp)
		}
	}
}
