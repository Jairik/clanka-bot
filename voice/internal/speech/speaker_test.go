package speech

import (
	"bufio"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/audio"
	"github.com/Jairik/clanka-bot/voice/internal/playback"
	"github.com/Jairik/clanka-bot/voice/internal/wyoming"
)

type ttsFixture struct {
	ln   net.Listener
	text chan string
}

func newTTSFixture(t *testing.T) *ttsFixture {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	f := &ttsFixture{ln: ln, text: make(chan string, 8)}
	t.Cleanup(func() { _ = ln.Close() })
	go f.serve()
	return f
}

func (f *ttsFixture) serve() {
	for {
		conn, err := f.ln.Accept()
		if err != nil {
			return
		}
		go f.handle(conn)
	}
}

func (f *ttsFixture) handle(conn net.Conn) {
	defer conn.Close()
	reader := bufio.NewReader(conn)
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			return
		}
		var header struct {
			Type string         `json:"type"`
			Data map[string]any `json:"data"`
		}
		if json.Unmarshal([]byte(line), &header) != nil {
			return
		}
		switch header.Type {
		case "synthesize":
			text, _ := header.Data["text"].(string)
			f.text <- text
			writeTestEvent(conn, "audio-start", map[string]any{"rate": 16000, "width": 2, "channels": 1}, nil)
			pcm := make([]byte, 320)
			for i := 0; i < 160; i++ {
				binary.LittleEndian.PutUint16(pcm[i*2:], uint16(1000))
			}
			writeTestEvent(conn, "audio-chunk", map[string]any{"rate": 16000, "width": 2, "channels": 1}, pcm)
			writeTestEvent(conn, "audio-stop", nil, nil)
		case "describe", "voice-info":
			writeTestEvent(conn, "info", map[string]any{"tts": []any{}}, nil)
		}
	}
}

func writeTestEvent(w io.Writer, typ string, data map[string]any, payload []byte) {
	header := map[string]any{"type": typ}
	if data != nil {
		header["data"] = data
	}
	if payload != nil {
		header["payload_length"] = len(payload)
	}
	raw, _ := json.Marshal(header)
	_, _ = w.Write(append(raw, '\n'))
	if payload != nil {
		_, _ = w.Write(payload)
	}
}

type fakeSink struct {
	mu       sync.Mutex
	writes   int
	bytes    int
	block    chan struct{}
	released chan struct{}
}

func (s *fakeSink) Open(ctx context.Context, _ audio.Format) (io.WriteCloser, error) {
	return &fakeWriter{sink: s, ctx: ctx}, nil
}

type fakeWriter struct {
	sink *fakeSink
	ctx  context.Context
}

func (w *fakeWriter) Write(p []byte) (int, error) {
	if err := w.ctx.Err(); err != nil {
		return 0, err
	}
	w.sink.mu.Lock()
	w.sink.writes++
	w.sink.bytes += len(p)
	block, released := w.sink.block, w.sink.released
	w.sink.mu.Unlock()
	if block != nil {
		close(released)
		select {
		case <-block:
		case <-w.ctx.Done():
			return 0, w.ctx.Err()
		}
	}
	return len(p), nil
}

func (w *fakeWriter) Close() error { return nil }

type fakeDucker struct {
	mu       sync.Mutex
	ducks    int
	restores int
}

func (d *fakeDucker) Duck(context.Context) (func(), error) {
	d.mu.Lock()
	d.ducks++
	d.mu.Unlock()
	var once sync.Once
	return func() {
		once.Do(func() {
			d.mu.Lock()
			d.restores++
			d.mu.Unlock()
		})
	}, nil
}

func (d *fakeDucker) counts() (int, int) {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.ducks, d.restores
}

func TestSayStreamsTTSIntoTheSinkAndDucksOnce(t *testing.T) {
	fixture := newTTSFixture(t)
	client := wyoming.NewClient(fixture.ln.Addr().String())
	sink := &fakeSink{}
	ducker := &fakeDucker{}
	speaker := New(client, sink, playback.New(), ducker, wyoming.Voice{Name: "alba"}, 1, nil)
	text := "**Hello** there. This is synthetic."
	result, err := speaker.Say(context.Background(), text)
	if err != nil {
		t.Fatal(err)
	}
	select {
	case got := <-fixture.text:
		if strings.Contains(got, "*") || strings.Contains(got, "**") {
			t.Fatalf("TTS got markdown: %q", got)
		}
	case <-time.After(time.Second):
		t.Fatal("TTS did not receive text")
	}
	sink.mu.Lock()
	if sink.writes != 1 || sink.bytes != 320 {
		t.Fatalf("writes=%d bytes=%d", sink.writes, sink.bytes)
	}
	sink.mu.Unlock()
	if result.StartedAt.IsZero() || result.FirstAudio <= 0 || result.Onset().IsZero() {
		t.Fatalf("result = %#v", result)
	}
	ducks, restores := ducker.counts()
	if ducks != 1 || restores != 1 {
		t.Fatalf("ducks=%d restores=%d", ducks, restores)
	}
}

