package bridge

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/audio"
	"github.com/Jairik/clanka-bot/voice/internal/busy"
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
	mu         sync.Mutex
	cue        int
	cueEnd     time.Time
	interrupts int
	events     *[]string
}

func (p *fakePlayer) PlayCue(context.Context, []byte, audio.Format) (speech.Result, error) {
	started := time.Now()
	p.mu.Lock()
	p.cue++
	// The real sink drains before PlayCue returns, so the cue's wall-clock end
	// is here, not at the call's start.
	p.cueEnd = time.Now()
	if p.events != nil {
		*p.events = append(*p.events, "cue")
	}
	p.mu.Unlock()
	return speech.Result{StartedAt: started, FirstAudio: time.Millisecond}, nil
}

// cueFinished is the wall-clock end of the most recent earcon.
func (p *fakePlayer) cueFinished() time.Time {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.cueEnd
}

func (p *fakePlayer) Interrupt() {
	p.mu.Lock()
	p.interrupts++
	p.mu.Unlock()
}

func (p *fakePlayer) interruptCount() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.interrupts
}

type fakeResponder struct {
	mu              sync.Mutex
	events          *[]string
	started         chan struct{}
	startOnce       sync.Once
	block           bool
	err             error
	calls           []string
	holdAfterCancel bool
	release         chan struct{}
}

func (r *fakeResponder) Respond(ctx context.Context, req Request) error {
	r.mu.Lock()
	r.calls = append(r.calls, req.Transcript)
	first := len(r.calls) == 1
	if r.events != nil {
		*r.events = append(*r.events, "respond:"+req.Transcript)
	}
	started := r.started
	block := r.block
	err := r.err
	hold := r.holdAfterCancel && first
	release := r.release
	r.mu.Unlock()
	if started != nil {
		r.startOnce.Do(func() { close(started) })
	}
	if hold {
		<-ctx.Done()
		if release != nil {
			<-release
		}
		return ctx.Err()
	}
	if block {
		<-ctx.Done()
		return ctx.Err()
	}
	return err
}

func (r *fakeResponder) transcripts() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string(nil), r.calls...)
}

type fakeDucker struct {
	mu      sync.Mutex
	ducks   int
	restore int
	events  *[]string
	gate    chan struct{}
	entered chan struct{}
}

func (d *fakeDucker) Duck(context.Context) (func(), error) {
	d.mu.Lock()
	d.ducks++
	if d.events != nil {
		*d.events = append(*d.events, "duck")
	}
	gate, entered := d.gate, d.entered
	d.gate = nil
	d.mu.Unlock()
	if gate != nil {
		if entered != nil {
			close(entered)
		}
		<-gate
	}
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
			WakeWords:   []string{"clanker"},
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
	player := &fakePlayer{}
	ducker := &fakeDucker{}
	started := make(chan struct{})
	responder := &fakeResponder{started: started, block: true}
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

func TestWakeOpensCaptureBeforeDucking(t *testing.T) {
	gate := make(chan struct{})
	entered := make(chan struct{})
	ducker := &fakeDucker{gate: gate, entered: entered}
	loop := newTestLoop(&fakeSTT{}, &fakeResponder{}, &fakePlayer{}, ducker)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		_, _, _ = loop.session(ctx, "clanker")
	}()
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("duck was not entered")
	}
	// The duck is deliberately still blocked. /busy must already report the
	// microphone capture that began on wake.
	if !loop.deps.Arbiter.Capturing() {
		t.Fatal("capture was not held while the duck was still blocking")
	}
	server, err := busy.New("127.0.0.1:0", loop.deps.Arbiter, nil, nil, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	if reasons := server.Reasons(context.Background()); !hasReason(reasons, "listening") {
		t.Fatalf("busy reasons = %v, want listening", reasons)
	}
	close(gate)
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("session did not stop after cancel")
	}
}

func hasReason(reasons []string, want string) bool {
	for _, reason := range reasons {
		if reason == want {
			return true
		}
	}
	return false
}

// countingSTT records the frames each stream receives. It proves a barge-in
// does not starve the replacement utterance's capture.
type countingSTT struct {
	mu          sync.Mutex
	opens       int
	transcripts []string
	streams     []*countingSTTStream
}

