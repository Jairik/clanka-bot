// Package music lowers and restores the music receiver's stream locally.
// The voice bridge holds a duck while it replies, so Soloist's Pulse stream is
// lowered without a Web API call. Ducking is a refcounted hold: overlapping
// holders restore only when the last one releases. The Hermes core can start
// Spotify through its plugin, but it never controls Pulse.
package music

import (
	"context"
	"log/slog"
	"sync"
	"time"
)

const (
	// DefaultDuckPercent is the stream level while ducked. It is a starting
	// value that has not been tuned on the Pi's speaker; #70's spike or live
	// listening should confirm or replace it.
	DefaultDuckPercent = 25
	// normalPercent is the stream level when not ducked. Spotify's own volume
	// (Web API / Connect) is separate from the Pulse stream volume, so the
	// stream always returns to full and the user's Spotify level stays theirs.
	normalPercent = 100
	// pactlTimeout bounds each Duck or restore, so a hung pactl cannot stall
	// the wake path or a Ring.
	pactlTimeout = time.Second

	// defaultRestoreRetry is the first delay before a failed final restore is
	// retried in the background, and restoreRetryMax caps the backoff.
	defaultRestoreRetry = 2 * time.Second
	restoreRetryMax     = 30 * time.Second
	// restoreRetryAttempts bounds the background retries. A later Pulse event
	// or a new turn still gets its own chance once the bound is spent.
	restoreRetryAttempts = 8
)

// Streams sets the Pulse volume of every music stream. The real implementation
// is PulseStreams; tests supply a fake.
type Streams interface {
	SetPercent(ctx context.Context, percent int) error
}

// PulseEvents streams local Pulse change notifications. The real
// implementation is PulseStreams; tests supply a channel-backed fake. It is a
// seam, not a Spotify client: nothing outside the voice bridge is involved.
type PulseEvents interface {
	// Watch calls onNewInput for each new sink-input until ctx is done.
	// A returned error is logged and the bridge keeps running.
	Watch(ctx context.Context, onNewInput func()) error
}

// Ducker is a refcounted local duck. It satisfies the voice loop's Ducker
// seam, so one instance serves every held reply. A nil Ducker is a no-op, so a
// setup without music spawns no pactl at all.
type Ducker struct {
	streams Streams
	percent int
	logger  *slog.Logger

	// life is cancelled by Close, which also ends a background restore retry.
	life   context.Context
	cancel context.CancelFunc
	// retryInterval and retryAttempts configure the background restore retry;
	// tests shorten them. They are only read when a retry is scheduled.
	retryInterval time.Duration
	retryAttempts int

	mu    sync.Mutex // guards depth, restorePending, closed and the retry
	depth int
	// restorePending records a final release whose restore failed. The next
	// Pulse event retries it, and a bounded background retry retries it
	// without one, so a transient pactl failure cannot leave music stuck at the
	// ducked level while the stream stays open. A new holder clears it: its
	// duck supersedes the pending restore.
	restorePending bool
	closed         bool
	// retryStop closes to end the active background retry; retryDone closes
	// when that goroutine has exited. At most one retry runs at a time.
	retryStop chan struct{}
	retryDone chan struct{}

	// opMu serializes the pactl work. Each run applies the level the depth
	// implies when it gets the lock, so a restore and a new duck can never
	// land out of order. applied is the last level set; -1 means unknown.
	opMu    sync.Mutex
	applied int
}

// NewDucker builds a Ducker. A percent outside 0..99 uses DefaultDuckPercent.
func NewDucker(streams Streams, duckPercent int, logger *slog.Logger) *Ducker {
	if duckPercent < 0 || duckPercent >= normalPercent {
		duckPercent = DefaultDuckPercent
	}
	if logger == nil {
		logger = slog.Default()
	}
	life, cancel := context.WithCancel(context.Background())
	return &Ducker{
		streams:       streams,
		percent:       duckPercent,
		logger:        logger,
		life:          life,
		cancel:        cancel,
		retryInterval: defaultRestoreRetry,
		retryAttempts: restoreRetryAttempts,
		applied:       -1,
	}
}

// Close stops a pending background restore retry and waits for it to exit.
// The final level is still the caller's job (the bridge calls Reset); a nil
// Ducker is a no-op.
func (d *Ducker) Close() {
	if d == nil {
		return
	}
	d.mu.Lock()
	if d.closed {
		d.mu.Unlock()
		return
	}
	d.closed = true
	stop, done := d.retryStop, d.retryDone
	d.retryStop, d.retryDone = nil, nil
	d.mu.Unlock()
	if d.cancel != nil {
		d.cancel()
	}
	if stop != nil {
		close(stop)
	}
	if done != nil {
		<-done
	}
}

