package hermes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

type fakeRun struct {
	id        string
	sessionID string
	status    string
	output    string
	events    chan Event
	stop      chan struct{}
	stopOnce  sync.Once
}

type fakeSession struct {
	id        string
	parent    string
	endReason string
}

type fakeRuntime struct {
	mu       sync.Mutex
	created  int
	sessions map[string]*fakeSession
	live     map[string]string
	runs     map[string]*fakeRun
	byKey    map[string]string
	next     int
	keys     []string

	admissionCalls     int
	dropFirstAdmission bool
	admissionGate      chan struct{}
	admissionStarted   chan struct{}
	stopCalls          []string
	immovable          bool
}

func newFakeRuntime() *fakeRuntime {
	return &fakeRuntime{
		sessions:         map[string]*fakeSession{},
		live:             map[string]string{},
		runs:             map[string]*fakeRun{},
		byKey:            map[string]string{},
		admissionStarted: make(chan struct{}),
	}
}

func (f *fakeRuntime) addSession(id, parent, endReason string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.sessions[id] = &fakeSession{id: id, parent: parent, endReason: endReason}
}

func (f *fakeRuntime) addRun(run *fakeRun) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if run.events == nil {
		run.events = make(chan Event, 32)
	}
	if run.stop == nil {
		run.stop = make(chan struct{})
	}
	f.runs[run.id] = run
}

func (f *fakeRuntime) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/sessions", f.createSession)
	mux.HandleFunc("/api/sessions/", f.getSession)
	mux.HandleFunc("/v1/runs", f.admit)
	mux.HandleFunc("/v1/runs/", f.run)
	return mux
}

func (f *fakeRuntime) createSession(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method", http.StatusMethodNotAllowed)
		return
	}
	var body struct {
		ID string `json:"id"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	f.mu.Lock()
	defer f.mu.Unlock()
	if body.ID == "" {
		http.Error(w, "missing id", http.StatusBadRequest)
		return
	}
	if _, exists := f.sessions[body.ID]; exists {
		http.Error(w, `{"error":{"message":"exists","code":"session_exists"}}`, http.StatusConflict)
		return
	}
	f.created++
	f.sessions[body.ID] = &fakeSession{id: body.ID}
	w.WriteHeader(http.StatusCreated)
	_ = json.NewEncoder(w).Encode(map[string]any{"session": map[string]string{"id": body.ID}})
}

func (f *fakeRuntime) getSession(w http.ResponseWriter, r *http.Request) {
	id := strings.TrimPrefix(r.URL.Path, "/api/sessions/")
	if r.Method != http.MethodGet || id == "" || strings.Contains(id, "/") {
		http.NotFound(w, r)
		return
	}
	f.mu.Lock()
	session := f.sessions[id]
	f.mu.Unlock()
	if session == nil {
		http.Error(w, `{"error":"not found"}`, http.StatusNotFound)
		return
	}
	_ = json.NewEncoder(w).Encode(map[string]any{
		"object": "hermes.session",
		"session": map[string]any{
			"id":                session.id,
			"parent_session_id": nullable(session.parent),
			"end_reason":        nullable(session.endReason),
		},
	})
}

func nullable(value string) any {
	if value == "" {
		return nil
	}
	return value
}

func (f *fakeRuntime) admit(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Input     string `json:"input"`
		SessionID string `json:"session_id"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	key := r.Header.Get("Idempotency-Key")
	if key == "" {
		http.Error(w, `{"error":"idempotency key required"}`, http.StatusBadRequest)
		return
	}

	f.mu.Lock()
	f.admissionCalls++
	first := f.admissionCalls == 1
	f.keys = append(f.keys, key)
	drop := first && f.dropFirstAdmission
	f.mu.Unlock()

	if first {
		close(f.admissionStarted)
	}
	if f.admissionGate != nil {
		<-f.admissionGate
	}

	f.mu.Lock()
	if id, ok := f.byKey[key]; ok {
		run := f.runs[id]
		f.mu.Unlock()
		w.WriteHeader(http.StatusAccepted)
		_ = json.NewEncoder(w).Encode(map[string]any{"run_id": run.id, "status": run.status})
		return
	}
	f.next++
	id := fmt.Sprintf("run_%d", f.next)
	sessionID := body.SessionID
	if resolved := f.live[sessionID]; resolved != "" {
		sessionID = resolved
	}
	run := &fakeRun{id: id, sessionID: sessionID, status: "running", events: make(chan Event, 32), stop: make(chan struct{})}
	f.runs[id] = run
	f.byKey[key] = id
	f.mu.Unlock()

	if drop {
		// Simulate a lost admission response: the run exists, but the client
		// never sees this response. A retry with the same key must recover it.
		panic(http.ErrAbortHandler)
	}
	w.WriteHeader(http.StatusAccepted)
	_ = json.NewEncoder(w).Encode(map[string]any{"run_id": id, "status": "started"})
}