func (s *countingSTT) Open(context.Context) (STTStream, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	transcript := ""
	if s.opens < len(s.transcripts) {
		transcript = s.transcripts[s.opens]
	}
	stream := &countingSTTStream{
		transcript: transcript,
		refused:    make(chan error),
		finished:   make(chan struct{}),
	}
	s.opens++
	s.streams = append(s.streams, stream)
	return stream, nil
}

func (s *countingSTT) stream(index int) *countingSTTStream {
	s.mu.Lock()
	defer s.mu.Unlock()
	if index >= len(s.streams) {
		return nil
	}
	return s.streams[index]
}

type countingSTTStream struct {
	mu         sync.Mutex
	frames     int
	transcript string
	refused    chan error
	finished   chan struct{}
	finishOnce sync.Once
}

func (s *countingSTTStream) Write([]byte) error {
	s.mu.Lock()
	s.frames++
	s.mu.Unlock()
	return nil
}

func (s *countingSTTStream) Finish() (string, error) {
	s.finishOnce.Do(func() { close(s.finished) })
	s.mu.Lock()
	defer s.mu.Unlock()
	return fmt.Sprintf("%s:%d", s.transcript, s.frames), nil
}

func (s *countingSTTStream) Close() error          { return nil }
func (s *countingSTTStream) Refused() <-chan error { return s.refused }
func (s *countingSTTStream) frameCount() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.frames
}

