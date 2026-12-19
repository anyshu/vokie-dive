package e2e

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vokie-dive/go-gateway/internal/gateway"
	"vokie-dive/go-gateway/internal/modelclient"
	"vokie-dive/go-gateway/internal/protocol"
)

// TestLiveNineTurnScenario executes the Gate 3 live 9-turn benchmark against the configured
// non-OpenAI endpoint (https://next-api.fazhiplus.com/v1) when SKYDIVE_RUN_LIVE_E2E=1.
func TestLiveNineTurnScenario(t *testing.T) {
	if os.Getenv("SKYDIVE_RUN_LIVE_E2E") != "1" {
		t.Skip("set SKYDIVE_RUN_LIVE_E2E=1 to execute live 9-turn E2E scenario")
	}

	repoRoot := filepath.Clean(filepath.Join("..", "..", ".."))
	envPath := filepath.Join(repoRoot, ".env")
	cfg := modelclient.ConfigFromEnv(envPath, filepath.Join(t.TempDir(), ".vlm_profiles.json"))
	if !cfg.HasAPIKey {
		t.Fatalf("missing API key in .env / environment")
	}
	if err := modelclient.ValidateEndpointURL(cfg.DirectorURL); err != nil {
		t.Fatalf("endpoint validation failed: %v", err)
	}
	router, err := modelclient.NewRouter(cfg)
	if err != nil {
		t.Fatal(err)
	}

	srv := gateway.NewServer(gateway.Options{
		DataDir: t.TempDir(),
		Router:  router,
		TTL:     30 * time.Minute,
	})

	type turnSpec struct {
		Num       int
		Utterance string
		Setup     func()
		WantOneOf []string
	}

	turns := []turnSpec{
		{
			Num:       1,
			Utterance: "帮我打开 Word",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{FrontmostApp: "Finder", FrontmostPID: 100})
			},
			WantOneOf: []string{protocol.IntentGUIFast},
		},
		{
			Num:       2,
			Utterance: "帮我新建一个文档",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{FrontmostApp: "Microsoft Word", FrontmostPID: 200, IsEditable: false})
			},
			WantOneOf: []string{protocol.IntentGUIFast},
		},
		{
			Num:       3,
			Utterance: "帮我写一个标题为《我的生活》的 Word 文档",
			Setup: func() {
				srv.Kernel.SetActiveDocCreated("Microsoft Word", true)
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
					FrontmostApp: "Microsoft Word",
					FrontmostPID: 200,
					WindowTitle:  "文档1",
					FocusedRole:  "AXTextArea",
					IsEditable:   true,
					IsSingleLine: false,
				})
			},
			WantOneOf: []string{protocol.IntentAICompose, protocol.IntentDictateAppend},
		},
		{
			Num:       4,
			Utterance: "嗯那个今年我是第一次尝试自己独立负责一个完整的跨端产品项目感觉收获特别大",
			Setup: func() {
				srv.Kernel.SetMode(protocol.ModeCoWriting)
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
					FrontmostApp:  "Microsoft Word",
					FrontmostPID:  200,
					FocusedRole:   "AXTextArea",
					IsEditable:    true,
					IsSingleLine:  false,
					PrefixContext: "我的生活\n",
				})
			},
			WantOneOf: []string{protocol.IntentDictateAppend},
		},
		{
			Num:       5,
			Utterance: "哎呀嗓子有点干我先喝口水啊",
			Setup:     func() {},
			WantOneOf: []string{protocol.IntentAmbientIgnore},
		},
		{
			Num:       6,
			Utterance: "把刚才那句里面的跨端产品项目改成桌面语音智能体项目",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
					FrontmostApp:  "Microsoft Word",
					FrontmostPID:  200,
					FocusedRole:   "AXTextArea",
					IsEditable:    true,
					IsSingleLine:  false,
					PrefixContext: "我的生活\n今年我是第一次尝试自己独立负责一个完整的跨端产品项目，感觉收获特别大。",
				})
			},
			WantOneOf: []string{protocol.IntentEditText},
		},
		{
			Num:       7,
			Utterance: "把这段话改得更正式一些",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
					FrontmostApp: "Microsoft Word",
					FrontmostPID: 200,
					FocusedRole:  "AXTextArea",
					IsEditable:   true,
					SelectedText: "今年我是第一次尝试自己独立负责一个完整的桌面语音智能体项目，感觉收获特别大。",
				})
			},
			WantOneOf: []string{protocol.IntentRewriteSelection},
		},
		{
			Num:       8,
			Utterance: "打开访达……算了别开访达打开备忘录",
			Setup: func() {
				srv.Kernel.SetMode(protocol.ModeCommand)
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{FrontmostApp: "Microsoft Word", FrontmostPID: 200, IsEditable: false})
			},
			WantOneOf: []string{protocol.IntentGUIFast},
		},
		{
			Num:       9,
			Utterance: "导出按钮在哪",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{FrontmostApp: "Microsoft Word", FrontmostPID: 200, IsEditable: false})
			},
			WantOneOf: []string{protocol.IntentScreenGuideOrQA},
		},
	}

	ctx := context.Background()
	passed := 0
	for _, tc := range turns {
		tc.Setup()
		task, err := srv.ProcessUtterance(ctx, tc.Utterance, "e2e", false)
		if err != nil {
			t.Errorf("Turn %d failed: %v", tc.Num, err)
			continue
		}
		ok := false
		for _, w := range tc.WantOneOf {
			if task.Intent == w {
				ok = true
				break
			}
		}
		status := "PASS"
		if !ok {
			status = "FAIL"
		} else {
			passed++
		}
		t.Logf("[%s] Turn %d | intent=%s (want=%v) | model=%s | latency=%dms | detail=%s",
			status, tc.Num, task.Intent, tc.WantOneOf, task.Model, task.LatencyMs, task.Detail)
	}

	// Verify 0 secrets leaked in traces
	req, _ := http.NewRequest(http.MethodGet, "/traces", nil)
	_ = req
	tracesRaw, _ := json.Marshal(srv.Kernel.Snapshot())
	if strings.Contains(string(tracesRaw), "sk-") {
		t.Fatalf("potential raw API key found in session snapshot")
	}
	if passed != len(turns) {
		t.Fatalf("live 9-turn E2E passed %d/%d", passed, len(turns))
	}
}
