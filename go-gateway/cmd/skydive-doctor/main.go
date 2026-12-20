package main

import (
	"context"
	"encoding/json"
	"flag"
	"net/http"
	"os"
	"strings"
	"time"

	"vokie-dive/go-gateway/internal/modelclient"
	"vokie-dive/go-gateway/internal/redact"
)

type ServiceCheck struct {
	OK      bool   `json:"ok"`
	URL     string `json:"url"`
	Latency int64  `json:"latency_ms"`
	Error   string `json:"error,omitempty"`
}

func probe(url string, timeout time.Duration) ServiceCheck {
	start := time.Now()
	client := &http.Client{Timeout: timeout}
	resp, err := client.Get(url)
	if err != nil {
		return ServiceCheck{OK: false, URL: redact.Text(url), Latency: time.Since(start).Milliseconds(), Error: redact.Text(err.Error())}
	}
	_ = resp.Body.Close()
	return ServiceCheck{OK: resp.StatusCode < 500, URL: redact.Text(url), Latency: time.Since(start).Milliseconds()}
}

func main() {
	jevURL := flag.String("jev-url", "http://127.0.0.1:18761", "jev_worker base URL")
	orchURL := flag.String("orch-url", "http://127.0.0.1:18762", "skydive-gateway base URL")
	timeoutSec := flag.Float64("timeout", 1.5, "probe timeout in seconds")
	liveModel := flag.Bool("live-model", false, "run live ping against configured non-OpenAI Director model")
	flag.Parse()

	timeout := time.Duration(*timeoutSec * float64(time.Second))
	if timeout < 200*time.Millisecond {
		timeout = 200 * time.Millisecond
	}

	jev := probe(strings.TrimRight(*jevURL, "/")+"/health", timeout)
	gw := probe(strings.TrimRight(*orchURL, "/")+"/status", timeout)

	cfg := modelclient.ConfigFromEnv(".env", ".vlm_profiles.json")
	var hints []string
	if !gw.OK {
		hints = append(hints, "Start skydive-gateway (./run.sh or go-gateway/bin/skydive-gateway)")
	}
	if !jev.OK {
		hints = append(hints, "Optional: start python/jev_worker.py on :18761 if using local MLX voiceprint/turn eval")
	}

	nonOpenAIOK := true
	for _, ep := range []struct {
		name string
		url  string
	}{
		{"director_url", cfg.DirectorURL},
		{"composer_url", cfg.ComposerURL},
		{"visual_url", cfg.VisualURL},
	} {
		if strings.TrimSpace(ep.url) == "" {
			continue
		}
		if err := modelclient.ValidateEndpointURL(ep.url); err != nil {
			nonOpenAIOK = false
			hints = append(hints, "Blocked "+ep.name+": "+redact.Text(err.Error()))
		}
	}
	for _, mdl := range []struct {
		name  string
		model string
	}{
		{"director_model", cfg.DirectorModel},
		{"composer_model", cfg.ComposerModel},
		{"visual_model", cfg.VisualModel},
	} {
		if err := modelclient.ValidateVisualModel(mdl.model); err != nil {
			hints = append(hints, "Blocked "+mdl.name+": "+redact.Text(err.Error()))
		}
	}

	var modelCheck map[string]any
	var visualModelCheck map[string]any
	if *liveModel && nonOpenAIOK {
		router, err := modelclient.NewRouter(cfg)
		if err == nil {
			res, err := router.TestConnection(context.Background(), cfg.DirectorURL, cfg.DirectorModel, cfg.APIKey)
			if err != nil {
				modelCheck = map[string]any{"ok": false, "error": redact.Text(err.Error())}
			} else {
				modelCheck = res
			}
			if cfg.VisualModuleStatus != "ax_ocr_semantic_standby" {
				vres, verr := router.TestConnection(context.Background(), cfg.VisualURL, cfg.VisualModel, cfg.APIKey)
				if verr != nil {
					visualModelCheck = map[string]any{"ok": false, "error": redact.Text(verr.Error())}
				} else {
					visualModelCheck = vres
				}
			}
		} else {
			modelCheck = map[string]any{"ok": false, "error": redact.Text(err.Error())}
		}
	}

	report := map[string]any{
		"orchestrator": gw,
		"jev_worker":   jev,
		"model_config": map[string]any{
			"director_url":         redact.Text(cfg.DirectorURL),
			"composer_url":         redact.Text(cfg.ComposerURL),
			"visual_url":           redact.Text(cfg.VisualURL),
			"director_model":       cfg.DirectorModel,
			"composer_model":       cfg.ComposerModel,
			"visual_model":         cfg.VisualModel,
			"visual_enabled":       cfg.VisualEnabled,
			"visual_explicit_url":  cfg.VisualExplicitURL,
			"visual_module_status": cfg.VisualModuleStatus,
			"blocked_models":       modelclient.BlockedModels(),
			"has_api_key":          cfg.HasAPIKey,
			"api_key_masked":       cfg.APIKeyMasked,
			"non_openai_ok":        nonOpenAIOK,
		},
		"live_model":        modelCheck,
		"live_visual_model": visualModelCheck,
		"hints":             hints,
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(report)
}
