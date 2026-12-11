package state

import (
	"os"
	"path/filepath"
	"testing"
)

func TestActiveRunRoundTripsAndClearsOnlyItsOwnRecord(t *testing.T) {
	store, err := New(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if _, ok, err := store.ActiveRun(); err != nil || ok {
		t.Fatalf("empty store = ok=%v err=%v", ok, err)
	}
	record := Record{RunID: "run_one", SessionID: "clanka-voice"}
	if err := store.SetActiveRun(record); err != nil {
		t.Fatal(err)
	}
	got, ok, err := store.ActiveRun()
	if err != nil || !ok || got != record {
		t.Fatalf("active run = %#v, %v, %v", got, ok, err)
	}
	// A late completion for an older run must not erase a newer marker.
	newer := Record{RunID: "run_two", SessionID: "clanka-voice"}
	if err := store.SetActiveRun(newer); err != nil {
		t.Fatal(err)
	}
	if err := store.ClearActiveRun("run_one"); err != nil {
		t.Fatal(err)
	}
	got, ok, err = store.ActiveRun()
	if err != nil || !ok || got != newer {
		t.Fatalf("newer marker = %#v, %v, %v", got, ok, err)
	}
	if err := store.ClearActiveRun("run_two"); err != nil {
		t.Fatal(err)
	}
	if _, ok, err := store.ActiveRun(); err != nil || ok {
		t.Fatalf("cleared store = ok=%v err=%v", ok, err)
	}
}

func TestMalformedMarkerIsRetained(t *testing.T) {
	dir := t.TempDir()
	store, err := New(dir)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, markerFile)
	if err := os.WriteFile(path, []byte("{broken"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := store.ActiveRun(); err == nil {
		t.Fatal("expected a malformed marker to fail closed")
	}
	if err := store.ClearActiveRun("run_one"); err == nil {
		t.Fatal("expected a malformed marker not to be cleared")
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatalf("marker should be retained: %v", err)
	}
}

func TestNewIDIsUUIDLikeAndUnique(t *testing.T) {
	first, err := NewID()
	if err != nil {
		t.Fatal(err)
	}
	second, err := NewID()
	if err != nil {
		t.Fatal(err)
	}
	if len(first) != 36 || first[14] != '4' || first == second {
		t.Fatalf("ids = %q %q", first, second)
	}
}

func TestRecordKeepsParentAndRotatedAdmittedIdentity(t *testing.T) {
	legacy := Record{RunID: "run_one", SessionID: "clanka-voice"}
	if got := legacy.Parent(); got != "clanka-voice" {
		t.Fatalf("legacy parent = %q", got)
	}
	if got := legacy.Admitted(); got != "" {
		t.Fatalf("legacy admitted = %q, want empty", got)
	}

	rotated := Record{
		RunID:           "run_two",
		SessionID:       "clanka-voice-c1",
		ParentSessionID: "clanka-voice",
	}
	if got := rotated.Parent(); got != "clanka-voice" {
		t.Fatalf("rotated parent = %q", got)
	}
	if got := rotated.Admitted(); got != "clanka-voice-c1" {
		t.Fatalf("rotated admitted = %q", got)
	}

	store, err := New(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err := store.SetActiveRun(rotated); err != nil {
		t.Fatal(err)
	}
	got, ok, err := store.ActiveRun()
	if err != nil || !ok || got != rotated {
		t.Fatalf("active run = %#v, %v, %v", got, ok, err)
	}
}
