package session

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"

	"vokie-dive/go-gateway/internal/protocol"
)

func TestCommandModeDoesNotStickToDictationOnIncidentalAppend(t *testing.T) {
	dir := t.TempDir()
	k := NewKernel(Options{
		SessionPath: filepath.Join(dir, ".live_session.json"),
		PrefsPath:   filepath.Join(dir, ".prefs.json"),
	})

	if got := k.Snapshot().Working.Mode; got != protocol.ModeCommand {
		t.Fatalf("expected initial mode=%q, got %q", protocol.ModeCommand, got)
	}

	osCtx := protocol.OSFocusContext{FrontmostApp: "Google Chrome", FrontmostPID: 100}

	// Incidental dictate_append with next_mode="dictation" while in command mode & !DocCreated MUST NOT stick
	k.UpdateAfterDirector(protocol.DirectorDecision{
		Intent:     protocol.IntentDictateAppend,
		TargetText: "背景视频解说",
		WriteMode:  "append",
		NextMode:   protocol.ModeDictation,
	}, osCtx)
	if got := k.Snapshot().Working.Mode; got != protocol.ModeCommand {
		t.Fatalf("expected mode to remain %q after incidental dictate_append->dictation, got %q", protocol.ModeCommand, got)
	}

	// Incidental dictate_append with next_mode="co_writing" while in command mode & !DocCreated MUST NOT stick
	k.UpdateAfterDirector(protocol.DirectorDecision{
		Intent:     protocol.IntentDictateAppend,
		TargetText: "另一句旁白",
		WriteMode:  "append",
		NextMode:   protocol.ModeCoWriting,
	}, osCtx)
	if got := k.Snapshot().Working.Mode; got != protocol.ModeCommand {
		t.Fatalf("expected mode to remain %q after incidental dictate_append->co_writing, got %q", protocol.ModeCommand, got)
	}

	// Explicit ai_compose MUST transition to co_writing and set DocCreated=true
	k.UpdateAfterDirector(protocol.DirectorDecision{
		Intent:     protocol.IntentAICompose,
		TargetText: "我的生活\n",
		WriteMode:  "append",
		NextMode:   protocol.ModeCoWriting,
	}, protocol.OSFocusContext{FrontmostApp: "TextEdit", FrontmostPID: 200, IsEditable: true})
	snap := k.Snapshot()
	if snap.Working.Mode != protocol.ModeCoWriting || !snap.Working.DocCreated {
		t.Fatalf("expected ai_compose to transition to co_writing with DocCreated=true, got mode=%q doc_created=%v", snap.Working.Mode, snap.Working.DocCreated)
	}
}

func TestLoadSessionHealsPoisonedDictationMode(t *testing.T) {
	dir := t.TempDir()
	now := time.Now()
	sessPath := filepath.Join(dir, ".live_session.json")
	prefsPath := filepath.Join(dir, ".prefs.json")

	writeSnap := func(mode string, docCreated bool) {
		snap := Snapshot{
			SessionID:      "sess_test_1",
			CreatedAt:      now.Add(-time.Minute).Unix(),
			LastActivityAt: now.Unix(),
			Working: WorkingState{
				Mode:       mode,
				DocCreated: docCreated,
			},
		}
		b, err := json.Marshal(snap)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(sessPath, b, 0o600); err != nil {
			t.Fatal(err)
		}
	}

	// 1. Poisoned dictation with doc_created=false MUST heal to command
	writeSnap(protocol.ModeDictation, false)
	k1 := NewKernel(Options{
		SessionPath: sessPath,
		PrefsPath:   prefsPath,
		TTL:         30 * time.Minute,
		NowFunc:     func() time.Time { return now },
	})
	if got := k1.Snapshot().Working.Mode; got != protocol.ModeCommand {
		t.Fatalf("expected poisoned dictation (doc_created=false) to heal to %q, got %q", protocol.ModeCommand, got)
	}

	// 2. Poisoned co_writing with doc_created=false MUST heal to command
	writeSnap(protocol.ModeCoWriting, false)
	k2 := NewKernel(Options{
		SessionPath: sessPath,
		PrefsPath:   prefsPath,
		TTL:         30 * time.Minute,
		NowFunc:     func() time.Time { return now },
	})
	if got := k2.Snapshot().Working.Mode; got != protocol.ModeCommand {
		t.Fatalf("expected poisoned co_writing (doc_created=false) to heal to %q, got %q", protocol.ModeCommand, got)
	}

	// 3. Valid doc_created=true, mode=co_writing MUST stay co_writing
	writeSnap(protocol.ModeCoWriting, true)
	k3 := NewKernel(Options{
		SessionPath: sessPath,
		PrefsPath:   prefsPath,
		TTL:         30 * time.Minute,
		NowFunc:     func() time.Time { return now },
	})
	if got := k3.Snapshot().Working.Mode; got != protocol.ModeCoWriting {
		t.Fatalf("expected active doc_created=true co_writing to remain %q, got %q", protocol.ModeCoWriting, got)
	}
}