func TestBargeInCapturesReplacementWhileStopIsHeld(t *testing.T) {
	release := make(chan struct{})
	player := &fakePlayer{}
	responder := &fakeResponder{
		started:         make(chan struct{}),
		holdAfterCancel: true,
		release:         release,
	}
	stt := &countingSTT{transcripts: []string{"first question", "second question"}}
	loop := newTestLoop(stt, responder, player, &fakeDucker{})
	// The watch stream fires on its first mic write, which happens while the
	// reply is still playing.
	loop.deps.Wake = firingWake{}

	go func() {
		feed(loop, speechFrames(3))
		feed(loop, silenceFrames(5))
	}()
	type sessionResult struct {
		bargeIn bool
		name    string
		err     error
	}
	firstDone := make(chan sessionResult, 1)
	go func() {
		bargeIn, name, err := loop.session(context.Background(), "clanker")
		firstDone <- sessionResult{bargeIn: bargeIn, name: name, err: err}
	}()
	select {
	case <-responder.started:
	case <-time.After(time.Second):
		t.Fatal("first responder did not start")
	}
	interruptsBefore := player.interruptCount()
	// One live frame triggers the barge-in. Its reply's stop confirmation is
	// held open by the fake responder.
	loop.frames <- micFrame{pcm: make([]byte, 320), at: time.Now()}
	var first sessionResult
	select {
	case first = <-firstDone:
	case <-time.After(time.Second):
		t.Fatal("barge-in blocked on the Hermes stop confirmation")
	}
	if first.err != nil || !first.bargeIn || first.name != "clanker" {
		t.Fatalf("first session = %#v", first)
	}
	if player.interruptCount() <= interruptsBefore {
		t.Fatalf("barge-in did not interrupt playback (before=%d after=%d)", interruptsBefore, player.interruptCount())
	}
	// Drop the silence tail the first turn left queued; the replacement
	// stream's frame count must be exactly its own utterance.
	for len(loop.frames) > 0 {
		<-loop.frames
	}

	// The next turn opens its own STT and captures the replacement utterance
	// while the first reply is still confirming its stop.
	secondDone := make(chan error, 1)
	go func() {
		_, _, err := loop.session(context.Background(), "clanker")
		secondDone <- err
	}()
	feed(loop, speechFrames(3))
	feed(loop, silenceFrames(5))
	deadline := time.Now().Add(2 * time.Second)
	var secondStream *countingSTTStream
	for {
		secondStream = stt.stream(1)
		if secondStream != nil && hasFinished(secondStream) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("replacement utterance was not transcribed")
		}
		time.Sleep(5 * time.Millisecond)
	}
	// 3 speech frames plus the 5 silence frames that reach the configured
	// 50 ms endpoint window (10 ms each). Every one must reach STT.
	if got := secondStream.frameCount(); got != 8 {
		t.Fatalf("replacement stream saw %d frames, want 8 (no dropped capture frames)", got)
	}
	if calls := responder.transcripts(); len(calls) != 1 {
		t.Fatalf("responder calls = %v; the next run must wait for the held stop", calls)
	}
	close(release)
	select {
	case err := <-secondDone:
		if err != nil {
			t.Fatalf("second session: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("second session did not finish after the stop was released")
	}
	calls := responder.transcripts()
	if len(calls) != 2 || !strings.HasPrefix(calls[0], "first question") || !strings.HasPrefix(calls[1], "second question") {
		t.Fatalf("responder calls = %v", calls)
	}
}

func hasFinished(s *countingSTTStream) bool {
	select {
	case <-s.finished:
		return true
	default:
		return false
	}
}

func TestShutdownWaitsForADetachedReply(t *testing.T) {
	loop := newTestLoop(&fakeSTT{}, &fakeResponder{}, &fakePlayer{}, &fakeDucker{})
	done := make(chan error, 1)
	loop.detachReply(done)
	finished := make(chan struct{})
	go func() {
		loop.waitPendingReply()
		close(finished)
	}()
	select {
	case <-finished:
		t.Fatal("shutdown did not wait for the detached reply")
	case <-time.After(30 * time.Millisecond):
	}
	done <- context.Canceled
	select {
	case <-finished:
	case <-time.After(time.Second):
		t.Fatal("shutdown did not finish after the detached reply settled")
	}
}

// gatedSTT blocks the Open call at blockIndex until the test opens its gate.
// The other Open calls pass through, so a test can make exactly one handshake
// slow and feed mic frames while it is in flight.
type gatedSTT struct {
	inner      *countingSTT
	blockIndex int
	opened     chan struct{}
	gate       chan struct{}

	mu    sync.Mutex
	opens int
}

func newGatedSTT(inner *countingSTT, blockIndex int) *gatedSTT {
	return &gatedSTT{
		inner:      inner,
		blockIndex: blockIndex,
		opened:     make(chan struct{}),
		gate:       make(chan struct{}),
	}
}

func (s *gatedSTT) Open(ctx context.Context) (STTStream, error) {
	s.mu.Lock()
	index := s.opens
	s.opens++
	s.mu.Unlock()
	if index == s.blockIndex {
		close(s.opened)
		select {
		case <-s.gate:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return s.inner.Open(ctx)
}

// gatedVAD blocks the VAD handshake at blockIndex until the test opens its gate.
type gatedVAD struct {
	blockIndex int
	opened     chan struct{}
	gate       chan struct{}

	mu    sync.Mutex
	opens int
}

func newGatedVAD(blockIndex int) *gatedVAD {
	return &gatedVAD{blockIndex: blockIndex, opened: make(chan struct{}), gate: make(chan struct{})}
}

func (v *gatedVAD) Open(ctx context.Context) (VADSession, error) {
	v.mu.Lock()
	index := v.opens
	v.opens++
	v.mu.Unlock()
	if index == v.blockIndex {
		close(v.opened)
		select {
		case <-v.gate:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return rmsVAD{}, nil
}

// rmsVAD answers like Silero does for the test fixtures: a frame with energy is
// speech and a silent one is not.
type rmsVAD struct{}

func (rmsVAD) Score(pcm []byte) (float64, error) {
	if rmsLevel(pcm) > 0 {
		return 0.9, nil
	}
	return 0, nil
}

func (rmsVAD) Close() error { return nil }

// timeoutVAD hands the endpointer a session whose scores fail like a silent
// Wyoming VAD peer did before its reads had a deadline.
type timeoutVAD struct{}

func (timeoutVAD) Open(context.Context) (VADSession, error) { return timeoutVADSession{}, nil }

type timeoutVADSession struct{}

func (timeoutVADSession) Score([]byte) (float64, error) {
	return 0, fmt.Errorf("wyoming: vad: no response: %w", os.ErrDeadlineExceeded)
}

func (timeoutVADSession) Close() error { return nil }

func TestSessionFallsBackToRMSWhenVADTimesOut(t *testing.T) {
	responder := &fakeResponder{}
	loop := newTestLoop(&fakeSTT{transcript: "synthetic question"}, responder, &fakePlayer{}, &fakeDucker{})
	loop.cfg.Endpoint.VAD = true
	loop.deps.VAD = timeoutVAD{}

	go func() {
		feed(loop, speechFrames(3))
		feed(loop, silenceFrames(8))
	}()
	if _, _, err := loop.session(context.Background(), "clanker"); err != nil {
		t.Fatal(err)
	}
	calls := responder.transcripts()
	if len(calls) != 1 || calls[0] != "synthetic question" {
		t.Fatalf("responder calls = %v; a VAD timeout must fall back to RMS", calls)
	}
}

func TestSessionKeepsSpeechSpokenWhileServicesOpen(t *testing.T) {
	stt := &countingSTT{transcripts: []string{"prompt question"}}
	gated := newGatedSTT(stt, 0)
	vad := newGatedVAD(0)
	player := &fakePlayer{}
	responder := &fakeResponder{}
	loop := newTestLoop(gated, responder, player, &fakeDucker{})
	loop.cfg.Endpoint.VAD = true
	loop.deps.VAD = vad

	done := make(chan error, 1)
	go func() {
		_, _, err := loop.session(context.Background(), "clanker")
		done <- err
	}()

	select {
	case <-gated.opened:
	case <-time.After(time.Second):
		t.Fatal("STT did not start opening")
	}
	cueEnd := player.cueFinished()
	if cueEnd.IsZero() {
		t.Fatal("the earcon did not play")
	}

	// The STT handshake is in flight. A frame inside the echo guard is still the
	// earcon's room tail; the user starts speaking well after it.
	loop.frames <- micFrame{pcm: speechFrames(1)[0], at: cueEnd.Add(40 * time.Millisecond)}
	time.Sleep(220 * time.Millisecond)
	for i := 0; i < 3; i++ {
		loop.frames <- micFrame{pcm: speechFrames(1)[0], at: time.Now()}
	}
	close(gated.gate)

	select {
	case <-vad.opened:
	case <-time.After(time.Second):
		t.Fatal("VAD did not start opening")
	}
	// More speech arrives while the VAD handshake is still in flight.
	time.Sleep(100 * time.Millisecond)
	loop.frames <- micFrame{pcm: speechFrames(1)[0], at: time.Now()}
	close(vad.gate)
	// Exactly the five silence frames that fill the 50 ms endpoint window.
	for i := 0; i < 5; i++ {
		loop.frames <- micFrame{pcm: make([]byte, 320), at: time.Now().Add(200 * time.Millisecond)}
	}

	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("session did not finish")
	}
	calls := responder.transcripts()
	if len(calls) != 1 || !strings.HasPrefix(calls[0], "prompt question:") {
		t.Fatalf("responder calls = %v; speech spoken while the services opened was dropped", calls)
	}
	// Four prompt speech frames plus the five silence frames that fill the
	// 50 ms endpoint window. The guard frame must not be among them.
	if calls[0] != "prompt question:9" {
		t.Fatalf("transcript = %q, want the four prompt frames and five silence frames", calls[0])
	}
}

func TestBargeInKeepsTheReplacementSpokenWhileServicesOpen(t *testing.T) {
	release := make(chan struct{})
	responder := &fakeResponder{
		started:         make(chan struct{}),
		holdAfterCancel: true,
		release:         release,
	}
	stt := &countingSTT{transcripts: []string{"first question", "second question"}}
	gated := newGatedSTT(stt, 1)
	vad := newGatedVAD(1)
	player := &fakePlayer{}
	loop := newTestLoop(gated, responder, player, &fakeDucker{})
	loop.cfg.Endpoint.VAD = true
	loop.deps.VAD = vad
	// The watch stream fires on its first mic write, which happens while the
	// reply is still playing.
	loop.deps.Wake = firingWake{}

	go func() {
		feed(loop, speechFrames(3))
		feed(loop, silenceFrames(5))
	}()
	firstDone := make(chan error, 1)
	go func() {
		_, _, err := loop.session(context.Background(), "clanker")
		firstDone <- err
	}()
	select {
	case <-responder.started:
	case <-time.After(time.Second):
		t.Fatal("first responder did not start")
	}
	loop.frames <- micFrame{pcm: make([]byte, 320), at: time.Now()}
	select {
	case err := <-firstDone:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("barge-in did not finish the first session")
	}
	for len(loop.frames) > 0 {
		<-loop.frames
	}

	secondDone := make(chan error, 1)
	go func() {
		_, _, err := loop.session(context.Background(), "clanker")
		secondDone <- err
	}()
	select {
	case <-gated.opened:
	case <-time.After(time.Second):
		t.Fatal("replacement STT did not start opening")
	}
	if player.cueFinished().IsZero() {
		t.Fatal("the barge-in earcon did not play")
	}
	// The replacement utterance starts right after the barge-in earcon, while
	// the STT handshake is still in flight.
	time.Sleep(220 * time.Millisecond)
	for i := 0; i < 3; i++ {
		loop.frames <- micFrame{pcm: speechFrames(1)[0], at: time.Now()}
	}
	close(gated.gate)
	select {
	case <-vad.opened:
	case <-time.After(time.Second):
		t.Fatal("replacement VAD did not start opening")
	}
	time.Sleep(100 * time.Millisecond)
	loop.frames <- micFrame{pcm: speechFrames(1)[0], at: time.Now()}
	close(vad.gate)
	// Exactly the five silence frames that fill the 50 ms endpoint window: a
	// sixth would be left for the reply phase and could fire the test's
	// barge-in watcher.
	for i := 0; i < 5; i++ {
		loop.frames <- micFrame{pcm: make([]byte, 320), at: time.Now().Add(200 * time.Millisecond)}
	}

	deadline := time.Now().Add(2 * time.Second)
	for {
		stream := stt.stream(1)
		if stream != nil && hasFinished(stream) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the replacement utterance was not transcribed")
		}
		time.Sleep(5 * time.Millisecond)
	}
	if got := stt.stream(1).frameCount(); got != 9 {
		t.Fatalf("replacement stream saw %d frames, want 9 (speech after the earcon must not be dropped)", got)
	}
	// The replacement is captured, but the next reply still waits for the held
	// stop confirmation.
	if calls := responder.transcripts(); len(calls) != 1 {
		t.Fatalf("responder calls = %v; the next run must wait for the held stop", calls)
	}
	close(release)
	select {
	case err := <-secondDone:
		if err != nil {
			t.Fatalf("second session: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("second session did not finish after the stop was released")
	}
	calls := responder.transcripts()
	if len(calls) != 2 || !strings.HasPrefix(calls[0], "first question") || !strings.HasPrefix(calls[1], "second question") {
		t.Fatalf("responder calls = %v", calls)
	}
}

type blockingVADService struct {
	opened chan struct{}
	once   sync.Once
}

func (s *blockingVADService) Open(ctx context.Context) (VADSession, error) {
	s.once.Do(func() { close(s.opened) })
	<-ctx.Done()
	return nil, ctx.Err()
}

func TestSlowVADSetupFallsBackToRMSAndPreservesShortRequest(t *testing.T) {
	stt := &countingSTT{transcripts: []string{"turn on the lights"}}
	vad := &blockingVADService{opened: make(chan struct{})}
	responder := &fakeResponder{}
	player := &fakePlayer{}
	loop := newTestLoop(stt, responder, player, &fakeDucker{})
	loop.cfg.Endpoint.VAD = true
	loop.cfg.VADOpenTimeout = 80 * time.Millisecond
	loop.deps.VAD = vad

	start := time.Now()
	done := make(chan error, 1)
	go func() {
		_, _, err := loop.session(context.Background(), "clanker")
		done <- err
	}()

	select {
	case <-vad.opened:
	case <-time.After(time.Second):
		t.Fatal("VAD.Open was not called")
	}

	// Short speech right after the echo guard, followed by silence, all while
	// VAD.Open is wedged. The bounded VAD setup timeout must fall back to RMS
	// inside the capture window and preserve every opening speech frame.
	postGuard := player.cueFinished().Add(echoGuard + 5*time.Millisecond)
	for i := 0; i < 4; i++ {
		loop.frames <- micFrame{pcm: speechFrames(1)[0], at: postGuard.Add(time.Duration(i*10) * time.Millisecond)}
	}
	for i := 0; i < 6; i++ {
		loop.frames <- micFrame{pcm: make([]byte, 320), at: postGuard.Add(time.Duration((4+i)*10) * time.Millisecond)}
	}

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("session: %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("session wedged on slow VAD setup instead of falling back to RMS")
	}
	if elapsed := time.Since(start); elapsed > 500*time.Millisecond {
		t.Fatalf("slow VAD fallback took %v, want <500ms", elapsed)
	}
	if got := stt.stream(0).frameCount(); got != 9 {
		t.Fatalf("STT saw %d frames, want 9 (all 4 opening speech frames + 5 silence frames)", got)
	}
	if calls := responder.transcripts(); len(calls) != 1 || calls[0] != "turn on the lights:9" {
		t.Fatalf("responder calls = %v, want [turn on the lights:9]", calls)
	}
}

func TestCaptureWindowPreservesOldestPostGuardFrames(t *testing.T) {
	ch := make(chan micFrame, 16)
	after := time.Now()
	w := openCaptureWindow(ch, after, 3)

	// Send 1 pre-guard frame, then 3 opening speech frames, then 3 trailing
	// silence frames. The window must keep the 3 oldest post-guard frames.
	ch <- micFrame{pcm: []byte{0}, at: after.Add(-10 * time.Millisecond)}
	for i := byte(1); i <= 6; i++ {
		ch <- micFrame{pcm: []byte{i}, at: after.Add(time.Duration(i) * time.Millisecond)}
	}
	deadline := time.Now().Add(time.Second)
	for len(ch) > 0 && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	got := w.Close()
	if len(got) != 3 {
		t.Fatalf("len(got) = %d, want 3", len(got))
	}
	for i, want := range []byte{1, 2, 3} {
		if len(got[i].pcm) != 1 || got[i].pcm[0] != want {
			t.Fatalf("got[%d] = %v, want [%d] (oldest post-guard frames must not be evicted)", i, got[i].pcm, want)
		}
	}
}

// ctxBoundVAD mirrors wyoming.VADStream's lifecycle: cancelling the Open
// context closes the returned session immediately so Score fails.
type ctxBoundVAD struct {
	mu     sync.Mutex
	scores int
}

func (v *ctxBoundVAD) Open(ctx context.Context) (VADSession, error) {
	return &ctxBoundVADSession{ctx: ctx, parent: v}, nil
}

func (v *ctxBoundVAD) scoreCount() int {
	v.mu.Lock()
	defer v.mu.Unlock()
	return v.scores
}

type ctxBoundVADSession struct {
	ctx    context.Context
	parent *ctxBoundVAD
}

func (s *ctxBoundVADSession) Score(pcm []byte) (float64, error) {
	if err := s.ctx.Err(); err != nil {
		return 0, err
	}
	s.parent.mu.Lock()
	s.parent.scores++
	s.parent.mu.Unlock()
	if rmsLevel(pcm) > 0 {
		return 0.9, nil
	}
	return 0, nil
}

func (s *ctxBoundVADSession) Close() error { return nil }

func TestVADSessionStaysAlivePastOpenTimeout(t *testing.T) {
	stt := &countingSTT{transcripts: []string{"still live"}}
	vad := &ctxBoundVAD{}
	responder := &fakeResponder{}
	player := &fakePlayer{}
	loop := newTestLoop(stt, responder, player, &fakeDucker{})
	loop.cfg.Endpoint.VAD = true
	loop.cfg.VADOpenTimeout = 30 * time.Millisecond
	loop.deps.VAD = vad

	done := make(chan error, 1)
	go func() {
		_, _, err := loop.session(context.Background(), "clanker")
		done <- err
	}()

	// Wait past VADOpenTimeout before sending speech and silence: the session
	// opened by Open must remain live and score every frame rather than closing
	// when the handshake bound expires.
	time.Sleep(60 * time.Millisecond)
	postGuard := time.Now().Add(echoGuard + 5*time.Millisecond)
	for i := 0; i < 3; i++ {
		loop.frames <- micFrame{pcm: speechFrames(1)[0], at: postGuard.Add(time.Duration(i*10) * time.Millisecond)}
	}
	for i := 0; i < 6; i++ {
		loop.frames <- micFrame{pcm: make([]byte, 320), at: postGuard.Add(time.Duration((3+i)*10) * time.Millisecond)}
	}

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("session: %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("session did not finish")
	}
	if got := vad.scoreCount(); got < 8 {
		t.Fatalf("vad.scoreCount() = %d, want >= 8 (VAD session must not close after Open returns or past VADOpenTimeout)", got)
	}
	if calls := responder.transcripts(); len(calls) != 1 || calls[0] != "still live:8" {
		t.Fatalf("responder calls = %v, want [still live:8]", calls)
	}
}
