// Package config loads the voice bridge's fixed deployment settings from the
// environment. Secrets are required, never defaulted, and never logged.
package config

import (
	"errors"
	"fmt"
	"math"
	"net"
	"os"
	"strconv"
	"strings"
	"time"
)

// Config is the voice bridge's runtime configuration.
type Config struct {
	// Hermes
	HermesURL    string
	HermesAPIKey string
	SessionID    string

	// Durable private state: the active-run ownership marker.
	StateDir string

	// Wyoming services
	WakeWordAddr string
	WakeWord     string
	// WakeThresholds is the per-model detection threshold map sent with every
	// detect request. The service's global threshold is only a fallback.
	WakeThresholds map[string]float64
	STTAddr        string
	STTLanguage    string
	STTModel       string
	TTSAddr        string
	TTSVoice       string
	TTSRate        float64

	// Pulse / audio
	MicEnabled  bool
	SinkMode    string
	PulseSource string
	PulseSink   string
	Parec       string
	Pacat       string
	MusicMatch  string
	Duck        bool
	DuckPercent int

	// Endpointing
	FrameBytes    int
	VAD           bool
	VADThreshold  float64
	Silence       time.Duration
	MaxUtterance  time.Duration
	MinSpeech     time.Duration
	ThresholdDBFS float64

	// MCP
	MCPAddr  string
	MCPToken string

	// Deploy-watcher status listener. Empty disables it; the only host
	// publication is loopback, and /mcp is never served here.
	BusyAddr string

	LogLevel string
}

// Load reads and validates the environment.
func Load() (Config, error) {
	cfg := Config{
		HermesURL:    env("VOICE_HERMES_URL", "http://core:8642"),
		HermesAPIKey: os.Getenv("VOICE_HERMES_API_KEY"),
		SessionID:    env("VOICE_SESSION_ID", "clanka-voice"),
		StateDir:     env("VOICE_STATE_DIR", "/data"),
		WakeWordAddr: env("VOICE_WAKEWORD_ADDR", "wakeword:10400"),
		// Comma-separated. The service is asked for every name, and only these
		// names may start a turn; anything else it fires is ignored.
		WakeWord:      envSet("VOICE_WAKE_WORD", "clanker,yo_dipshit,bitchbot"),
		STTAddr:       env("VOICE_STT_ADDR", "stt:10300"),
		STTLanguage:   env("VOICE_STT_LANGUAGE", "en"),
		STTModel:      env("VOICE_STT_MODEL", ""),
		TTSAddr:       env("VOICE_TTS_ADDR", "tts:10200"),
		TTSVoice:      env("VOICE_TTS_VOICE", "alba"),
		TTSRate:       float("VOICE_TTS_RATE", 1.0),
		MicEnabled:    boolean("VOICE_MIC", true),
		SinkMode:      strings.ToLower(env("VOICE_AUDIO_SINK", "pulse")),
		PulseSource:   os.Getenv("VOICE_PULSE_SOURCE"),
		PulseSink:     os.Getenv("VOICE_PULSE_SINK"),
		Parec:         env("VOICE_PAREC", "parec"),
		Pacat:         env("VOICE_PACAT", "pacat"),
		MusicMatch:    env("VOICE_MUSIC_MATCH", "spotify"),
		Duck:          boolean("VOICE_DUCK", true),
		DuckPercent:   integer("VOICE_DUCK_PERCENT", 25),
		FrameBytes:    integer("VOICE_FRAME_BYTES", 1024),
		VAD:           boolean("VOICE_VAD", true),
		VADThreshold:  float("VOICE_VAD_THRESHOLD", 0.45),
		Silence:       duration("VOICE_SILENCE", 800*time.Millisecond),
		MaxUtterance:  duration("VOICE_MAX_UTTERANCE", 15*time.Second),
		MinSpeech:     duration("VOICE_MIN_SPEECH", 200*time.Millisecond),
		ThresholdDBFS: float("VOICE_THRESHOLD_DBFS", -50),
		MCPAddr:       env("VOICE_MCP_ADDR", ":8788"),
		MCPToken:      os.Getenv("VOICE_MCP_TOKEN"),
		BusyAddr:      env("VOICE_BUSY_ADDR", ""),
		LogLevel:      env("VOICE_LOG_LEVEL", "info"),
	}
	thresholds, err := parseWakeThresholds(envSet("VOICE_WAKEWORD_THRESHOLDS", "clanker:0.7,yo_dipshit:0.9,bitchbot:0.97"))
	if err != nil {
		return Config{}, err
	}
	cfg.WakeThresholds = thresholds
	if len(cfg.WakeThresholds) == 0 {
		return Config{}, errors.New("VOICE_WAKEWORD_THRESHOLDS must name at least one model")
	}
	words := cfg.WakeWords()
	if len(words) == 0 {
		return Config{}, errors.New("VOICE_WAKE_WORD must name at least one model")
	}
	for name := range cfg.WakeThresholds {
		found := false
		for _, word := range words {
			if word == name {
				found = true
				break
			}
		}
		if !found {
			return Config{}, fmt.Errorf("VOICE_WAKEWORD_THRESHOLDS names %q, which is not in VOICE_WAKE_WORD", name)
		}
	}
	for _, word := range words {
		if _, ok := cfg.WakeThresholds[word]; !ok {
			return Config{}, fmt.Errorf("VOICE_WAKEWORD_THRESHOLDS has no entry for %q", word)
		}
	}
	if strings.TrimSpace(cfg.HermesAPIKey) == "" {
		return Config{}, errors.New("VOICE_HERMES_API_KEY is required")
	}
	if len(cfg.MCPToken) < 16 {
		return Config{}, errors.New("VOICE_MCP_TOKEN must be at least 16 bytes")
	}
	if strings.TrimSpace(cfg.SessionID) == "" {
		return Config{}, errors.New("VOICE_SESSION_ID must not be empty")
	}
	if strings.TrimSpace(cfg.StateDir) == "" {
		return Config{}, errors.New("VOICE_STATE_DIR must not be empty")
	}
	if cfg.SinkMode != "pulse" && cfg.SinkMode != "null" {
		return Config{}, errors.New("VOICE_AUDIO_SINK must be pulse or null")
	}
	if cfg.FrameBytes <= 0 {
		return Config{}, errors.New("VOICE_FRAME_BYTES must be positive")
	}
	if cfg.TTSRate <= 0 {
		cfg.TTSRate = 1.0
	}
	if cfg.DuckPercent < 0 || cfg.DuckPercent >= 100 {
		cfg.DuckPercent = 25
	}
	if cfg.VADThreshold <= 0 || cfg.VADThreshold >= 1 {
		cfg.VADThreshold = 0.45
	}
	if cfg.MicEnabled && cfg.SinkMode == "null" {
		// A null sink is the headless fixture path; the mic could still run,
		// but the fixture keeps both off so no host audio is touched.
		cfg.MicEnabled = false
	}
	if cfg.BusyAddr != "" {
		host, _, err := net.SplitHostPort(cfg.BusyAddr)
		if err != nil {
			return Config{}, fmt.Errorf("VOICE_BUSY_ADDR must be a host:port address: %w", err)
		}
		switch host {
		case "", "0.0.0.0", "127.0.0.1", "::1":
		default:
			return Config{}, fmt.Errorf("VOICE_BUSY_ADDR host %q is not loopback; the busy listener must stay local", host)
		}
	}
	return cfg, nil
}

