package gateway

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"vokie-dive/go-gateway/internal/modelclient"
	"vokie-dive/go-gateway/internal/protocol"
)

func TestConcurrentGUILoopPreemptionAndHandoff(t *testing.T) {
	var mu sync.Mutex
	var recordedPrompts []string

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Messages []struct {
				Role    string `json:"role"`
				Content any    `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&payload)

		var textPrompt string
		for _, m := range payload.Messages {
			if m.Role != "user" {
				continue
			}
			if arr, ok := m.Content.([]any); ok {
				for _, item := range arr {
					if part, ok := item.(map[string]any); ok && part["type"] == "text" {
						textPrompt, _ = part["text"].(string)
					}
				}
			}
		}

		mu.Lock()
		recordedPrompts = append(recordedPrompts, textPrompt)
		mu.Unlock()

		w.Header().Set("Content-Type", "text/event-stream")
		out := `{"observed":"完成","prev_ok":true,"action":"done","summary":"ok"}`
		if strings.HasPrefix(textPrompt, "goal: 打开B站看凡人修仙传\n") || strings.HasPrefix(textPrompt, "goal: 打开计算器\n") {
			out = `{"observed":"准备打开","prev_ok":true,"action":"open_app","name":"Safari"}`
		} else if !strings.Contains(textPrompt, "step 1:") {
			out = `{"observed":"执行中","prev_ok":true,"action":"click","x":220,"y":180}`
		}
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockVLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockVLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 100 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	var inFlightExec atomic.Int32
	var maxConcurrentExec atomic.Int32
	var abortCount atomic.Int32
	slowExecStarted := make(chan struct{}, 4)
	releaseSlowExec := make(chan struct{}, 4)
	blockSlowExec := atomic.Bool{}
	blockSlowExec.Store(true)

	frameB64 := base64.StdEncoding.EncodeToString([]byte("frame-preempt-1"))

	go func() {
		for {
			msg, err := client.ReadJSON(3 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "abort_execution":
				abortCount.Add(1)
				select {
				case releaseSlowExec <- struct{}{}:
				default:
				}
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 1,
					"frontmost_app":     "Finder",
					"frontmost_pid":     101,
					"screenshot_b64":    frameB64,
					"ui_elements":       []map[string]any{{"id": 1, "source": "ax", "role": "button", "text": "确定"}},
					"ocr_elements":      []map[string]any{},
				})
			case "execute_action":
				cur := inFlightExec.Add(1)
				for {
					prevMax := maxConcurrentExec.Load()
					if cur <= prevMax || maxConcurrentExec.CompareAndSwap(prevMax, cur) {
						break
					}
				}
				act, _ := msg["action"].(map[string]any)
				if act["action"] == "open_app" && blockSlowExec.Load() {
					select {
					case slowExecStarted <- struct{}{}:
					default:
					}
					select {
					case <-releaseSlowExec:
					case <-time.After(800 * time.Millisecond):
					}
				}
				inFlightExec.Add(-1)
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// Phase 1: Loop A preempted by Loop B without cancellation words -> Loop B inherits PriorGoal
	type loopRes struct {
		detail string
		err    error
	}
	resACh := make(chan loopRes, 1)
	go func() {
		d, _, _, e := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "打开B站看凡人修仙传", "打开B站看凡人修仙传", false, 6)
		resACh <- loopRes{detail: d, err: e}
	}()

	select {
	case <-slowExecStarted:
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for Loop A execute_action to start")
	}

	dB, _, _, errB := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "搜索凡人修仙传", "搜索凡人修仙传", false, 6)
	if errB != nil {
		t.Fatalf("Loop B failed: %v", errB)
	}
	if dB != "ok" {
		t.Fatalf("expected Loop B to complete cleanly, got %q", dB)
	}

	resA := <-resACh
	if resA.err == nil {
		t.Fatalf("expected Loop A to be cancelled on preemption, got nil err (detail=%q)", resA.detail)
	}
	if abortCount.Load() == 0 {
		t.Fatalf("expected abort_execution to be sent to host on preemption")
	}
	if maxConcurrentExec.Load() != 1 {
		t.Fatalf("expected strict single-owner execute_action (maxConcurrent=1), got %d", maxConcurrentExec.Load())
	}

	mu.Lock()
	var sawPriorGoalInB bool
	for _, p := range recordedPrompts {
		if strings.Contains(p, "goal: 搜索凡人修仙传") && strings.Contains(p, "prior_unfinished_goal: 打开B站看凡人修仙传") {
			sawPriorGoalInB = true
		}
	}
	recordedPrompts = nil
	mu.Unlock()
	if !sawPriorGoalInB {
		t.Fatalf("expected Loop B prompt to inherit prior_unfinished_goal=打开B站看凡人修仙传")
	}

	// Phase 2: Loop C preempted by Loop D WITH "算了" -> Loop D MUST NOT inherit PriorGoal
	resCCh := make(chan loopRes, 1)
	go func() {
		d, _, _, e := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "打开计算器", "打开计算器", false, 6)
		resCCh <- loopRes{detail: d, err: e}
	}()

	select {
	case <-slowExecStarted:
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for Loop C execute_action to start")
	}

	dD, _, _, errD := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "打开备忘录", "算了改开备忘录", false, 6)
	if errD != nil || dD != "ok" {
		t.Fatalf("expected Loop D to complete cleanly, got detail=%q err=%v", dD, errD)
	}
	resC := <-resCCh
	if resC.err == nil {
		t.Fatalf("expected Loop C to be cancelled on preemption")
	}
	if maxConcurrentExec.Load() != 1 {
		t.Fatalf("expected maxConcurrent=1 across Phase 2, got %d", maxConcurrentExec.Load())
	}

	mu.Lock()
	for _, p := range recordedPrompts {
		if strings.Contains(p, "goal: 打开备忘录") && strings.Contains(p, "prior_unfinished_goal:") {
			mu.Unlock()
			t.Fatalf("Loop D with '算了' must NOT inherit prior_unfinished_goal, got prompt:\n%s", p)
		}
	}
	mu.Unlock()
}

func TestNormalizePlannedGUIActionAndDefaultWaitSettle(t *testing.T) {
	// 1. Unit assertions for normalizePlannedGUIAction
	a1, heal1, err1 := normalizePlannedGUIAction(map[string]any{"action": " click_id ", "id": float64(0), "text": "搜索"}, nil)
	if err1 != "" || heal1 == "" || a1["action"] != "click_text" || a1["text"] != "搜索" {
		t.Fatalf("expected click_id=0 with text to heal to click_text, got act=%v heal=%q err=%q", a1, heal1, err1)
	}

	a2, heal2, err2 := normalizePlannedGUIAction(map[string]any{"action": "click_id", "id": float64(0), "x": float64(320), "y": float64(180)}, nil)
	if err2 != "" || heal2 == "" || a2["action"] != "click" {
		t.Fatalf("expected click_id=0 with valid (x,y) to heal to click, got act=%v heal=%q err=%q", a2, heal2, err2)
	}

	_, _, err3 := normalizePlannedGUIAction(map[string]any{"action": "click_id", "id": float64(0), "x": float64(500), "y": float64(500)}, nil)
	if err3 == "" {
		t.Fatalf("expected click_id=0 with default (500,500) and no text to fail validation")
	}

	a4, _, err4 := normalizePlannedGUIAction(map[string]any{"action": "open_url", "url": "", "text": "bilibili.com"}, nil)
	if err4 != "" || a4["url"] != "bilibili.com" {
		t.Fatalf("expected open_url to promote text->url, got act=%v err=%q", a4, err4)
	}
	if _, _, err5 := normalizePlannedGUIAction(map[string]any{"action": "open_url", "url": ""}, nil); err5 == "" {
		t.Fatalf("expected open_url with empty url & text to fail validation")
	}

	// 2. ReAct integration: invalid click_id=0 skips Host RPC, mutating actions inject wait_settle=true,
	//    and unchanged frame hash streak >= 2 injects [ANTI-THRASH ALERT]
	var mu sync.Mutex
	var stepCount int
	var prompts []string
	var dispatchedActions []map[string]any

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Messages []struct {
				Role    string `json:"role"`
				Content any    `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&payload)
		var textPrompt string
		for _, m := range payload.Messages {
			if m.Role == "user" {
				if arr, ok := m.Content.([]any); ok {
					for _, item := range arr {
						if part, ok := item.(map[string]any); ok && part["type"] == "text" {
							textPrompt, _ = part["text"].(string)
						}
					}
				}
			}
		}

		mu.Lock()
		stepCount++
		cur := stepCount
		prompts = append(prompts, textPrompt)
		mu.Unlock()

		var out string
		switch cur {
		case 1:
			out = `{"observed":"首页加载","prev_ok":true,"action":"click_id","id":0,"x":500,"y":500}`
		case 2:
			out = `{"observed":"需要点目标","prev_ok":true,"action":"click","x":120,"y":80}`
		case 3:
			out = `{"observed":"再试一次","prev_ok":true,"action":"click","x":130,"y":90}`
		case 4:
			out = `{"observed":"像素无变化，改用open_url","prev_ok":false,"action":"open_url","url":"https://www.bilibili.com"}`
		default:
			out = `{"observed":"已到达目标","prev_ok":true,"action":"done","summary":"已打开B站"}`
		}

		w.Header().Set("Content-Type", "text/event-stream")
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockVLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockVLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 100 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	sameFrameB64 := base64.StdEncoding.EncodeToString([]byte("unchanged-frame-bytes"))
	changedFrameB64 := base64.StdEncoding.EncodeToString([]byte("changed-frame-bytes"))
	currentFrame := sameFrameB64

	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				mu.Lock()
				img := currentFrame
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 1,
					"frontmost_app":     "Google Chrome",
					"frontmost_pid":     202,
					"screenshot_b64":    img,
					"ui_elements":       []map[string]any{{"id": 1, "source": "ax", "role": "button", "text": "刷新"}},
					"ocr_elements":      []map[string]any{},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				mu.Lock()
				dispatchedActions = append(dispatchedActions, act)
				if act["action"] == "open_url" {
					currentFrame = changedFrameB64
				}
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	detail, _, _, loopErr := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "打开B站", "打开B站", false, 8)
	if loopErr != nil || detail != "已打开B站" {
		t.Fatalf("expected clean completion '已打开B站', got detail=%q err=%v", detail, loopErr)
	}

	mu.Lock()
	defer mu.Unlock()

	// Step 1 click_id=0 must have skipped Host RPC, leaving 3 dispatched actions (click, click, open_url)
	if len(dispatchedActions) != 3 {
		t.Fatalf("expected 3 dispatched execute_action RPCs (step 1 rejected without RPC), got %d: %v", len(dispatchedActions), dispatchedActions)
	}
	for i, da := range dispatchedActions {
		if ws, _ := da["wait_settle"].(bool); !ws {
			t.Fatalf("expected dispatched action #%d (%v) to have wait_settle=true", i, da["action"])
		}
	}

	// Step 4 prompt (after 2 unchanged steps: step 2 & step 3) must contain [ANTI-THRASH ALERT
	if len(prompts) < 4 || !strings.Contains(prompts[3], "[ANTI-THRASH ALERT") {
		t.Fatalf("expected step 4 prompt to include [ANTI-THRASH ALERT, got prompts=%v", prompts)
	}
}

