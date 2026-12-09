package bridge

import (
	"context"
	"errors"
	"sync"
	"testing"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/audio"
	"github.com/Jairik/clanka-bot/voice/internal/playback"
	"github.com/Jairik/clanka-bot/voice/internal/speech"
)

type fakeWake struct {
	onWrite func()
	mu      sync.Mutex
	fired   bool
}

func (w *fakeWake) Open(context.Context) (WakeStream, error) {
	return &fakeWakeStream{service: w, detections: make(chan Detection, 1)}, nil
}

type fakeWakeStream struct {
	service    *fakeWake
	detections chan Detection
	once       sync.Once
}

func (s *fakeWakeStream) Write([]byte) error {
	s.service.mu.Lock()
	onWrite := s.service.onWrite
	s.service.mu.Unlock()
	if onWrite != nil {
		s.once.Do(onWrite)
	}
	return nil
}
func (s *fakeWakeStream) Detections() <-chan Detection { return s.detections }
func (s *fakeWakeStream) Err() error                   { return nil }
func (s *fakeWakeStream) Close() error                 { return nil }

type fakeSTT struct {
	transcript string
	finishErr  error
}

func (s *fakeSTT) Open(context.Context) (STTStream, error) {
	return &fakeSTTStream{transcript: s.transcript, finishErr: s.finishErr, refused: make(chan error)}, nil
}

type fakeSTTStream struct {
	transcript string
	finishErr  error
	refused    chan error
}

func (s *fakeSTTStream) Write([]byte) error      { return nil }
func (s *fakeSTTStream) Finish() (string, error) { return s.transcript, s.finishErr }
func (s *fakeSTTStream) Close() error            { return nil }
func (s *fakeSTTStream) Refused() <-chan error   { return s.refused }

type fakePlayer struct {
	mu     sync.Mutex
	cue    int
	events *[]string
}

func (p *fakePlayer) PlayCue(context.Context, []byte, audio.Format) (speech.Result, error) {
	p.mu.Lock()
	p.cue++
	if p.events != nil {
		*p.events = append(*p.events, "cue")
	}
	p.mu.Unlock()
	return speech.Result{StartedAt: time.Now(), FirstAudio: time.Millisecond}, nil
}

type fakeResponder struct {
	events  *[]string
	started chan struct{}
	block   bool
	err     error
}

func (r *fakeResponder) Respond(ctx context.Context, req Request) error {
	if r.events != nil {
		*r.events = append(*r.events, "respond:"+req.Transcript)
	}
	if r.started != nil {
		close(r.started)
	}
	if r.block {
		<-ctx.Done()
		return ctx.Err()
	}
	return r.err
}

type fakeDucker struct {
	mu      sync.Mutex
	ducks   int
	restore int
	events  *[]string
}

func (d *fakeDucker) Duck(context.Context) (func(), error) {
	d.mu.Lock()
	d.ducks++
	if d.events != nil {
		*d.events = append(*d.events, "duck")
	}
	d.mu.Unlock()
	var once sync.Once
	return func() {
		once.Do(func() {
			d.mu.Lock()
			d.restore++
			if d.events != nil {
				*d.events = append(*d.events, "restore")
			}
			d.mu.Unlock()
		})
	}, nil
}

func newTestLoop(stt STTService, responder Responder, player CuePlayer, ducker Ducker) *Loop {
	return &Loop{
		cfg: LoopConfig{
			FrameBytes: 320,
			Endpoint: EndpointConfig{
				Rate:          16000,
				Silence:       50 * time.Millisecond,
				ThresholdDBFS: -60,
				MaxUtterance:  time.Second,
			},
			Chime:       []byte{1, 2},
			ChimeFormat: audio.Format{Rate: 16000, Width: 2, Channels: 1},
			WakeWord:    "clanker",
		},
		deps: LoopDeps{
			Wake:      &fakeWake{},
			STT:       stt,
			Player:    player,
			Responder: responder,
			Ducker:    ducker,
			Arbiter:   playback.New(),
			Logger:    testLogger(),
		},
		frames: make(chan micFrame, 32),
	}
}

func speechFrames(n int) [][]byte {
	out := make([][]byte, n)
	for i := range out {
		frame := make([]byte, 320)
		for j := range frame {
			frame[j] = 0x20
		}
		out[i] = frame
	}
	return out
}

func silenceFrames(n int) [][]byte {
	out := make([][]byte, n)
	for i := range out {
		out[i] = make([]byte, 320)
	}
	return out
}

func feed(l *Loop, frames [][]byte) {
	at := time.Now().Add(time.Second)
	for _, frame := range frames {
		l.frames <- micFrame{pcm: frame, at: at}
	}
}

