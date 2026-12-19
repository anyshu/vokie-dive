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
	urlErr := modelclient.ValidateEndpointURL(cfg.DirectorURL)
	var hints []string
	if !gw.OK {
		hints = append(hints, "Start skydive-gateway (./run.sh or go-gateway/bin/skydive-gateway)")
	}
	if !jev.OK {
		hints = append(hints, "Optional: start python/jev_worker.py on :18761 if using local MLX voiceprint/turn eval")
	}
	if urlErr != nil {
		hints = append(hints, "Blocked endpoint URL: "+redact.Text(urlErr.Error()))
	}

	var modelCheck map[string]any
	if *liveModel && urlErr == nil {
		router, err := modelclient.NewRouter(cfg)
		if err == nil {
			res, err := router.TestConnection(context.Background(), cfg.DirectorURL, cfg.DirectorModel, cfg.APIKey)
			if err != nil {
				modelCheck = map[string]any{"ok": false, "error": redact.Text(err.Error())}
			} else {
				modelCheck = res
			}
		}
	}

	report := map[string]any{
		"orchestrator": gw,
		"jev_worker":   jev,
		"model_config": map[string]any{
			"director_url":   redact.Text(cfg.DirectorURL),
			"director_model": cfg.DirectorModel,
			"composer_model": cfg.ComposerModel,
			"visual_model":   cfg.VisualModel,
			"has_api_key":    cfg.HasAPIKey,
			"api_key_masked": cfg.APIKeyMasked,
			"non_openai_ok":  urlErr == nil,
		},
		"live_model": modelCheck,
		"hints":      hints,
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(report)
}
