package bridge

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"strings"
	"sync"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/audio"
	"github.com/Jairik/clanka-bot/voice/internal/playback"
	"github.com/Jairik/clanka-bot/voice/internal/speech"
	"github.com/Jairik/clanka-bot/voice/internal/wyoming"
)

// Detection is one wake word firing.
type Detection struct {
	Name string
}

// Source opens a continuous PCM stream from the microphone.
type Source interface {
	Open(ctx context.Context) (io.ReadCloser, error)
}

// WakeStream accepts mic audio and reports at most one detection. Detections is
// closed when the stream ends; Err then carries the reason, if any.
type WakeStream interface {
	Write(pcm []byte) error
	Detections() <-chan Detection
	Err() error
	Close() error
}

// WakeService opens a wake word detection stream.
type WakeService interface {
	Open(ctx context.Context) (WakeStream, error)
}

// STTStream accepts mic audio and returns the final transcript on Finish.
type STTStream interface {
	Write(pcm []byte) error
	Finish() (string, error)
	Close() error
	Refused() <-chan error
}

// STTService opens a speech-to-text stream.
type STTService interface {
	Open(ctx context.Context) (STTStream, error)
}

// VADService opens a per-utterance Silero VAD stream.
type VADService interface {
	Open(ctx context.Context) (VADSession, error)
}

// CuePlayer plays one complete PCM buffer, such as the wake earcon. The result
// carries the floor-acquisition time and the sink-write onset so wake-to-earcon
// can be logged without a latency gate.
type CuePlayer interface {
	PlayCue(ctx context.Context, pcm []byte, format audio.Format) (speech.Result, error)
}

// Responder answers one utterance. Cancelling the session context abandons the
// reply and must cancel its Hermes run through the bridge's targeted stop.
type Responder interface {
	Respond(ctx context.Context, req Request) error
}

// Ducker lowers playing music for one turn. The restore it returns must always
// run, including after a cancellation or a failure.
type Ducker interface {
	Duck(ctx context.Context) (restore func(), err error)
}

// LoopConfig is the voice loop's fixed settings.
type LoopConfig struct {
	// FrameBytes is the PCM frame size handed to the services. 1024 bytes is
	// 32 ms of 16 kHz mono PCM16.
	FrameBytes int
	Endpoint   EndpointConfig
	// Chime plays on wake detection; nil disables it.
	Chime       []byte
	ChimeFormat audio.Format
	WakeWord    string
}

// LoopDeps are the loop's collaborators, separated so tests fake the services
// without touching the mic.
type LoopDeps struct {
	Source    Source
	Wake      WakeService
	STT       STTService
	VAD       VADService
	Player    CuePlayer
	Responder Responder
	Ducker    Ducker
	Arbiter   *playback.Arbiter
	Logger    *slog.Logger
}

// Loop is the microphone state machine.
type Loop struct {
	cfg  LoopConfig
	deps LoopDeps
	// frames is the capture fan-out. Buffered so a model finalising does not
	// block Pulse.
	frames chan micFrame

	// replyMu guards pendingReply, the completion of a reply detached on
	// barge-in. The next turn waits for it only after its own microphone phase
	// has captured the replacement utterance, and Run waits for it at shutdown.
	replyMu      sync.Mutex
	pendingReply chan error
}

type micFrame struct {
	pcm []byte
	at  time.Time
}

// NewLoop validates the config and returns a loop.
func NewLoop(cfg LoopConfig, deps LoopDeps) (*Loop, error) {
	if cfg.FrameBytes <= 0 {
		return nil, errors.New("voice: frame size must be positive")
	}
	if deps.Source == nil || deps.Wake == nil || deps.STT == nil || deps.Responder == nil {
		return nil, errors.New("voice: source, wake, stt and responder are required")
	}
	if len(cfg.Chime) > 0 && deps.Player == nil {
		return nil, errors.New("voice: a player is required when a wake earcon is configured")
	}
	if deps.Logger == nil {
		deps.Logger = slog.Default()
	}
	if deps.Arbiter == nil {
		deps.Arbiter = playback.New()
	}
	return &Loop{cfg: cfg, deps: deps}, nil
}