// Duck lowers the music and returns an idempotent restore. The restore is
// always non-nil, even on error, so callers can defer it unconditionally.
// Only the first holder lowers the stream and only the last restores it.
func (d *Ducker) Duck(ctx context.Context) (func(), error) {
	if d == nil || d.streams == nil {
		return func() {}, nil
	}
	d.mu.Lock()
	d.depth++
	d.restorePending = false
	d.stopRestoreRetryLocked()
	d.mu.Unlock()

	err := d.apply(ctx, false)
	var once sync.Once
	return func() { once.Do(d.release) }, err
}

// Reapply lowers the music when a new sink-input appears while a reply holds
// the duck. It ignores the applied cache, but it does nothing when no holder is
// active: a Pulse event that arrives after the last release must not touch the
// user's stream level at all. Reading the depth under opMu is what makes the
// late event race-safe through release: a reapply ordered after the restore
// sees depth 0, and a reapply ordered before it is followed by the restore.
// A nil Ducker or one with no streams is a no-op.
func (d *Ducker) Reapply(ctx context.Context) error {
	if d == nil || d.streams == nil {
		return nil
	}
	d.opMu.Lock()
	defer d.opMu.Unlock()
	d.mu.Lock()
	ducked := d.depth > 0
	pending := d.restorePending
	closed := d.closed
	want := d.percent
	d.mu.Unlock()
	if closed {
		return nil
	}
	if !ducked {
		if !pending {
			return nil
		}
		// Re-check under the operation lock: a new holder may have arrived
		// while this event waited, in which case its duck supersedes the
		// pending restore.
		d.mu.Lock()
		retry := d.depth == 0 && d.restorePending
		d.mu.Unlock()
		if !retry {
			return nil
		}
		d.logger.Info("music restore", "reason", "retrying a failed final restore", "percent", normalPercent)
		ctx, cancel := context.WithTimeout(ctx, pactlTimeout)
		defer cancel()
		if err := d.streams.SetPercent(ctx, normalPercent); err != nil {
			d.applied = -1
			d.mu.Lock()
			d.scheduleRestoreRetryLocked()
			d.mu.Unlock()
			return err
		}
		d.applied = normalPercent
		d.mu.Lock()
		d.restorePending = false
		d.stopRestoreRetryLocked()
		d.mu.Unlock()
		return nil
	}
	d.logger.Info("music reapply", "reason", "stream appeared mid-duck", "percent", want)
	ctx, cancel := context.WithTimeout(ctx, pactlTimeout)
	defer cancel()
	if err := d.streams.SetPercent(ctx, want); err != nil {
		d.applied = -1 // a partial failure leaves the real level unknown
		return err
	}
	d.applied = want
	return nil
}

// reapplyDelay is the short second look after a new sink-input event. Pulse can
// announce the input just before its volume is settable; the retry is inside
// opMu-ordered work, so a release in between still wins.
const reapplyDelay = 100 * time.Millisecond

// Watch lowers sink inputs that appear after a duck has started. It is the
// local Pulse-owned replacement for the old "call Reapply from the Spotify
// Tool" path: the Hermes core controls Spotify, but never Pulse, and the voice
// bridge reacts to what Pulse reports on this host.
func (d *Ducker) Watch(ctx context.Context, events PulseEvents) error {
	if d == nil || d.streams == nil || events == nil {
		return nil
	}
	return events.Watch(ctx, func() {
		if err := d.Reapply(ctx); err != nil {
			d.logger.Warn("music reapply", "error", err.Error())
		}
		timer := time.NewTimer(reapplyDelay)
		defer timer.Stop()
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
		}
		if err := d.Reapply(ctx); err != nil {
			d.logger.Warn("music reapply", "error", err.Error())
		}
	})
}

// Reset sets the stream to full volume. The voice bridge calls it once at startup
// so a duck left behind by a crash (or remembered by Pulse's stream-restore)
// does not persist. It is nil-safe.
func (d *Ducker) Reset(ctx context.Context) error {
	if d == nil || d.streams == nil {
		return nil
	}
	d.opMu.Lock()
	defer d.opMu.Unlock()
	ctx, cancel := context.WithTimeout(ctx, pactlTimeout)
	defer cancel()
	if err := d.streams.SetPercent(ctx, normalPercent); err != nil {
		return err
	}
	d.applied = normalPercent
	d.mu.Lock()
	d.restorePending = false
	d.stopRestoreRetryLocked()
	d.mu.Unlock()
	return nil
}

