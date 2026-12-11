// Package busy serves the voice bridge's deploy-watcher status endpoint. It is
// deliberately separate from /mcp: the MCP listener stays on VOICE_MCP_ADDR and
// carries the speaker bearer, while this listener only reports whether audio
// work is in flight. Compose publishes it on 127.0.0.1 only.
package busy

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"sync"
	"time"
)

// DefaultMusicTimeout bounds the Pulse probe so a slow pactl cannot block the
// deploy watcher's response.
const DefaultMusicTimeout = 500 * time.Millisecond

// Gate reports the speaker floor and microphone capture state. The playback
// arbiter satisfies it.
type Gate interface {
	Speaking() bool
	Capturing() bool
}

// MusicProbe reports an active matched music stream. The Pulse stream reader
// satisfies it; a nil probe means music reporting is not configured.
type MusicProbe interface {
	Present(ctx context.Context) (bool, error)
}

// Status is the exact payload consumed by scripts/deploy-watch.sh.
type Status struct {
	Busy    bool     `json:"busy"`
	Reasons []string `json:"reasons"`
}

// Server is one status HTTP endpoint.
type Server struct {
	gate         Gate
	reply        func() bool
	music        MusicProbe
	musicTimeout time.Duration
	logger       *slog.Logger
	mux          *http.ServeMux
	http         *http.Server

	lnMu sync.Mutex
	ln   net.Listener
}

// New builds a server. An empty address is a programming error: callers must
// not start the listener when VOICE_BUSY_ADDR is empty.
func New(addr string, gate Gate, reply func() bool, music MusicProbe, logger *slog.Logger) (*Server, error) {
	if addr == "" {
		return nil, errors.New("busy: address is required")
	}
	if logger == nil {
		logger = slog.Default()
	}
	s := &Server{
		gate:         gate,
		reply:        reply,
		music:        music,
		musicTimeout: DefaultMusicTimeout,
		logger:       logger,
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /busy", s.handleBusy)
	s.mux = mux
	s.http = &http.Server{
		Addr:              addr,
		Handler:           mux,
		ReadHeaderTimeout: 2 * time.Second,
		ReadTimeout:       5 * time.Second,
		WriteTimeout:      5 * time.Second,
		IdleTimeout:       30 * time.Second,
	}
	return s, nil
}

// Handler returns the HTTP handler for tests and callers that own a listener.
func (s *Server) Handler() http.Handler { return s.mux }

// Addr returns the bound address after Run has started.
func (s *Server) Addr() string {
	s.lnMu.Lock()
	defer s.lnMu.Unlock()
	if s.ln == nil {
		return s.http.Addr
	}
	return s.ln.Addr().String()
}

// Run listens until ctx is cancelled, then shuts the server down.
func (s *Server) Run(ctx context.Context) error {
	ln, err := net.Listen("tcp", s.http.Addr)
	if err != nil {
		return fmt.Errorf("busy: listen: %w", err)
	}
	s.lnMu.Lock()
	s.ln = ln
	s.lnMu.Unlock()
	s.logger.Info("voice: busy status listening", "addr", ln.Addr().String())

	done := make(chan error, 1)
	go func() { done <- s.http.Serve(ln) }()
	select {
	case <-ctx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = s.http.Shutdown(shutdownCtx)
		err := <-done
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	case err := <-done:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	}
}

// Reasons returns the activity labels in a stable order. It is exported so a
// test can pin the deploy-watch contract without an HTTP round trip.
func (s *Server) Reasons(ctx context.Context) []string {
	reasons := make([]string, 0, 4)
	if s.gate != nil && s.gate.Speaking() {
		reasons = append(reasons, "speaking")
	}
	if s.gate != nil && s.gate.Capturing() {
		reasons = append(reasons, "listening")
	}
	if s.reply != nil && s.reply() {
		reasons = append(reasons, "reply")
	}
	if s.music != nil {
		probeCtx, cancel := context.WithTimeout(ctx, s.musicTimeout)
		present, err := s.music.Present(probeCtx)
		cancel()
		if err == nil && present {
			reasons = append(reasons, "music")
		}
	}
	return reasons
}

func (s *Server) handleBusy(w http.ResponseWriter, r *http.Request) {
	reasons := s.Reasons(r.Context())
	status := Status{Busy: len(reasons) > 0, Reasons: reasons}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(status)
}
