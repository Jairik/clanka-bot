// Command voice is the clanka Hermes voice bridge: Pulse microphone ->
// clanker wake -> Parakeet STT -> one API-owned Hermes session -> streamed
// Pocket TTS, with a speaker MCP for cron and other unprompted speech.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/audio"
	"github.com/Jairik/clanka-bot/voice/internal/bridge"
	"github.com/Jairik/clanka-bot/voice/internal/busy"
	"github.com/Jairik/clanka-bot/voice/internal/config"
	"github.com/Jairik/clanka-bot/voice/internal/earcon"
	"github.com/Jairik/clanka-bot/voice/internal/hermes"
	"github.com/Jairik/clanka-bot/voice/internal/mcpserver"
	"github.com/Jairik/clanka-bot/voice/internal/music"
	"github.com/Jairik/clanka-bot/voice/internal/playback"
	"github.com/Jairik/clanka-bot/voice/internal/speech"
	"github.com/Jairik/clanka-bot/voice/internal/state"
	"github.com/Jairik/clanka-bot/voice/internal/wyoming"
	"github.com/Jairik/clanka-bot/voice/internal/wyomingadapter"
)

// captureFormat is the one format the model services see. Pulse resamples the
// source, so the pipeline never negotiates another layout.
var (
	captureFormat = audio.Format{Rate: 16000, Width: 2, Channels: 1}
	captureWire   = wyoming.Format{Rate: 16000, Width: 2, Channels: 1}
)

// volumeSink is the speaker level surface shared by the Pulse and null sinks.
type volumeSink interface {
	SetVolume(ctx context.Context, percent int) error
}

func main() {
	cfg, err := config.Load()
	if err != nil {
		fmt.Fprintln(os.Stderr, "voice:", err)
		os.Exit(2)
	}
	logger := newLogger(cfg.LogLevel)
	if err := run(cfg, logger); err != nil {
		logger.Error("voice: stopped", "error", err.Error())
		os.Exit(1)
	}
}

