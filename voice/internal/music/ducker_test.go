package music

import (
	"context"
	"errors"
	"sync"
	"testing"
	"time"
)

type fakeStreams struct {
	mu       sync.Mutex
	levels   []int
	fail     bool
	failNext int
	setting  []int
}

func (s *fakeStreams) SetPercent(_ context.Context, percent int) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.setting = append(s.setting, percent)
	if s.fail || s.failNext > 0 {
		if s.failNext > 0 {
			s.failNext--
		}
		return errors.New("synthetic pactl failure")
	}
	s.levels = append(s.levels, percent)
	return nil
}

// calls is how many times a level was attempted, including failures.
func (s *fakeStreams) calls() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.setting)
}

// history is every level that was actually applied.
func (s *fakeStreams) history() []int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]int(nil), s.levels...)
}

// last is the most recent applied level.
func (s *fakeStreams) last() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.levels) == 0 {
		return -1
	}
	return s.levels[len(s.levels)-1]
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
	defer d.Close()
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

// fakeEvents drives Watch from a test channel.
type fakeEvents struct{ ch chan struct{} }

func (e *fakeEvents) Watch(ctx context.Context, onNewInput func()) error {
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-e.ch:
			onNewInput()
		}
	}
}

// waitLevel polls until the last applied level is want, so the 100ms retry does
// not make the test timing-sensitive.
func waitLevel(t *testing.T, s *fakeStreams, want int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		s.mu.Lock()
		got := 0
		if len(s.levels) > 0 {
			got = s.levels[len(s.levels)-1]
		}
		s.mu.Unlock()
		if got == want {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	t.Fatalf("last level = %v, want %d", s.levels, want)
}

func TestWatchLowersLateSinkInputAndStaysSafeAfterRelease(t *testing.T) {
	streams := &fakeStreams{}
	d := NewDucker(streams, 25, nil)
	events := &fakeEvents{ch: make(chan struct{}, 4)}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- d.Watch(ctx, events) }()

	restore, err := d.Duck(ctx)
	if err != nil {
		t.Fatal(err)
	}
	events.ch <- struct{}{} // the track opens after the reply started
	waitLevel(t, streams, 25)
	events.ch <- struct{}{} // a second new input is lowered too
	waitLevel(t, streams, 25)

	restore()
	waitLevel(t, streams, 100)

	// A late event after the last release must leave the stream at full: the
	// reapply re-reads depth under the same lock as release.
	events.ch <- struct{}{}
	waitLevel(t, streams, 100)
	streams.mu.Lock()
	last := streams.levels[len(streams.levels)-1]
	streams.mu.Unlock()
	if last != 100 {
		t.Fatalf("late event left level %d after release", last)
	}

	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("watcher did not stop with its context")
	}
}

// gatedStreams blocks the first SetPercent until the test opens the gate, so
// the restore and the reapply genuinely contend for the operation lock.
type gatedStreams struct {
	mu      sync.Mutex
	levels  []int
	gate    chan struct{}
	entered chan struct{}
	block   bool
}

