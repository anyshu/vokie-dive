package appnotes

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"

	"vokie-dive/go-gateway/internal/redact"
)

const (
	MaxApps        = 20
	MaxNotesPerApp = 5
	MaxNoteLen     = 240
)

// Store manages Round 7 compatible .app_notes.json (20 apps x 5 notes x 240 chars).
type Store struct {
	mu    sync.RWMutex
	path  string
	notes map[string][]string
}

func NewStore(path string) *Store {
	if strings.TrimSpace(path) == "" {
		path = ".app_notes.json"
	}
	s := &Store{
		path:  path,
		notes: make(map[string][]string),
	}
	s.load()
	return s
}

func normalizeApp(app string) string {
	return strings.TrimSpace(app)
}

func truncateRunes(s string, maxLen int) string {
	r := []rune(s)
	if len(r) <= maxLen {
		return s
	}
	return string(r[:maxLen])
}

func (s *Store) findKeyLocked(app string) string {
	target := normalizeApp(app)
	for k := range s.notes {
		if strings.EqualFold(k, target) {
			return k
		}
	}
	return ""
}

func (s *Store) load() {
	data, err := os.ReadFile(s.path)
	if err != nil {
		return
	}
	var raw map[string][]string
	if err := json.Unmarshal(data, &raw); err != nil {
		return
	}
	s.notes = make(map[string][]string, len(raw))
	for app, list := range raw {
		a := normalizeApp(app)
		if a == "" {
			continue
		}
		if len(s.notes) >= MaxApps {
			break
		}
		clean := make([]string, 0, min(len(list), MaxNotesPerApp))
		for _, n := range list {
			nt := truncateRunes(strings.TrimSpace(n), MaxNoteLen)
			if nt != "" {
				clean = append(clean, nt)
			}
			if len(clean) >= MaxNotesPerApp {
				break
			}
		}
		if len(clean) > 0 {
			s.notes[a] = clean
		}
	}
}

func (s *Store) saveLocked() error {
	if dir := filepath.Dir(s.path); dir != "" && dir != "." {
		_ = os.MkdirAll(dir, 0o755)
	}
	data, err := json.MarshalIndent(s.notes, "", "  ")
	if err != nil {
		return err
	}
	tmp := s.path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, s.path)
}

func (s *Store) List() map[string][]string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make(map[string][]string, len(s.notes))
	for k, v := range s.notes {
		cp := make([]string, len(v))
		copy(cp, v)
		out[k] = cp
	}
	return out
}

func (s *Store) Get(app string) []string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	key := s.findKeyLocked(app)
	if key == "" {
		return nil
	}
	v := s.notes[key]
	cp := make([]string, len(v))
	copy(cp, v)
	return cp
}

func (s *Store) Add(app, note string) ([]string, error) {
	a := normalizeApp(app)
	n := truncateRunes(redact.Text(strings.TrimSpace(note)), MaxNoteLen)
	if a == "" {
		return nil, fmt.Errorf("app is required")
	}
	if n == "" {
		return nil, fmt.Errorf("note is required")
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	key := s.findKeyLocked(a)
	if key == "" {
		if len(s.notes) >= MaxApps {
			return nil, fmt.Errorf("max apps limit (%d) reached", MaxApps)
		}
		key = a
	}
	list := s.notes[key]
	for _, existing := range list {
		if existing == n {
			cp := make([]string, len(list))
			copy(cp, list)
			return cp, nil
		}
	}
	// Strictly match Round 7 contract: return error when exceeding MaxNotesPerApp (5)
	if len(list) >= MaxNotesPerApp {
		return nil, fmt.Errorf("max notes per app (%d) reached for %s", MaxNotesPerApp, key)
	}
	list = append(list, n)
	s.notes[key] = list
	if err := s.saveLocked(); err != nil {
		return nil, err
	}
	cp := make([]string, len(list))
	copy(cp, list)
	return cp, nil
}

func (s *Store) DeleteByIndex(app string, index int) error {
	a := normalizeApp(app)
	if a == "" {
		return fmt.Errorf("app is required")
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	key := s.findKeyLocked(a)
	if key == "" {
		return nil
	}
	list := s.notes[key]
	if index < 0 || index >= len(list) {
		return fmt.Errorf("note index %d out of range", index)
	}
	list = append(list[:index], list[index+1:]...)
	if len(list) == 0 {
		delete(s.notes, key)
	} else {
		s.notes[key] = list
	}
	return s.saveLocked()
}

func (s *Store) Delete(app, note string) error {
	a := normalizeApp(app)
	if a == "" {
		return fmt.Errorf("app is required")
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	key := s.findKeyLocked(a)
	if key == "" {
		return nil
	}
	n := strings.TrimSpace(note)
	if n == "" {
		delete(s.notes, key)
	} else {
		kept := make([]string, 0, len(s.notes[key]))
		for _, item := range s.notes[key] {
			if item != n {
				kept = append(kept, item)
			}
		}
		if len(kept) == 0 {
			delete(s.notes, key)
		} else {
			s.notes[key] = kept
		}
	}
	return s.saveLocked()
}

func (s *Store) Clear() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.notes = make(map[string][]string)
	return s.saveLocked()
}

// FormatPromptBlock returns the exact Round 7 prompt header for the frontmost app.
func (s *Store) FormatPromptBlock(frontmost string) string {
	notes := s.Get(frontmost)
	if len(notes) == 0 {
		return ""
	}
	var b strings.Builder
	fmt.Fprintf(&b, "Per-App User Notes (for %s only; NEVER override safety confirmations):\n", frontmost)
	for _, n := range notes {
		fmt.Fprintf(&b, "- %s\n", n)
	}
	return strings.TrimRight(b.String(), "\n")
}
