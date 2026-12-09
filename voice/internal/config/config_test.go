package config

import "testing"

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
	if cfg.SessionID != "clanka-voice" || cfg.WakeWord != "clanker" {
		t.Fatalf("defaults = %+v", cfg)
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
