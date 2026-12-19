package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"
)

func TestAllSevenMCPTools(t *testing.T) {
	mockGW := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/status":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "session_mode": "command"})
		case "/enqueue":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "task": map[string]any{"id": "t1"}})
		case "/stop":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
		case "/mode":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
		case "/metrics":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "director_p50_ms": 210})
		case "/skills":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "skills": []any{}})
		case "/observe":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "frontmost_app": "Microsoft Word"})
		case "/app-notes":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "notes": map[string]any{"Mail": []string{"Best"}}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer mockGW.Close()
	_ = os.Setenv("SKYDIVE_ORCHESTRATOR_HTTP", mockGW.URL)
	defer os.Unsetenv("SKYDIVE_ORCHESTRATOR_HTTP")

	client := &http.Client{Timeout: 5 * time.Second}
	listResp := handleRequest(client, map[string]any{"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
	tools := listResp["result"].(map[string]any)["tools"].([]map[string]any)
	if len(tools) != 7 {
		t.Fatalf("expected 7 MCP tools, got %d", len(tools))
	}

	required := []string{
		"skydive_status",
		"skydive_enqueue",
		"skydive_stop",
		"skydive_set_mode",
		"skydive_metrics",
		"skydive_observe",
		"skydive_app_notes",
	}
	seen := map[string]bool{}
	for _, tl := range tools {
		seen[tl["name"].(string)] = true
	}
	for _, name := range required {
		if !seen[name] {
			t.Fatalf("missing required MCP tool: %s", name)
		}
	}

	for i, tc := range []struct {
		name string
		args map[string]any
	}{
		{"skydive_status", map[string]any{}},
		{"skydive_enqueue", map[string]any{"instruction": "打开 Word"}},
		{"skydive_stop", map[string]any{"clear_queue": true}},
		{"skydive_set_mode", map[string]any{"cursorless": true}},
		{"skydive_metrics", map[string]any{}},
		{"skydive_observe", map[string]any{"include_image": false}},
		{"skydive_app_notes", map[string]any{"action": "list"}},
	} {
		resp := handleRequest(client, map[string]any{
			"jsonrpc": "2.0",
			"id":      i + 10,
			"method":  "tools/call",
			"params":  map[string]any{"name": tc.name, "arguments": tc.args},
		})
		res := resp["result"].(map[string]any)
		if isErr, _ := res["isError"].(bool); isErr {
			t.Fatalf("tool %s returned error: %v", tc.name, res)
		}
	}
}
