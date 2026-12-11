package speech

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"strings"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/audio"
	"github.com/Jairik/clanka-bot/voice/internal/playback"
	"github.com/Jairik/clanka-bot/voice/internal/wyoming"
)

// Sink plays a PCM stream. Production uses audio.PulseSink or audio.NullSink;
// tests use a fake.
type Sink interface {
	Open(ctx context.Context, format audio.Format) (io.WriteCloser, error)
}

// Ducker lowers music for one audio unit and returns an idempotent restore.
type Ducker interface {
	Duck(ctx context.Context) (func(), error)
}

// Result reports what was played for one speak unit.
type Result struct {
	// StartedAt is when the unit took the speaker floor. It is the reference
	// for FirstAudio and for wake-to-first-audio timings.
	StartedAt time.Time
	// FirstAudio is when the sink accepted the first PCM chunk, measured from
	// StartedAt, not when the DAC emitted it. pacat and the host audio stack
	// add buffer latency.
	FirstAudio time.Duration
	AudioBytes int
	Chunks     int
	AudioTime  time.Duration
}

// Onset is the wall-clock time the sink accepted the first sample, or the
// floor-acquisition time when the unit produced no audio.
func (r Result) Onset() time.Time {
	if r.StartedAt.IsZero() {
		return time.Time{}
	}
	return r.StartedAt.Add(r.FirstAudio)
}

// Speaker turns text into Wyoming TTS audio and plays it through the shared
// arbiter. One instance serves streamed replies, cues and speaker-MCP calls.
// Each unit ducks music after it takes the floor, so a queued MCP call never
// holds the duck while it waits.
type Speaker struct {
	client *wyoming.Client
	sink   Sink
	gate   *playback.Arbiter
	ducker Ducker
	voice  wyoming.Voice
	rate   float64
	logger *slog.Logger
}

// New builds a Speaker. An empty voice uses the TTS service default. A rate of
// zero or less uses 1.0. A nil ducker skips music ducking.
func New(client *wyoming.Client, sink Sink, gate *playback.Arbiter, ducker Ducker, voice wyoming.Voice, rate float64, logger *slog.Logger) *Speaker {
	if rate <= 0 {
		rate = 1.0
	}
	if gate == nil {
		gate = playback.New()
	}
	if logger == nil {
		logger = slog.Default()
	}
	return &Speaker{client: client, sink: sink, gate: gate, ducker: ducker, voice: voice, rate: rate, logger: logger}
}

// Say speaks one reply sentence. It takes the floor immediately after the
// current unit, so a reply never waits behind background speech. Cancelling ctx
// stops both synthesis and the sink write, which is how a barge-in abandons
// playback.
func (s *Speaker) Say(ctx context.Context, text string) (Result, error) {
	return s.say(ctx, text, playback.Voice)
}

// SayUnprompted speaks one speaker-MCP line. It waits until the microphone
// capture phase ends, then takes the same floor as a reply unit. It does not
// wait for the whole reply: an inline Hermes tool call must be able to speak
// while the turn that issued it is still streaming.
func (s *Speaker) SayUnprompted(ctx context.Context, text string) (Result, error) {
	return s.say(ctx, text, playback.Background)
}

