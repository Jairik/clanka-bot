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

	mu    sync.Mutex // guards depth and restorePending
	depth int
	// restorePending records a final release whose restore failed. The next
	// Pulse event retries it, so a transient pactl failure cannot leave music
	// stuck at the ducked level. A new holder clears it: its duck supersedes
	// the pending restore.
	restorePending bool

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
	return &Ducker{streams: streams, percent: duckPercent, logger: logger, applied: -1}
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
	want := d.percent
	d.mu.Unlock()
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
			return err
		}
		d.applied = normalPercent
		d.mu.Lock()
		d.restorePending = false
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
			// pending flag so a Pulse event can retry the restore.
			d.mu.Lock()
			d.restorePending = true
			d.mu.Unlock()
		}
		return err
	}
	d.applied = want
	if want == normalPercent {
		d.mu.Lock()
		d.restorePending = false
		d.mu.Unlock()
	}
	return nil
}
