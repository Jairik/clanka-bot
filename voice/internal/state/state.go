// Package state persists the one durable run the voice bridge currently owns.
// The marker is written immediately after admission and cleared only after a
// confirmed terminal status or a positively identified gone run, so a restart
// can stop an orphan instead of leaving it streaming into nowhere. The marker
// holds no prompt text: recovery only needs the run and session identities.
package state

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

const markerFile = "active-run.json"

// Record is the private ownership marker. RunID is the only identity needed for
// a targeted stop; the session fields prove which transcript admitted it.
//
// Hermes resolves the configured session id to its live compression child at
// admission, so SessionID may name that child after a rotation. ParentSessionID
// keeps the configured transcript identity, which is what a later process
// checks before trusting the marker. Markers written before rotation tracking
// carry only SessionID; it is then the configured parent.
type Record struct {
	RunID           string `json:"run_id"`
	SessionID       string `json:"session_id"`
	ParentSessionID string `json:"parent_session_id,omitempty"`
}

// Parent is the configured transcript identity the marker belongs to. It is
// the only identity compared with this process's configured session id.
func (r Record) Parent() string {
	if parent := strings.TrimSpace(r.ParentSessionID); parent != "" {
		return parent
	}
	return strings.TrimSpace(r.SessionID)
}

// Admitted is the live session the run was admitted into when it differs from
// the configured parent. An older marker has no separate admitted identity.
func (r Record) Admitted() string {
	if strings.TrimSpace(r.ParentSessionID) == "" {
		return ""
	}
	return strings.TrimSpace(r.SessionID)
}

// Store is a directory with atomic, mode-0600 files.
type Store struct {
	dir string
	mu  sync.Mutex
}

// New creates the store directory if needed.
func New(dir string) (*Store, error) {
	if strings.TrimSpace(dir) == "" {
		return nil, errors.New("state: directory is required")
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("state: create %s: %w", dir, err)
	}
	return &Store{dir: dir}, nil
}

// Dir reports the backing directory.
func (s *Store) Dir() string { return s.dir }

// ActiveRun returns the recorded run marker, if any. A missing marker is a
// clean state. A malformed marker is an error: the caller must not assume the
// run is gone and must not admit a new run over it.
func (s *Store) ActiveRun() (Record, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	data, err := os.ReadFile(filepath.Join(s.dir, markerFile))
	if errors.Is(err, os.ErrNotExist) {
		return Record{}, false, nil
	}
	if err != nil {
		return Record{}, false, fmt.Errorf("state: read active run: %w", err)
	}
	var record Record
	if err := json.Unmarshal(data, &record); err != nil {
		return Record{}, false, fmt.Errorf("state: decode active run: %w", err)
	}
	record.RunID = strings.TrimSpace(record.RunID)
	record.SessionID = strings.TrimSpace(record.SessionID)
	record.ParentSessionID = strings.TrimSpace(record.ParentSessionID)
	if record.RunID == "" {
		return Record{}, false, errors.New("state: active run marker has no run id")
	}
	if record.SessionID == "" {
		return Record{}, false, errors.New("state: active run marker has no session id")
	}
	return record, true, nil
}

// SetActiveRun records the run this process owns. It replaces a marker only
// after the caller has reconciled the previous one; the bridge enforces that
// ordering before admission.
func (s *Store) SetActiveRun(record Record) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if strings.TrimSpace(record.RunID) == "" {
		return errors.New("state: run id is required")
	}
	if strings.TrimSpace(record.SessionID) == "" {
		return errors.New("state: session id is required")
	}
	raw, err := json.Marshal(Record{
		RunID:           strings.TrimSpace(record.RunID),
		SessionID:       strings.TrimSpace(record.SessionID),
		ParentSessionID: strings.TrimSpace(record.ParentSessionID),
	})
	if err != nil {
		return fmt.Errorf("state: encode active run: %w", err)
	}
	return writeAtomic(filepath.Join(s.dir, markerFile), append(raw, '\n'))
}

// ClearActiveRun removes the record only when it still names runID, so a late
// completion cannot erase a newer turn's ownership.
func (s *Store) ClearActiveRun(runID string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	path := filepath.Join(s.dir, markerFile)
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("state: read active run: %w", err)
	}
	var record Record
	if err := json.Unmarshal(data, &record); err != nil {
		// A malformed marker is retained for the operator; refusing to clear
		// it is safer than deleting an identity the bridge cannot verify.
		return fmt.Errorf("state: decode active run: %w", err)
	}
	if strings.TrimSpace(record.RunID) != strings.TrimSpace(runID) {
		return nil
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("state: clear active run: %w", err)
	}
	return nil
}

// NewID returns a UUID v4 string built from crypto/rand. It is used for
// per-utterance idempotency keys; it does not persist prompt text.
func NewID() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", fmt.Errorf("state: random id: %w", err)
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	var out [36]byte
	hex.Encode(out[0:8], b[0:4])
	out[8] = '-'
	hex.Encode(out[9:13], b[4:6])
	out[13] = '-'
	hex.Encode(out[14:18], b[6:8])
	out[18] = '-'
	hex.Encode(out[19:23], b[8:10])
	out[23] = '-'
	hex.Encode(out[24:36], b[10:16])
	return string(out[:]), nil
}

func writeAtomic(path string, data []byte) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), ".tmp-*")
	if err != nil {
		return fmt.Errorf("state: temp file: %w", err)
	}
	name := tmp.Name()
	defer os.Remove(name)
	if err := tmp.Chmod(0o600); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("state: chmod: %w", err)
	}
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("state: write: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("state: sync: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("state: close: %w", err)
	}
	if err := os.Rename(name, path); err != nil {
		return fmt.Errorf("state: rename: %w", err)
	}
	// Persist the directory entry as well as the file contents, so a sudden
	// restart cannot lose a marker that was already acknowledged.
	if dir, err := os.Open(filepath.Dir(path)); err == nil {
		_ = dir.Sync()
		_ = dir.Close()
	}
	return nil
}
