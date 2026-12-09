package audio

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"testing"
)

func TestSampleFormat(t *testing.T) {
	cases := map[int]string{1: "u8", 2: "s16le", 4: "s32le"}
	for width, want := range cases {
		got, err := sampleFormat(width)
		if err != nil || got != want {
			t.Fatalf("width %d = %q, %v; want %q", width, got, err, want)
		}
	}
	if _, err := sampleFormat(3); err == nil {
		t.Fatal("expected unsupported width to fail")
	}
}

func TestParsePactlPercent(t *testing.T) {
	got, ok := parsePactlPercent("Volume: front-left: 42598 /  65% / -11.23 dB")
	if !ok || got != 65 {
		t.Fatalf("got %d, %v", got, ok)
	}
	if _, ok := parsePactlPercent("no number"); ok {
		t.Fatal("expected no percent")
	}
}

func TestPulseSinkWritesRawPCMThroughPacat(t *testing.T) {
	dir := t.TempDir()
	out := filepath.Join(dir, "pcm")
	script := filepath.Join(dir, "pacat")
	if err := os.WriteFile(script, []byte("#!/bin/sh\ncat > \"$FAKE_PACAT_OUT\"\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_PACAT_OUT", out)
	sink := NewPulseSink(script, "")
	writer, err := sink.Open(context.Background(), Format{Rate: 16000, Width: 2, Channels: 1})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := writer.Write([]byte{1, 2, 3, 4}); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(out)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string([]byte{1, 2, 3, 4}) {
		t.Fatalf("pcm = %v", got)
	}
}

func TestPulseSourceReadsFrames(t *testing.T) {
	dir := t.TempDir()
	sourceFile := filepath.Join(dir, "pcm")
	if err := os.WriteFile(sourceFile, []byte{9, 8, 7, 6}, 0o600); err != nil {
		t.Fatal(err)
	}
	script := filepath.Join(dir, "parec")
	if err := os.WriteFile(script, []byte("#!/bin/sh\ncat \"$FAKE_PAREC_IN\"\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_PAREC_IN", sourceFile)
	source := NewPulseSource(script, "", Format{Rate: 16000, Width: 2, Channels: 1})
	reader, err := source.Open(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	got := make([]byte, 4)
	if _, err := io.ReadFull(reader, got); err != nil {
		t.Fatal(err)
	}
	if err := reader.Close(); err != nil {
		t.Fatal(err)
	}
	if string(got) != string([]byte{9, 8, 7, 6}) {
		t.Fatalf("pcm = %v", got)
	}
}