// Run captures audio until ctx is cancelled. A capture or service failure is
// logged and retried; only cancellation ends the loop.
func (l *Loop) Run(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()

	l.frames = make(chan micFrame, 8)
	go l.capture(ctx, l.frames)
	// A barge-in detaches the stopped reply so capture can restart at once;
	// shutdown still waits for its targeted stop and terminal confirmation.
	defer l.waitPendingReply()

	for {
		if ctx.Err() != nil {
			return nil
		}
		if err := l.listen(ctx); err != nil {
			if ctx.Err() != nil {
				return nil
			}
			l.deps.Logger.Error("voice: session", "error", err.Error())
			if !sleep(ctx, 500*time.Millisecond) {
				return nil
			}
		}
	}
}

// listen waits for one wake word, runs its turn, and repeats. A barge-in wake
// starts the next turn immediately: the interrupting wake is also the request.
func (l *Loop) listen(ctx context.Context) error {
	pending := ""
	haveTurn := false
	for {
		if !haveTurn {
			name, detected, err := l.waitForWake(ctx)
			if err != nil {
				return err
			}
			if !detected {
				continue
			}
			pending = name
			haveTurn = true
		}
		bargeIn, name, err := l.session(ctx, pending)
		if err != nil {
			return err
		}
		if bargeIn {
			pending = name
			haveTurn = true
			continue
		}
		pending = ""
		haveTurn = false
	}
}

// waitForWake feeds mic frames to the wake word service until `clanker` fires.
func (l *Loop) waitForWake(ctx context.Context) (string, bool, error) {
	for {
		wake, err := l.deps.Wake.Open(ctx)
		if err != nil {
			return "", false, err
		}
		name, fired, err := l.readWake(ctx, wake)
		_ = wake.Close()
		if err != nil {
			return "", false, err
		}
		if !fired {
			continue
		}
		if l.cfg.WakeWord != "" && name != l.cfg.WakeWord {
			l.deps.Logger.Warn("voice: wake ignored", "model", name)
			continue
		}
		l.deps.Logger.Info("voice: wake", "model", name)
		return name, true, nil
	}
}

func (l *Loop) readWake(ctx context.Context, wake WakeStream) (string, bool, error) {
	detections := wake.Detections()
	for {
		select {
		case <-ctx.Done():
			return "", false, ctx.Err()
		case fr := <-l.frames:
			if err := wake.Write(fr.pcm); err != nil {
				return "", false, err
			}
		case detection, ok := <-detections:
			if !ok {
				if err := wake.Err(); err != nil {
					return "", false, err
				}
				return "", false, nil
			}
			return detection.Name, true, nil
		}
	}
}

