package bridge

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/hermes"
	"github.com/Jairik/clanka-bot/voice/internal/speech"
	"github.com/Jairik/clanka-bot/voice/internal/state"
)

func testLogger() *slog.Logger {
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

type scriptTurn struct {
	events chan hermes.Event
	closed chan struct{}

	mu         sync.Mutex
	status     string
	terminal   bool
	canceled   bool
	cancelErr  error
	err        error
	confirm    hermes.RunStatus
	confirmErr error
	nextErr    error
}

func newScriptTurn(runID string) *scriptTurn {
	return &scriptTurn{events: make(chan hermes.Event, 32), closed: make(chan struct{})}
}

func (t *scriptTurn) RunID() string { return "run_voice" }
func (t *scriptTurn) Next() (hermes.Event, error) {
	t.mu.Lock()
	nextErr := t.nextErr
	t.mu.Unlock()
	if nextErr != nil {
		return hermes.Event{}, nextErr
	}
	select {
	case event, ok := <-t.events:
		if !ok {
			return hermes.Event{}, io.EOF
		}
		if strings.HasPrefix(event.Name, "run.") {
			t.mu.Lock()
			t.terminal = true
			t.status = strings.TrimPrefix(event.Name, "run.")
			t.mu.Unlock()
		}
		return event, nil
	case <-t.closed:
		return hermes.Event{}, io.EOF
	}
}
func (t *scriptTurn) Err() error {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.err
}
func (t *scriptTurn) Status() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.status
}
func (t *scriptTurn) Terminal() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.terminal
}
func (t *scriptTurn) CancelAndWait(context.Context) error {
	t.mu.Lock()
	t.canceled = true
	err := t.cancelErr
	if err == nil {
		t.terminal = true
		t.status = "cancelled"
	}
	t.mu.Unlock()
	return err
}
func (t *scriptTurn) Confirm(context.Context) (hermes.RunStatus, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.confirm, t.confirmErr
}
func (t *scriptTurn) Close() error {
	select {
	case <-t.closed:
	default:
		close(t.closed)
	}
	return nil
}
func (t *scriptTurn) wasCanceled() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.canceled
}

type scriptEngine struct {
	mu         sync.Mutex
	turn       Turn
	startErr   error
	onStart    func()
	startCalls int
	keys       []string
}

func (e *scriptEngine) StartTurn(_ context.Context, _ string, key string) (Turn, error) {
	e.mu.Lock()
	e.startCalls++
	e.keys = append(e.keys, key)
	onStart := e.onStart
	err := e.startErr
	turn := e.turn
	e.mu.Unlock()
	if onStart != nil {
		onStart()
	}
	if err != nil {
		return nil, err
	}
	return turn, nil
}

func (e *scriptEngine) calls() int {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.startCalls
}

type fakeSpeaker struct {
	mu       sync.Mutex
	text     []string
	onSay    func(string)
	failOn   string
	block    chan struct{}
	released chan struct{}
}

func (s *fakeSpeaker) Say(ctx context.Context, text string) (speech.Result, error) {
	s.mu.Lock()
	s.text = append(s.text, text)
	onSay := s.onSay
	fail := s.failOn != "" && strings.Contains(text, s.failOn)
	block, released := s.block, s.released
	s.mu.Unlock()
	if onSay != nil {
		onSay(text)
	}
	if block != nil {
		if released != nil {
			select {
			case released <- struct{}{}:
			default:
			}
		}
		select {
		case <-block:
		case <-ctx.Done():
			return speech.Result{}, ctx.Err()
		}
	}
	if fail {
		return speech.Result{}, errors.New("synthetic tts failure")
	}
	if err := ctx.Err(); err != nil {
		return speech.Result{}, err
	}
	return speech.Result{StartedAt: time.Now(), FirstAudio: time.Millisecond, AudioBytes: 320}, nil
}

func (s *fakeSpeaker) spoken() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.text...)
}

type fakeReconciler struct {
	mu     sync.Mutex
	status hermes.RunStatus
	err    error
	calls  int
}

func (r *fakeReconciler) ReconcileRun(context.Context, string, string, time.Duration) (hermes.RunStatus, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.calls++
	return r.status, r.err
}

func (r *fakeReconciler) callCount() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.calls
}