// envSet is like env but distinguishes an unset variable from one that is set
// to the empty string. A set-but-empty value reaches validation instead of
// silently selecting the default.
func envSet(key, fallback string) string {
	if value, ok := os.LookupEnv(key); ok {
		return value
	}
	return fallback
}

func env(key, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(key)); value != "" {
		return value
	}
	return fallback
}

func integer(key string, fallback int) int {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" {
		return fallback
	}
	n, err := strconv.Atoi(value)
	if err != nil {
		return fallback
	}
	return n
}

func float(key string, fallback float64) float64 {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" {
		return fallback
	}
	n, err := strconv.ParseFloat(value, 64)
	if err != nil {
		return fallback
	}
	return n
}

func boolean(key string, fallback bool) bool {
	value := strings.ToLower(strings.TrimSpace(os.Getenv(key)))
	switch value {
	case "1", "true", "yes", "on":
		return true
	case "0", "false", "no", "off":
		return false
	default:
		return fallback
	}
}

func duration(key string, fallback time.Duration) time.Duration {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" {
		return fallback
	}
	d, err := time.ParseDuration(value)
	if err != nil {
		return fallback
	}
	return d
}

// parseWakeThresholds reads name:value pairs. Empty entries are dropped; a
// malformed pair or a value outside 0..1 fails startup instead of silently
// falling back to the service's global threshold.
func parseWakeThresholds(raw string) (map[string]float64, error) {
	out := make(map[string]float64)
	for _, entry := range strings.Split(raw, ",") {
		entry = strings.TrimSpace(entry)
		if entry == "" {
			continue
		}
		name, value, ok := strings.Cut(entry, ":")
		if !ok {
			return nil, fmt.Errorf("VOICE_WAKEWORD_THRESHOLDS: want name:value, got %q", entry)
		}
		name = strings.TrimSpace(name)
		threshold, err := strconv.ParseFloat(strings.TrimSpace(value), 64)
		if name == "" || err != nil || math.IsNaN(threshold) || math.IsInf(threshold, 0) || threshold < 0 || threshold > 1 {
			return nil, fmt.Errorf("VOICE_WAKEWORD_THRESHOLDS: invalid entry %q", entry)
		}
		out[name] = threshold
	}
	return out, nil
}

// WakeWords splits the configured allowlist. A name may be a house-trained
// detector ("clanker", "yo_dipshit", "bitchbot") or an upstream one
// ("okay_nabu"). Empty entries are dropped so a trailing comma is harmless.
func (c Config) WakeWords() []string {
	var names []string
	for _, name := range strings.Split(c.WakeWord, ",") {
		if name = strings.TrimSpace(name); name != "" {
			names = append(names, name)
		}
	}
	return names
}

// String never includes a secret.
func (c Config) String() string {
	return fmt.Sprintf("voice(session=%s hermes=%s wake=%s stt=%s tts=%s state=%s)", c.SessionID, c.HermesURL, c.WakeWordAddr, c.STTAddr, c.TTSAddr, c.StateDir)
}