func TestInterruptCancelsPlaybackAndRestoresDuck(t *testing.T) {
	fixture := newTTSFixture(t)
	client := wyoming.NewClient(fixture.ln.Addr().String())
	block := make(chan struct{})
	released := make(chan struct{})
	sink := &fakeSink{block: block, released: released}
	ducker := &fakeDucker{}
	speaker := New(client, sink, playback.New(), ducker, wyoming.Voice{}, 1, nil)
	done := make(chan error, 1)
	go func() {
		_, err := speaker.Say(context.Background(), "blocking")
		done <- err
	}()
	select {
	case <-released:
	case <-time.After(time.Second):
		t.Fatal("playback did not start")
	}
	speaker.Interrupt()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("err = %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("interrupt did not unblock playback")
	}
	ducks, restores := ducker.counts()
	if ducks != 1 || restores != 1 {
		t.Fatalf("ducks=%d restores=%d", ducks, restores)
	}
}

func TestPlayCueDoesNotCallTTSAndReportsOnset(t *testing.T) {
	fixture := newTTSFixture(t)
	client := wyoming.NewClient(fixture.ln.Addr().String())
	sink := &fakeSink{}
	speaker := New(client, sink, playback.New(), nil, wyoming.Voice{}, 1, nil)
	result, err := speaker.PlayCue(context.Background(), []byte{1, 2, 3, 4}, audio.Format{Rate: 16000, Width: 2, Channels: 1})
	if err != nil {
		t.Fatal(err)
	}
	if result.Onset().IsZero() {
		t.Fatal("cue did not report its onset")
	}
	select {
	case text := <-fixture.text:
		t.Fatalf("cue contacted TTS with %q", text)
	default:
	}
	sink.mu.Lock()
	defer sink.mu.Unlock()
	if sink.writes != 1 {
		t.Fatalf("writes = %d", sink.writes)
	}
}

func TestBackgroundSpeechWaitsForCaptureThenSharesTheFloor(t *testing.T) {
	fixture := newTTSFixture(t)
	client := wyoming.NewClient(fixture.ln.Addr().String())
	sink := &fakeSink{}
	gate := playback.New()
	speaker := New(client, sink, gate, nil, wyoming.Voice{}, 1, nil)
	end := gate.BeginCapture()
	done := make(chan error, 1)
	go func() {
		_, err := speaker.SayUnprompted(context.Background(), "cron reminder")
		done <- err
	}()
	select {
	case <-fixture.text:
		t.Fatal("unprompted speech reached TTS during capture")
	case <-time.After(100 * time.Millisecond):
	}
	end()
	select {
	case <-fixture.text:
	case <-time.After(time.Second):
		t.Fatal("unprompted speech did not start after capture")
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}

func TestExclusiveRunsOnlyWhileHoldingTheFloor(t *testing.T) {
	fixture := newTTSFixture(t)
	client := wyoming.NewClient(fixture.ln.Addr().String())
	sink := &fakeSink{}
	gate := playback.New()
	speaker := New(client, sink, gate, nil, wyoming.Voice{}, 1, nil)
	_, release, err := gate.Acquire(context.Background(), gate.NewOwner(), playback.Voice)
	if err != nil {
		t.Fatal(err)
	}
	ran := make(chan struct{})
	go func() {
		_ = speaker.Exclusive(context.Background(), playback.Background, func(context.Context) error {
			close(ran)
			return nil
		})
	}()
	select {
	case <-ran:
		t.Fatal("exclusive work ran while another unit held the floor")
	case <-time.After(50 * time.Millisecond):
	}
	release()
	select {
	case <-ran:
	case <-time.After(time.Second):
		t.Fatal("exclusive work did not run after the floor was released")
	}
}

func TestPlayCueDucksMusicForItsOwnPlayback(t *testing.T) {
	fixture := newTTSFixture(t)
	client := wyoming.NewClient(fixture.ln.Addr().String())
	sink := &fakeSink{}
	ducker := &fakeDucker{}
	speaker := New(client, sink, playback.New(), ducker, wyoming.Voice{}, 1, nil)
	if _, err := speaker.PlayCue(context.Background(), []byte{1, 2}, audio.Format{Rate: 16000, Width: 2, Channels: 1}); err != nil {
		t.Fatal(err)
	}
	ducks, restores := ducker.counts()
	if ducks != 1 || restores != 1 {
		t.Fatalf("play_sound ducks=%d restores=%d", ducks, restores)
	}
}
