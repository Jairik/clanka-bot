package busy

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func testLogger() *slog.Logger {
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

type fakeGate struct {
	speaking  bool
	capturing bool
}

func (g fakeGate) Speaking() bool  { return g.speaking }
func (g fakeGate) Capturing() bool { return g.capturing }

type fakeMusic struct {
	present bool
	err     error
	block   bool
}

func (m fakeMusic) Present(ctx context.Context) (bool, error) {
	if m.block {
		<-ctx.Done()
		return false, ctx.Err()
	}
	return m.present, m.err
}

func getStatus(t *testing.T, s *Server) Status {
	t.Helper()
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/busy", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var status Status
	if err := json.NewDecoder(rec.Body).Decode(&status); err != nil {
		t.Fatalf("decode: %v", err)
	}
	return status
}

func TestReasonsAreStableAndComplete(t *testing.T) {
	s, err := New("127.0.0.1:0", fakeGate{speaking: true, capturing: true}, func() bool { return true },
		fakeMusic{present: true}, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	status := getStatus(t, s)
	if !status.Busy {
		t.Fatal("busy = false, want true")
	}
	want := []string{"speaking", "listening", "reply", "music"}
	if len(status.Reasons) != len(want) {
		t.Fatalf("reasons = %v, want %v", status.Reasons, want)
	}
	for i, reason := range want {
		if status.Reasons[i] != reason {
			t.Fatalf("reasons = %v, want %v", status.Reasons, want)
		}
	}
}

func TestIdleReturnsAnEmptyReasonList(t *testing.T) {
	s, err := New("127.0.0.1:0", fakeGate{}, func() bool { return false }, fakeMusic{}, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/busy", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var raw map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &raw); err != nil {
		t.Fatal(err)
	}
	if raw["busy"] != false {
		t.Fatalf("busy = %v, want false", raw["busy"])
	}
	if reasons, ok := raw["reasons"].([]any); !ok || len(reasons) != 0 {
		t.Fatalf("reasons = %v, want []", raw["reasons"])
	}
}

func TestSlowMusicProbeCannotBlockBusy(t *testing.T) {
	s, err := New("127.0.0.1:0", fakeGate{}, func() bool { return false }, fakeMusic{block: true}, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	s.musicTimeout = 20 * time.Millisecond
	started := time.Now()
	status := getStatus(t, s)
	if elapsed := time.Since(started); elapsed > time.Second {
		t.Fatalf("busy took %s, want under a second", elapsed)
	}
	if status.Busy {
		t.Fatalf("busy = true from a timed-out probe: %v", status.Reasons)
	}
}

func TestMusicProbeErrorIsIgnored(t *testing.T) {
	s, err := New("127.0.0.1:0", fakeGate{}, func() bool { return false },
		fakeMusic{err: errors.New("pactl: unavailable")}, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	if status := getStatus(t, s); status.Busy {
		t.Fatalf("busy = true from a failed probe: %v", status.Reasons)
	}
}

func TestOnlyBusyIsServed(t *testing.T) {
	s, err := New("127.0.0.1:0", fakeGate{}, func() bool { return false }, nil, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusNotFound {
		t.Fatalf("GET /healthz = %d, want 404", rec.Code)
	}
	rec = httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/busy", nil))
	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("POST /busy = %d, want 405", rec.Code)
	}
}

func TestNewRequiresAnAddress(t *testing.T) {
	if _, err := New("", nil, nil, nil, nil); err == nil {
		t.Fatal("expected an empty address to fail")
	}
}

func TestRunServesAndStops(t *testing.T) {
	s, err := New("127.0.0.1:0", fakeGate{speaking: true}, nil, nil, testLogger())
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- s.Run(ctx) }()

	var status Status
	deadline := time.Now().Add(2 * time.Second)
	for {
		resp, err := http.Get("http://" + s.Addr() + "/busy")
		if err == nil {
			if decodeErr := json.NewDecoder(resp.Body).Decode(&status); decodeErr != nil {
				resp.Body.Close()
				t.Fatalf("decode: %v", decodeErr)
			}
			resp.Body.Close()
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("server did not start: %v", err)
		}
		time.Sleep(10 * time.Millisecond)
	}
	if !status.Busy || len(status.Reasons) != 1 || status.Reasons[0] != "speaking" {
		t.Fatalf("status = %+v", status)
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("Run: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Run did not stop")
	}
}
