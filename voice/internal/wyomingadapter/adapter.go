// Package wyomingadapter adapts the Wyoming clients to the bridge's small
// service interfaces. It keeps the protocol ownership in internal/wyoming and
// the voice loop free of transport details.
package wyomingadapter

import (
	"context"
	"sync"

	"github.com/Jairik/clanka-bot/voice/internal/bridge"
	"github.com/Jairik/clanka-bot/voice/internal/wyoming"
)

// Wake adapts the Wyoming detect client to bridge.WakeService.
type Wake struct {
	client     *wyoming.Client
	names      []string
	thresholds map[string]float64
	allowed    map[string]bool
	format     wyoming.Format
}

// NewWake builds a wake service. names is the explicit allowlist sent with
// every detect request and enforced again on the reply.
func NewWake(client *wyoming.Client, names []string, thresholds map[string]float64, format wyoming.Format) *Wake {
	allowed := make(map[string]bool, len(names))
	for _, name := range names {
		allowed[name] = true
	}
	return &Wake{client: client, names: names, thresholds: thresholds, allowed: allowed, format: format}
}

// Open starts a detection stream.
func (w *Wake) Open(ctx context.Context) (bridge.WakeStream, error) {
	stream, err := w.client.Detect(ctx, w.names, w.format, wyoming.WithDetectThresholds(w.thresholds))
	if err != nil {
		return nil, err
	}
	s := &wakeStream{stream: stream, allowed: w.allowed, detections: make(chan bridge.Detection, 1)}
	go s.pump()
	return s, nil
}

type wakeStream struct {
	stream     *wyoming.DetectStream
	allowed    map[string]bool
	detections chan bridge.Detection

	mu  sync.Mutex
	err error
}

func (s *wakeStream) pump() {
	defer close(s.detections)
	detection, detected, err := s.stream.Next()
	s.mu.Lock()
	s.err = err
	s.mu.Unlock()
	if err == nil && detected && len(s.allowed) > 0 && s.allowed[detection.Name] {
		s.detections <- bridge.Detection{Name: detection.Name}
	}
}

func (s *wakeStream) Write(pcm []byte) error { return s.stream.Write(pcm) }

func (s *wakeStream) Detections() <-chan bridge.Detection { return s.detections }

func (s *wakeStream) Err() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.err
}

func (s *wakeStream) Close() error { return s.stream.Close() }

// STT adapts the Wyoming transcription client to bridge.STTService.
type STT struct {
	client *wyoming.Client
	opts   wyoming.TranscribeOptions
	format wyoming.Format
}

// NewSTT builds a transcription adapter.
func NewSTT(client *wyoming.Client, opts wyoming.TranscribeOptions, format wyoming.Format) *STT {
	return &STT{client: client, opts: opts, format: format}
}

// Open starts one transcription stream.
func (s *STT) Open(ctx context.Context) (bridge.STTStream, error) {
	return s.client.Transcribe(ctx, s.opts, s.format)
}

// VAD adapts the Wyoming Silero VAD client to bridge.VADService.
type VAD struct {
	client *wyoming.Client
	format wyoming.Format
}

// NewVAD builds a Silero VAD adapter.
func NewVAD(client *wyoming.Client, format wyoming.Format) *VAD {
	return &VAD{client: client, format: format}
}

// Open starts one VAD session.
func (v *VAD) Open(ctx context.Context) (bridge.VADSession, error) {
	return v.client.OpenVAD(ctx, v.format)
}
