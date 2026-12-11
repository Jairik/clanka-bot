// Package playback arbitrates the one speaker between voice replies, wake
// cues and speaker-MCP calls. Every unit of speech takes the floor for its whole
// duration and releases it between streamed reply sentences, so an inline
// speaker tool call can run while the bridge waits for the next model event.
// Background speech is excluded only while the microphone is capturing; holding
// that exclusion through the reply would deadlock a Hermes turn that calls its
// own speaker inline.
package playback

import (
	"context"
	"errors"
	"sync"
)

// Priority selects how a speaker waits for the floor.
type Priority int

const (
	// Voice is a reply sentence, an earcon or another cue owned by the voice
	// loop. It may start while a capture is open.
	Voice Priority = iota
	// Background is an MCP speak, sound or volume operation. It waits until
	// the microphone capture phase ends, then takes the same floor between
	// reply units.
	Background
)

// Arbiter is the speaker owner. The zero value is not usable; build one with
// New. All methods are safe for concurrent use.
type Arbiter struct {
	mu      sync.Mutex
	changed chan struct{}

	speaking bool
	// speaker is the owner token of the unit currently playing. It makes the
	// release idempotent and keeps one unit from freeing another's floor.
	speaker uint64
	// capture counts open microphone captures. Background speech waits for
	// zero; voice reply units do not.
	capture int
	// waiters are served by class and FIFO within a class. A voice unit may
	// pass a queued background unit so a cron reminder cannot delay a reply.
	waiters []*waiter
	// interrupt cancels the active playback context on barge-in or shutdown.
	interrupt context.CancelFunc
	ownerSeq  uint64
	closed    bool
}

type waiter struct {
	priority Priority
	// cancel lets Interrupt retire a queued background unit. Voice waiters
	// are never cancelled by a wake; only the active unit is interrupted.
	cancel     chan struct{}
	cancelOnce sync.Once
}

func (w *waiter) interrupt() {
	w.cancelOnce.Do(func() { close(w.cancel) })
}

// New builds an open arbiter.
func New() *Arbiter {
	return &Arbiter{changed: make(chan struct{})}
}

// NewOwner mints a unique token for one unit. A nil arbiter returns 0.
func (a *Arbiter) NewOwner() uint64 {
	if a == nil {
		return 0
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	a.ownerSeq++
	return a.ownerSeq
}

// BeginCapture marks the microphone path as active and returns an idempotent
// end function. Background speech waits for every capture to end. A nil arbiter
// returns a no-op.
func (a *Arbiter) BeginCapture() func() {
	if a == nil {
		return func() {}
	}
	a.mu.Lock()
	a.capture++
	a.mu.Unlock()

	var once sync.Once
	return func() {
		once.Do(func() {
			a.mu.Lock()
			if a.capture > 0 {
				a.capture--
			}
			a.notifyLocked()
			a.mu.Unlock()
		})
	}
}

// Acquire waits for the floor and returns a playback context cancelled by
// Interrupt. The caller must always call release exactly once. Background
// additionally waits until no capture is open.
func (a *Arbiter) Acquire(ctx context.Context, owner uint64, priority Priority) (context.Context, func(), error) {
	if a == nil {
		return ctx, func() {}, nil
	}
	if err := ctx.Err(); err != nil {
		return nil, nil, err
	}
	a.mu.Lock()
	if a.closed {
		a.mu.Unlock()
		return nil, nil, ErrClosed
	}
	w := &waiter{priority: priority, cancel: make(chan struct{})}
	a.waiters = append(a.waiters, w)
	a.notifyLocked()
	for {
		if a.closed {
			a.removeLocked(w)
			a.notifyLocked()
			a.mu.Unlock()
			return nil, nil, ErrClosed
		}
		select {
		case <-w.cancel:
			a.removeLocked(w)
			a.notifyLocked()
			a.mu.Unlock()
			return nil, nil, ErrInterrupted
		default:
		}
		if a.eligibleLocked(w) {
			a.removeLocked(w)
			a.speaking = true
			a.speaker = owner
			playCtx, cancel := context.WithCancel(ctx)
			a.interrupt = cancel
			a.notifyLocked()
			a.mu.Unlock()

			var once sync.Once
			release := func() {
				once.Do(func() {
					cancel()
					a.mu.Lock()
					if a.speaking && a.speaker == owner {
						a.speaking = false
						a.interrupt = nil
						a.notifyLocked()
					}
					a.mu.Unlock()
				})
			}
			return playCtx, release, nil
		}
		changed := a.changed
		a.mu.Unlock()
		select {
		case <-changed:
			a.mu.Lock()
		case <-w.cancel:
			a.mu.Lock()
			a.removeLocked(w)
			a.notifyLocked()
			a.mu.Unlock()
			return nil, nil, ErrInterrupted
		case <-ctx.Done():
			a.mu.Lock()
			a.removeLocked(w)
			a.notifyLocked()
			a.mu.Unlock()
			return nil, nil, ctx.Err()
		}
	}
}

// Interrupt cancels the active playback unit and retires queued background
// units. A wake therefore cuts both a reminder that is already playing and one
// that is still waiting for the floor. Voice waiters are left alone so a barge-in
// can start the next reply. The caller that holds the active unit still releases
// the floor when its write path returns.
func (a *Arbiter) Interrupt() {
	if a == nil {
		return
	}
	a.mu.Lock()
	for _, w := range a.waiters {
		if w.priority == Background {
			w.interrupt()
		}
	}
	cancel := a.interrupt
	a.mu.Unlock()
	if cancel != nil {
		cancel()
	}
}

// Speaking reports whether a unit currently owns the floor.
func (a *Arbiter) Speaking() bool {
	if a == nil {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.speaking
}

// Capturing reports whether a microphone capture is open.
func (a *Arbiter) Capturing() bool {
	if a == nil {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.capture > 0
}

// Close makes later acquisitions fail and interrupts active playback. It is
// for shutdown only; a closed arbiter does not reopen.
func (a *Arbiter) Close() {
	if a == nil {
		return
	}
	a.mu.Lock()
	a.closed = true
	cancel := a.interrupt
	a.notifyLocked()
	a.mu.Unlock()
	if cancel != nil {
		cancel()
	}
}

// ErrClosed reports that the arbiter was closed during shutdown.
var ErrClosed = errors.New("playback: arbiter is closed")

// ErrInterrupted reports a queued background unit retired by a wake.
var ErrInterrupted = errors.New("playback: superseded by a wake")

// eligibleLocked reports whether w may take the floor. The caller holds a.mu.
func (a *Arbiter) eligibleLocked(w *waiter) bool {
	if a.speaking {
		return false
	}
	if w.priority == Background && a.capture > 0 {
		return false
	}
	// Voice units pass every queued background unit, so a cron reminder or an
	// MCP sound cannot delay the streamed answer.
	if w.priority == Background {
		for _, other := range a.waiters {
			if other != w && other.priority == Voice {
				return false
			}
		}
	}
	for _, earlier := range a.waiters {
		if earlier == w {
			return true
		}
		if earlier.priority == w.priority {
			return false
		}
	}
	return false
}

// removeLocked drops w from the waiter list. The caller holds a.mu.
func (a *Arbiter) removeLocked(w *waiter) {
	for i, item := range a.waiters {
		if item == w {
			a.waiters = append(a.waiters[:i], a.waiters[i+1:]...)
			return
		}
	}
}

// notifyLocked wakes every waiter. The caller holds a.mu.
func (a *Arbiter) notifyLocked() {
	close(a.changed)
	a.changed = make(chan struct{})
}
