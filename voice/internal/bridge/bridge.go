// Package bridge joins one transcribed request to one Hermes streaming run and
// speaks completed sentences as they arrive. It never sends transcript history:
// the configured session id makes Hermes load the durable transcript, so a
// browser continuation and a voice turn share one record without replay.
//
// Run ownership is explicit. The bridge reconciles any marker left by a
// previous process before admitting a new run, persists the admitted run id,
// and clears the marker only after a terminal status or a positively identified
// gone run. A failed, cancelled or uncertain turn never flushes its text tail
// into TTS.
package bridge

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"strings"
	"sync/atomic"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/hermes"
	"github.com/Jairik/clanka-bot/voice/internal/speech"
	"github.com/Jairik/clanka-bot/voice/internal/state"
)

// Turn is the part of a Hermes run the bridge consumes. *hermes.Turn satisfies
// it; tests supply a scripted fake.
type Turn interface {
	RunID() string
	// SessionID is the live session the run was admitted into (a compression
	// child after a rotation). ParentSessionID is the configured transcript.
	SessionID() string
	ParentSessionID() string
	Next() (hermes.Event, error)
	Err() error
	Status() string
	Terminal() bool
	CancelAndWait(ctx context.Context) error
	Confirm(ctx context.Context) (hermes.RunStatus, error)
	Close() error
}

// Engine admits one streaming run in the configured session.
type Engine interface {
	StartTurn(ctx context.Context, text, idempotencyKey string) (Turn, error)
}

// Reconciler settles a run recorded by a previous process. It must not stop a
// run that belongs to another transcript.
type Reconciler interface {
	ReconcileRun(ctx context.Context, owner hermes.RunOwnership, runID string, timeout time.Duration) (hermes.RunStatus, error)
}

// Marker persists the one run this process owns. It contains no prompt text.
type Marker interface {
	ActiveRun() (state.Record, bool, error)
	SetActiveRun(record state.Record) error
	ClearActiveRun(runID string) error
}

// Speaker is the one shared speech owner.
type Speaker interface {
	Say(ctx context.Context, text string) (speech.Result, error)
}

// Request is one transcribed voice request.
type Request struct {
	Transcript string
	// WakeAt is when the wake word fired. It feeds the timing log only; there
	// is no latency budget gate.
	WakeAt time.Time
}

// Options are the bridge's collaborators and bounds.
type Options struct {
	Engine     Engine
	Speaker    Speaker
	Marker     Marker
	SessionID  string
	Reconciler Reconciler
	Logger     *slog.Logger
	// ReconcileTimeout bounds a pre-admission orphan reconciliation.
	ReconcileTimeout time.Duration
	// SentenceBuffer bounds how far the SSE reader may run ahead of TTS. When
	// the buffer fills, the reader waits; it never grows without bound.
	SentenceBuffer int
}

// Bridge streams Hermes replies into TTS.
type Bridge struct {
	engine     Engine
	speaker    Speaker
	marker     Marker
	reconciler Reconciler
	sessionID  string
	logger     *slog.Logger

	reconcileTimeout time.Duration
	sentenceBuffer   int
	// active counts in-flight reply turns. The deploy watcher reads it through
	// Active so a busy status never depends on speech already having started.
	active atomic.Int32
}

const defaultSentenceBuffer = 8

// New builds a bridge.
func New(opts Options) (*Bridge, error) {
	if opts.Engine == nil || opts.Speaker == nil {
		return nil, errors.New("bridge: engine and speaker are required")
	}
	if opts.Marker != nil && strings.TrimSpace(opts.SessionID) == "" {
		return nil, errors.New("bridge: session id is required when run ownership is persisted")
	}
	if opts.Marker != nil && opts.Reconciler == nil {
		return nil, errors.New("bridge: reconciler is required when run ownership is persisted")
	}
	if opts.Logger == nil {
		opts.Logger = slog.Default()
	}
	if opts.ReconcileTimeout <= 0 {
		opts.ReconcileTimeout = 5 * time.Second
	}
	if opts.SentenceBuffer <= 0 {
		opts.SentenceBuffer = defaultSentenceBuffer
	}
	return &Bridge{
		engine:           opts.Engine,
		speaker:          opts.Speaker,
		marker:           opts.Marker,
		reconciler:       opts.Reconciler,
		sessionID:        opts.SessionID,
		logger:           opts.Logger,
		reconcileTimeout: opts.ReconcileTimeout,
		sentenceBuffer:   opts.SentenceBuffer,
	}, nil
}

