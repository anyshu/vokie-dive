package main

import (
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"time"

	"vokie-dive/go-gateway/internal/gateway"
	"vokie-dive/go-gateway/internal/modelclient"
)

func main() {
	addr := os.Getenv("SKYDIVE_GATEWAY_ADDR")
	if addr == "" {
		addr = "127.0.0.1:18762"
	}
	dataDir := os.Getenv("SKYDIVE_DATA_DIR")
	if dataDir == "" {
		dataDir, _ = os.Getwd()
	}
	envPath := gateway.FindRepoEnv(dataDir)
	profilesPath := filepath.Join(dataDir, ".vlm_profiles.json")
	cfg := modelclient.ConfigFromEnv(envPath, profilesPath)
	router, err := modelclient.NewRouter(cfg)
	if err != nil {
		log.Fatalf("[skydive-gateway] invalid model config: %v", err)
	}

	ttl := 30 * time.Minute
	if raw := os.Getenv("SKYDIVE_SESSION_TTL_SEC"); raw != "" {
		if secs, err := strconv.Atoi(raw); err == nil && secs > 0 {
			ttl = time.Duration(secs) * time.Second
		}
	}

	jevURL := os.Getenv("SKYDIVE_JEV_URL")
	srv := gateway.NewServer(gateway.Options{
		DataDir: dataDir,
		Router:  router,
		JevURL:  jevURL,
		TTL:     ttl,
	})

	fmt.Printf("[skydive-gateway] v3.0 listening on http://%s (ws: /live/v1, /host) director=%s composer=%s\n",
		addr, cfg.DirectorModel, cfg.ComposerModel)
	httpSrv := &http.Server{
		Addr:              addr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}
	if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatalf("[skydive-gateway] server error: %v", err)
	}
}
