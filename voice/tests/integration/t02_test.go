//go:build integration

// Package integration contains the opt-in checks that run against the real
// pinned Hermes image in voice/tests/e2e. They use synthetic prompts only.
package integration

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/audio"
	"github.com/Jairik/clanka-bot/voice/internal/bridge"
	"github.com/Jairik/clanka-bot/voice/internal/hermes"
	"github.com/Jairik/clanka-bot/voice/internal/playback"
	"github.com/Jairik/clanka-bot/voice/internal/speech"
	"github.com/Jairik/clanka-bot/voice/internal/state"
	"github.com/Jairik/clanka-bot/voice/internal/wyoming"
)

func env(key, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(key)); value != "" {
		return value
	}
	return fallback
}

func testLogger() *slog.Logger {
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

func newClient(t *testing.T, session string) *hermes.Client {
	t.Helper()
	base := env("T02_HERMES_URL", "http://127.0.0.1:8642")
	key := os.Getenv("T02_HERMES_KEY")
	if key == "" {
		t.Skip("T02_HERMES_KEY is not set")
	}
	client, err := hermes.New(base, key, session, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := client.EnsureSession(ctx); err != nil {
		t.Fatal(err)
	}
	return client
}

type recordingSink struct {
	mu      sync.Mutex
	format  audio.Format
	first   time.Time
	writes  int
	bytes   int
	started time.Time
}

func (s *recordingSink) Open(_ context.Context, format audio.Format) (io.WriteCloser, error) {
	s.mu.Lock()
	s.format = format
	s.started = time.Now()
	s.mu.Unlock()
	return &recordingWriter{sink: s}, nil
}

type recordingWriter struct{ sink *recordingSink }

func (w *recordingWriter) Write(p []byte) (int, error) {
	w.sink.mu.Lock()
	defer w.sink.mu.Unlock()
	if w.sink.first.IsZero() {
		w.sink.first = time.Now()
	}
	w.sink.writes++
	w.sink.bytes += len(p)
	return len(p), nil
}

func (w *recordingWriter) Close() error { return nil }

func (s *recordingSink) firstAudio() time.Time {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.first
}

type engine struct{ client *hermes.Client }

func (e engine) StartTurn(ctx context.Context, text, key string) (bridge.Turn, error) {
	return e.client.StartTurn(ctx, text, key)
}

func newBridge(t *testing.T, client *hermes.Client, sink *recordingSink) (*bridge.Bridge, *playback.Arbiter) {
	t.Helper()
	gate := playback.New()
	tts := wyoming.NewClient(env("T02_TTS_ADDR", "127.0.0.1:11020"), wyoming.WithTimeout(30*time.Second))
	speaker := speech.New(tts, sink, gate, nil, wyoming.Voice{Name: "alba"}, 1, testLogger())
	b, err := bridge.New(bridge.Options{
		Engine:  engine{client: client},
		Speaker: speaker,
		Logger:  testLogger(),
	})
	if err != nil {
		t.Fatal(err)
	}
	return b, gate
}

func TestSentencesReachTTSBeforeTheRealStreamEnds(t *testing.T) {
	session := fmt.Sprintf("t02-int-%d", time.Now().UnixNano())
	client := newClient(t, session)
	sink := &recordingSink{}
	b, _ := newBridge(t, client, sink)
	started := time.Now()
	if err := b.Respond(context.Background(), bridge.Request{
		Transcript: "WEATHER",
		WakeAt:     started,
	}); err != nil {
		t.Fatal(err)
	}
	elapsed := time.Since(started)
	first := sink.firstAudio()
	if first.IsZero() {
		t.Fatal("no audio reached the sink")
	}
	firstAt := first.Sub(started)
	// The fixture holds the second sentence for 500 ms. First audio must arrive
	// while the reply stream is still open, not after its end.
	if elapsed < 500*time.Millisecond {
		t.Fatalf("reply finished in %s; the fixture's sentence delay did not run", elapsed)
	}
	if firstAt >= elapsed-100*time.Millisecond {
		t.Fatalf("first audio after %s of a %s reply; TTS waited for the whole reply", firstAt, elapsed)
	}
	t.Logf("first audio %s of %s reply", firstAt, elapsed)
}

func TestTargetedStopLeavesAnOverlappingBrowserAdmissionIntact(t *testing.T) {
	session := fmt.Sprintf("t02-overlap-%d", time.Now().UnixNano())
	voiceClient := newClient(t, session)
	browserClient := newClient(t, session)

	voiceCtx, voiceCancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer voiceCancel()
	voice, err := voiceClient.StartTurn(voiceCtx, "SLOW_STREAM", "voice-overlap-"+session)
	if err != nil {
		t.Fatal(err)
	}
	defer voice.Close()
	runID := voice.RunID()
	if runID == "" {
		t.Fatal("no run id")
	}

	// Read the first voice sentence, proving the run is live, then admit the
	// independent browser turn on the same session.
	first := make(chan struct{}, 1)
	readDone := make(chan error, 1)
	go func() {
		for {
			event, err := voice.Next()
			if err != nil {
				readDone <- err
				return
			}
			if (event.Name == "message.delta" || event.Name == "assistant.delta") &&
				strings.TrimSpace(event.String("delta")) != "" {
				select {
				case first <- struct{}{}:
				default:
				}
			}
		}
	}()
	select {
	case <-first:
	case err := <-readDone:
		t.Fatalf("voice stream ended before its first delta: %v", err)
	case <-time.After(10 * time.Second):
		t.Fatal("voice run produced no streamed text")
	}

	browserCtx, browserCancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer browserCancel()
	browser, err := browserClient.StartTurn(browserCtx, "BROWSER_TURN", "browser-overlap-"+session)
	if err != nil {
		t.Fatalf("browser admission: %v", err)
	}
	defer browser.Close()
	time.Sleep(500 * time.Millisecond)

	if err := voice.CancelAndWait(context.Background()); err != nil {
		t.Fatalf("targeted stop: %v", err)
	}
	status, err := voiceClient.Status(context.Background(), runID)
	if err != nil {
		t.Fatal(err)
	}
	if status.Status != "cancelled" {
		t.Fatalf("voice status = %q, want cancelled", status.Status)
	}

	browserStatus, err := browserClient.WaitTerminal(browserCtx, browser.RunID(), 30*time.Second)
	if err != nil {
		t.Fatalf("browser run: %v", err)
	}
	if browserStatus.Status != "completed" || !strings.Contains(browserStatus.Output, "Browser turn complete") {
		t.Fatalf("browser run = %#v", browserStatus)
	}
	counts := sessionUserMessageCounts(t, voiceClient)
	if counts["SLOW_STREAM"] != 1 || counts["BROWSER_TURN"] != 1 {
		t.Fatalf("user message counts = %v; the stop must not cancel or replay the browser admission", counts)
	}
}

func TestBargeInBeforeFirstDeltaStopsTheAdmittedRun(t *testing.T) {
	session := fmt.Sprintf("t02-quiet-%d", time.Now().UnixNano())
	client := newClient(t, session)
	turn, err := client.StartTurn(context.Background(), "QUIET_STREAM", "voice-quiet-"+session)
	if err != nil {
		t.Fatal(err)
	}
	defer turn.Close()
	// No event has been read; this is cancellation before the first delta.
	if err := turn.CancelAndWait(context.Background()); err != nil {
		t.Fatalf("confirmed cancellation: %v", err)
	}
	status, err := client.Status(context.Background(), turn.RunID())
	if err != nil {
		t.Fatal(err)
	}
	if status.Status != "cancelled" {
		t.Fatalf("run status = %q, want cancelled", status.Status)
	}
}

func TestRestartOrphanCleanupStopsOnlyTheVoiceOwnedRun(t *testing.T) {
	session := fmt.Sprintf("t02-orphan-%d", time.Now().UnixNano())
	client := newClient(t, session)
	dir := t.TempDir()
	store, err := state.New(dir)
	if err != nil {
		t.Fatal(err)
	}

	turn, err := client.StartTurn(context.Background(), "SLOW_STREAM", "voice-orphan-"+session)
	if err != nil {
		t.Fatal(err)
	}
	defer turn.Close()
	if err := store.SetActiveRun(state.Record{RunID: turn.RunID(), SessionID: session}); err != nil {
		t.Fatal(err)
	}

	// Simulate a new process: reopen the same private store and use a fresh
	// client. It must read the marker, stop exactly that run, confirm terminal,
	// and only then clear the marker.
	restarted, err := state.New(dir)
	if err != nil {
		t.Fatal(err)
	}
	record, ok, err := restarted.ActiveRun()
	if err != nil || !ok {
		t.Fatalf("marker = %#v, %v, %v", record, ok, err)
	}
	restartClient, err := hermes.New(env("T02_HERMES_URL", "http://127.0.0.1:8642"), os.Getenv("T02_HERMES_KEY"), session, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	status, err := restartClient.ReconcileRun(context.Background(), hermes.RunOwnership{
		ParentSessionID:   record.Parent(),
		AdmittedSessionID: record.Admitted(),
	}, record.RunID, 10*time.Second)
	if err != nil {
		t.Fatalf("reconcile: %v", err)
	}
	if status.Status != "cancelled" {
		t.Fatalf("orphan status = %q, want cancelled", status.Status)
	}
	if err := restarted.ClearActiveRun(record.RunID); err != nil {
		t.Fatal(err)
	}
	if _, ok, err := restarted.ActiveRun(); err != nil || ok {
		t.Fatalf("marker after cleanup = ok=%v err=%v", ok, err)
	}

	// A marker that names another session must not stop this run.
	foreign, err := client.StartTurn(context.Background(), "SLOW_STREAM", "voice-foreign-"+session)
	if err != nil {
		t.Fatal(err)
	}
	defer foreign.Close()
	if _, err := restartClient.ReconcileRun(context.Background(), hermes.RunOwnership{ParentSessionID: "another-session"}, foreign.RunID(), 2*time.Second); !errors.Is(err, hermes.ErrForeignRun) {
		t.Fatalf("foreign reconcile = %v, want ErrForeignRun", err)
	}
	foreignStatus, err := client.Status(context.Background(), foreign.RunID())
	if err != nil {
		t.Fatal(err)
	}
	if foreignStatus.TerminalOrGone() {
		t.Fatalf("foreign run was settled by reconciliation: %#v", foreignStatus)
	}
	if err := foreign.CancelAndWait(context.Background()); err != nil {
		t.Fatalf("cleanup foreign run: %v", err)
	}
}

func TestCoreCrashRecoveryUnblocksNextVoiceTurn(t *testing.T) {
	// Only the disposable Compose runner opts into restarting a core container.
	project := os.Getenv("T02_E2E_PROJECT")
	if !strings.HasPrefix(project, "voice-t02-synthesis-") {
		t.Skip("requires the disposable T-02 Compose project")
	}
	// The pinned core can retain a five-minute turn lease across PID namespaces.
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Minute)
	defer cancel()
	session := fmt.Sprintf("t02-crash-%d", time.Now().UnixNano())
	client := newClient(t, session)
	streamCtx, cancelStream := context.WithTimeout(ctx, 20*time.Second)
	defer cancelStream()
	turn, err := client.StartTurn(streamCtx, "SLOW_STREAM", "crash-"+session)
	if err != nil {
		t.Fatal(err)
	}
	defer turn.Close()
	waitStatus := func(runID, want string) {
		t.Helper()
		for {
			status, err := client.Status(ctx, runID)
			if err == nil && status.Status == want {
				return
			}
			if err == nil && status.TerminalOrGone() {
				t.Fatalf("run settled as %q before reaching %q", status.Status, want)
			}
			select {
			case <-ctx.Done():
				t.Fatalf("waiting for %q: last status %q, error %v", want, status.Status, err)
			case <-time.After(time.Second):
			}
		}
	}
	// A reply delta proves inference has started and the turn holds its lease.
	for {
		event, err := turn.Next()
		if err != nil {
			t.Fatalf("voice stream ended before its first delta: %v", err)
		}
		if (event.Name == "message.delta" || event.Name == "assistant.delta") &&
			strings.TrimSpace(event.String("delta")) != "" {
			break
		}
	}
	compose := func(args ...string) {
		t.Helper()
		command := append([]string{"compose", "-p", project, "-f", "../e2e/docker-compose.yml"}, args...)
		if output, err := exec.CommandContext(ctx, "docker", command...).CombinedOutput(); err != nil {
			t.Fatalf("docker compose %s: %v\n%s", args[0], err, output)
		}
	}
	compose("kill", "-s", "SIGKILL", "core")
	cancelStream()
	compose("start", "core")
	waitStatus(turn.RunID(), "unknown")
	restarted := newClient(t, session)
	if _, err := restarted.ReconcileRun(ctx, hermes.RunOwnership{ParentSessionID: "another-session"}, turn.RunID(), 5*time.Second); !errors.Is(err, hermes.ErrForeignRun) {
		t.Fatalf("reconcile for another session: %v", err)
	}
	status, err := restarted.ReconcileRun(ctx, hermes.RunOwnership{ParentSessionID: session}, turn.RunID(), 5*time.Second)
	if err != nil || status.Status != "cancelled" {
		t.Fatalf("reconcile after core crash: status %q, error %v", status.Status, err)
	}
	t.Log("orphan resolved; waiting for the same session to resume")
	next, err := restarted.StartTurn(ctx, "BROWSER_TURN", "after-crash-"+session)
	if err != nil {
		t.Fatal(err)
	}
	defer next.Close()
	waitStatus(next.RunID(), "completed")
}

func TestSpeakerMCPTools(t *testing.T) {
	base := strings.TrimRight(env("T02_MCP_URL", ""), "/")
	token := os.Getenv("T02_MCP_TOKEN")
	if base == "" || token == "" {
		t.Skip("T02_MCP_URL and T02_MCP_TOKEN are not set")
	}
	callTool := func(id int, name string, args map[string]any) map[string]any {
		body, _ := json.Marshal(map[string]any{
			"jsonrpc": "2.0", "id": id, "method": "tools/call",
			"params": map[string]any{"name": name, "arguments": args},
		})
		req, _ := http.NewRequest(http.MethodPost, base+"/mcp", bytes.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/event-stream")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return out
	}
	for i, tool := range []struct {
		name string
		args map[string]any
	}{
		{"speak", map[string]any{"text": "Synthetic MCP check."}},
		{"play_sound", map[string]any{"name": "success"}},
		{"set_volume", map[string]any{"percent": 35}},
	} {
		out := callTool(i+1, tool.name, tool.args)
		result, ok := out["result"].(map[string]any)
		if !ok || result["isError"] == true {
			t.Fatalf("%s failed: %#v", tool.name, out)
		}
	}
}

func sessionUserMessageCounts(t *testing.T, client *hermes.Client) map[string]int {
	t.Helper()
	base := env("T02_HERMES_URL", "http://127.0.0.1:8642")
	key := os.Getenv("T02_HERMES_KEY")
	req, _ := http.NewRequest(http.MethodGet, base+"/api/sessions/"+client.SessionID()+"/messages", nil)
	req.Header.Set("Authorization", "Bearer "+key)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var payload struct {
		Data []struct {
			Role    string `json:"role"`
			Content string `json:"content"`
		} `json:"data"`
		Messages []struct {
			Role    string `json:"role"`
			Content string `json:"content"`
		} `json:"messages"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatal(err)
	}
	rows := payload.Data
	if len(rows) == 0 {
		rows = payload.Messages
	}
	counts := map[string]int{}
	for _, row := range rows {
		if row.Role != "user" {
			continue
		}
		for _, marker := range []string{"SLOW_STREAM", "BROWSER_TURN"} {
			if strings.Contains(row.Content, marker) {
				counts[marker]++
			}
		}
	}
	return counts
}

func TestConfiguredSessionIsListedForTheStockWebapp(t *testing.T) {
	session := fmt.Sprintf("t02-list-%d", time.Now().UnixNano())
	client := newClient(t, session)
	base := env("T02_HERMES_URL", "http://127.0.0.1:8642")
	key := os.Getenv("T02_HERMES_KEY")
	req, _ := http.NewRequest(http.MethodGet, base+"/api/sessions?limit=50&include_children=false", nil)
	req.Header.Set("Authorization", "Bearer "+key)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("list sessions = %d", resp.StatusCode)
	}
	var payload struct {
		Data     []map[string]any `json:"data"`
		Sessions []map[string]any `json:"sessions"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatal(err)
	}
	rows := payload.Data
	if len(rows) == 0 {
		rows = payload.Sessions
	}
	for _, row := range rows {
		if id, _ := row["id"].(string); id == client.SessionID() {
			return
		}
	}
	t.Fatalf("configured session %q is not listed for the Webapp", client.SessionID())
}