func newBridge(t *testing.T, engine Engine, speaker Speaker, marker Marker, reconciler Reconciler) *Bridge {
	t.Helper()
	b, err := New(Options{
		Engine:     engine,
		Speaker:    speaker,
		Marker:     marker,
		Reconciler: reconciler,
		SessionID:  "clanka-voice",
		Logger:     testLogger(),
	})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func TestRespondSpeaksSentencesBeforeStreamEnds(t *testing.T) {
	turn := newScriptTurn("run_voice")
	firstSpoken := make(chan struct{}, 1)
	speaker := &fakeSpeaker{onSay: func(string) {
		select {
		case firstSpoken <- struct{}{}:
		default:
		}
	}}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic", WakeAt: time.Now()}) }()
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "First sentence. "}}
	select {
	case <-firstSpoken:
	case <-time.After(time.Second):
		t.Fatal("first sentence was not spoken before the stream ended")
	}
	select {
	case <-done:
		t.Fatal("reply ended before the stream finished")
	default:
	}
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "Second sentence."}}
	turn.events <- hermes.Event{Name: "run.completed", Data: map[string]any{"output": "First sentence. Second sentence."}}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(speaker.spoken(), " "); got != "First sentence. Second sentence." {
		t.Fatalf("spoken = %q", got)
	}
}

func TestRespondDoesNotSpeakAnIncompleteClause(t *testing.T) {
	turn := newScriptTurn("run_voice")
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "The weather is mild, with a light breeze"}}
	time.Sleep(50 * time.Millisecond)
	if got := speaker.spoken(); len(got) != 0 {
		t.Fatalf("spoke an incomplete clause: %q", got)
	}
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": " and no rain. "}}
	turn.events <- hermes.Event{Name: "run.completed"}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(speaker.spoken(), " "); got != "The weather is mild, with a light breeze and no rain." {
		t.Fatalf("spoken = %q", got)
	}
}

func TestRespondDropsTheTailOnFailure(t *testing.T) {
	turn := newScriptTurn("run_voice")
	turn.err = errors.New("provider failed")
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "A complete sentence. A partial answer"}}
	turn.events <- hermes.Event{Name: "error", Data: map[string]any{"message": "provider failed"}}
	turn.events <- hermes.Event{Name: "run.failed", Data: map[string]any{"message": "provider failed"}}
	if err := <-done; err == nil {
		t.Fatal("expected the failed run to return an error")
	}
	if got := strings.Join(speaker.spoken(), " "); got != "A complete sentence." {
		t.Fatalf("spoken = %q; failure tail must not be spoken", got)
	}
}

func TestRespondFlushesTheTailOnlyOnSuccess(t *testing.T) {
	turn := newScriptTurn("run_voice")
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "A complete thought without a period"}}
	time.Sleep(30 * time.Millisecond)
	if got := speaker.spoken(); len(got) != 0 {
		t.Fatalf("spoke before completion: %q", got)
	}
	turn.events <- hermes.Event{Name: "run.completed"}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(speaker.spoken(), " "); got != "A complete thought without a period" {
		t.Fatalf("spoken = %q", got)
	}
}

func TestRespondIgnoresToolsProgressAndErrors(t *testing.T) {
	turn := newScriptTurn("run_voice")
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "assistant.commentary", Data: map[string]any{"text": "I will call a tool."}}
	turn.events <- hermes.Event{Name: "tool.started", Data: map[string]any{"tool": "web_search", "preview": "secret payload"}}
	turn.events <- hermes.Event{Name: "tool.completed", Data: map[string]any{"tool": "web_search", "preview": "tool output"}}
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "The safe answer."}}
	turn.events <- hermes.Event{Name: "run.completed"}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(speaker.spoken(), " "); got != "The safe answer." {
		t.Fatalf("spoken = %q", got)
	}
}

func TestRespondFallsBackWhenNoDeltasArrive(t *testing.T) {
	turn := newScriptTurn("run_voice")
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "assistant.completed", Data: map[string]any{"content": "One complete answer."}}
	turn.events <- hermes.Event{Name: "run.completed", Data: map[string]any{"output": "One complete answer."}}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(speaker.spoken(), " "); got != "One complete answer." {
		t.Fatalf("spoken = %q", got)
	}
}

func TestRespondCancellationStopsTheRunAndClearsOnlyOnConfirmation(t *testing.T) {
	store, err := state.New(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	turn := newScriptTurn("run_voice")
	turn.cancelErr = nil
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, store, &fakeReconciler{})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- b.Respond(ctx, Request{Transcript: "synthetic"}) }()
	// Wait until the bridge has persisted the admitted run.
	deadline := time.Now().Add(time.Second)
	for {
		if _, ok, err := store.ActiveRun(); err == nil && ok {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("run marker was not persisted")
		}
		time.Sleep(5 * time.Millisecond)
	}
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("err = %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("reply did not stop after cancellation")
	}
	if !turn.wasCanceled() {
		t.Fatal("cancellation did not call the targeted stop")
	}
	if _, ok, _ := store.ActiveRun(); ok {
		t.Fatal("confirmed cancellation left the marker behind")
	}
}