func TestV351L0FallthroughCompoundGuardAndHumanHUDStatus(t *testing.T) {
	// 1. formatHumanStepStatus & isMutatingReActAction checks
	if !isMutatingReActAction(map[string]any{"action": "scroll", "dy": -400}) {
		t.Fatalf("expected isMutatingReActAction to include scroll")
	}
	status := formatHumanStepStatus(1, 16, map[string]any{
		"observed":   "看见桌面",
		"step_badge": "直达B站搜凡人256集",
		"action":     "open_url",
		"url":        "https://search.bilibili.com/all?keyword=凡人修仙传",
	})
	if status != "第1/16步 · 看见桌面 → 直达B站搜凡人256集" {
		t.Fatalf("unexpected formatHumanStepStatus: %q", status)
	}
	fallbackStatus := formatHumanStepStatus(2, 16, map[string]any{
		"observed": "网页已加载",
		"action":   "open_url",
		"url":      "https://search.bilibili.com/all?keyword=test",
	})
	if !strings.Contains(fallbackStatus, "第2/16步 · 网页已加载 → 直达网页 search.bilibili.com") {
		t.Fatalf("unexpected fallback formatHumanStepStatus: %q", fallbackStatus)
	}

	// 2. L0 open_app failure falls through to LiveDirector + IntentGUIFast compound guard
	var mu sync.Mutex
	var directorCalls int
	var visualCalls int
	var executedActions []map[string]any

	mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Messages []struct {
				Role    string `json:"role"`
				Content any    `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&payload)

		var sysPrompt string
		var userText string
		for _, m := range payload.Messages {
			if m.Role == "system" {
				sysPrompt, _ = m.Content.(string)
			}
			if m.Role == "user" {
				switch v := m.Content.(type) {
				case string:
					userText = v
				case []any:
					for _, it := range v {
						if part, ok := it.(map[string]any); ok && part["type"] == "text" {
							userText, _ = part["text"].(string)
						}
					}
				}
			}
		}

		var out string
		if strings.Contains(sysPrompt, "LiveDirector") {
			mu.Lock()
			directorCalls++
			mu.Unlock()
			if strings.Contains(userText, "播放《凡人修仙传》") {
				// Simulate LiveDirector returning IntentGUIFast with truncated goal="打开浏览器"
				out = `{"intent":"gui_fast","target_text":"","write_mode":"none","next_mode":"command","goal":"打开浏览器","hotkey":[],"compose_delegate":false}`
			} else {
				// L0 failed open_app("不存在应用") fell through to LiveDirector
				out = `{"intent":"gui_grounding_needed","target_text":"","write_mode":"none","next_mode":"command","goal":"打开备选应用","hotkey":[],"compose_delegate":false}`
			}
		} else {
			mu.Lock()
			visualCalls++
			vc := visualCalls
			mu.Unlock()
			if strings.Contains(userText, "step 1:") {
				out = `{"observed":"已完成","prev_ok":true,"action":"done","summary":"导航完成"}`
			} else if vc%2 == 1 {
				out = `{"observed":"桌面","prev_ok":true,"action":"open_url","url":"https://search.bilibili.com/all?keyword=凡人修仙传","step_badge":"直达B站搜凡人"}`
			} else {
				out = `{"observed":"完成","prev_ok":true,"action":"done","summary":"完成"}`
			}
		}

		w.Header().Set("Content-Type", "text/event-stream")
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockLLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockLLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockLLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 100 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	frameB64 := base64.StdEncoding.EncodeToString([]byte("frame-v351"))
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 1,
					"frontmost_app":     "Finder",
					"frontmost_pid":     101,
					"screenshot_b64":    frameB64,
					"ui_elements":       []map[string]any{},
					"ocr_elements":      []map[string]any{},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				mu.Lock()
				executedActions = append(executedActions, act)
				mu.Unlock()
				res := map[string]any{"ok": true}
				if act["action"] == "open_app" && act["name"] == "不存在应用" {
					res = map[string]any{"ok": false, "error": "app_not_found"}
				}
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     res,
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// Case A: L0 open_app("不存在应用") returns ok:false -> must fall through to LiveDirector & ReAct loop (never falsely return fastpath-l0)
	taskA, errA := srv.ProcessUtterance(context.Background(), "打开不存在应用", "http", true)
	if errA != nil {
		t.Fatalf("Case A failed: %v", errA)
	}
	if taskA.Model == "fastpath-l0" {
		t.Fatalf("Case A must fall through from failed L0 open_app to LiveDirector, got model=%q detail=%q", taskA.Model, taskA.Detail)
	}

	// Case B: Compound utterance "打开浏览器播放《凡人修仙传》" when LiveDirector emits IntentGUIFast(goal="打开浏览器")
	// MUST NOT match L0 open_app("Google Chrome"), MUST run ReAct loop (open_url)
	taskB, errB := srv.ProcessUtterance(context.Background(), "打开浏览器播放《凡人修仙传》", "http", true)
	if errB != nil {
		t.Fatalf("Case B failed: %v", errB)
	}
	if strings.Contains(taskB.Model, "fastpath-l0") || strings.Contains(taskB.Detail, "gui_fast->fastpath") {
		t.Fatalf("Case B compound utterance must NOT be truncated to L0 fastpath, got model=%q detail=%q", taskB.Model, taskB.Detail)
	}
	if !strings.Contains(taskB.Detail, "gui_fast->react:") {
		t.Fatalf("Case B expected gui_fast->react execution, got detail=%q", taskB.Detail)
	}

	mu.Lock()
	defer mu.Unlock()
	if directorCalls < 2 {
		t.Fatalf("expected LiveDirector called for both Case A fallthrough and Case B, got %d", directorCalls)
	}
	sawOpenURL := false
	for _, ea := range executedActions {
		if ea["action"] == "open_url" {
			sawOpenURL = true
		}
		if ea["action"] == "open_app" && ea["name"] == "Google Chrome" {
			t.Fatalf("compound utterance must NEVER dispatch L0 open_app(Google Chrome)")
		}
	}
	if !sawOpenURL {
		t.Fatalf("expected Case B ReAct loop to execute open_url, got %v", executedActions)
	}
}

func TestDeviationSelfCorrectionDeadzoneCrosshairAndSetSlider(t *testing.T) {
	var mu sync.Mutex
	type vlmReq struct {
		textPrompt string
		imageURLs  []string
	}
	var vlmReqs []vlmReq
	var observeReqs []map[string]any
	var executedActions []map[string]any
	var stepIdx int

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Messages []struct {
				Role    string `json:"role"`
				Content any    `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&payload)

		var req vlmReq
		for _, m := range payload.Messages {
			if m.Role != "user" {
				continue
			}
			if arr, ok := m.Content.([]any); ok {
				for _, item := range arr {
					part, _ := item.(map[string]any)
					if part["type"] == "text" {
						req.textPrompt, _ = part["text"].(string)
					} else if part["type"] == "image_url" {
						if iu, ok := part["image_url"].(map[string]any); ok {
							if u, _ := iu["url"].(string); u != "" {
								req.imageURLs = append(req.imageURLs, u)
							}
						}
					}
				}
			}
		}

		mu.Lock()
		stepIdx++
		cur := stepIdx
		vlmReqs = append(vlmReqs, req)
		mu.Unlock()

		var out string
		switch cur {
		case 1:
			out = `{"observed":"正在播放视频","prev_ok":true,"action":"click","x":500,"y":822,"step_badge":"尝试点击进度条50%"}`
		case 2:
			out = `{"observed":"点中了清晰度菜单，未跳转","prev_ok":false,"action":"click","x":492,"y":820,"step_badge":"微调尝试点击"}`
		case 3:
			out = `{"observed":"死区拦截，改用set_slider在按钮上方轨道调节50%","prev_ok":false,"action":"set_slider","x1":110,"x2":677,"y":800,"percent":50,"step_badge":"调节进度至50%"}`
		default:
			out = `{"observed":"视频进度已显示 10:02 / 20:04","prev_ok":true,"action":"done","summary":"已把视频进度调至50% (10:02 / 20:04)"}`
		}

		w.Header().Set("Content-Type", "text/event-stream")
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockVLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockVLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 100 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	uiEls := []map[string]any{
		{"id": 66, "source": "ax", "role": "button", "text": "播放/暂停", "x": 119, "y": 822, "w": 32, "h": 28},
		{"id": 67, "source": "ax", "role": "button", "text": "清晰度", "x": 500, "y": 822, "w": 48, "h": 28},
	}

	var frameCounter int
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				mu.Lock()
				frameCounter++
				fc := frameCounter
				observeReqs = append(observeReqs, msg)
				mu.Unlock()
				// Dynamic changing screenshot every step (simulates live video playback where screen_pixels_changed=true)
				imgB64 := base64.StdEncoding.EncodeToString([]byte("video-frame-" + string(rune('0'+fc))))
				roiB64 := ""
				if _, hasROI := msg["roi_focus"]; hasROI {
					roiB64 = base64.StdEncoding.EncodeToString([]byte("roi-2x-patch-" + string(rune('0'+fc))))
				}
				timeText := "02:10 / 20:04"
				if fc >= 4 {
					timeText = "10:02 / 20:04"
				}
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": fc,
					"frontmost_app":     "Google Chrome",
					"frontmost_pid":     303,
					"active_url":        "https://www.bilibili.com/video/BV1xx411c7mD",
					"screenshot_b64":    imgB64,
					"roi_b64":           roiB64,
					"ui_elements":       uiEls,
					"ocr_elements":      []map[string]any{{"id": 0, "source": "ocr", "role": "text", "text": timeText}},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				mu.Lock()
				executedActions = append(executedActions, act)
				mu.Unlock()
				res := map[string]any{"ok": true}
				if act["action"] == "set_slider" {
					res["x"] = float64(394)
					res["y"] = float64(800)
					res["detail"] = "set_slider 50% -> (394, 800)"
				}
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     res,
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	detail, _, _, loopErr := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "把视频进度调到50%", "把视频进度调到50%", false, 8)
	if loopErr != nil || !strings.Contains(detail, "10:02") {
		t.Fatalf("expected clean completion containing 10:02, got detail=%q err=%v", detail, loopErr)
	}

	mu.Lock()
	defer mu.Unlock()

	// Step 2 click(492,820) MUST be blocked by deadzone -> only 2 Host execute_action RPCs (step 1 click + step 3 set_slider)
	if len(executedActions) != 2 {
		t.Fatalf("expected exactly 2 Host execute_action RPCs (step 2 deadzone blocked), got %d: %v", len(executedActions), executedActions)
	}
	if executedActions[0]["action"] != "click" || executedActions[1]["action"] != "set_slider" {
		t.Fatalf("expected [click, set_slider], got %v", executedActions)
	}
	if ws, _ := executedActions[1]["wait_settle"].(bool); !ws {
		t.Fatalf("expected set_slider to inject wait_settle=true")
	}

	// Step 2 observe_request must carry last_action_xy=[500,822] and roi_focus=[500,822]
	if len(observeReqs) < 3 {
		t.Fatalf("expected at least 3 observe_requests, got %d", len(observeReqs))
	}
	lastXY, _ := observeReqs[1]["last_action_xy"].([]any)
	roiXY, _ := observeReqs[1]["roi_focus"].([]any)
	if len(lastXY) != 2 || lastXY[0] != float64(500) || lastXY[1] != float64(822) || len(roiXY) != 2 || roiXY[0] != float64(500) || roiXY[1] != float64(822) {
		t.Fatalf("expected step 2 observe_request last_action_xy=[500,822] & roi_focus=[500,822], got last=%v roi=%v", lastXY, roiXY)
	}

	// Step 2 VLM request must receive 2 image_urls (main screenshot + 2x ROI) and hit_ui feedback in step_history
	if len(vlmReqs) < 4 {
		t.Fatalf("expected 4 VLM requests, got %d", len(vlmReqs))
	}
	if len(vlmReqs[1].imageURLs) != 2 {
		t.Fatalf("expected step 2 VLM request to attach 2 image_urls (main + 2x ROI), got %d", len(vlmReqs[1].imageURLs))
	}
	if !strings.Contains(vlmReqs[1].textPrompt, `hit_ui=#67 button \"清晰度\" at (500,822)`) {
		t.Fatalf("expected step 2 step_history to report hit_ui collision on #67, got:\n%s", vlmReqs[1].textPrompt)
	}

	// Step 3 VLM request must include [DEVIATION DETECTED and banned_failed_coords=[(500,822)] even though screen_pixels_changed=true
	if !strings.Contains(vlmReqs[2].textPrompt, "screen_pixels_changed=true") {
		t.Fatalf("expected dynamic video frame to report screen_pixels_changed=true in step 3, got:\n%s", vlmReqs[2].textPrompt)
	}
	if !strings.Contains(vlmReqs[2].textPrompt, "[DEVIATION DETECTED") || !strings.Contains(vlmReqs[2].textPrompt, "banned_failed_coords=[(500,822)]") {
		t.Fatalf("expected step 3 prompt to include [DEVIATION DETECTED and banned_failed_coords=[(500,822)], got:\n%s", vlmReqs[2].textPrompt)
	}
}