// release drops one hold and restores when none remain.
func (d *Ducker) release() {
	d.mu.Lock()
	d.depth--
	last := d.depth == 0
	d.mu.Unlock()
	// The holder's context may already be cancelled (a stopped reply), and a
	// stuck duck would leave the music quiet, so the restore has its own clock.
	// The final release (depth 0) always re-issues SetPercent(100) rather than
	// trusting applied: Pulse's stream-restore may have remembered a ducked
	// level for the receiver, so the cache must not suppress the restore.
	if err := d.apply(context.Background(), last); err != nil {
		d.logger.Warn("music restore", "error", err.Error())
	}
}

// apply sets the level implied by the current depth, once it holds the pactl
// lock. A level already applied is skipped unless force is set; a failure
// forgets it, so the next call retries.
func (d *Ducker) apply(ctx context.Context, force bool) error {
	d.opMu.Lock()
	defer d.opMu.Unlock()
	d.mu.Lock()
	want := normalPercent
	if d.depth > 0 {
		want = d.percent
		// A live holder supersedes a restore that an earlier final release
		// could not complete.
		d.restorePending = false
		d.stopRestoreRetryLocked()
	}
	d.mu.Unlock()
	if want == d.applied && !force {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, pactlTimeout)
	defer cancel()
	if err := d.streams.SetPercent(ctx, want); err != nil {
		d.applied = -1 // a partial failure leaves the real level unknown
		if want == normalPercent {
			// The last hold is gone but the stream is still ducked. Keep the
			// pending flag and retry in the background, so the music comes back
			// even when the stream stays open and no Pulse event follows.
			d.mu.Lock()
			d.restorePending = true
			d.scheduleRestoreRetryLocked()
			d.mu.Unlock()
		}
		return err
	}
	d.applied = want
	if want == normalPercent {
		d.mu.Lock()
		d.restorePending = false
		d.stopRestoreRetryLocked()
		d.mu.Unlock()
	}
	return nil
}

// scheduleRestoreRetryLocked starts the bounded background retry for a final
// restore that just failed. At most one retry runs. It stops on success, when a
// new holder supersedes it, or when the ducker is closed. Requires d.mu.
func (d *Ducker) scheduleRestoreRetryLocked() {
	if d.closed || d.retryStop != nil {
		return
	}
	stop := make(chan struct{})
	done := make(chan struct{})
	d.retryStop, d.retryDone = stop, done
	go d.restoreRetry(stop, done, d.retryInterval, d.retryAttempts)
}

// stopRestoreRetryLocked ends the background retry, if any. The retry goroutine
// exits at its next select. Requires d.mu.
func (d *Ducker) stopRestoreRetryLocked() {
	if d.retryStop == nil {
		return
	}
	close(d.retryStop)
	d.retryStop, d.retryDone = nil, nil
}

// restoreRetry re-issues a failed final restore with exponential backoff. Every
// attempt runs under opMu like any other level change, so a retry that wakes up
// after a new holder cannot restore over an active duck.
func (d *Ducker) restoreRetry(stop <-chan struct{}, done chan struct{}, interval time.Duration, attempts int) {
	defer close(done)
	defer func() {
		d.mu.Lock()
		if d.retryStop == stop {
			d.retryStop, d.retryDone = nil, nil
		}
		d.mu.Unlock()
	}()
	if interval <= 0 {
		interval = defaultRestoreRetry
	}
	delay := interval
	for attempt := 0; attempt < attempts; attempt++ {
		timer := time.NewTimer(delay)
		select {
		case <-stop:
			timer.Stop()
			return
		case <-d.life.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		if !d.retryRestoreOnce() {
			return
		}
		if delay < restoreRetryMax {
			delay *= 2
			if delay > restoreRetryMax {
				delay = restoreRetryMax
			}
		}
	}
	d.logger.Warn("music restore", "error", "background restore retry exhausted", "attempts", attempts)
}

// retryRestoreOnce re-issues the final restore while it is still pending. It
// reports whether another attempt is warranted.
func (d *Ducker) retryRestoreOnce() bool {
	d.opMu.Lock()
	defer d.opMu.Unlock()
	d.mu.Lock()
	pending := d.restorePending && d.depth == 0 && !d.closed
	d.mu.Unlock()
	if !pending {
		return false
	}
	d.logger.Info("music restore", "reason", "retrying a failed final restore", "percent", normalPercent)
	ctx, cancel := context.WithTimeout(d.life, pactlTimeout)
	defer cancel()
	if err := d.streams.SetPercent(ctx, normalPercent); err != nil {
		d.applied = -1 // the real level is still unknown
		return true
	}
	d.applied = normalPercent
	d.mu.Lock()
	d.restorePending = false
	d.stopRestoreRetryLocked()
	d.mu.Unlock()
	return false
}
