package modelclient

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"vokie-dive/go-gateway/internal/protocol"
)

func clearModelEnvForTest(t *testing.T) {
	t.Helper()
	keys := []string{
		"SKYDIVE_ENV_PATH",
		"SKYDIVE_VLM_BACKEND",
		"SKYDIVE_VLM_URL",
		"SKYDIVE_VLM_MODEL",
		"SKYDIVE_VLM_API_KEY",
		"SKYDIVE_DIRECTOR_URL",
		"SKYDIVE_DIRECTOR_MODEL",
		"SKYDIVE_DIRECTOR_API_KEY",
		"SKYDIVE_COMPOSER_URL",
		"SKYDIVE_COMPOSER_MODEL",
		"SKYDIVE_VISUAL_URL",
		"SKYDIVE_VISUAL_MODEL",
		"SKYDIVE_VISUAL_ENABLED",
		"OPENAI_API_KEY",
	}
	for _, k := range keys {
		t.Setenv(k, "")
	}
}

func TestConfigFromEnvSingleVLMAndThreeBrainDualMode(t *testing.T) {
	t.Run("single vLLM endpoint inherits SKYDIVE_VLM_MODEL for VisualModel and ComposerModel", func(t *testing.T) {
		clearModelEnvForTest(t)
		t.Setenv("SKYDIVE_VLM_BACKEND", "vllm")
		t.Setenv("SKYDIVE_VLM_URL", "http://127.0.0.1:8000/v1")
		t.Setenv("SKYDIVE_VLM_MODEL", "holo4-27b")
		t.Setenv("SKYDIVE_VLM_API_KEY", "test-vllm-key")

		cfg := ConfigFromEnv("", "")
		if cfg.Backend != "vllm" {
			t.Fatalf("expected backend=vllm, got %q", cfg.Backend)
		}
		if cfg.DirectorModel != "holo4-27b" || cfg.ComposerModel != "holo4-27b" || cfg.VisualModel != "holo4-27b" {
			t.Fatalf("expected all 3 models to inherit holo4-27b, got director=%q composer=%q visual=%q",
				cfg.DirectorModel, cfg.ComposerModel, cfg.VisualModel)
		}
		if cfg.VisualURL != "http://127.0.0.1:8000/v1" || cfg.ComposerURL != "http://127.0.0.1:8000/v1" {
			t.Fatalf("expected ComposerURL/VisualURL to share SKYDIVE_VLM_URL, got composer=%q visual=%q",
				cfg.ComposerURL, cfg.VisualURL)
		}
		if cfg.VisualExplicitURL {
			t.Fatalf("expected VisualExplicitURL=false when SKYDIVE_VISUAL_URL is unset")
		}
	})

	t.Run("explicit visual or composer model overrides single VLM inheritance", func(t *testing.T) {
		clearModelEnvForTest(t)
		t.Setenv("SKYDIVE_VLM_BACKEND", "vllm")
		t.Setenv("SKYDIVE_VLM_URL", "http://127.0.0.1:8000/v1")
		t.Setenv("SKYDIVE_VLM_MODEL", "holo4-27b")
		t.Setenv("SKYDIVE_VISUAL_MODEL", "custom-vis")
		t.Setenv("SKYDIVE_COMPOSER_MODEL", "custom-comp")

		cfg := ConfigFromEnv("", "")
		if cfg.VisualModel != "custom-vis" || cfg.ComposerModel != "custom-comp" || cfg.DirectorModel != "holo4-27b" {
			t.Fatalf("unexpected override result: director=%q composer=%q visual=%q",
				cfg.DirectorModel, cfg.ComposerModel, cfg.VisualModel)
		}
	})

	t.Run("cloud three-brain defaults preserved when SKYDIVE_VLM_MODEL is unset", func(t *testing.T) {
		clearModelEnvForTest(t)
		t.Setenv("SKYDIVE_VLM_BACKEND", "openai")
		t.Setenv("SKYDIVE_DIRECTOR_URL", "https://next-api.fazhiplus.com/v1")

		cfg := ConfigFromEnv("", "")
		if cfg.DirectorModel != "qwen4-35b-a3b" {
			t.Fatalf("expected default DirectorModel=qwen4-35b-a3b, got %q", cfg.DirectorModel)
		}
		if cfg.ComposerModel != "Qwen3.8-27B" {
			t.Fatalf("expected default ComposerModel=Qwen3.8-27B, got %q", cfg.ComposerModel)
		}
		if cfg.VisualModel != "deepseek-v4.1-flash" {
			t.Fatalf("expected default VisualModel=deepseek-v4.1-flash, got %q", cfg.VisualModel)
		}
	})
}