func run(cfg config.Config, logger *slog.Logger) error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	store, err := state.New(cfg.StateDir)
	if err != nil {
		return err
	}
	engine, err := hermes.New(cfg.HermesURL, cfg.HermesAPIKey, cfg.SessionID, logger)
	if err != nil {
		return err
	}

	gate := playback.New()
	var sink interface {
		speech.Sink
		volumeSink
		Stop(context.Context) error
	}
	switch cfg.SinkMode {
	case "null":
		null := audio.NullSink{}
		sink = null
		logger.Warn("voice: null audio sink; local fixture checks only")
	default:
		sink = audio.NewPulseSink(cfg.Pacat, cfg.PulseSink)
	}

	var ducker *music.Ducker
	var musicEvents music.PulseEvents
	var musicProbe busy.MusicProbe
	if cfg.Duck && cfg.SinkMode == "pulse" {
		streams := music.NewPulseStreams(cfg.Pacat, cfg.MusicMatch)
		musicEvents = streams
		musicProbe = streams
		ducker = music.NewDucker(streams, cfg.DuckPercent, logger)
		// A failed restore retries in the background; Close ends that retry at
		// shutdown after the final Reset below has had its chance.
		defer ducker.Close()
		// A crash can leave a Pulse stream input at the ducked level; restore
		// it once before any speech starts.
		resetCtx, resetCancel := context.WithTimeout(ctx, 2*time.Second)
		if err := ducker.Reset(resetCtx); err != nil {
			logger.Warn("voice: music reset", "error", err.Error())
		}
		resetCancel()
	}

	ttsClient := wyoming.NewClient(cfg.TTSAddr, wyoming.WithTimeout(60*time.Second))
	sp := speech.New(ttsClient, sink, gate, ducker, wyoming.Voice{Name: cfg.TTSVoice}, cfg.TTSRate, logger)

	reply, err := bridge.New(bridge.Options{
		Engine:     hermesEngine{client: engine},
		Speaker:    sp,
		Marker:     store,
		Reconciler: engine,
		SessionID:  cfg.SessionID,
		Logger:     logger,
	})
	if err != nil {
		return err
	}

	audioService := &speakerAudio{speaker: sp, volume: sink, logger: logger}
	mcp, err := mcpserver.New(cfg.MCPAddr, cfg.MCPToken, audioService, logger)
	if err != nil {
		return err
	}

	var busyServer *busy.Server
	if cfg.BusyAddr != "" {
		busyServer, err = busy.New(cfg.BusyAddr, gate, reply.Active, musicProbe, logger)
		if err != nil {
			return err
		}
	}

	// A marker left by the previous process is settled before a new turn can
	// claim ownership. An uncertain outcome keeps the marker for the next
	// attempt; no session-wide stop is ever used.
	if record, ok, err := store.ActiveRun(); err != nil {
		logger.Warn("voice: read orphan marker", "error", err.Error())
	} else if ok {
		logger.Info("voice: orphan run recorded", "run_id", record.RunID)
		go reconcileOrphan(ctx, engine, store, record, logger)
	}
	go ensureSession(ctx, engine, logger)
	if ducker != nil && musicEvents != nil {
		// A Spotify track started by the Hermes plugin opens a sink-input
		// while a reply may already hold the duck. The local Pulse event loop
		// lowers it; core never controls Pulse or Spotify playback state.
		go func() {
			logger.Info("voice: music watcher starting")
			if err := ducker.Watch(ctx, musicEvents); err != nil && ctx.Err() == nil {
				logger.Warn("voice: music watcher stopped", "error", err.Error())
			}
		}()
	}

	wakeClient := wyoming.NewClient(cfg.WakeWordAddr, wyoming.WithTimeout(30*time.Second))
	sttClient := wyoming.NewClient(cfg.STTAddr,
		wyoming.WithTimeout(30*time.Second),
		wyoming.WithRefusalDeadline(300*time.Millisecond),
	)
	// VAD runs only for per-frame speech detection and falls back to RMS when
	// unavailable; keep its handshake/read timeout short so a slow or wedged
	// VAD service never outlasts the capture window.
	vadClient := wyoming.NewClient(cfg.STTAddr, wyoming.WithTimeout(500*time.Millisecond))
	wake := wyomingadapter.NewWake(wakeClient, cfg.WakeWords(), cfg.WakeThresholds, captureWire)
	stt := wyomingadapter.NewSTT(sttClient, wyoming.TranscribeOptions{
		Language: cfg.STTLanguage,
		Name:     cfg.STTModel,
	}, captureWire)
	vad := wyomingadapter.NewVAD(vadClient, captureWire)

	wakeCue, ok := earcon.Builtin("wake")
	if !ok {
		return errors.New("voice: missing wake earcon")
	}
	loop, err := bridge.NewLoop(bridge.LoopConfig{
		FrameBytes: cfg.FrameBytes,
		Endpoint: bridge.EndpointConfig{
			Rate:          captureFormat.Rate,
			VAD:           cfg.VAD,
			VADThreshold:  cfg.VADThreshold,
			Silence:       cfg.Silence,
			ThresholdDBFS: cfg.ThresholdDBFS,
			MinSpeech:     cfg.MinSpeech,
			MaxUtterance:  cfg.MaxUtterance,
		},
		Chime:       wakeCue,
		ChimeFormat: captureFormat,
		WakeWords:   cfg.WakeWords(),
	}, bridge.LoopDeps{
		Source:    audio.NewPulseSource(cfg.Parec, cfg.PulseSource, captureFormat),
		Wake:      wake,
		STT:       stt,
		VAD:       vad,
		Player:    sp,
		Responder: reply,
		Ducker:    ducker,
		Arbiter:   gate,
		Logger:    logger,
	})
	if err != nil {
		return err
	}

	var wg sync.WaitGroup
	wg.Add(1)
	errCh := make(chan error, 3)
	go func() {
		defer wg.Done()
		errCh <- mcp.Run(ctx)
	}()
	if busyServer != nil {
		wg.Add(1)
		go func() {
			defer wg.Done()
			errCh <- busyServer.Run(ctx)
		}()
		logger.Info("voice: busy status enabled", "addr", cfg.BusyAddr)
	}
	if cfg.MicEnabled {
		wg.Add(1)
		go func() {
			defer wg.Done()
			errCh <- loop.Run(ctx)
		}()
		logger.Info("voice: microphone loop starting", "wake_word", cfg.WakeWord)
	} else {
		logger.Info("voice: microphone disabled; MCP speaker only")
	}

	var firstErr error
	select {
	case <-ctx.Done():
	case err := <-errCh:
		if err != nil && ctx.Err() == nil {
			firstErr = err
			stop()
		}
	}
	stop()
	gate.Close()
	sp.Interrupt()

	// Give the loops a bounded chance to unwind. A bridge turn cancelled here
	// sends its targeted stop and retains the marker if that stop cannot be
	// confirmed; the next process retries it.
	done := make(chan struct{})
	go func() { wg.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		logger.Warn("voice: shutdown timed out")
	}
	if sink != nil {
		_ = sink.Stop(context.Background())
	}
	if ducker != nil {
		restoreCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		if err := ducker.Reset(restoreCtx); err != nil {
			logger.Warn("voice: final music restore", "error", err.Error())
		}
		cancel()
	}
	return firstErr
}