func (f *fakeRuntime) run(w http.ResponseWriter, r *http.Request) {
	path := strings.TrimPrefix(r.URL.Path, "/v1/runs/")
	parts := strings.Split(path, "/")
	id := parts[0]
	f.mu.Lock()
	run := f.runs[id]
	f.mu.Unlock()
	if run == nil {
		http.Error(w, `{"error":"not found"}`, http.StatusNotFound)
		return
	}
	switch {
	case r.Method == http.MethodGet && len(parts) == 1:
		f.mu.Lock()
		status, output := run.status, run.output
		sessionID := run.sessionID
		f.mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{
			"run_id": id, "status": status, "session_id": sessionID, "output": output,
		})
	case r.Method == http.MethodPost && len(parts) == 2 && parts[1] == "stop":
		f.mu.Lock()
		f.stopCalls = append(f.stopCalls, id)
		if !f.immovable && (run.status == "running" || run.status == "queued") {
			run.status = "cancelled"
		}
		stopping := run.status
		f.mu.Unlock()
		run.stopOnce.Do(func() { close(run.stop) })
		_ = json.NewEncoder(w).Encode(map[string]any{"run_id": id, "status": stopping})
	case r.Method == http.MethodGet && len(parts) == 2 && parts[1] == "events":
		f.stream(w, run)
	default:
		http.NotFound(w, r)
	}
}

func (f *fakeRuntime) stream(w http.ResponseWriter, run *fakeRun) {
	w.Header().Set("Content-Type", "text/event-stream")
	w.WriteHeader(http.StatusOK)
	flusher, _ := w.(http.Flusher)
	if flusher != nil {
		flusher.Flush()
	}
	for {
		select {
		case <-run.stop:
			writeSSE(w, Event{Name: "run.cancelled", Data: map[string]any{"run_id": run.id}})
			return
		case ev := <-run.events:
			writeSSE(w, ev)
			if ev.Name == "run.completed" || ev.Name == "run.failed" || ev.Name == "run.cancelled" {
				return
			}
		}
	}
}

func writeSSE(w http.ResponseWriter, ev Event) {
	raw, _ := json.Marshal(map[string]any{"event": ev.Name, "delta": ev.String("delta"), "output": ev.String("output")})
	_, _ = fmt.Fprintf(w, "data: %s\n\n", raw)
	if f, ok := w.(http.Flusher); ok {
		f.Flush()
	}
}

func testClient(t *testing.T, fake *fakeRuntime) *Client {
	t.Helper()
	server := httptest.NewServer(fake.handler())
	t.Cleanup(server.Close)
	client, err := New(server.URL, "test-key", "voice-session", nil)
	if err != nil {
		t.Fatal(err)
	}
	client.confirmTimeout = 2 * time.Second
	client.stopTimeout = time.Second
	client.admissionTimeout = 2 * time.Second
	return client
}