func TestRejectZeroStepPrematureDoneOnResidualScreen(t *testing.T) {
	// Unit checks for Case 2 & Case 3
	if reject, missing := shouldRejectZeroStepPrematureDone("100 - 50 - 20", "100 - 50 - 20", protocol.ObservationResponse{
		FrontmostApp: "计算器",
		OCRElements: []protocol.UIElement{
			{Source: "ax", Role: "text", Text: "100-50-20"},
			{Source: "ax", Role: "text", Text: "30"},
		},
	}); reject {
		t.Fatalf("Case 2 expected reject=false when 100-50-20 and 30 are already on screen, got missing=%q", missing)
	}

	if reject, missing := shouldRejectZeroStepPrematureDone("打开《凡人修仙传》", "打开《凡人修仙传》", protocol.ObservationResponse{
		FrontmostApp: "Google Chrome",
		WindowTitle:  "哔哩哔哩",
		OCRElements:  []protocol.UIElement{{Source: "ocr", Role: "text", Text: "首页"}},
	}); !reject || missing != "凡人修仙传" {
		t.Fatalf("Case 3 expected reject=true missing='凡人修仙传', got reject=%v missing=%q", reject, missing)
	}

	if reject, missing := shouldRejectZeroStepPrematureDone("打开《凡人修仙传》", "打开《凡人修仙传》", protocol.ObservationResponse{
		FrontmostApp: "Google Chrome",
		WindowTitle:  "凡人修仙传第1集-bilibili",
		OCRElements:  nil,
	}); reject {
		t.Fatalf("Case 4 expected reject=false when WindowTitle contains title even with empty OCRElements, got missing=%q", missing)
	}

	// Integration checks with ReAct loop:
	// - Case 1: "100 - 50 - 20" with residual ["100-20", "80"] -> Step 1 hallucinated done is rejected with PREMATURE_DONE_REJECTED("50"),
	//   Step 2 runs click_sequence, Step 3 sees "30" and completes cleanly.
	// - Case 2: "100 - 50 - 20" with ["100-50-20", "30"] already on screen -> Step 1 done allowed immediately.
	// - Case 3: "打开《凡人修仙传》" with WindowTitle="哔哩哔哩", OCR=["首页"] -> Step 1 done rejected with PREMATURE_DONE_REJECTED("凡人修仙传").
	var mu sync.Mutex
	var scenario int
	var stepCount int
	var prompts []string
	var currentOCR []map[string]any
	var currentTitle string
	var currentApp string

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Messages []struct {
				Role    string `json:"role"`
				Content any    `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&payload)

		var textPrompt string
		for _, m := range payload.Messages {
			if m.Role != "user" {
				continue
			}
			if arr, ok := m.Content.([]any); ok {
				for _, item := range arr {
					if part, ok := item.(map[string]any); ok && part["type"] == "text" {
						textPrompt, _ = part["text"].(string)
					}
				}
			}
		}

		mu.Lock()
		stepCount++
		sc := scenario
		st := stepCount
		prompts = append(prompts, textPrompt)
		mu.Unlock()

		var out string
		switch sc {
		case 1:
			switch st {
			case 1:
				// Hallucinating VLM echoes "100 - 50 - 20" inside observedStr!
				out = `{"observed":"计算器屏幕已显示 100-20，结果为 80，即 100 - 50 - 20 = 80","prev_ok":true,"action":"done","summary":"80"}`
			case 2:
				out = `{"observed":"需要清零并重新计算 100-50-20","prev_ok":false,"action":"click_sequence","ids":[7,18,23,23,17,15,23,17,19,23,25]}`
			default:
				out = `{"observed":"计算器已显示 30","prev_ok":true,"action":"done","summary":"计算结果是 30"}`
			}
		case 2:
			out = `{"observed":"计算器屏幕已显示 100-50-20 和 30","prev_ok":true,"action":"done","summary":"结果已显示为 30"}`
		case 3:
			switch st {
			case 1:
				out = `{"observed":"已经在B站首页","prev_ok":true,"action":"done","summary":"已打开"}`
			default:
				out = `{"observed":"执行搜索凡人修仙传","prev_ok":false,"action":"open_url","url":"https://search.bilibili.com/all?keyword=凡人修仙传"}`
			}
		case 4:
			out = `{"observed":"当前窗口已是凡人修仙传第1集-bilibili","prev_ok":true,"action":"done","summary":"已打开凡人修仙传第1集"}`
		}

		w.Header().Set("Content-Type", "text/event-stream")
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockVLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockVLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 100 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	frameB64 := base64.StdEncoding.EncodeToString([]byte("calc-frame-premature-done"))
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				mu.Lock()
				ocr := currentOCR
				title := currentTitle
				app := currentApp
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 1,
					"frontmost_app":     app,
					"window_title":      title,
					"frontmost_pid":     505,
					"screenshot_b64":    frameB64,
					"ui_elements":       []map[string]any{{"id": 7, "source": "ax", "role": "button", "text": "AC"}},
					"ocr_elements":      ocr,
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				if act["action"] == "click_sequence" {
					mu.Lock()
					currentOCR = []map[string]any{
						{"id": 0, "source": "ax", "role": "text", "text": "100-50-20"},
						{"id": 0, "source": "ax", "role": "text", "text": "30"},
					}
					mu.Unlock()
				} else if act["action"] == "open_url" {
					mu.Lock()
					currentOCR = []map[string]any{{"id": 0, "source": "ocr", "role": "text", "text": "凡人修仙传"}}
					mu.Unlock()
				}
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// Case 1
	mu.Lock()
	scenario = 1
	stepCount = 0
	prompts = nil
	currentApp = "计算器"
	currentTitle = "计算器"
	currentOCR = []map[string]any{
		{"id": 0, "source": "ax", "role": "text", "text": "100-20"},
		{"id": 0, "source": "ax", "role": "text", "text": "80"},
	}
	mu.Unlock()
	d1, _, _, err1 := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "计算 100 - 50 - 20", "100 - 50 - 20", false, 6)
	if err1 != nil || !strings.Contains(d1, "30") {
		t.Fatalf("Case 1 expected completion containing 30 after rejecting premature done, got detail=%q err=%v", d1, err1)
	}
	mu.Lock()
	if len(prompts) != 3 || !strings.Contains(prompts[1], "PREMATURE_DONE_REJECTED") || !strings.Contains(prompts[1], `\"50\"`) {
		t.Fatalf("Case 1 expected step 2 prompt to contain PREMATURE_DONE_REJECTED mentioning 50, got prompts=%v", prompts)
	}
	mu.Unlock()

	// Case 2
	mu.Lock()
	scenario = 2
	stepCount = 0
	prompts = nil
	currentApp = "计算器"
	currentTitle = "计算器"
	currentOCR = []map[string]any{
		{"id": 0, "source": "ax", "role": "text", "text": "100-50-20"},
		{"id": 0, "source": "ax", "role": "text", "text": "30"},
	}
	mu.Unlock()
	d2, _, _, err2 := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "计算 100 - 50 - 20", "100 - 50 - 20", false, 6)
	if err2 != nil || !strings.Contains(d2, "30") {
		t.Fatalf("Case 2 expected immediate Step 1 done containing 30, got detail=%q err=%v", d2, err2)
	}
	mu.Lock()
	if len(prompts) != 1 {
		t.Fatalf("Case 2 expected immediate completion in 1 VLM call, got %d", len(prompts))
	}
	mu.Unlock()

	// Case 3
	mu.Lock()
	scenario = 3
	stepCount = 0
	prompts = nil
	currentApp = "Google Chrome"
	currentTitle = "哔哩哔哩"
	currentOCR = []map[string]any{
		{"id": 0, "source": "ocr", "role": "text", "text": "首页"},
	}
	mu.Unlock()
	_, _, _, err3 := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "打开《凡人修仙传》", "打开《凡人修仙传》", false, 2)
	if err3 != nil {
		t.Fatalf("Case 3 unexpected error: %v", err3)
	}
	mu.Lock()
	if len(prompts) < 2 || !strings.Contains(prompts[1], "PREMATURE_DONE_REJECTED") || !strings.Contains(prompts[1], "凡人修仙传") {
		t.Fatalf("Case 3 expected step 2 prompt to contain PREMATURE_DONE_REJECTED mentioning 凡人修仙传, got prompts=%v", prompts)
	}
	mu.Unlock()

	// Case 4: Empty OCR (rich AX page) with WindowTitle="凡人修仙传第1集-bilibili" -> immediate Step 1 done allowed
	srv.Fastpath.DeleteSkill("", "")
	mu.Lock()
	scenario = 4
	stepCount = 0
	prompts = nil
	currentApp = "Google Chrome"
	currentTitle = "凡人修仙传第1集-bilibili"
	currentOCR = nil
	mu.Unlock()
	d4, _, _, err4 := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "打开《凡人修仙传》", "打开《凡人修仙传》", false, 4)
	if err4 != nil || !strings.Contains(d4, "凡人修仙传") {
		t.Fatalf("Case 4 expected immediate Step 1 done containing 凡人修仙传, got detail=%q err=%v", d4, err4)
	}
	mu.Lock()
	if len(prompts) != 1 {
		t.Fatalf("Case 4 expected immediate completion in 1 VLM call without false rejection, got %d", len(prompts))
	}
	mu.Unlock()
}

