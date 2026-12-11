package config

import (
	"reflect"
	"testing"
)

func TestLoadRequiresSecrets(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "")
	t.Setenv("VOICE_MCP_TOKEN", "")
	if _, err := Load(); err == nil {
		t.Fatal("expected missing API key to fail")
	}
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	if _, err := Load(); err == nil {
		t.Fatal("expected missing MCP token to fail")
	}
	t.Setenv("VOICE_MCP_TOKEN", "short")
	if _, err := Load(); err == nil {
		t.Fatal("expected short MCP token to fail")
	}
}

func TestLoadDefaults(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	cfg, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SessionID != "clanka-voice" || cfg.WakeWord != "clanker,yo_dipshit,bitchbot" {
		t.Fatalf("defaults = %+v", cfg)
	}
	if got, want := cfg.WakeWords(), []string{"clanker", "yo_dipshit", "bitchbot"}; !reflect.DeepEqual(got, want) {
		t.Fatalf("wake allowlist = %v, want %v", got, want)
	}
	if cfg.StateDir != "/data" || !cfg.MicEnabled || cfg.SinkMode != "pulse" || !cfg.Duck {
		t.Fatalf("audio/state defaults = %+v", cfg)
	}
	if cfg.FrameBytes != 1024 || cfg.VADThreshold != 0.45 || cfg.DuckPercent != 25 {
		t.Fatalf("audio defaults = %+v", cfg)
	}
	if cfg.HermesAPIKey == "" || cfg.MCPToken == "" {
		t.Fatal("secrets should be present")
	}
}

func TestNullSinkDisablesTheMicrophone(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_AUDIO_SINK", "null")
	cfg, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.MicEnabled {
		t.Fatal("the headless fixture path must not open the microphone")
	}
}

func TestBusyAddrDefaultsOff(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	cfg, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.BusyAddr != "" {
		t.Fatalf("BusyAddr = %q, want empty (disabled)", cfg.BusyAddr)
	}
}

func TestBusyAddrAcceptsLoopbackAndWildcard(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	for _, addr := range []string{":8789", "127.0.0.1:8789", "0.0.0.0:8789", "[::1]:8789"} {
		t.Setenv("VOICE_BUSY_ADDR", addr)
		cfg, err := Load()
		if err != nil {
			t.Fatalf("Load(%q): %v", addr, err)
		}
		if cfg.BusyAddr != addr {
			t.Fatalf("BusyAddr = %q, want %q", cfg.BusyAddr, addr)
		}
	}
}

func TestBusyAddrRejectsAPublicHost(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_BUSY_ADDR", "192.0.2.10:8789")
	if _, err := Load(); err == nil {
		t.Fatal("expected a public busy address to fail")
	}
}