func (s *Speaker) say(ctx context.Context, text string, priority playback.Priority) (Result, error) {
	text = strings.TrimSpace(Clean(text))
	if text == "" {
		return Result{}, nil
	}
	playCtx, release, err := s.gate.Acquire(ctx, s.gate.NewOwner(), priority)
	if err != nil {
		return Result{}, err
	}
	defer release()

	restore := s.duck(playCtx)
	defer restore()

	stream, err := s.client.Synthesize(playCtx, text, s.voice, wyoming.WithRate(s.rate))
	if err != nil {
		return Result{}, err
	}
	defer stream.Close()

	format := audio.Format{Rate: stream.Format.Rate, Width: stream.Format.Width, Channels: stream.Format.Channels}
	writer, err := s.sink.Open(playCtx, format)
	if err != nil {
		return Result{}, err
	}

	result := Result{StartedAt: time.Now()}
	var playErr error
	for {
		chunk, err := stream.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			playErr = err
			break
		}
		n, err := writer.Write(chunk)
		if err != nil {
			playErr = err
			break
		}
		result.Chunks++
		result.AudioBytes += n
		if n > 0 && result.FirstAudio == 0 {
			result.FirstAudio = time.Since(result.StartedAt)
		}
	}
	if err := writer.Close(); playErr == nil {
		playErr = err
	}
	if bps := format.Rate * format.Width * format.Channels; bps > 0 {
		result.AudioTime = time.Duration(result.AudioBytes) * time.Second / time.Duration(bps)
	}
	if playErr != nil {
		if ctx.Err() != nil {
			s.logger.Info("speech interrupted", "text_chars", len(text), "audio_ms", result.AudioTime.Milliseconds())
		} else {
			s.logger.Warn("speech failed", "text_chars", len(text), "error", playErr.Error())
		}
		return result, fmt.Errorf("speech: %w", playErr)
	}
	s.logger.Info("speech",
		"text_chars", len(text),
		"chunks", result.Chunks,
		"audio_ms", result.AudioTime.Milliseconds(),
		"first_audio_ms", result.FirstAudio.Milliseconds())
	return result, nil
}

// PlayCue plays one complete PCM buffer (an earcon) after taking the floor.
func (s *Speaker) PlayCue(ctx context.Context, pcm []byte, format audio.Format) (Result, error) {
	return s.playCue(ctx, pcm, format, playback.Voice)
}

// PlayCueUnprompted plays an MCP-requested sound after the capture phase ends.
func (s *Speaker) PlayCueUnprompted(ctx context.Context, pcm []byte, format audio.Format) (Result, error) {
	return s.playCue(ctx, pcm, format, playback.Background)
}

func (s *Speaker) playCue(ctx context.Context, pcm []byte, format audio.Format, priority playback.Priority) (Result, error) {
	if len(pcm) == 0 {
		return Result{}, nil
	}
	playCtx, release, err := s.gate.Acquire(ctx, s.gate.NewOwner(), priority)
	if err != nil {
		return Result{}, err
	}
	defer release()

	restore := s.duck(playCtx)
	defer restore()

	writer, err := s.sink.Open(playCtx, format)
	if err != nil {
		return Result{}, err
	}
	result := Result{StartedAt: time.Now()}
	n, writeErr := writer.Write(pcm)
	if n > 0 {
		result.FirstAudio = time.Since(result.StartedAt)
		result.AudioBytes = n
		result.Chunks = 1
	}
	if err := writer.Close(); writeErr == nil {
		writeErr = err
	}
	if bps := format.Rate * format.Width * format.Channels; bps > 0 {
		result.AudioTime = time.Duration(result.AudioBytes) * time.Second / time.Duration(bps)
	}
	if writeErr != nil {
		if ctx.Err() != nil {
			return result, ctx.Err()
		}
		return result, fmt.Errorf("speech cue: %w", writeErr)
	}
	return result, nil
}

// Exclusive runs fn while holding the same speaker floor. It is used for
// set_volume, which must not change the sink level in the middle of a sentence.
func (s *Speaker) Exclusive(ctx context.Context, priority playback.Priority, fn func(context.Context) error) error {
	playCtx, release, err := s.gate.Acquire(ctx, s.gate.NewOwner(), priority)
	if err != nil {
		return err
	}
	defer release()
	return fn(playCtx)
}

// Interrupt cancels the active playback unit.
func (s *Speaker) Interrupt() {
	if s != nil {
		s.gate.Interrupt()
	}
}

// duck lowers music for the unit that already holds the floor.
func (s *Speaker) duck(ctx context.Context) func() {
	if s.ducker == nil {
		return func() {}
	}
	restore, err := s.ducker.Duck(ctx)
	if err != nil {
		s.logger.Warn("speech: duck", "error", err.Error())
	}
	if restore == nil {
		return func() {}
	}
	return restore
}