type readOutcome struct {
	status   string
	terminal bool
	err      error
}

type speakOutcome struct {
	err        error
	firstAudio time.Time
	units      int
}

// Respond speaks one turn. Only assistant text deltas reach TTS: commentary,
// tool events, progress and error frames are never spoken. Complete sentences
// stream while the run is open; the remaining tail is flushed only after the
// run reports a successful completion.
func (b *Bridge) Respond(ctx context.Context, req Request) error {
	transcript := strings.TrimSpace(req.Transcript)
	if transcript == "" {
		return nil
	}
	b.active.Add(1)
	defer b.active.Add(-1)
	started := time.Now()

	if err := b.reconcilePending(ctx); err != nil {
		return fmt.Errorf("bridge: pending run: %w", err)
	}
	key, err := state.NewID()
	if err != nil {
		return fmt.Errorf("bridge: admission key: %w", err)
	}
	turn, err := b.engine.StartTurn(ctx, transcript, "voice-"+key)
	if err != nil {
		return fmt.Errorf("bridge: start turn: %w", err)
	}
	defer turn.Close()

	runID := turn.RunID()
	if b.marker != nil {
		record := state.Record{RunID: runID, SessionID: b.sessionID}
		// Persist the live session Hermes admitted the run into. A compression
		// rotation makes it a child of the configured transcript, so keep the
		// configured parent for the restart ownership check.
		if admitted := strings.TrimSpace(turn.SessionID()); admitted != "" && admitted != b.sessionID {
			record.SessionID = admitted
			record.ParentSessionID = b.sessionID
		}
		if err := b.marker.SetActiveRun(record); err != nil {
			// The run is live but cannot be recovered after a crash. Stop it
			// now rather than leave an unowned run behind.
			if stopErr := turn.CancelAndWait(ctx); stopErr != nil {
				b.logger.Warn("voice: unowned run could not be stopped", "run_id", runID, "error", stopErr.Error())
			}
			return fmt.Errorf("bridge: persist run ownership: %w", err)
		}
	}

	// The admission intentionally ignored caller cancellation so it could
	// learn the run id. A barge-in that fired during admission is handled here.
	if err := ctx.Err(); err != nil {
		b.cancelAndClear(turn, "barge-in during admission")
		return err
	}

	workCtx, workCancel := context.WithCancel(ctx)
	defer workCancel()
	chunks := make(chan string, b.sentenceBuffer)
	readCh := make(chan readOutcome, 1)
	speakCh := make(chan speakOutcome, 1)
	go func() {
		readCh <- b.readTurn(workCtx, turn, chunks)
	}()
	go func() {
		speakCh <- b.speakChunks(workCtx, chunks)
	}()

	var read readOutcome
	var spoke speakOutcome
	readDone := false
	speakDone := false
	for !readDone || !speakDone {
		select {
		case <-ctx.Done():
			workCancel()
			_ = turn.Close()
			if !readDone {
				read = <-readCh
				readDone = true
			}
			if !speakDone {
				spoke = <-speakCh
				speakDone = true
			}
		case read = <-readCh:
			readDone = true
			if read.err != nil || !read.terminal || read.status != "completed" {
				workCancel()
				_ = turn.Close()
			}
		case spoke = <-speakCh:
			speakDone = true
			if spoke.err != nil {
				workCancel()
				_ = turn.Close()
			}
		}
	}

	if ctx.Err() != nil {
		b.cancelAndClear(turn, "barge-in")
		return ctx.Err()
	}
	// A reader-side failure cancels the speaker too, so a context.Canceled
	// from TTS is not a second failure. A non-canceled playback error is the
	// cause and takes precedence.
	if spoke.err != nil && !errors.Is(spoke.err, context.Canceled) {
		b.cancelAndClear(turn, "playback failed")
		return fmt.Errorf("bridge: speak: %w", spoke.err)
	}

	switch {
	case read.terminal && read.status == "completed":
		b.clear(runID)
		b.logReply(started, req.WakeAt, turn.RunID(), spoke.firstAudio)
		return nil
	case read.terminal && read.status == "failed":
		b.clear(runID)
		if err := turn.Err(); err != nil {
			return err
		}
		if read.err != nil {
			return read.err
		}
		return errors.New("bridge: Hermes run failed")
	case read.terminal && (read.status == "cancelled" || read.status == "interrupted"):
		b.clear(runID)
		b.logger.Info("voice: Hermes run cancelled", "run_id", runID)
		return context.Canceled
	case read.err != nil:
		b.cancelAndClear(turn, "turn failed")
		return fmt.Errorf("bridge: read turn: %w", read.err)
	default:
		b.cancelAndClear(turn, "turn ended without a terminal event")
		return errors.New("bridge: run ended without a terminal event")
	}
}