// session records one request: earcon, listen with endpointing, transcribe,
// then stream the Hermes reply. wakeWord is the model that started the turn.
// It reports whether a wake word interrupted the reply and, when it did, that
// model's name so the caller starts a fresh turn without another wake.
func (l *Loop) session(ctx context.Context, wakeWord string) (bool, string, error) {
	wakeAt := time.Now()

	sessCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	// Take the capture hold before the duck. /busy must report "listening" as
	// soon as the wake fires; a pactl call can block for up to its timeout and
	// must not leave the status idle in the gap.
	// Background speaker calls are excluded only while the microphone is
	// capturing. The hold is released before the reply so an inline Hermes
	// speaker tool call can take the same floor between reply units.
	endCapture := l.deps.Arbiter.BeginCapture()
	captureHeld := true
	defer func() {
		if captureHeld {
			endCapture()
		}
	}()

	// Music stays ducked for the whole turn. The restore is deferred so a
	// normal completion, a failure and a barge-in all put the music back.
	if l.deps.Ducker != nil {
		restore, err := l.deps.Ducker.Duck(sessCtx)
		if err != nil {
			l.deps.Logger.Warn("voice: music duck", "error", err.Error())
		}
		if restore != nil {
			defer restore()
		}
	}

	// A wake takes the floor: cut any unprompted speaker-MCP line or a stale
	// cue before the earcon so the user hears the acknowledgement immediately.
	if interrupter, ok := l.deps.Player.(interface{ Interrupt() }); ok {
		interrupter.Interrupt()
	}
	// The earcon plays before capture so its tail is not transcribed. It also
	// gives the user an immediate acknowledgement that the wake fired.
	if len(l.cfg.Chime) > 0 && l.deps.Player != nil {
		cueCtx, cueCancel := context.WithTimeout(sessCtx, 3*time.Second)
		result, err := l.deps.Player.PlayCue(cueCtx, l.cfg.Chime, l.cfg.ChimeFormat)
		cueCancel()
		if err != nil && ctx.Err() == nil {
			l.deps.Logger.Warn("voice: wake earcon", "error", err.Error())
		}
		if onset := result.Onset(); !onset.IsZero() {
			l.deps.Logger.Info("voice: wake to earcon", "wake_to_earcon_ms", onset.Sub(wakeAt).Milliseconds())
		}
	} else {
		l.deps.Logger.Info("voice: wake to earcon", "wake_to_earcon_ms", time.Since(wakeAt).Milliseconds())
	}

	stt, err := l.deps.STT.Open(sessCtx)
	if err != nil {
		if errors.Is(err, wyoming.ErrBusy) {
			l.deps.Logger.Warn("voice: speech recognition busy")
			return false, "", nil
		}
		return false, "", err
	}
	defer stt.Close()

	var detector FrameDetector
	if l.cfg.Endpoint.VAD && l.deps.VAD != nil {
		vadSess, vadErr := l.deps.VAD.Open(sessCtx)
		if vadErr != nil {
			l.deps.Logger.Warn("voice: vad unavailable, falling back to rms", "error", vadErr.Error())
		} else {
			defer vadSess.Close()
			detector = NewVADDetector(vadSess, l.cfg.Endpoint.VADThreshold)
		}
	}
	endpointer, err := NewEndpointerWithDetector(l.cfg.Endpoint, detector, func(vadErr error) {
		l.deps.Logger.Warn("voice: vad error mid-utterance, falling back to rms", "error", vadErr.Error())
	})
	if err != nil {
		return false, "", err
	}

	// Drop frames captured during the earcon. The sink's Close drains before
	// returning, so after it returns the room tail is still arriving; the
	// capture time check plus a short guard keeps the earcon out of STT.
	captureAfter := time.Now().Add(120 * time.Millisecond)
	prerollMax := PrerollFrameCount(l.cfg.FrameBytes, l.cfg.Endpoint.Rate)
	var preroll [][]byte
	sttStarted := false
	for ended := false; !ended; {
		select {
		case <-ctx.Done():
			return false, "", ctx.Err()
		case fr := <-l.frames:
			if fr.at.Before(captureAfter) {
				continue
			}
			ended = endpointer.Add(fr.pcm)
			if sttStarted {
				if err := stt.Write(fr.pcm); err != nil {
					return false, "", err
				}
				continue
			}
			preroll = append(preroll, append([]byte(nil), fr.pcm...))
			if endpointer.SpeechHeard() {
				for _, p := range preroll {
					if err := stt.Write(p); err != nil {
						return false, "", err
					}
				}
				preroll = nil
				sttStarted = true
			} else if len(preroll) > prerollMax {
				preroll = preroll[1:]
			}
		case err := <-stt.Refused():
			if errors.Is(err, wyoming.ErrBusy) {
				l.deps.Logger.Warn("voice: speech recognition busy")
				return false, "", nil
			}
			return false, "", err
		}
	}

	if !endpointer.SpeechHeard() {
		l.deps.Logger.Info("voice: no speech", "wake_word", wakeWord)
		return false, "", nil
	}
	transcript, err := stt.Finish()
	if err != nil {
		if errors.Is(err, wyoming.ErrBusy) {
			l.deps.Logger.Warn("voice: speech recognition busy")
			return false, "", nil
		}
		return false, "", err
	}
	transcript = strings.TrimSpace(transcript)
	if transcript == "" {
		l.deps.Logger.Info("voice: no speech", "wake_word", wakeWord)
		return false, "", nil
	}
	l.deps.Logger.Info("voice: transcript", "wake_word", wakeWord, "text_chars", len(transcript))

	// The microphone phase is over. Release it before admission and playback
	// so an inline speaker call from the Hermes turn is not blocked by the
	// turn that issued it.
	endCapture()
	captureHeld = false

	// A barge-in during the previous reply detached its Hermes stop. The
	// replacement utterance is already captured above, so serialise the two
	// turns here: the previous run must finish its stop confirmation before a
	// new run takes ownership of the one marker slot.
	if !l.awaitPendingReply(ctx) {
		return false, "", ctx.Err()
	}

	// Wake detection stays live while the reply plays so the user can cut in.
	watch, detections := l.watch(sessCtx)
	defer func() {
		if watch != nil {
			_ = watch.Close()
		}
	}()

	done := make(chan error, 1)
	go func() {
		done <- l.deps.Responder.Respond(sessCtx, Request{Transcript: transcript, WakeAt: wakeAt})
	}()
	for {
		select {
		case <-ctx.Done():
			cancel()
			<-done
			return false, "", ctx.Err()
		case err := <-done:
			if err != nil && sessCtx.Err() == nil {
				return false, "", err
			}
			return false, "", nil
		case fr := <-l.frames:
			if watch == nil {
				continue
			}
			if err := watch.Write(fr.pcm); err != nil {
				l.deps.Logger.Warn("voice: barge-in watch", "error", err.Error())
				_ = watch.Close()
				watch, detections = nil, nil
			}
		case detection, ok := <-detections:
			if !ok {
				watch, detections = nil, nil
				continue
			}
			if l.cfg.WakeWord != "" && detection.Name != l.cfg.WakeWord {
				l.deps.Logger.Warn("voice: detection ignored", "model", detection.Name)
				_ = watch.Close()
				watch, detections = l.watch(sessCtx)
				continue
			}
			l.deps.Logger.Info("voice: barge-in", "model", detection.Name)
			cancel()
			// Cut playback at once. The reply's targeted stop and terminal
			// confirmation run in the detached goroutine; waiting here would
			// leave the microphone unconsumed and drop the replacement
			// utterance.
			if interrupter, ok := l.deps.Player.(interface{ Interrupt() }); ok {
				interrupter.Interrupt()
			}
			l.detachReply(done)
			return true, detection.Name, nil
		}
	}
}