func TestRespondRetainsTheMarkerWhenTheStopIsUnconfirmed(t *testing.T) {
	store, err := state.New(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	turn := newScriptTurn("run_voice")
	turn.cancelErr = errors.New("synthetic stop timeout")
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, store, &fakeReconciler{})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- b.Respond(ctx, Request{Transcript: "synthetic"}) }()
	deadline := time.Now().Add(time.Second)
	for {
		if _, ok, err := store.ActiveRun(); err == nil && ok {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("run marker was not persisted")
		}
		time.Sleep(5 * time.Millisecond)
	}
	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("reply did not stop")
	}
	if _, ok, _ := store.ActiveRun(); !ok {
		t.Fatal("an unconfirmed stop must retain the marker")
	}
}

func TestRespondPlaybackFailureCancelsTheRun(t *testing.T) {
	turn := newScriptTurn("run_voice")
	speaker := &fakeSpeaker{failOn: "bad"}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "bad sentence. "}}
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "good sentence. "}}
	if err := <-done; err == nil {
		t.Fatal("expected a TTS failure")
	}
	if !turn.wasCanceled() {
		t.Fatal("playback failure must cancel the Hermes run")
	}
	if got := strings.Join(speaker.spoken(), " "); got != "bad sentence." {
		t.Fatalf("spoken = %q", got)
	}
}

func TestRespondStopsAnAdmissionThatWasCancelledBeforeTheFirstDelta(t *testing.T) {
	turn := newScriptTurn("run_voice")
	gate := make(chan struct{})
	engine := &scriptEngine{turn: turn, onStart: func() { <-gate }}
	b := newBridge(t, engine, &fakeSpeaker{}, nil, nil)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- b.Respond(ctx, Request{Transcript: "synthetic"}) }()
	deadline := time.Now().Add(time.Second)
	for engine.calls() == 0 {
		if time.Now().After(deadline) {
			t.Fatal("admission did not start")
		}
		time.Sleep(5 * time.Millisecond)
	}
	cancel()
	close(gate)
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("err = %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("respond did not stop the admitted run")
	}
	if !turn.wasCanceled() {
		t.Fatal("barge-in before the first delta did not stop the run")
	}
}

func TestRespondBlocksAdmissionWhileAnOldMarkerIsUnsettled(t *testing.T) {
	store, err := state.New(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err := store.SetActiveRun(state.Record{RunID: "run_old", SessionID: "clanka-voice"}); err != nil {
		t.Fatal(err)
	}
	engine := &scriptEngine{turn: newScriptTurn("run_voice")}
	reconciler := &fakeReconciler{err: errors.New("synthetic uncertain status")}
	b := newBridge(t, engine, &fakeSpeaker{}, store, reconciler)
	err = b.Respond(context.Background(), Request{Transcript: "synthetic"})
	if err == nil {
		t.Fatal("expected an unresolved marker to block admission")
	}
	if engine.calls() != 0 {
		t.Fatal("a new run was admitted over an unresolved marker")
	}
	if record, ok, _ := store.ActiveRun(); !ok || record.RunID != "run_old" {
		t.Fatal("an uncertain reconciliation must retain the old marker")
	}
}

func TestRespondSettlesAnOldMarkerBeforeAdmission(t *testing.T) {
	store, err := state.New(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err := store.SetActiveRun(state.Record{RunID: "run_old", SessionID: "clanka-voice"}); err != nil {
		t.Fatal(err)
	}
	turn := newScriptTurn("run_voice")
	engine := &scriptEngine{turn: turn}
	reconciler := &fakeReconciler{status: hermes.RunStatus{ID: "run_old", Status: "cancelled"}}
	b := newBridge(t, engine, &fakeSpeaker{}, store, reconciler)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	deadline := time.Now().Add(time.Second)
	for engine.calls() == 0 {
		if time.Now().After(deadline) {
			t.Fatal("admission did not start after reconciliation")
		}
		time.Sleep(5 * time.Millisecond)
	}
	if reconciler.callCount() != 1 {
		t.Fatalf("reconcile calls = %d", reconciler.callCount())
	}
	turn.events <- hermes.Event{Name: "run.completed"}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if _, ok, _ := store.ActiveRun(); ok {
		t.Fatal("the completed run's marker was not cleared")
	}
}

func TestRespondWriteFailureStopsTheRun(t *testing.T) {
	turn := newScriptTurn("run_voice")
	marker := &failingMarker{err: errors.New("synthetic marker write failure")}
	b := newBridge(t, &scriptEngine{turn: turn}, &fakeSpeaker{}, marker, &fakeReconciler{})
	err := b.Respond(context.Background(), Request{Transcript: "synthetic"})
	if err == nil {
		t.Fatal("expected the marker write failure")
	}
	if !turn.wasCanceled() {
		t.Fatal("an unrecorded run must be stopped")
	}
}

type failingMarker struct{ err error }

func (m *failingMarker) ActiveRun() (state.Record, bool, error) { return state.Record{}, false, nil }
func (m *failingMarker) SetActiveRun(state.Record) error        { return m.err }
func (m *failingMarker) ClearActiveRun(string) error            { return nil }

func TestRespondConfirmsAStreamThatEndedWithoutATerminalEvent(t *testing.T) {
	turn := newScriptTurn("run_voice")
	turn.confirm = hermes.RunStatus{ID: "run_voice", Status: "completed"}
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "A complete sentence. A tail"}}
	close(turn.events)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(speaker.spoken(), " "); got != "A complete sentence. A tail" {
		t.Fatalf("spoken = %q", got)
	}
}

