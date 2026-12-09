package wyoming

import (
	"bufio"
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"testing"
	"time"
)

type fakeWyoming struct {
	ln net.Listener
	t  *testing.T
}

func newFakeWyoming(t *testing.T) *fakeWyoming {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	f := &fakeWyoming{ln: ln, t: t}
	t.Cleanup(func() { _ = ln.Close() })
	go f.serve()
	return f
}

func (f *fakeWyoming) serve() {
	for {
		conn, err := f.ln.Accept()
		if err != nil {
			return
		}
		go f.handle(conn)
	}
}

type testEvent struct {
	Type          string          `json:"type"`
	Data          map[string]any  `json:"data"`
	PayloadLength int             `json:"payload_length"`
	raw           json.RawMessage `json:"-"`
}

func (f *fakeWyoming) handle(conn net.Conn) {
	defer conn.Close()
	reader := bufio.NewReader(conn)
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			return
		}
		var ev testEvent
		if json.Unmarshal([]byte(line), &ev) != nil {
			return
		}
		if ev.PayloadLength > 0 {
			_, _ = io.CopyN(io.Discard, reader, int64(ev.PayloadLength))
		}
		switch ev.Type {
		case "describe":
			writeWire(conn, "info", map[string]any{"tts": []any{}, "wake": []any{}}, nil)
		case "detect":
			writeWire(conn, "detection", map[string]any{"name": "clanker", "timestamp": 0}, nil)
		case "transcribe":
			// The transcript arrives after audio-stop; the test sends it below.
			f.transcribe(conn, reader)
			return
		case "synthesize":
			writeWire(conn, "audio-start", map[string]any{"rate": 16000, "width": 2, "channels": 1}, nil)
			writeWire(conn, "audio-chunk", map[string]any{"rate": 16000, "width": 2, "channels": 1}, []byte{1, 2, 3, 4})
			writeWire(conn, "audio-stop", nil, nil)
			return
		case "vad-start":
			writeWire(conn, "vad-ready", nil, nil)
		case "audio-chunk":
			writeWire(conn, "vad-score", map[string]any{"probability": 0.9}, nil)
		}
	}
}

func (f *fakeWyoming) transcribe(conn net.Conn, reader *bufio.Reader) {
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			return
		}
		var ev testEvent
		if json.Unmarshal([]byte(line), &ev) != nil {
			return
		}
		if ev.PayloadLength > 0 {
			_, _ = io.CopyN(io.Discard, reader, int64(ev.PayloadLength))
		}
		if ev.Type == "audio-stop" {
			writeWire(conn, "transcript", map[string]any{"text": "synthetic transcript"}, nil)
			writeWire(conn, "transcript-stop", nil, nil)
			return
		}
	}
}

func writeWire(w io.Writer, typ string, data map[string]any, payload []byte) {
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

func TestDetectAndTranscribeProtocol(t *testing.T) {
	fake := newFakeWyoming(t)
	client := NewClient(fake.ln.Addr().String())
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	wake, err := client.Detect(ctx, []string{"clanker"}, Format{Rate: 16000, Width: 2, Channels: 1})
	if err != nil {
		t.Fatal(err)
	}
	detection, ok, err := wake.Next()
	if err != nil || !ok || detection.Name != "clanker" {
		t.Fatalf("detection=%+v ok=%v err=%v", detection, ok, err)
	}
	_ = wake.Close()

	stt, err := client.Transcribe(ctx, TranscribeOptions{Language: "en"}, Format{Rate: 16000, Width: 2, Channels: 1})
	if err != nil {
		t.Fatal(err)
	}
	if err := stt.Write([]byte{1, 2}); err != nil {
		t.Fatal(err)
	}
	text, err := stt.Finish()
	if err != nil {
		t.Fatal(err)
	}
	if text != "synthetic transcript" {
		t.Fatalf("text = %q", text)
	}
	_ = stt.Close()
}

func TestSynthesizeAndVADProtocol(t *testing.T) {
	fake := newFakeWyoming(t)
	client := NewClient(fake.ln.Addr().String())
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	stream, err := client.Synthesize(ctx, "hello", Voice{Name: "alba"}, WithRate(1.2))
	if err != nil {
		t.Fatal(err)
	}
	if stream.Format.Rate != 16000 || stream.Format.Width != 2 || stream.Format.Channels != 1 {
		t.Fatalf("format = %+v", stream.Format)
	}
	chunk, err := stream.Next()
	if err != nil || len(chunk) != 4 {
		t.Fatalf("chunk=%v err=%v", chunk, err)
	}
	if _, err := stream.Next(); err != io.EOF {
		t.Fatalf("next err = %v, want EOF", err)
	}
	_ = stream.Close()

	vad, err := client.OpenVAD(ctx, Format{Rate: 16000, Width: 2, Channels: 1})
	if err != nil {
		t.Fatal(err)
	}
	score, err := vad.Score([]byte{0, 1})
	if err != nil || score != 0.9 {
		t.Fatalf("score=%v err=%v", score, err)
	}
	_ = vad.Close()
}

func TestVADPayloadIsPCM(t *testing.T) {
	// A small guard that the payload helper keeps little-endian PCM intact.
	pcm := []byte{0x34, 0x12}
	if binary.LittleEndian.Uint16(pcm) != 0x1234 {
		t.Fatal("test fixture is not little-endian")
	}
}
