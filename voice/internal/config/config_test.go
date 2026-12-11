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
	if got, want := cfg.WakeThresholds, map[string]float64{"clanker": 0.7, "yo_dipshit": 0.9, "bitchbot": 0.97}; !reflect.DeepEqual(got, want) {
		t.Fatalf("wake thresholds = %v, want %v", got, want)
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

func TestLoadRejectsEmptyWakeAllowlist(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_WAKE_WORD", ", ,")
	if _, err := Load(); err == nil {
		t.Fatal("expected an empty allowlist to fail")
	}
}

func TestLoadRejectsThresholdOutsideAllowlist(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_WAKEWORD_THRESHOLDS", "clanker:0.7,okay_nabu:0.5")
	if _, err := Load(); err == nil {
		t.Fatal("expected a threshold for an unlisted model to fail")
	}
}

func TestLoadRejectsMalformedThreshold(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_WAKEWORD_THRESHOLDS", "clanker=0.7")
	if _, err := Load(); err == nil {
		t.Fatal("expected a malformed threshold to fail")
	}
}

func TestLoadAcceptsTailoredAllowlistAndThresholds(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_WAKE_WORD", "clanker")
	t.Setenv("VOICE_WAKEWORD_THRESHOLDS", "clanker:0.6")
	cfg, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	if got := cfg.WakeThresholds["clanker"]; got != 0.6 {
		t.Fatalf("clanker threshold = %v", got)
	}
}

func TestLoadRejectsExplicitEmptyWakeWord(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_WAKE_WORD", "")
	if _, err := Load(); err == nil {
		t.Fatal("expected an explicitly empty allowlist to fail")
	}
}

func TestLoadRejectsExplicitEmptyThresholds(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_WAKEWORD_THRESHOLDS", "")
	if _, err := Load(); err == nil {
		t.Fatal("expected explicitly empty thresholds to fail")
	}
}

func TestLoadRejectsNaNThreshold(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_WAKEWORD_THRESHOLDS", "clanker:NaN,yo_dipshit:0.9,bitchbot:0.97")
	if _, err := Load(); err == nil {
		t.Fatal("expected NaN to fail")
	}
}

func TestLoadRejectsPartialThresholdMap(t *testing.T) {
	t.Setenv("VOICE_HERMES_API_KEY", "api-key")
	t.Setenv("VOICE_MCP_TOKEN", "long-enough-token-1234")
	t.Setenv("VOICE_WAKEWORD_THRESHOLDS", "clanker:0.7")
	if _, err := Load(); err == nil {
		t.Fatal("expected a missing model threshold to fail")
	}
}