func TestEnsureSessionCreatesOnceAndAcceptsExisting(t *testing.T) {
	fake := newFakeRuntime()
	client := testClient(t, fake)
	ctx := context.Background()
	if err := client.EnsureSession(ctx); err != nil {
		t.Fatal(err)
	}
	if err := client.EnsureSession(ctx); err != nil {
		t.Fatal(err)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if fake.created != 1 {
		t.Fatalf("create calls = %d, want 1", fake.created)
	}
}

func TestStartRunRetriesWithTheSameKeyAfterALostResponse(t *testing.T) {
	fake := newFakeRuntime()
	fake.dropFirstAdmission = true
	client := testClient(t, fake)
	runID, err := client.StartRun(context.Background(), "synthetic weather", "turn-1")
	if err != nil {
		t.Fatal(err)
	}
	if runID != "run_1" {
		t.Fatalf("run id = %q", runID)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if fake.admissionCalls != 2 {
		t.Fatalf("admission calls = %d, want 2", fake.admissionCalls)
	}
	if len(fake.byKey) != 1 || fake.byKey["turn-1"] != "run_1" {
		t.Fatalf("byKey = %#v", fake.byKey)
	}
	for _, key := range fake.keys {
		if key != "turn-1" {
			t.Fatalf("retry used key %q, want turn-1", key)
		}
	}
}

func TestStartTurnSkipsAdmissionWhenAlreadyCanceled(t *testing.T) {
	fake := newFakeRuntime()
	client := testClient(t, fake)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := client.StartTurn(ctx, "synthetic question", "turn-cancel"); !errors.Is(err, context.Canceled) {
		t.Fatalf("admission = %v, want context.Canceled", err)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if len(fake.keys) != 0 {
		t.Fatal("an already-cancelled turn reached the run endpoint")
	}
}

func TestStartTurnAdmissionSurvivesCallerCancellationAndStopsTheRun(t *testing.T) {
	fake := newFakeRuntime()
	fake.admissionGate = make(chan struct{})
	client := testClient(t, fake)

	ctx, cancel := context.WithCancel(context.Background())
	type result struct {
		turn *Turn
		err  error
	}
	done := make(chan result, 1)
	go func() {
		turn, err := client.StartTurn(ctx, "synthetic question", "turn-cancel")
		done <- result{turn: turn, err: err}
	}()
	select {
	case <-fake.admissionStarted:
	case <-time.After(time.Second):
		t.Fatal("admission did not start")
	}
	cancel()
	close(fake.admissionGate)
	got := <-done
	if got.err != nil {
		t.Fatalf("admission: %v", got.err)
	}
	if got.turn == nil || got.turn.RunID() != "run_1" {
		t.Fatalf("turn = %#v", got.turn)
	}
	if err := got.turn.CancelAndWait(context.Background()); err != nil {
		t.Fatalf("cancel: %v", err)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if len(fake.stopCalls) != 1 || fake.stopCalls[0] != "run_1" {
		t.Fatalf("stop calls = %v", fake.stopCalls)
	}
	if fake.runs["run_1"].status != "cancelled" {
		t.Fatalf("status = %q", fake.runs["run_1"].status)
	}
}

func TestCancelAndWaitPollsStatusAfterTheStop(t *testing.T) {
	fake := newFakeRuntime()
	client := testClient(t, fake)
	turn, err := client.StartTurn(context.Background(), "synthetic", "turn-1")
	if err != nil {
		t.Fatal(err)
	}
	fake.mu.Lock()
	run := fake.runs[turn.RunID()]
	fake.mu.Unlock()
	go func() {
		time.Sleep(100 * time.Millisecond)
		fake.mu.Lock()
		run.status = "cancelled"
		fake.mu.Unlock()
	}()
	if err := turn.CancelAndWait(context.Background()); err != nil {
		t.Fatal(err)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if len(fake.stopCalls) != 1 {
		t.Fatalf("stop calls = %v", fake.stopCalls)
	}
}

func TestCancelAndWaitDoesNotConfirmAnUnmovingRun(t *testing.T) {
	fake := newFakeRuntime()
	fake.immovable = true
	client := testClient(t, fake)
	client.confirmTimeout = 150 * time.Millisecond
	turn, err := client.StartTurn(context.Background(), "synthetic", "turn-1")
	if err != nil {
		t.Fatal(err)
	}
	if err := turn.CancelAndWait(context.Background()); err == nil {
		t.Fatal("expected an unconfirmed cancellation error")
	}
}

func TestReconcileRunRefusesAnotherSessionAndStopsItsOwn(t *testing.T) {
	fake := newFakeRuntime()
	client := testClient(t, fake)
	turn, err := client.StartTurn(context.Background(), "synthetic", "turn-1")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := client.ReconcileRun(context.Background(), RunOwnership{ParentSessionID: "other-session"}, turn.RunID(), time.Second); !errors.Is(err, ErrForeignRun) {
		t.Fatalf("foreign reconcile = %v, want ErrForeignRun", err)
	}
	fake.mu.Lock()
	if len(fake.stopCalls) != 0 {
		t.Fatalf("foreign run was stopped: %v", fake.stopCalls)
	}
	fake.mu.Unlock()
	status, err := client.ReconcileRun(context.Background(), RunOwnership{ParentSessionID: "voice-session"}, turn.RunID(), time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if status.Status != "cancelled" {
		t.Fatalf("status = %q", status.Status)
	}
}

func TestReconcileRunTreatsANotFoundRunAsGone(t *testing.T) {
	fake := newFakeRuntime()
	client := testClient(t, fake)
	status, err := client.ReconcileRun(context.Background(), RunOwnership{ParentSessionID: "voice-session"}, "run_missing", time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if !status.Gone() {
		t.Fatalf("status = %#v", status)
	}
}

// rotationFixture configures a configured parent that Hermes has compressed
// into a live child, exactly as GET /api/sessions and run status report it.
func rotationFixture() (*fakeRuntime, *fakeSession, *fakeSession) {
	fake := newFakeRuntime()
	parent := &fakeSession{id: "voice-session", endReason: "compression"}
	child := &fakeSession{id: "voice-session-c1", parent: "voice-session"}
	fake.addSession(parent.id, parent.parent, parent.endReason)
	fake.addSession(child.id, child.parent, child.endReason)
	fake.live[parent.id] = child.id
	return fake, parent, child
}

func TestStartTurnRecordsTheAdmittedCompressionChild(t *testing.T) {
	fake, parent, child := rotationFixture()
	client := testClient(t, fake)
	turn, err := client.StartTurn(context.Background(), "synthetic", "turn-1")
	if err != nil {
		t.Fatal(err)
	}
	defer turn.Close()
	if got := turn.SessionID(); got != child.id {
		t.Fatalf("admitted session = %q, want %q", got, child.id)
	}
	if got := turn.ParentSessionID(); got != parent.id {
		t.Fatalf("parent session = %q, want %q", got, parent.id)
	}
}

func TestReconcileRunAcceptsACompressionChildByParent(t *testing.T) {
	fake, parent, _ := rotationFixture()
	client := testClient(t, fake)
	turn, err := client.StartTurn(context.Background(), "synthetic", "turn-1")
	if err != nil {
		t.Fatal(err)
	}
	// A marker from an older process names only the configured parent. The
	// run status names the live child; the lineage edge proves ownership.
	status, err := client.ReconcileRun(context.Background(), RunOwnership{ParentSessionID: parent.id}, turn.RunID(), time.Second)
	if err != nil {
		t.Fatalf("reconcile rotated child: %v", err)
	}
	if status.Status != "cancelled" {
		t.Fatalf("status = %q", status.Status)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if len(fake.stopCalls) != 1 || fake.stopCalls[0] != turn.RunID() {
		t.Fatalf("stop calls = %v, want the rotated run", fake.stopCalls)
	}
}

func TestReconcileRunAcceptsTheRecordedAdmittedChild(t *testing.T) {
	fake := newFakeRuntime()
	fake.addSession("voice-session", "", "")
	fake.addSession("voice-session-c1", "voice-session", "")
	fake.live["voice-session"] = "voice-session-c1"
	client := testClient(t, fake)
	turn, err := client.StartTurn(context.Background(), "synthetic", "turn-1")
	if err != nil {
		t.Fatal(err)
	}
	// This fixture deliberately has no compression end stamp, so the lineage
	// walk cannot prove the edge. The persisted admitted identity is enough.
	status, err := client.ReconcileRun(context.Background(), RunOwnership{
		ParentSessionID:   "voice-session",
		AdmittedSessionID: turn.SessionID(),
	}, turn.RunID(), time.Second)
	if err != nil {
		t.Fatalf("reconcile admitted child: %v", err)
	}
	if status.Status != "cancelled" {
		t.Fatalf("status = %q", status.Status)
	}
}

func TestReconcileRunFollowsMultipleCompressionHops(t *testing.T) {
	fake := newFakeRuntime()
	fake.addSession("voice-session", "", "compression")
	fake.addSession("voice-session-c1", "voice-session", "compression")
	fake.addSession("voice-session-c2", "voice-session-c1", "")
	fake.live["voice-session"] = "voice-session-c2"
	client := testClient(t, fake)
	turn, err := client.StartTurn(context.Background(), "synthetic", "turn-1")
	if err != nil {
		t.Fatal(err)
	}
	status, err := client.ReconcileRun(context.Background(), RunOwnership{ParentSessionID: "voice-session"}, turn.RunID(), time.Second)
	if err != nil {
		t.Fatalf("reconcile twice-rotated child: %v", err)
	}
	if status.Status != "cancelled" {
		t.Fatalf("status = %q", status.Status)
	}
}

func TestReconcileRunRejectsAForkAndAnUnrelatedSession(t *testing.T) {
	fake := newFakeRuntime()
	// A fork shares parent_session_id with the configured session but its
	// parent did not end by compression, so it is not a rotation.
	fake.addSession("voice-session", "", "")
	fake.addSession("voice-session-fork", "voice-session", "")
	fake.live["voice-session"] = "voice-session-fork"
	client := testClient(t, fake)
	forked, err := client.StartTurn(context.Background(), "synthetic", "turn-fork")
	if err != nil {
		t.Fatal(err)
	}
	defer forked.Close()
	if _, err := client.ReconcileRun(context.Background(), RunOwnership{ParentSessionID: "voice-session"}, forked.RunID(), time.Second); !errors.Is(err, ErrForeignRun) {
		t.Fatalf("fork reconcile = %v, want ErrForeignRun", err)
	}
	fake.addRun(&fakeRun{id: "run_unrelated", sessionID: "unrelated-session", status: "running"})
	if _, err := client.ReconcileRun(context.Background(), RunOwnership{ParentSessionID: "voice-session"}, "run_unrelated", time.Second); !errors.Is(err, ErrForeignRun) {
		t.Fatalf("unrelated reconcile = %v, want ErrForeignRun", err)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if len(fake.stopCalls) != 0 {
		t.Fatalf("foreign or forked runs were stopped: %v", fake.stopCalls)
	}
	if fake.runs["run_unrelated"].status != "running" {
		t.Fatalf("unrelated run settled as %q", fake.runs["run_unrelated"].status)
	}
}

func TestTurnReadsDeltasAndTerminalWithTheRunStream(t *testing.T) {
	fake := newFakeRuntime()
	client := testClient(t, fake)
	turn, err := client.StartTurn(context.Background(), "synthetic", "turn-events")
	if err != nil {
		t.Fatal(err)
	}
	defer turn.Close()
	stream, err := turn.Events()
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		fake.mu.Lock()
		run := fake.runs[turn.RunID()]
		fake.mu.Unlock()
		run.events <- Event{Name: "message.delta", Data: map[string]any{"delta": "It is mild. "}}
		run.events <- Event{Name: "tool.started", Data: map[string]any{"name": "web_search"}}
		run.events <- Event{Name: "tool.completed", Data: map[string]any{"name": "web_search"}}
		run.events <- Event{Name: "message.delta", Data: map[string]any{"delta": "Rain later."}}
		run.events <- Event{Name: "run.completed", Data: map[string]any{"output": "It is mild. Rain later."}}
	}()
	var deltas strings.Builder
	for {
		event, err := stream.Next()
		if err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			t.Fatal(err)
		}
		switch event.Name {
		case "message.delta":
			deltas.WriteString(event.String("delta"))
		case "tool.started", "tool.completed":
			if event.String("delta") != "" || event.String("output") != "" {
				t.Fatalf("tool event leaked text: %#v", event)
			}
		case "run.completed":
			if event.String("output") != "It is mild. Rain later." {
				t.Fatalf("output = %q", event.String("output"))
			}
			return
		}
	}
	t.Fatalf("deltas = %q", deltas.String())
}

func TestStatusGoneIsNotAnError(t *testing.T) {
	fake := newFakeRuntime()
	client := testClient(t, fake)
	status, err := client.Status(context.Background(), "run_missing")
	if err != nil {
		t.Fatal(err)
	}
	if !status.Gone() {
		t.Fatalf("status = %#v", status)
	}
	if err := client.StopRun(context.Background(), "run_missing"); !errors.Is(err, ErrRunNotFound) {
		t.Fatalf("stop = %v, want ErrRunNotFound", err)
	}
}

func TestNewRejectsUnsafeSessionID(t *testing.T) {
	if _, err := New("http://core:8642", "key", "bad/id", nil); err == nil {
		t.Fatal("expected unsafe session id to fail")
	}
}