// Active reports whether a non-empty voice reply turn is in flight.
func (b *Bridge) Active() bool {
	return b.active.Load() > 0
}

// reconcilePending settles a marker left by an earlier process before a new
// admission. An unresolved marker blocks admission instead of being overwritten,
// so ownership is never lost silently.
func (b *Bridge) reconcilePending(ctx context.Context) error {
	if b.marker == nil {
		return nil
	}
	record, ok, err := b.marker.ActiveRun()
	if err != nil {
		return err
	}
	if !ok {
		return nil
	}
	if record.SessionID == "" {
		return fmt.Errorf("recorded run %s has no session identity", record.RunID)
	}
	parent := record.Parent()
	if parent != b.sessionID {
		return fmt.Errorf("recorded run belongs to session %q, not %q", parent, b.sessionID)
	}
	reconcileCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), b.reconcileTimeout)
	defer cancel()
	status, err := b.reconciler.ReconcileRun(reconcileCtx, hermes.RunOwnership{
		ParentSessionID:   b.sessionID,
		AdmittedSessionID: record.Admitted(),
	}, record.RunID, b.reconcileTimeout)
	if err != nil {
		return fmt.Errorf("reconcile run %s: %w", record.RunID, err)
	}
	if !status.TerminalOrGone() {
		return fmt.Errorf("run %s did not settle", record.RunID)
	}
	if err := b.marker.ClearActiveRun(record.RunID); err != nil {
		return err
	}
	b.logger.Info("voice: previous run settled", "run_id", record.RunID, "state", status.Status)
	return nil
}

