package playback

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestBackgroundWaitsForCaptureButVoiceReplyDoesNot(t *testing.T) {
	gate := New()
	end := gate.BeginCapture()
	owner := gate.NewOwner()

	// A reply sentence is voice-owned and may start while the capture is
	// still open.
	voiceCtx, voiceRelease, err := gate.Acquire(context.Background(), owner, Voice)
	if err != nil {
		t.Fatal(err)
	}
	if voiceCtx == nil {
		t.Fatal("no playback context")
	}

	got := make(chan error, 1)
	go func() {
		_, release, err := gate.Acquire(context.Background(), gate.NewOwner(), Background)
		if err == nil {
			release()
		}
		got <- err
	}()
	select {
	case <-got:
		t.Fatal("background speech started during capture")
	case <-time.After(50 * time.Millisecond):
	}
	voiceRelease()
	end()
	select {
	case err := <-got:
		if err != nil {
			t.Fatalf("acquire: %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("background speech did not start after capture")
	}
}

func TestInlineBackgroundSpeechRunsBetweenReplyUnits(t *testing.T) {
	// This is the deadlock guard: a Hermes turn that calls its own speaker
	// inline must be able to speak while the voice reply is still streaming.
	// The reply holds the floor for one sentence only, then the background unit
	// gets it before the next reply sentence.
	gate := New()
	firstCtx, firstRelease, err := gate.Acquire(context.Background(), gate.NewOwner(), Voice)
	if err != nil {
		t.Fatal(err)
	}
	if firstCtx == nil {
		t.Fatal("no playback context")
	}
	bgAcquired := make(chan struct{})
	go func() {
		_, release, err := gate.Acquire(context.Background(), gate.NewOwner(), Background)
		if err == nil {
			close(bgAcquired)
			release()
		}
	}()
	select {
	case <-bgAcquired:
		t.Fatal("background speech overlapped the current sentence")
	case <-time.After(50 * time.Millisecond):
	}
	firstRelease()
	select {
	case <-bgAcquired:
	case <-time.After(time.Second):
		t.Fatal("background speech never got the floor between reply units")
	}
}

func TestBackgroundIsFIFOAndVoicePassesQueuedBackground(t *testing.T) {
	gate := New()
	_, release, err := gate.Acquire(context.Background(), gate.NewOwner(), Voice)
	if err != nil {
		t.Fatal(err)
	}
	order := make(chan string, 3)
	go func() {
		_, rel, err := gate.Acquire(context.Background(), gate.NewOwner(), Background)
		if err == nil {
			order <- "bg1"
			rel()
		}
	}()
	time.Sleep(20 * time.Millisecond)
	go func() {
		_, rel, err := gate.Acquire(context.Background(), gate.NewOwner(), Background)
		if err == nil {
			order <- "bg2"
			rel()
		}
	}()
	time.Sleep(20 * time.Millisecond)
	go func() {
		_, rel, err := gate.Acquire(context.Background(), gate.NewOwner(), Voice)
		if err == nil {
			order <- "voice"
			rel()
		}
	}()
	time.Sleep(20 * time.Millisecond)
	release()
	got := []string{<-order, <-order, <-order}
	if got[0] != "voice" || got[1] != "bg1" || got[2] != "bg2" {
		t.Fatalf("order = %v, want voice, bg1, bg2", got)
	}
}

func TestInterruptCancelsActivePlayback(t *testing.T) {
	gate := New()
	ctx, release, err := gate.Acquire(context.Background(), gate.NewOwner(), Voice)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	gate.Interrupt()
	select {
	case <-ctx.Done():
	case <-time.After(time.Second):
		t.Fatal("interrupt did not cancel the playback context")
	}
}

func TestCaptureEndIsIdempotent(t *testing.T) {
	gate := New()
	end := gate.BeginCapture()
	if !gate.Capturing() {
		t.Fatal("capture should be active")
	}
	end()
	end()
	if gate.Capturing() {
		t.Fatal("capture should be inactive")
	}
}

func TestCloseWakesWaiters(t *testing.T) {
	gate := New()
	_, release, err := gate.Acquire(context.Background(), gate.NewOwner(), Voice)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	done := make(chan error, 1)
	go func() {
		_, _, err := gate.Acquire(context.Background(), gate.NewOwner(), Voice)
		done <- err
	}()
	time.Sleep(20 * time.Millisecond)
	gate.Close()
	if err := <-done; !errors.Is(err, ErrClosed) {
		t.Fatalf("waiting acquire = %v, want ErrClosed", err)
	}
}

func TestInterruptRetiresQueuedBackgroundButKeepsVoiceWaiters(t *testing.T) {
	gate := New()
	_, release, err := gate.Acquire(context.Background(), gate.NewOwner(), Voice)
	if err != nil {
		t.Fatal(err)
	}
	background := make(chan error, 1)
	go func() {
		_, rel, err := gate.Acquire(context.Background(), gate.NewOwner(), Background)
		if err == nil {
			rel()
		}
		background <- err
	}()
	voice := make(chan error, 1)
	go func() {
		_, rel, err := gate.Acquire(context.Background(), gate.NewOwner(), Voice)
		if err == nil {
			rel()
		}
		voice <- err
	}()
	time.Sleep(20 * time.Millisecond)
	gate.Interrupt()
	select {
	case err := <-background:
		if !errors.Is(err, ErrInterrupted) {
			t.Fatalf("background acquire = %v, want ErrInterrupted", err)
		}
	case <-time.After(time.Second):
		t.Fatal("queued background unit was not retired by the wake")
	}
	release()
	select {
	case err := <-voice:
		if err != nil {
			t.Fatalf("voice acquire = %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("voice waiter was incorrectly retired by the wake")
	}
}