// detachReply records a reply whose completion must be joined before the next
// admission rather than on the barge-in path.
func (l *Loop) detachReply(done chan error) {
	l.replyMu.Lock()
	l.pendingReply = done
	l.replyMu.Unlock()
}

func (l *Loop) takePendingReply() chan error {
	l.replyMu.Lock()
	defer l.replyMu.Unlock()
	done := l.pendingReply
	l.pendingReply = nil
	return done
}

// awaitPendingReply waits for a detached reply, putting it back when the loop
// is shutting down so Run still joins it.
func (l *Loop) awaitPendingReply(ctx context.Context) bool {
	done := l.takePendingReply()
	if done == nil {
		return true
	}
	select {
	case err := <-done:
		if err != nil && !errors.Is(err, context.Canceled) {
			l.deps.Logger.Warn("voice: previous reply", "error", err.Error())
		}
		return true
	case <-ctx.Done():
		l.detachReply(done)
		return false
	}
}

// waitPendingReply joins a reply detached by barge-in. It is the shutdown
// barrier for that reply's targeted stop and terminal confirmation.
func (l *Loop) waitPendingReply() {
	done := l.takePendingReply()
	if done == nil {
		return
	}
	if err := <-done; err != nil && !errors.Is(err, context.Canceled) {
		l.deps.Logger.Warn("voice: previous reply", "error", err.Error())
	}
}

func (l *Loop) watch(ctx context.Context) (WakeStream, <-chan Detection) {
	wake, err := l.deps.Wake.Open(ctx)
	if err != nil {
		l.deps.Logger.Warn("voice: barge-in watch unavailable", "error", err.Error())
		return nil, nil
	}
	return wake, wake.Detections()
}

func (l *Loop) capture(ctx context.Context, frames chan<- micFrame) {
	for {
		err := l.captureOnce(ctx, frames)
		if ctx.Err() != nil {
			return
		}
		l.deps.Logger.Error("voice: capture", "error", err.Error())
		if !sleep(ctx, time.Second) {
			return
		}
	}
}

func (l *Loop) captureOnce(ctx context.Context, frames chan<- micFrame) error {
	reader, err := l.deps.Source.Open(ctx)
	if err != nil {
		return err
	}
	defer reader.Close()
	pcm := make([]byte, l.cfg.FrameBytes)
	for {
		if _, err := io.ReadFull(reader, pcm); err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return fmt.Errorf("voice: capture: %w", err)
		}
		select {
		case frames <- micFrame{pcm: pcm, at: time.Now()}:
			pcm = make([]byte, l.cfg.FrameBytes)
		default:
			// Consumer is busy; drop this frame.
		}
	}
}

// PrerollFrameCount is the fixed number of captured frames held before speech
// is heard. At 1024 bytes and 16 kHz the bound is 16 frames, about 512 ms.
func PrerollFrameCount(frameBytes, rate int) int {
	if rate <= 0 || frameBytes < 2 {
		return 0
	}
	frameDur := float64(frameBytes/2) / float64(rate)
	const target = 0.5
	n := int(math.Ceil(target / frameDur))
	if n < 1 {
		n = 1
	}
	return n
}

func sleep(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}
