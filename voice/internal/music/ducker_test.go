package music

import (
	"context"
	"errors"
	"sync"
	"testing"
)

type fakeStreams struct {
	mu      sync.Mutex
	levels  []int
	fail    bool
	setting []int
}

func (s *fakeStreams) SetPercent(_ context.Context, percent int) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.setting = append(s.setting, percent)
	if s.fail {
		return errors.New("synthetic pactl failure")
	}
	s.levels = append(s.levels, percent)
	return nil
}

func TestDuckIsRefcountedAndRestores(t *testing.T) {
	streams := &fakeStreams{}
	d := NewDucker(streams, 25, nil)
	restore1, err := d.Duck(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	restore2, err := d.Duck(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	restore1()
	streams.mu.Lock()
	levelsAfterFirst := append([]int(nil), streams.levels...)
	streams.mu.Unlock()
	if len(levelsAfterFirst) != 1 || levelsAfterFirst[0] != 25 {
		t.Fatalf("levels after first restore = %v; the second holder must keep the duck", levelsAfterFirst)
	}
	restore2()
	streams.mu.Lock()
	defer streams.mu.Unlock()
	if got := streams.levels[len(streams.levels)-1]; got != 100 {
		t.Fatalf("last level = %d, want 100", got)
	}
}

func TestRestoreIsIdempotent(t *testing.T) {
	streams := &fakeStreams{}
	d := NewDucker(streams, 25, nil)
	restore, _ := d.Duck(context.Background())
	restore()
	restore()
	streams.mu.Lock()
	defer streams.mu.Unlock()
	if len(streams.levels) != 2 {
		t.Fatalf("levels = %v, want duck and one restore", streams.levels)
	}
}

func TestResetRestoresAfterACrash(t *testing.T) {
	streams := &fakeStreams{}
	d := NewDucker(streams, 25, nil)
	if err := d.Reset(context.Background()); err != nil {
		t.Fatal(err)
	}
	streams.mu.Lock()
	defer streams.mu.Unlock()
	if len(streams.levels) != 1 || streams.levels[0] != 100 {
		t.Fatalf("levels = %v", streams.levels)
	}
}

func TestDuckFailureStillReturnsRestore(t *testing.T) {
	streams := &fakeStreams{fail: true}
	d := NewDucker(streams, 25, nil)
	restore, err := d.Duck(context.Background())
	if err == nil {
		t.Fatal("expected the fake pactl failure")
	}
	if restore == nil {
		t.Fatal("restore must be non-nil even after a duck failure")
	}
	restore() // must not panic
}

func TestPulseStreamsMatchesOnlyMusic(t *testing.T) {
	p := &PulseStreams{match: "spotify"}
	if !p.matches(sinkInput{Properties: map[string]string{"application.name": "Spotify"}}) {
		t.Fatal("spotify stream should match")
	}
	if p.matches(sinkInput{Properties: map[string]string{"application.name": "clanka-voice"}}) {
		t.Fatal("voice stream must not duck itself")
	}
}