func TestRespondDoesNotFlushTheTailWhenAStreamEndWithoutConfirmation(t *testing.T) {
	turn := newScriptTurn("run_voice")
	turn.confirmErr = errors.New("synthetic status timeout")
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "A complete sentence. A tail"}}
	close(turn.events)
	if err := <-done; err == nil {
		t.Fatal("expected an unconfirmed stream error")
	}
	if got := strings.Join(speaker.spoken(), " "); got != "A complete sentence." {
		t.Fatalf("spoken = %q", got)
	}
}

func TestRespondReturnsTheReadFailureNotTheCancelledSpeaker(t *testing.T) {
	turn := newScriptTurn("run_voice")
	turn.nextErr = errors.New("synthetic network read failure")
	b := newBridge(t, &scriptEngine{turn: turn}, &fakeSpeaker{}, nil, nil)
	if err := b.Respond(context.Background(), Request{Transcript: "synthetic"}); err == nil ||
		!strings.Contains(err.Error(), "synthetic network read failure") {
		t.Fatalf("err = %v", err)
	}
	if !turn.wasCanceled() {
		t.Fatal("a read failure must stop the Hermes run")
	}
}

func TestRespondFallsBackToRunCompletedOutput(t *testing.T) {
	turn := newScriptTurn("run_voice")
	speaker := &fakeSpeaker{}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()
	turn.events <- hermes.Event{Name: "run.completed", Data: map[string]any{"output": "One output-only answer."}}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(speaker.spoken(), " "); got != "One output-only answer." {
		t.Fatalf("spoken = %q", got)
	}
}

func TestActiveTracksAnInFlightReply(t *testing.T) {
	turn := newScriptTurn("run_voice")
	block := make(chan struct{})
	released := make(chan struct{}, 1)
	speaker := &fakeSpeaker{block: block, released: released}
	b := newBridge(t, &scriptEngine{turn: turn}, speaker, nil, nil)
	if b.Active() {
		t.Fatal("a fresh bridge must be idle")
	}
	done := make(chan error, 1)
	go func() { done <- b.Respond(context.Background(), Request{Transcript: "synthetic"}) }()

	turn.events <- hermes.Event{Name: "message.delta", Data: map[string]any{"delta": "First sentence. "}}
	select {
	case <-released:
	case <-time.After(time.Second):
		t.Fatal("the reply did not reach the speaker")
	}
	if !b.Active() {
		t.Fatal("a reply blocked in the speaker must be active")
	}
	close(block)
	turn.events <- hermes.Event{Name: "run.completed", Data: map[string]any{"output": "First sentence."}}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if b.Active() {
		t.Fatal("a finished reply must be inactive")
	}
}

func TestActiveIgnoresAnEmptyTranscript(t *testing.T) {
	b := newBridge(t, &scriptEngine{turn: newScriptTurn("run_voice")}, &fakeSpeaker{}, nil, nil)
	if err := b.Respond(context.Background(), Request{Transcript: "   "}); err != nil {
		t.Fatal(err)
	}
	if b.Active() {
		t.Fatal("an empty transcript must not mark the bridge active")
	}
}