func TestSessionSpeaksAfterTranscriptionAndRestoresDuck(t *testing.T) {
	var events []string
	player := &fakePlayer{events: &events}
	ducker := &fakeDucker{events: &events}
	stt := &fakeSTT{transcript: "synthetic question"}
	responder := &fakeResponder{events: &events}
	loop := newTestLoop(stt, responder, player, ducker)

	go func() {
		feed(loop, speechFrames(3))
		feed(loop, silenceFrames(8))
	}()
	bargeIn, _, err := loop.session(context.Background(), "clanker")
	if err != nil {
		t.Fatal(err)
	}
	if bargeIn {
		t.Fatal("unexpected barge-in")
	}
	ducker.mu.Lock()
	defer ducker.mu.Unlock()
	if ducker.ducks != 1 || ducker.restore != 1 {
		t.Fatalf("ducks=%d restore=%d", ducker.ducks, ducker.restore)
	}
	if len(events) < 3 || events[0] != "duck" || events[1] != "cue" || events[2] != "respond:synthetic question" {
		t.Fatalf("events = %v", events)
	}
	if events[len(events)-1] != "restore" {
		t.Fatalf("last event = %q, want restore", events[len(events)-1])
	}
}

func TestSessionBargeInCancelsTheReplyAndKeepsDuckRestored(t *testing.T) {
	var events []string
	player := &fakePlayer{events: &events}
	ducker := &fakeDucker{events: &events}
	started := make(chan struct{})
	responder := &fakeResponder{events: &events, started: started, block: true}
	loop := newTestLoop(&fakeSTT{transcript: "synthetic question"}, responder, player, ducker)
	// The watch stream fires on its first mic write, which happens while the
	// reply is still playing.
	loop.deps.Wake = firingWake{}

	go func() {
		feed(loop, speechFrames(3))
		feed(loop, silenceFrames(8))
	}()
	done := make(chan struct{})
	go func() {
		defer close(done)
		bargeIn, name, err := loop.session(context.Background(), "clanker")
		if err != nil {
			t.Errorf("session: %v", err)
		}
		if !bargeIn || name != "clanker" {
			t.Errorf("bargeIn=%v name=%q", bargeIn, name)
		}
	}()
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("responder did not start")
	}
	// Feed frames during the reply so the watch receives one and fires.
	go func() {
		for i := 0; i < 20; i++ {
			loop.frames <- micFrame{pcm: make([]byte, 320), at: time.Now()}
			time.Sleep(5 * time.Millisecond)
		}
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("barge-in did not finish the session")
	}
	ducker.mu.Lock()
	defer ducker.mu.Unlock()
	if ducker.ducks != 1 || ducker.restore != 1 {
		t.Fatalf("ducks=%d restore=%d", ducker.ducks, ducker.restore)
	}
}

type firingWake struct{}

func (firingWake) Open(context.Context) (WakeStream, error) {
	return &firingStream{detections: make(chan Detection, 1), once: &sync.Once{}}, nil
}

type firingStream struct {
	detections chan Detection
	once       *sync.Once
}

func (s *firingStream) Write([]byte) error {
	s.once.Do(func() { s.detections <- Detection{Name: "clanker"} })
	return nil
}
func (s *firingStream) Detections() <-chan Detection { return s.detections }
func (s *firingStream) Err() error                   { return nil }
func (s *firingStream) Close() error                 { return nil }

func TestSessionFailureRestoresDuck(t *testing.T) {
	ducker := &fakeDucker{}
	loop := newTestLoop(&fakeSTT{finishErr: errors.New("synthetic stt failure")}, &fakeResponder{}, &fakePlayer{}, ducker)
	go func() {
		feed(loop, speechFrames(3))
		feed(loop, silenceFrames(8))
	}()
	if _, _, err := loop.session(context.Background(), "clanker"); err == nil {
		t.Fatal("expected the synthetic STT failure")
	}
	ducker.mu.Lock()
	defer ducker.mu.Unlock()
	if ducker.ducks != 1 || ducker.restore != 1 {
		t.Fatalf("ducks=%d restore=%d", ducker.ducks, ducker.restore)
	}
}

func TestSessionNoSpeechSkipsTheReplyAndRestoresDuck(t *testing.T) {
	ducker := &fakeDucker{}
	responder := &fakeResponder{}
	loop := newTestLoop(&fakeSTT{transcript: "should not be used"}, responder, &fakePlayer{}, ducker)
	go func() {
		for i := 0; i < 100; i++ {
			loop.frames <- micFrame{pcm: make([]byte, 320), at: time.Now().Add(time.Second)}
			time.Sleep(time.Millisecond)
		}
	}()
	if _, _, err := loop.session(context.Background(), "clanker"); err != nil {
		t.Fatal(err)
	}
	ducker.mu.Lock()
	defer ducker.mu.Unlock()
	if ducker.ducks != 1 || ducker.restore != 1 {
		t.Fatalf("ducks=%d restore=%d", ducker.ducks, ducker.restore)
	}
}

func TestSessionReleasesTheCapturePhaseBeforeTheReply(t *testing.T) {
	started := make(chan struct{})
	responder := &fakeResponder{started: started, block: true}
	loop := newTestLoop(&fakeSTT{transcript: "synthetic question"}, responder, &fakePlayer{}, &fakeDucker{})
	go func() {
		feed(loop, speechFrames(3))
		feed(loop, silenceFrames(8))
	}()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		_, _, _ = loop.session(ctx, "clanker")
	}()
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("responder did not start")
	}
	if loop.deps.Arbiter.Capturing() {
		t.Fatal("capture stayed held through the reply; an inline speaker call would deadlock")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("session did not finish after the fake reply was interrupted")
	}
}