// hermesEngine adapts the concrete client to the bridge's narrow seams.
type hermesEngine struct{ client *hermes.Client }

func (e hermesEngine) StartTurn(ctx context.Context, text, idempotencyKey string) (bridge.Turn, error) {
	return e.client.StartTurn(ctx, text, idempotencyKey)
}

func ensureSession(ctx context.Context, client *hermes.Client, logger *slog.Logger) {
	delay := 500 * time.Millisecond
	for {
		err := client.EnsureSession(ctx)
		if err == nil {
			logger.Info("voice: session ready", "session", client.SessionID())
			return
		}
		if ctx.Err() != nil {
			return
		}
		logger.Warn("voice: session not ready", "session", client.SessionID(), "error", err.Error())
		timer := time.NewTimer(delay)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		if delay < 30*time.Second {
			delay *= 2
		}
	}
}

// reconcileOrphan stops only the recorded run and clears the marker only after
// the runtime confirms a terminal status or positively reports the run gone.
// An uncertain or foreign result keeps the marker for a later attempt.
func reconcileOrphan(ctx context.Context, client *hermes.Client, store *state.Store, record state.Record, logger *slog.Logger) {
	if parent := record.Parent(); parent != client.SessionID() {
		logger.Error("voice: orphan marker belongs to another session",
			"run_id", record.RunID, "recorded_session", parent, "session", client.SessionID())
		return
	}
	owner := hermes.RunOwnership{
		ParentSessionID:   client.SessionID(),
		AdmittedSessionID: record.Admitted(),
	}
	delay := 500 * time.Millisecond
	for {
		if err := client.EnsureSession(ctx); err != nil {
			if ctx.Err() != nil {
				return
			}
			logger.Warn("voice: orphan session not ready", "error", err.Error())
		} else {
			status, err := client.ReconcileRun(ctx, owner, record.RunID, 5*time.Second)
			switch {
			case errors.Is(err, hermes.ErrForeignRun):
				logger.Error("voice: orphan run belongs to another session", "run_id", record.RunID)
				return
			case err == nil && status.TerminalOrGone():
				if clearErr := store.ClearActiveRun(record.RunID); clearErr != nil {
					logger.Warn("voice: clear orphan marker", "error", clearErr.Error())
					return
				}
				logger.Info("voice: orphan run settled", "run_id", record.RunID, "state", status.Status)
				return
			case err != nil:
				logger.Warn("voice: orphan run not settled", "run_id", record.RunID, "error", err.Error())
			default:
				logger.Warn("voice: orphan run still active", "run_id", record.RunID, "state", status.Status)
			}
		}
		if ctx.Err() != nil {
			return
		}
		timer := time.NewTimer(delay)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		if delay < 10*time.Second {
			delay *= 2
		}
	}
}

// speakerAudio exposes the MCP tools through the same floor as voice replies.
type speakerAudio struct {
	speaker *speech.Speaker
	volume  volumeSink
	logger  *slog.Logger
}

func (a *speakerAudio) Speak(ctx context.Context, text string) error {
	started := time.Now()
	_, err := a.speaker.SayUnprompted(ctx, text)
	if err != nil {
		return err
	}
	a.logger.Info("voice: MCP speak", "text_chars", len(text), "duration_ms", time.Since(started).Milliseconds())
	return nil
}

func (a *speakerAudio) PlaySound(ctx context.Context, name string) error {
	pcm, ok := earcon.Builtin(name)
	if !ok {
		return fmt.Errorf("voice: unknown sound %q", name)
	}
	_, err := a.speaker.PlayCueUnprompted(ctx, pcm, captureFormat)
	return err
}

func (a *speakerAudio) SetVolume(ctx context.Context, percent int) error {
	return a.speaker.Exclusive(ctx, playback.Background, func(ctx context.Context) error {
		return a.volume.SetVolume(ctx, percent)
	})
}

func newLogger(level string) *slog.Logger {
	var lvl slog.Level
	switch strings.ToLower(strings.TrimSpace(level)) {
	case "debug":
		lvl = slog.LevelDebug
	case "warn", "warning":
		lvl = slog.LevelWarn
	case "error":
		lvl = slog.LevelError
	default:
		lvl = slog.LevelInfo
	}
	return slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: lvl}))
}