func (s *gatedStreams) SetPercent(_ context.Context, percent int) error {
	if s.block {
		s.block = false
		close(s.entered)
		<-s.gate
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.levels = append(s.levels, percent)
	return nil
}

func TestReapplyAndRestoreCannotLandOutOfOrder(t *testing.T) {
	streams := &gatedStreams{gate: make(chan struct{}), entered: make(chan struct{})}
	d := NewDucker(streams, 25, nil)
	restore, err := d.Duck(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	streams.block = true
	reapplied := make(chan struct{})
	go func() {
		_ = d.Reapply(context.Background())
		close(reapplied)
	}()
	<-streams.entered
	restored := make(chan struct{})
	go func() {
		restore()
		close(restored)
	}()
	// The restore must wait for the in-flight reapply; it cannot land first and
	// be followed by a ducked level.
	select {
	case <-restored:
		t.Fatal("restore overtook an in-flight reapply")
	case <-time.After(50 * time.Millisecond):
	}
	close(streams.gate)
	<-reapplied
	<-restored
	streams.mu.Lock()
	defer streams.mu.Unlock()
	if len(streams.levels) != 3 || streams.levels[0] != 25 || streams.levels[1] != 25 || streams.levels[2] != 100 {
		t.Fatalf("levels = %v, want [25 25 100]", streams.levels)
	}
}

func TestPulseSubscribeLineParsing(t *testing.T) {
	for line, want := range map[string]bool{
		"Event 'new' on sink-input #42":    true,
		"Event 'remove' on sink-input #42": false,
		"Event 'new' on source-output #7":  false,
	} {
		if got := isNewSinkInput(line); got != want {
			t.Fatalf("isNewSinkInput(%q) = %v, want %v", line, got, want)
		}
	}
}

func TestReapplyDoesNothingWithoutAHolder(t *testing.T) {
	streams := &fakeStreams{}
	d := NewDucker(streams, 25, nil)
	if err := d.Reapply(context.Background()); err != nil {
		t.Fatal(err)
	}
	streams.mu.Lock()
	defer streams.mu.Unlock()
	if len(streams.setting) != 0 {
		t.Fatalf("reapply touched %v without a duck", streams.setting)
	}
}

func TestPulseEventRetriesAFailedFinalRestore(t *testing.T) {
	streams := &fakeStreams{}
	d := NewDucker(streams, 25, nil)
	defer d.Close()
	events := &fakeEvents{ch: make(chan struct{}, 4)}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- d.Watch(ctx, events) }()

	restore, err := d.Duck(ctx)
	if err != nil {
		t.Fatal(err)
	}
	streams.mu.Lock()
	streams.failNext = 1
	streams.mu.Unlock()
	// The final release fails, so music stays at the ducked level.
	restore()
	streams.mu.Lock()
	level := streams.levels[len(streams.levels)-1]
	streams.mu.Unlock()
	if level != 25 {
		t.Fatalf("level after a failed restore = %d, want the ducked 25", level)
	}

	// A later Pulse event must retry the restore rather than short-circuit on
	// depth == 0.
	events.ch <- struct{}{}
	waitLevel(t, streams, 100)

	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("watcher did not stop")
	}
}

// A final restore failure must come back on its own. The stream stays open and
// no Pulse event ever fires, so only the background retry can undo the duck.
func TestFailedFinalRestoreRetriesInTheBackground(t *testing.T) {
	streams := &fakeStreams{}
	d := NewDucker(streams, 25, nil)
	// Long enough that the immediate "still ducked" check below cannot race the
	// first retry, short enough for a fast test.
	d.retryInterval = 20 * time.Millisecond
	d.retryAttempts = 4
	defer d.Close()

	restore, err := d.Duck(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	streams.mu.Lock()
	streams.failNext = 1
	streams.mu.Unlock()

	// The release fails, so the track is still ducked.
	restore()
	if got := streams.last(); got != 25 {
		t.Fatalf("level after a failed restore = %d, want the ducked 25", got)
	}

	// The backend recovers with no Pulse event and no new turn.
	waitLevel(t, streams, 100)
}

// A new holder cancels a pending restore retry, so the retry cannot restore
// full volume over the new duck.
func TestNewHoldCancelsTheRestoreRetry(t *testing.T) {
	streams := &fakeStreams{}
	d := NewDucker(streams, 25, nil)
	d.retryInterval = 40 * time.Millisecond
	d.retryAttempts = 4
	defer d.Close()

	restore, err := d.Duck(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	streams.mu.Lock()
	streams.failNext = 1
	streams.mu.Unlock()
	restore()

	next, err := d.Duck(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	// Several retry intervals pass while the new holder is active.
	time.Sleep(150 * time.Millisecond)
	for _, level := range streams.history() {
		if level == 100 {
			t.Fatalf("levels = %v; a superseded restore retry must not unduck", streams.history())
		}
	}

	next()
	waitLevel(t, streams, 100)
}

// Close ends the retry goroutine, so a ducker shutting down stops touching the
// stream.
func TestCloseStopsTheRestoreRetry(t *testing.T) {
	streams := &fakeStreams{fail: true}
	d := NewDucker(streams, 25, nil)
	d.retryInterval = time.Millisecond
	d.retryAttempts = 1 << 20

	restore, err := d.Duck(context.Background())
	if err == nil {
		t.Fatal("expected the synthetic pactl failure")
	}
	restore()

	// Let the retry run a few times, then close while it is still failing.
	time.Sleep(20 * time.Millisecond)
	d.Close()
	after := streams.calls()
	time.Sleep(30 * time.Millisecond)
	if got := streams.calls(); got != after {
		t.Fatalf("retry touched the stream %d more times after Close", got-after)
	}
}