func TestObserveRequestDefaultsToAXOnlyAndRespectsEnv(t *testing.T) {
	t.Setenv("SKYDIVE_SOM_MODE", "")
	if got := configuredSOMMode(); got != "ax_only" {
		t.Fatalf("expected default configuredSOMMode=ax_only, got %q", got)
	}
	t.Setenv("SKYDIVE_SOM_MODE", "legacy")
	if got := configuredSOMMode(); got != "legacy" {
		t.Fatalf("expected SKYDIVE_SOM_MODE=legacy -> legacy, got %q", got)
	}
	t.Setenv("SKYDIVE_SOM_MODE", "clean")
	if got := configuredSOMMode(); got != "clean" {
		t.Fatalf("expected SKYDIVE_SOM_MODE=clean -> clean, got %q", got)
	}
	t.Setenv("SKYDIVE_SOM_MODE", "")

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"{\\\"observed\\\":\\\"ok\\\",\\\"prev_ok\\\":true,\\\"action\\\":\\\"done\\\",\\\"summary\\\":\\\"ok\\\"}\"}}]}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:     "vllm",
		DirectorURL: mockVLM.URL,
		VisualURL:   mockVLM.URL,
		VisualModel: "holo4-27b",
		APIKey:      "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	var mu sync.Mutex
	var observeSOMModes []string
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			if msg["type"] == "observe_request" {
				som, _ := msg["som_mode"].(string)
				mu.Lock()
				observeSOMModes = append(observeSOMModes, som)
				mu.Unlock()
				reqID, _ := msg["request_id"].(string)
				_ = client.WriteJSON(map[string]any{
					"type":           "observe_response",
					"request_id":     reqID,
					"frontmost_app":  "Notes",
					"screenshot_b64": base64.StdEncoding.EncodeToString([]byte("main-frame")),
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	if _, _, _, err := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "查看当前窗口", "查看当前窗口", false, 2); err != nil {
		t.Fatal(err)
	}
	t.Setenv("SKYDIVE_SOM_MODE", "legacy")
	if _, _, _, err := srv.runMultiStepGUILoopWithUtterance(context.Background(), 2, "查看当前窗口", "查看当前窗口", false, 2); err != nil {
		t.Fatal(err)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(observeSOMModes) < 2 || observeSOMModes[0] != "ax_only" || observeSOMModes[1] != "legacy" {
		t.Fatalf("expected observe_request som_mode sequence [ax_only, legacy], got %v", observeSOMModes)
	}
}

func TestRetinaROIRetryPreservesFullScreenshotAndAttachesROISecond(t *testing.T) {
	t.Setenv("SKYDIVE_SOM_MODE", "")

	type vlmCall struct {
		goal      string
		text      string
		imageURLs []string
	}
	var mu sync.Mutex
	var calls []vlmCall

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var payload struct {
			Messages []struct {
				Content any `json:"content"`
			} `json:"messages"`
		}
		_ = json.Unmarshal(body, &payload)

		var rec vlmCall
		if len(payload.Messages) >= 2 {
			if parts, ok := payload.Messages[1].Content.([]any); ok {
				for _, p := range parts {
					pm, _ := p.(map[string]any)
					if pm["type"] == "text" {
						rec.text, _ = pm["text"].(string)
					} else if pm["type"] == "image_url" {
						if iu, ok := pm["image_url"].(map[string]any); ok {
							if u, _ := iu["url"].(string); u != "" {
								rec.imageURLs = append(rec.imageURLs, u)
							}
						}
					}
				}
			}
		}

		mu.Lock()
		calls = append(calls, rec)
		callNum := len(calls)
		mu.Unlock()

		var out string
		switch callNum {
		case 1:
			out = `{"observed":"看到按钮","prev_ok":true,"action":"click","x":150,"y":250,"step_badge":"点击目标"}`
		case 2:
			out = `{"observed":"看清主图与2x放大图","prev_ok":false,"action":"click","x":162,"y":254,"step_badge":"修正坐标点击"}`
		default:
			out = `{"observed":"点击成功","prev_ok":true,"action":"done","summary":"已完成"}`
		}

		w.Header().Set("Content-Type", "text/event-stream")
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "vllm",
		DirectorURL:   mockVLM.URL,
		VisualURL:     mockVLM.URL,
		VisualModel:   "holo4-27b",
		VisualEnabled: "enabled",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 100 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	fullB64 := base64.StdEncoding.EncodeToString([]byte("full-window-som-frame"))
	roiCropB64 := base64.StdEncoding.EncodeToString([]byte("cropped-320px-roi-2x"))

	var execCount atomic.Int32
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				if _, isROI := msg["roi_focus"]; isROI {
					// Even if roiObs omits screenshot_b64, gateway must fall back to obs.ScreenshotB64, NEVER roi_b64!
					_ = client.WriteJSON(map[string]any{
						"type":              "observe_response",
						"request_id":        reqID,
						"observation_epoch": 2,
						"frontmost_app":     "Google Chrome",
						"frontmost_pid":     303,
						"roi_b64":           roiCropB64,
						"installed_apps":    []string{"Google Chrome", "Notes"},
					})
				} else {
					_ = client.WriteJSON(map[string]any{
						"type":              "observe_response",
						"request_id":        reqID,
						"observation_epoch": 1,
						"frontmost_app":     "Google Chrome",
						"frontmost_pid":     303,
						"screenshot_b64":    fullB64,
						"installed_apps":    []string{"Google Chrome", "Notes"},
					})
				}
			case "execute_action":
				n := execCount.Add(1)
				okVal := n > 1
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": okVal},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	detail, _, _, err := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "点击图标", "点击图标", false, 4)
	if err != nil || !strings.Contains(detail, "已完成") {
		t.Fatalf("expected clean completion, got detail=%q err=%v", detail, err)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(calls) < 2 {
		t.Fatalf("expected at least 2 VLM calls (initial + 2x ROI retry), got %d", len(calls))
	}
	roiCall := calls[1]
	if !strings.Contains(roiCall.text, "2x Retina ROI retry") {
		t.Fatalf("expected 2nd VLM call to be 2x Retina ROI retry, got:\n%s", roiCall.text)
	}
	if !strings.Contains(roiCall.text, "installed_apps: Google Chrome, Notes") {
		t.Fatalf("expected installed_apps passed in ROI retry prompt, got:\n%s", roiCall.text)
	}
	if len(roiCall.imageURLs) != 2 {
		t.Fatalf("expected 2 image_urls (full screenshot + 2x ROI) in ROI retry, got %d", len(roiCall.imageURLs))
	}
	wantFull := "data:image/jpeg;base64," + fullB64
	wantROI := "data:image/jpeg;base64," + roiCropB64
	if roiCall.imageURLs[0] != wantFull {
		t.Fatalf("expected first image_url to remain full screenshot %q, got %q", wantFull, roiCall.imageURLs[0])
	}
	if roiCall.imageURLs[1] != wantROI {
		t.Fatalf("expected second image_url to be 2x ROI crop %q, got %q", wantROI, roiCall.imageURLs[1])
	}
}

func TestFormatComposedTaskModelAndSingleVLMAIComposeRewrite(t *testing.T) {
	if got := formatComposedTaskModel("holo4-27b", "holo4-27b"); got != "holo4-27b" {
		t.Fatalf("expected single-VLM deduped model holo4-27b, got %q", got)
	}
	if got := formatComposedTaskModel("qwen4-35b-a3b", "Qwen3.8-27B"); got != "qwen4-35b-a3b+Qwen3.8-27B" {
		t.Fatalf("expected distinct composer model concatenated, got %q", got)
	}

	var callNum atomic.Int32
	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		n := callNum.Add(1)
		var out string
		switch n {
		case 1:
			out = `{"intent":"ai_compose","target_text":"","write_mode":"append","next_mode":"co_writing","goal":"写一段项目总结","hotkey":[],"compose_delegate":true}`
		case 2:
			out = `这是项目总结正文。`
		case 3:
			out = `{"intent":"rewrite_selection","target_text":"","write_mode":"replace_selection","next_mode":"co_writing","goal":"润色选中文字","hotkey":[],"compose_delegate":true}`
		default:
			out = `这是润色后的正文。`
		}
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "vllm",
		DirectorURL:   mockVLM.URL,
		DirectorModel: "holo4-27b",
		ComposerURL:   mockVLM.URL,
		ComposerModel: "holo4-27b",
		VisualURL:     mockVLM.URL,
		VisualModel:   "holo4-27b",
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := NewServer(Options{DataDir: t.TempDir(), Router: router})
	srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
		FrontmostApp: "Notes",
		SelectedText: "原句",
		IsEditable:   true,
	})

	taskCompose, err := srv.ProcessUtterance(context.Background(), "帮我写一段项目总结", "option_d", false)
	if err != nil {
		t.Fatal(err)
	}
	if taskCompose.Model != "holo4-27b" {
		t.Fatalf("expected ai_compose task.Model=holo4-27b without +Qwen3.8-27B, got %q", taskCompose.Model)
	}

	taskRewrite, err := srv.ProcessUtterance(context.Background(), "帮我润色这段话", "option_d", false)
	if err != nil {
		t.Fatal(err)
	}
	if taskRewrite.Model != "holo4-27b" {
		t.Fatalf("expected rewrite_selection task.Model=holo4-27b without +Qwen3.8-27B, got %q", taskRewrite.Model)
	}
}

func TestRepeatOpenURLBlockedAcrossWaitLoop(t *testing.T) {
	var mu sync.Mutex
	var llmStep int
	var step4UserMsg string

	mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Messages []struct {
				Role    string `json:"role"`
				Content any    `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&payload)
		userMsg := ""
		if len(payload.Messages) > 0 {
			userMsg, _ = payload.Messages[len(payload.Messages)-1].Content.(string)
		}

		mu.Lock()
		llmStep++
		cur := llmStep
		if cur == 4 {
			step4UserMsg = userMsg
		}
		mu.Unlock()

		var out string
		switch cur {
		case 1:
			out = `{"observed":"桌面","prev_ok":true,"action":"open_url","url":"https://example.com/feed/"}`
		case 2:
			out = `{"observed":"页面加载中","prev_ok":true,"action":"wait","seconds":0.01}`
		case 3:
			// Redirected back to homepage; model tries to re-open the same normalized URL after wait
			out = `{"observed":"被重定向回首页","prev_ok":true,"action":"open_url","url":"https://example.com/feed"}`
		default:
			out = `{"observed":"改用页面入口","prev_ok":true,"action":"done","summary":"switched_from_repeat_open_url"}`
		}

		w.Header().Set("Content-Type", "text/event-stream")
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockLLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockLLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	var execMu sync.Mutex
	var executedActions []map[string]any
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":          "observe_response",
					"request_id":    reqID,
					"frontmost_app": "Google Chrome",
					"active_url":    "https://example.com/",
					"ui_elements": []map[string]any{
						{"id": 1, "role": "AXButton", "text": "Feed", "x": 100, "y": 100, "w": 60, "h": 30},
					},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				execMu.Lock()
				executedActions = append(executedActions, act)
				execMu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	detail, _, _, loopErr := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "打开动态页面", "打开动态页面", false, 6)
	if loopErr != nil {
		t.Fatalf("runMultiStepGUILoopWithUtterance error: %v", loopErr)
	}
	if detail != "switched_from_repeat_open_url" {
		t.Fatalf("expected switched_from_repeat_open_url, got %q", detail)
	}

	execMu.Lock()
	var openURLCount, waitCount int
	for _, ea := range executedActions {
		switch ea["action"] {
		case "open_url":
			openURLCount++
		case "wait":
			waitCount++
		}
	}
	execMu.Unlock()

	if openURLCount != 1 {
		t.Fatalf("expected exactly 1 open_url dispatched to host (repeat blocked), got %d (%v)", openURLCount, executedActions)
	}
	if waitCount != 1 {
		t.Fatalf("expected 1 wait dispatched to host, got %d", waitCount)
	}

	mu.Lock()
	msg4 := step4UserMsg
	mu.Unlock()
	var sawVisualDiffWarn, sawStepHistoryWarn bool
	for _, line := range strings.Split(msg4, "\n") {
		if strings.HasPrefix(line, "visual_diff:") && strings.Contains(line, "[URL_ALREADY_OPENED_OR_REDIRECTED:") {
			sawVisualDiffWarn = true
		}
		if strings.HasPrefix(line, "step_history:") && strings.Contains(line, "[URL_ALREADY_OPENED_OR_REDIRECTED:") {
			sawStepHistoryWarn = true
		}
	}
	if !sawVisualDiffWarn || !sawStepHistoryWarn {
		t.Fatalf("expected step 4 prompt to include URL_ALREADY_OPENED_OR_REDIRECTED in both visual_diff (%v) and step_history (%v), got:\n%s",
			sawVisualDiffWarn, sawStepHistoryWarn, msg4)
	}

	srv.stateMu.RLock()
	var sawBlockedTrace bool
	for _, tr := range srv.traces {
		if tr.Kind == "repeat_open_url_blocked" {
			sawBlockedTrace = true
			break
		}
	}
	srv.stateMu.RUnlock()
	if !sawBlockedTrace {
		t.Fatalf("expected repeat_open_url_blocked trace to be recorded")
	}
}

func TestRepeatTypedURLBlockedAfterOpenURL(t *testing.T) {
	cases := []struct {
		name               string
		goal               string
		llmSteps           []string
		wantDone           string
		wantOpenURLCount   int
		wantTypeTextCounts int
		wantTypedTexts     []string
		promptStep         int
	}{
		{
			name: "open_url_then_typed_url_blocked",
			goal: "打开YouTube热门视频",
			llmSteps: []string{
				`{"observed":"桌面","prev_ok":true,"action":"open_url","url":"https://www.youtube.com/feed/trending"}`,
				// Model tries to bypass repeat open_url block by typing the same URL into Chrome address bar
				`{"observed":"被重定向回首页","prev_ok":true,"action":"type_text","id":1,"text":"https://www.youtube.com/feed/trending","replace":true,"submit":true}`,
				// Non-URL search text must NOT be blocked
				`{"observed":"改用站内搜索","prev_ok":true,"action":"type_text","id":1,"text":"trending","replace":true,"submit":true}`,
				`{"observed":"搜索结果已展示","prev_ok":true,"action":"done","summary":"switched_from_repeat_typed_url"}`,
			},
			wantDone:           "switched_from_repeat_typed_url",
			wantOpenURLCount:   1,
			wantTypeTextCounts: 1,
			wantTypedTexts:     []string{"trending"},
			promptStep:         3,
		},
		{
			name: "typed_url_recorded_then_repeat_blocked",
			goal: "打开YouTube热门",
			llmSteps: []string{
				`{"observed":"地址栏聚焦","prev_ok":true,"action":"type_text","id":1,"text":"https://www.youtube.com/feed/trending/","replace":true,"submit":true}`,
				`{"observed":"被重定向回首页","prev_ok":true,"action":"type_text","id":1,"text":"https://www.youtube.com/feed/trending","replace":true,"submit":true}`,
				`{"observed":"改用页面入口","prev_ok":true,"action":"done","summary":"typed_url_repeat_blocked"}`,
			},
			wantDone:           "typed_url_repeat_blocked",
			wantOpenURLCount:   0,
			wantTypeTextCounts: 1,
			wantTypedTexts:     []string{"https://www.youtube.com/feed/trending/"},
			promptStep:         3,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var llmStep int
			var capturedUserMsg string

			mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var payload struct {
					Messages []struct {
						Role    string `json:"role"`
						Content any    `json:"content"`
					} `json:"messages"`
				}
				_ = json.NewDecoder(r.Body).Decode(&payload)
				userMsg := ""
				if len(payload.Messages) > 0 {
					userMsg, _ = payload.Messages[len(payload.Messages)-1].Content.(string)
				}

				mu.Lock()
				llmStep++
				cur := llmStep
				if cur == tc.promptStep {
					capturedUserMsg = userMsg
				}
				mu.Unlock()

				out := tc.llmSteps[len(tc.llmSteps)-1]
				if cur-1 < len(tc.llmSteps) {
					out = tc.llmSteps[cur-1]
				}

				w.Header().Set("Content-Type", "text/event-stream")
				b, _ := json.Marshal(map[string]any{
					"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
				})
				_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
				_, _ = w.Write([]byte("data: [DONE]\n\n"))
			}))
			defer mockLLM.Close()

			router, err := modelclient.NewRouter(modelclient.Config{
				Backend:       "openai",
				DirectorURL:   mockLLM.URL,
				DirectorModel: "qwen4-35b-a3b",
				APIKey:        "test-token",
			})
			if err != nil {
				t.Fatal(err)
			}

			srv := NewServer(Options{DataDir: t.TempDir(), Router: router})
			ts := httptest.NewServer(srv.Handler())
			defer ts.Close()

			client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
			defer client.Close()

			var execMu sync.Mutex
			var executedActions []map[string]any
			go func() {
				for {
					msg, err := client.ReadJSON(2 * time.Second)
					if err != nil {
						return
					}
					typ, _ := msg["type"].(string)
					reqID, _ := msg["request_id"].(string)
					switch typ {
					case "observe_request":
						_ = client.WriteJSON(map[string]any{
							"type":          "observe_response",
							"request_id":    reqID,
							"frontmost_app": "Google Chrome",
							"active_url":    "https://www.youtube.com/",
							"ui_elements": []map[string]any{
								{"id": 1, "role": "AXTextField", "text": "Search", "x": 300, "y": 80, "w": 240, "h": 30},
							},
						})
					case "execute_action":
						act, _ := msg["action"].(map[string]any)
						execMu.Lock()
						executedActions = append(executedActions, act)
						execMu.Unlock()
						_ = client.WriteJSON(map[string]any{
							"type":       "execute_result",
							"request_id": reqID,
							"result":     map[string]any{"ok": true},
						})
					}
				}
			}()
			for !srv.hasHostConn() {
				time.Sleep(10 * time.Millisecond)
			}

			detail, _, _, loopErr := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, tc.goal, tc.goal, false, 6)
			if loopErr != nil {
				t.Fatalf("runMultiStepGUILoopWithUtterance error: %v", loopErr)
			}
			if detail != tc.wantDone {
				t.Fatalf("expected %q, got %q", tc.wantDone, detail)
			}

			execMu.Lock()
			var openURLCount, typeTextCount int
			var typedTexts []string
			for _, ea := range executedActions {
				switch ea["action"] {
				case "open_url":
					openURLCount++
				case "type_text":
					typeTextCount++
					typedTexts = append(typedTexts, asString(ea["text"]))
				}
			}
			execMu.Unlock()

			if openURLCount != tc.wantOpenURLCount {
				t.Fatalf("expected %d open_url dispatched to host, got %d (%v)", tc.wantOpenURLCount, openURLCount, executedActions)
			}
			if typeTextCount != tc.wantTypeTextCounts || len(typedTexts) != len(tc.wantTypedTexts) || (len(typedTexts) == 1 && typedTexts[0] != tc.wantTypedTexts[0]) {
				t.Fatalf("expected type_text %v dispatched to host, got %v (%v)", tc.wantTypedTexts, typedTexts, executedActions)
			}

			mu.Lock()
			msg := capturedUserMsg
			mu.Unlock()
			var sawVisualDiffWarn, sawStepHistoryWarn bool
			for _, line := range strings.Split(msg, "\n") {
				if strings.HasPrefix(line, "visual_diff:") && strings.Contains(line, "[URL_ALREADY_OPENED_OR_REDIRECTED:") && strings.Contains(line, "地址栏") {
					sawVisualDiffWarn = true
				}
				if strings.HasPrefix(line, "step_history:") && strings.Contains(line, "[URL_ALREADY_OPENED_OR_REDIRECTED:") {
					sawStepHistoryWarn = true
				}
			}
			if !sawVisualDiffWarn || !sawStepHistoryWarn {
				t.Fatalf("expected step %d prompt to include URL_ALREADY_OPENED_OR_REDIRECTED in both visual_diff (%v) and step_history (%v), got:\n%s",
					tc.promptStep, sawVisualDiffWarn, sawStepHistoryWarn, msg)
			}

			srv.stateMu.RLock()
			var sawBlockedTrace bool
			for _, tr := range srv.traces {
				if tr.Kind == "repeat_open_url_blocked" && tr.Summary == "https://www.youtube.com/feed/trending" {
					sawBlockedTrace = true
					break
				}
			}
			srv.stateMu.RUnlock()
			if !sawBlockedTrace {
				t.Fatalf("expected repeat_open_url_blocked trace for https://www.youtube.com/feed/trending to be recorded")
			}
		})
	}
}

func TestPrematureDoneRejectedAfterOpenAppWithoutBusinessAction(t *testing.T) {
	if !requiresFreshBusinessAction("打开 DimAgent 新建对话并输入你好并发送", "打开 DimAgent 新建对话并输入你好并发送") {
		t.Fatalf("expected requiresFreshBusinessAction=true for 新建/输入/发送")
	}
	if requiresFreshBusinessAction("打开 DimAgent", "打开 DimAgent") {
		t.Fatalf("expected requiresFreshBusinessAction=false for pure open_app goal")
	}

	var mu sync.Mutex
	var scenario int
	var stepCount int
	var prompts []string
	var executedActions []string

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Messages []struct {
				Role    string `json:"role"`
				Content any    `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&payload)

		var textPrompt string
		for _, m := range payload.Messages {
			if m.Role != "user" {
				continue
			}
			if arr, ok := m.Content.([]any); ok {
				for _, item := range arr {
					if part, ok := item.(map[string]any); ok && part["type"] == "text" {
						textPrompt, _ = part["text"].(string)
					}
				}
			}
		}

		mu.Lock()
		stepCount++
		sc := scenario
		st := stepCount
		prompts = append(prompts, textPrompt)
		mu.Unlock()

		var out string
		switch sc {
		case 1:
			switch st {
			case 1:
				out = `{"observed":"桌面","prev_ok":true,"action":"open_app","name":"DimAgent"}`
			case 2:
				// Model gets fooled by residual old conversation text after open_app and outputs done immediately
				out = `{"observed":"看到DimAgent里已有今天天气怎么样","prev_ok":true,"action":"done","summary":"已完成发送"}`
			case 3:
				out = `{"observed":"被拦截，点击新建对话","prev_ok":false,"action":"click_id","id":1}`
			default:
				out = `{"observed":"已完成新建对话并发送","prev_ok":true,"action":"done","summary":"已新建会话并完成"}`
			}
		case 2:
			switch st {
			case 1:
				out = `{"observed":"桌面","prev_ok":true,"action":"open_app","name":"DimAgent"}`
			default:
				out = `{"observed":"DimAgent已打开","prev_ok":true,"action":"done","summary":"已打开 DimAgent"}`
			}
		}

		w.Header().Set("Content-Type", "text/event-stream")
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockVLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockVLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 100 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	frameB64 := base64.StdEncoding.EncodeToString([]byte("dimagent-residual-frame"))
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 1,
					"frontmost_app":     "DimAgent",
					"window_title":      "DimAgent",
					"frontmost_pid":     606,
					"screenshot_b64":    frameB64,
					"ui_elements": []map[string]any{
						{"id": 1, "source": "ax", "role": "button", "text": "新建对话", "x": 120, "y": 80, "w": 80, "h": 30},
					},
					"ocr_elements": []map[string]any{
						{"id": 0, "source": "ocr", "role": "text", "text": "今天天气怎么样"},
					},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				mu.Lock()
				executedActions = append(executedActions, asString(act["action"]))
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// Scenario 1: open_app followed by premature done must be rejected when fresh business action is required
	mu.Lock()
	scenario = 1
	stepCount = 0
	prompts = nil
	executedActions = nil
	mu.Unlock()

	goal := "打开 DimAgent 新建对话并输入今天天气怎么样然后发送"
	detail, _, _, loopErr := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, goal, goal, false, 6)
	if loopErr != nil || detail != "已新建会话并完成" {
		t.Fatalf("expected clean completion after premature_done_rejected, got detail=%q err=%v", detail, loopErr)
	}

	mu.Lock()
	if len(prompts) != 4 {
		t.Fatalf("expected 4 VLM calls (open_app, rejected done, click_id, final done), got %d", len(prompts))
	}
	if !strings.Contains(prompts[2], "PREMATURE_DONE_REJECTED:") || !strings.Contains(prompts[2], "仅切换窗口或等待") {
		t.Fatalf("expected step 3 prompt to include PREMATURE_DONE_REJECTED warning, got:\n%s", prompts[2])
	}
	if len(executedActions) != 2 || executedActions[0] != "open_app" || executedActions[1] != "click_id" {
		t.Fatalf("expected [open_app click_id] executed, got %v", executedActions)
	}
	mu.Unlock()

	srv.stateMu.RLock()
	var sawPrematureTrace bool
	for _, tr := range srv.traces {
		if tr.Kind == "premature_done_rejected" {
			sawPrematureTrace = true
			break
		}
	}
	srv.stateMu.RUnlock()
	if !sawPrematureTrace {
		t.Fatalf("expected premature_done_rejected trace to be recorded")
	}

	// Scenario 2: pure open_app goal allows done right after open_app
	srv.Fastpath.DeleteSkill("", "")
	mu.Lock()
	scenario = 2
	stepCount = 0
	prompts = nil
	executedActions = nil
	mu.Unlock()
	srv.stateMu.Lock()
	srv.traces = nil
	srv.stateMu.Unlock()

	detail2, _, _, loopErr2 := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "打开 DimAgent", "打开 DimAgent", false, 4)
	if loopErr2 != nil || detail2 != "已打开 DimAgent" {
		t.Fatalf("expected pure open_app goal to finish cleanly, got detail=%q err=%v", detail2, loopErr2)
	}
	srv.stateMu.RLock()
	for _, tr := range srv.traces {
		if tr.Kind == "premature_done_rejected" {
			srv.stateMu.RUnlock()
			t.Fatalf("did not expect premature_done_rejected for pure open_app goal")
		}
	}
	srv.stateMu.RUnlock()
}