func TestBuildVisualUserContentCompactFormattingAndInstalledApps(t *testing.T) {
	var apps []string
	for i := 1; i <= 260; i++ {
		if i == 85 {
			apps = append(apps, "DimAgent")
			continue
		}
		apps = append(apps, fmt.Sprintf("App%03d", i))
	}
	apps = append(apps, "App001", "dimagent") // case-insensitive duplicates should be deduped

	parts := buildVisualUserContent(VisualRequest{
		Goal:          "在测试应用中发送消息",
		FrontmostApp:  "Notes",
		WindowTitle:   "笔记",
		ActiveURL:     "https://example.local/doc",
		InstalledApps: apps,
		UIElements: []protocol.UIElement{
			{ID: 1, Source: "ax", Role: "AXButton", Text: "发送", X: 420, Y: 880, W: 60, H: 30, Href: "https://example.local/send"},
			{ID: 2, Source: "ax", Role: "AXTextField", Text: "", X: 200, Y: 880, W: 180, H: 30},
		},
		OCRElements: []protocol.UIElement{
			{ID: 0, Source: "ocr", Role: "text", Text: "示例文字", X: 120, Y: 240},
		},
		ScreenshotB64: "ZmFrZV9tYWlu",
	})

	if len(parts) != 2 {
		t.Fatalf("expected 2 content parts (text + image), got %d", len(parts))
	}
	text, _ := parts[0]["text"].(string)

	if !strings.HasPrefix(text, "goal: 在测试应用中发送消息\n") {
		t.Fatalf("expected prompt to start with goal line, got:\n%s", text)
	}
	if !strings.Contains(text, "installed_apps: App001, App002,") ||
		!strings.Contains(text, "DimAgent") ||
		strings.Contains(text, "dimagent") ||
		!strings.Contains(text, "App250") ||
		strings.Contains(text, "App251") {
		t.Fatalf("expected installed_apps capped at 250 unique entries (preserving #85 DimAgent), got:\n%s", text)
	}
	if !strings.Contains(text, `[1] button "发送" @(420,880) -> https://example.local/send`) {
		t.Fatalf("expected compact ui_elements format, got:\n%s", text)
	}
	if !strings.Contains(text, `[2] textfield @(200,880)`) {
		t.Fatalf("expected unlabeled element compact format, got:\n%s", text)
	}
	if !strings.Contains(text, `- "示例文字" @(120,240)`) {
		t.Fatalf("expected compact ocr_elements format, got:\n%s", text)
	}
	if strings.Contains(text, `"source":"ax"`) {
		t.Fatalf("expected verbose JSON marshal to be replaced by compact lines, got:\n%s", text)
	}

	// Verify ElementsJSON / OCRJSON fallback path remains compatible
	fallbackParts := buildVisualUserContent(VisualRequest{
		Goal:         "兼容旧字段",
		ElementsJSON: `[{"id":7,"source":"ax","role":"button","text":"确定","x":300,"y":400}]`,
		OCRJSON:      `[{"id":0,"source":"ocr","role":"text","text":"提示","x":150,"y":250}]`,
	})
	fbText, _ := fallbackParts[0]["text"].(string)
	if !strings.Contains(fbText, `[7] button "确定" @(300,400)`) || !strings.Contains(fbText, `- "提示" @(150,250)`) {
		t.Fatalf("expected ElementsJSON/OCRJSON fallback to render compact format, got:\n%s", fbText)
	}
}

func TestVisualPromptAndMaxTokens(t *testing.T) {
	for _, banned := range []string{"凡人修仙传", "100-50-20", "x1≈106"} {
		if strings.Contains(VisualActorSystemPrompt, banned) {
			t.Fatalf("VisualActorSystemPrompt still contains E2E-overfitted token %q", banned)
		}
	}
	for _, required := range []string{"红色编号框", "click_id", "click(x,y)", "installed_apps", "set_slider", "banned_failed_coords"} {
		if !strings.Contains(VisualActorSystemPrompt, required) {
			t.Fatalf("VisualActorSystemPrompt missing required rule token %q", required)
		}
	}

	var gotMaxTokens float64
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var payload map[string]any
		_ = json.Unmarshal(body, &payload)
		gotMaxTokens, _ = payload["max_tokens"].(float64)

		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"{\\\"observed\\\":\\\"ok\\\",\\\"prev_ok\\\":true,\\\"action\\\":\\\"done\\\",\\\"summary\\\":\\\"ok\\\"}\"}}]}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer ts.Close()

	router, err := NewRouter(Config{
		Backend:     "vllm",
		DirectorURL: ts.URL,
		VisualURL:   ts.URL,
		VisualModel: "holo4-27b",
		APIKey:      "dummy",
	})
	if err != nil {
		t.Fatal(err)
	}
	act, _, _, err := router.StreamVisualActionWithModel(context.Background(), VisualRequest{Goal: "test"}, nil)
	if err != nil || act["action"] != "done" {
		t.Fatalf("unexpected StreamVisualActionWithModel result: act=%v err=%v", act, err)
	}
	if gotMaxTokens != 512 {
		t.Fatalf("expected callVisualSSE max_tokens=512, got %v", gotMaxTokens)
	}
}