// readTurn consumes the run's event stream and emits complete sentences. It
// closes chunks when done. A stream that ends without a terminal event is
// confirmed through GET /v1/runs/{id}; the tail is flushed only if that
// confirmation reports success.
func (b *Bridge) readTurn(ctx context.Context, turn Turn, chunks chan<- string) readOutcome {
	defer close(chunks)
	cleaner := speech.NewCleaner()
	chunker := speech.NewChunker()
	spokeAny := false
	fallback := ""
	var streamErr error

	send := func(chunk string) bool {
		if strings.TrimSpace(chunk) == "" {
			return true
		}
		select {
		case chunks <- chunk:
			spokeAny = true
			return true
		case <-ctx.Done():
			return false
		}
	}
	flush := func() bool {
		text := cleaner.Flush()
		for _, chunk := range chunker.Write(text) {
			if !send(chunk) {
				return false
			}
		}
		if tail := chunker.Flush(); tail != "" {
			if !send(tail) {
				return false
			}
		}
		if !spokeAny && fallback != "" {
			return send(speech.Clean(fallback))
		}
		return true
	}

	for {
		if err := ctx.Err(); err != nil {
			return readOutcome{err: err}
		}
		event, err := turn.Next()
		if err != nil {
			if ctx.Err() != nil {
				return readOutcome{err: ctx.Err()}
			}
			if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
				// The stream closed without a terminal frame. Confirm through
				// the status endpoint before speaking any tail.
				status, confirmErr := turn.Confirm(ctx)
				if confirmErr != nil {
					if streamErr != nil {
						return readOutcome{err: streamErr}
					}
					return readOutcome{err: fmt.Errorf("stream ended before a terminal event: %w", confirmErr)}
				}
				if status.Status == "completed" {
					// The stream can close before any delta arrives (a buffered
					// replay miss or an early proxy close). The terminal status
					// still carries the reply text; speak it instead of flushing
					// an empty chunker and returning without speech.
					if !spokeAny && fallback == "" && strings.TrimSpace(status.Output) != "" {
						fallback = status.Output
					}
					if !flush() {
						return readOutcome{err: ctx.Err()}
					}
					return readOutcome{status: "completed", terminal: true}
				}
				if status.Terminal() {
					return readOutcome{status: status.Status, terminal: true}
				}
				return readOutcome{err: fmt.Errorf("run %s has no terminal status", turn.RunID())}
			}
			return readOutcome{err: err}
		}
		switch event.Name {
		case "message.delta", "assistant.delta":
			raw := event.String("delta")
			if raw == "" {
				continue
			}
			cleaned := cleaner.Write(raw)
			// The cleaner deliberately drops trailing whitespace. A delta that
			// ended with a space is proof that a trailing full stop ended a
			// sentence, so keep one boundary character for the chunker and let
			// TTS start before the next model event arrives.
			if cleaned != "" && isSpace(raw[len(raw)-1]) {
				cleaned += " "
			}
			for _, chunk := range chunker.Write(cleaned) {
				if !send(chunk) {
					return readOutcome{err: ctx.Err()}
				}
			}
		case "assistant.completed", "message.completed":
			if content := event.String("content"); content != "" {
				fallback = content
			}
		case "run.completed":
			if !spokeAny && fallback == "" {
				fallback = event.String("output")
			}
			if !flush() {
				return readOutcome{err: ctx.Err()}
			}
			if turn.Err() != nil {
				return readOutcome{err: turn.Err()}
			}
			return readOutcome{status: "completed", terminal: true}
		case "run.failed":
			return readOutcome{status: "failed", terminal: true, err: turn.Err()}
		case "run.cancelled", "run.interrupted":
			return readOutcome{status: strings.TrimPrefix(event.Name, "run."), terminal: true, err: context.Canceled}
		case "replay.truncated":
			return readOutcome{err: errors.New("bridge: Hermes event replay was truncated")}
		case "error":
			if streamErr == nil {
				streamErr = turn.Err()
				if streamErr == nil {
					streamErr = errors.New("bridge: Hermes stream error")
				}
			}
			// Keep reading for the terminal frame; failure text never reaches TTS.
		}
	}
}

// speakChunks drains complete sentences sequentially on the shared floor. A
// fatal playback error returns immediately; the caller cancels the reader and
// stops the Hermes run.
func (b *Bridge) speakChunks(ctx context.Context, chunks <-chan string) speakOutcome {
	out := speakOutcome{}
	for chunk := range chunks {
		result, err := b.speaker.Say(ctx, chunk)
		if err != nil {
			out.err = err
			return out
		}
		out.units++
		if out.firstAudio.IsZero() && !result.StartedAt.IsZero() {
			out.firstAudio = result.Onset()
		}
	}
	return out
}

// cancelAndClear sends the targeted stop and clears the marker only after a
// terminal or gone confirmation. An uncertain stop leaves the marker in place so
// a restart can retry it.
func (b *Bridge) cancelAndClear(turn Turn, reason string) {
	if err := turn.CancelAndWait(context.Background()); err != nil {
		b.logger.Warn("voice: targeted Hermes stop unconfirmed",
			"run_id", turn.RunID(), "reason", reason, "error", err.Error())
		return
	}
	b.clear(turn.RunID())
}

// clear removes the marker for runID only; a newer run's marker is untouched.
func (b *Bridge) clear(runID string) {
	if b.marker == nil {
		return
	}
	if err := b.marker.ClearActiveRun(runID); err != nil {
		b.logger.Warn("voice: clear run marker", "run_id", runID, "error", err.Error())
	}
}

func (b *Bridge) logReply(started time.Time, wakeAt time.Time, runID string, firstAudio time.Time) {
	attrs := []any{
		"run_id", runID,
		"reply_ms", time.Since(started).Milliseconds(),
	}
	if !wakeAt.IsZero() {
		attrs = append(attrs, "wake_to_reply_ms", time.Since(wakeAt).Milliseconds())
		if !firstAudio.IsZero() {
			attrs = append(attrs, "wake_to_first_audio_ms", firstAudio.Sub(wakeAt).Milliseconds())
		}
	}
	b.logger.Info("voice: reply", attrs...)
}

func isSpace(b byte) bool {
	return b == ' ' || b == '\t' || b == '\n' || b == '\r'
}