func TestScrollRepeatBreakerRelaxedToEight(t *testing.T) {
	var mu sync.Mutex
	var stepCount int
	var scrollLimit int
	var executedScrolls int

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		stepCount++
		st := stepCount
		lim := scrollLimit
		mu.Unlock()

		var out string
		if st <= lim {
			out = `{"observed":"长列表滚动查找中","prev_ok":true,"action":"scroll","x":500,"y":600,"dy":-400}`
		} else {
			out = `{"observed":"找到目标","prev_ok":true,"action":"done","summary":"滚动后已找到目标"}`
		}

		w.Header().Set("Content-Type", "text/event-stream")
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockVLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockVLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 100 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	frameB64 := base64.StdEncoding.EncodeToString([]byte("scroll-frame"))
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 1,
					"frontmost_app":     "Google Chrome",
					"frontmost_pid":     707,
					"screenshot_b64":    frameB64,
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				if act["action"] == "scroll" {
					mu.Lock()
					executedScrolls++
					mu.Unlock()
				}
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// Subcase 1: 4 identical scrolls must NOT trip repeat_breaker_tripped
	mu.Lock()
	stepCount = 0
	scrollLimit = 4
	executedScrolls = 0
	mu.Unlock()

	detail1, _, _, err1 := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "向下滚动选集列表", "向下滚动选集列表", false, 8)
	if err1 != nil || detail1 != "滚动后已找到目标" {
		t.Fatalf("expected 4 identical scrolls to complete without repeat_breaker, got detail=%q err=%v", detail1, err1)
	}
	mu.Lock()
	if executedScrolls != 4 {
		t.Fatalf("expected 4 scrolls executed, got %d", executedScrolls)
	}
	mu.Unlock()

	// Subcase 2: 8+ identical scrolls trips repeat_breaker_tripped on the 8th repeat
	mu.Lock()
	stepCount = 0
	scrollLimit = 10
	executedScrolls = 0
	mu.Unlock()

	detail2, _, _, err2 := srv.runMultiStepGUILoopWithUtterance(context.Background(), 1, "向下滚动选集列表", "向下滚动选集列表", false, 12)
	if err2 != nil || !strings.HasPrefix(detail2, "repeat_breaker_tripped:") {
		t.Fatalf("expected repeat_breaker_tripped on 8th identical scroll, got detail=%q err=%v", detail2, err2)
	}
	mu.Lock()
	if executedScrolls != 7 {
		t.Fatalf("expected 7 scrolls executed before tripping on 8th, got %d", executedScrolls)
	}
	mu.Unlock()
}
