package mcpserver

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

type fakeAudio struct {
	mu      sync.Mutex
	spoke   []string
	sounds  []string
	volumes []int
}

func (a *fakeAudio) Speak(_ context.Context, text string) error {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.spoke = append(a.spoke, text)
	return nil
}

func (a *fakeAudio) PlaySound(_ context.Context, name string) error {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.sounds = append(a.sounds, name)
	return nil
}

func (a *fakeAudio) SetVolume(_ context.Context, percent int) error {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.volumes = append(a.volumes, percent)
	return nil
}

func newTestServer(t *testing.T) (*Server, *fakeAudio, *httptest.Server) {
	t.Helper()
	audio := &fakeAudio{}
	s, err := New(":0", "synthetic-token-1234", audio, nil)
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(s.Handler())
	t.Cleanup(server.Close)
	return s, audio, server
}

func postMCP(t *testing.T, server *httptest.Server, body string) (*http.Response, map[string]any) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, server.URL+"/mcp", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer synthetic-token-1234")
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var payload map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatalf("decode: %v", err)
	}
	return resp, payload
}

func TestRequiresBearer(t *testing.T) {
	_, _, server := newTestServer(t)
	resp, err := http.Post(server.URL+"/mcp", "application/json", bytes.NewReader([]byte(`{"jsonrpc":"2.0","id":1,"method":"ping"}`)))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", resp.StatusCode)
	}
}

func TestInitializeAndListTools(t *testing.T) {
	_, _, server := newTestServer(t)
	_, init := postMCP(t, server, `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}`)
	result := init["result"].(map[string]any)
	if result["protocolVersion"] != "2025-03-26" {
		t.Fatalf("protocol = %v", result["protocolVersion"])
	}
	_, list := postMCP(t, server, `{"jsonrpc":"2.0","id":2,"method":"tools/list"}`)
	tools := list["result"].(map[string]any)["tools"].([]any)
	names := map[string]bool{}
	for _, raw := range tools {
		names[raw.(map[string]any)["name"].(string)] = true
	}
	for _, want := range []string{"speak", "play_sound", "set_volume"} {
		if !names[want] {
			t.Fatalf("missing tool %q in %v", want, names)
		}
	}
}

func TestSpeakToolUsesTheSharedAudioPath(t *testing.T) {
	_, audio, server := newTestServer(t)
	resp, payload := postMCP(t, server, `{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"speak","arguments":{"text":"Synthetic reminder."}}}`)
	if resp.StatusCode != 200 {
		t.Fatalf("status = %d", resp.StatusCode)
	}
	result := payload["result"].(map[string]any)
	if result["isError"] != false {
		t.Fatalf("result = %v", result)
	}
	audio.mu.Lock()
	defer audio.mu.Unlock()
	if len(audio.spoke) != 1 || audio.spoke[0] != "Synthetic reminder." {
		t.Fatalf("spoke = %v", audio.spoke)
	}
}

func TestPlaySoundAndSetVolume(t *testing.T) {
	_, audio, server := newTestServer(t)
	postMCP(t, server, `{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"play_sound","arguments":{"name":"success"}}}`)
	postMCP(t, server, `{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"set_volume","arguments":{"percent":42}}}`)
	audio.mu.Lock()
	defer audio.mu.Unlock()
	if len(audio.sounds) != 1 || audio.sounds[0] != "success" {
		t.Fatalf("sounds = %v", audio.sounds)
	}
	if len(audio.volumes) != 1 || audio.volumes[0] != 42 {
		t.Fatalf("volumes = %v", audio.volumes)
	}
}

func TestToolArgumentsAreValidated(t *testing.T) {
	_, _, server := newTestServer(t)
	_, payload := postMCP(t, server, `{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"set_volume","arguments":{"percent":101}}}`)
	result := payload["result"].(map[string]any)
	if result["isError"] != true {
		t.Fatalf("result = %v", result)
	}
	_, payload = postMCP(t, server, `{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"speak","arguments":{"text":"x","extra":true}}}`)
	if payload["error"] == nil {
		t.Fatalf("unknown argument should be a protocol error: %v", payload)
	}
}

func TestNotificationGetsNoBody(t *testing.T) {
	_, _, server := newTestServer(t)
	req, _ := http.NewRequest(http.MethodPost, server.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","method":"notifications/initialized"}`))
	req.Header.Set("Authorization", "Bearer synthetic-token-1234")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("status = %d, want 202", resp.StatusCode)
	}
}

func TestNewFailsClosedWithoutToken(t *testing.T) {
	if _, err := New(":0", "short", &fakeAudio{}, nil); err == nil {
		t.Fatal("expected a short token to fail")
	}
}
