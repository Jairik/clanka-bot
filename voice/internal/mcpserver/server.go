// Package mcpserver exposes the speaker as a Model Context Protocol server. It
// is a small stateless Streamable HTTP implementation: JSON-RPC over POST,
// bearer authentication, tools/list and tools/call. The three tools share the
// same audio arbiter as streamed voice replies.
package mcpserver

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/earcon"
)

const (
	// Version is the server implementation version reported by initialize.
	Version = "1.0.0"
	// maxBodyBytes bounds one JSON-RPC request.
	maxBodyBytes = 1 << 20
	// latestProtocol is used when the client does not name a supported version.
	latestProtocol = "2025-03-26"
)

var supportedProtocols = map[string]bool{
	"2024-11-05": true,
	"2025-03-26": true,
	"2025-06-18": true,
}

// Audio is the shared speaker surface. The voice loop, MCP calls and the
// wake earcon all use one implementation.
type Audio interface {
	Speak(ctx context.Context, text string) error
	PlaySound(ctx context.Context, name string) error
	SetVolume(ctx context.Context, percent int) error
}

// Server is one MCP HTTP endpoint.
type Server struct {
	audio  Audio
	token  string
	logger *slog.Logger
	mux    *http.ServeMux
	http   *http.Server

	lnMu sync.Mutex
	ln   net.Listener
}

// New builds a server. An empty or short token fails closed rather than
// exposing speaker control without authentication.
func New(addr, token string, audio Audio, logger *slog.Logger) (*Server, error) {
	if audio == nil {
		return nil, errors.New("mcpserver: audio is required")
	}
	if len(token) < 16 {
		return nil, errors.New("mcpserver: token must be at least 16 bytes")
	}
	if logger == nil {
		logger = slog.Default()
	}
	s := &Server{audio: audio, token: token, logger: logger}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", s.health)
	mux.HandleFunc("POST /mcp", s.auth(s.handleMCP))
	mux.HandleFunc("GET /mcp", s.auth(s.handleGET))
	mux.HandleFunc("DELETE /mcp", s.auth(s.handleDelete))
	s.mux = mux
	s.http = &http.Server{
		Addr:              addr,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
		// A tool call may speak for a couple of minutes; the per-request
		// context and the client's disconnect still bound it.
		ReadTimeout:  10 * time.Second,
		WriteTimeout: 5 * time.Minute,
		IdleTimeout:  2 * time.Minute,
	}
	return s, nil
}

// Handler returns the HTTP handler for tests and for a caller that owns the
// listener.
func (s *Server) Handler() http.Handler { return s.mux }

// Addr returns the bound address after Listen has started.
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
		return fmt.Errorf("mcpserver: listen: %w", err)
	}
	s.lnMu.Lock()
	s.ln = ln
	s.lnMu.Unlock()
	s.logger.Info("voice: MCP listening", "addr", ln.Addr().String())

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

func (s *Server) health(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	_, _ = io.WriteString(w, `{"status":"ok"}`+"\n")
}

func (s *Server) auth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		header := r.Header.Get("Authorization")
		got, ok := strings.CutPrefix(header, "Bearer ")
		if !ok || len(got) != len(s.token) ||
			subtle.ConstantTimeCompare([]byte(got), []byte(s.token)) != 1 {
			w.Header().Set("WWW-Authenticate", `Bearer realm="clanka-voice"`)
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		next(w, r)
	}
}

func (s *Server) handleGET(w http.ResponseWriter, _ *http.Request) {
	// This server has no server-initiated messages. The MCP Streamable HTTP
	// transport permits 405 for GET when no SSE stream is offered.
	w.Header().Set("Allow", "POST, DELETE")
	http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
}

func (s *Server) handleDelete(w http.ResponseWriter, _ *http.Request) {
	w.WriteHeader(http.StatusNoContent)
}

func (s *Server) handleMCP(w http.ResponseWriter, r *http.Request) {
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBodyBytes))
	if err != nil {
		writeRPCError(w, nil, -32700, "parse error")
		return
	}
	trimmed := strings.TrimSpace(string(body))
	if trimmed == "" {
		writeRPCError(w, nil, -32700, "parse error")
		return
	}

	// JSON-RPC batching is accepted for clients that still send it. The MCP
	// 2025-03-26 revision removed batching, but answering an array is harmless.
	if strings.HasPrefix(trimmed, "[") {
		var batch []json.RawMessage
		if err := json.Unmarshal(body, &batch); err != nil {
			writeRPCError(w, nil, -32700, "parse error")
			return
		}
		responses := make([]json.RawMessage, 0, len(batch))
		anyRequest := false
		for _, raw := range batch {
			resp, isRequest := s.dispatch(r.Context(), raw)
			if isRequest {
				anyRequest = true
				responses = append(responses, resp)
			}
		}
		if !anyRequest {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(responses)
		return
	}

	resp, isRequest := s.dispatch(r.Context(), body)
	if !isRequest {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(resp)
}

type rpcRequest struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id,omitempty"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params,omitempty"`
}

type rpcError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

type rpcResponse struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id,omitempty"`
	Result  any             `json:"result,omitempty"`
	Error   *rpcError       `json:"error,omitempty"`
}

func (s *Server) dispatch(ctx context.Context, raw json.RawMessage) (json.RawMessage, bool) {
	var req rpcRequest
	if err := json.Unmarshal(raw, &req); err != nil {
		return marshalResponse(rpcResponse{JSONRPC: "2.0", Error: &rpcError{Code: -32700, Message: "parse error"}}), true
	}
	if req.Method == "" {
		return marshalResponse(rpcResponse{JSONRPC: "2.0", ID: req.ID, Error: &rpcError{Code: -32600, Message: "invalid request"}}), true
	}
	// A notification has no id and never gets a response.
	isNotification := len(req.ID) == 0 || string(req.ID) == "null"

	var result any
	var rpcErr *rpcError
	switch req.Method {
	case "initialize":
		result = s.initialize(req.Params)
	case "notifications/initialized", "notifications/cancelled", "notifications/roots/list_changed":
		return nil, false
	case "ping":
		result = map[string]any{}
	case "tools/list":
		result = map[string]any{"tools": toolDefs()}
	case "tools/call":
		result, rpcErr = s.callTool(ctx, req.Params)
	default:
		rpcErr = &rpcError{Code: -32601, Message: "method not found"}
	}
	if isNotification {
		return nil, false
	}
	resp := rpcResponse{JSONRPC: "2.0", ID: req.ID, Result: result, Error: rpcErr}
	return marshalResponse(resp), true
}

func (s *Server) initialize(params json.RawMessage) map[string]any {
	requested := ""
	var p struct {
		ProtocolVersion string `json:"protocolVersion"`
	}
	if json.Unmarshal(params, &p) == nil {
		requested = strings.TrimSpace(p.ProtocolVersion)
	}
	if !supportedProtocols[requested] {
		requested = latestProtocol
	}
	return map[string]any{
		"protocolVersion": requested,
		"capabilities": map[string]any{
			"tools": map[string]any{"listChanged": false},
		},
		"serverInfo": map[string]any{
			"name":    "clanka-voice",
			"version": Version,
		},
	}
}

func (s *Server) callTool(ctx context.Context, params json.RawMessage) (any, *rpcError) {
	var call struct {
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments"`
	}
	if err := json.Unmarshal(params, &call); err != nil || call.Name == "" {
		return nil, &rpcError{Code: -32602, Message: "invalid tools/call params"}
	}
	switch call.Name {
	case "speak":
		var args struct {
			Text string `json:"text"`
		}
		if err := decodeArgs(call.Arguments, &args); err != nil {
			return nil, &rpcError{Code: -32602, Message: "invalid speak arguments"}
		}
		args.Text = strings.TrimSpace(args.Text)
		if args.Text == "" || len(args.Text) > 2000 {
			return toolError("text must be 1-2000 characters"), nil
		}
		if err := s.audio.Speak(ctx, args.Text); err != nil {
			return toolError("speech failed"), nil
		}
		return toolText(fmt.Sprintf("Spoke %d characters.", len(args.Text))), nil
	case "play_sound":
		var args struct {
			Name string `json:"name"`
		}
		if err := decodeArgs(call.Arguments, &args); err != nil {
			return nil, &rpcError{Code: -32602, Message: "invalid play_sound arguments"}
		}
		if args.Name == "" {
			args.Name = "chime"
		}
		if _, ok := earcon.Builtin(args.Name); !ok {
			return toolError("unknown sound; use one of: " + strings.Join(earcon.Names(), ", ")), nil
		}
		if err := s.audio.PlaySound(ctx, args.Name); err != nil {
			return toolError("sound failed"), nil
		}
		return toolText("Played " + args.Name + "."), nil
	case "set_volume":
		var args struct {
			Percent *int `json:"percent"`
		}
		if err := decodeArgs(call.Arguments, &args); err != nil {
			return nil, &rpcError{Code: -32602, Message: "invalid set_volume arguments"}
		}
		if args.Percent == nil || *args.Percent < 0 || *args.Percent > 100 {
			return toolError("percent must be an integer from 0 to 100"), nil
		}
		if err := s.audio.SetVolume(ctx, *args.Percent); err != nil {
			return toolError("volume change failed"), nil
		}
		return toolText("Volume set to " + strconv.Itoa(*args.Percent) + "%."), nil
	default:
		return nil, &rpcError{Code: -32602, Message: "unknown tool: " + call.Name}
	}
}

func decodeArgs(raw json.RawMessage, dst any) error {
	if len(raw) == 0 || string(raw) == "null" {
		raw = json.RawMessage(`{}`)
	}
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return err
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return errors.New("trailing data")
	}
	return nil
}

func toolText(text string) map[string]any {
	return map[string]any{
		"content": []map[string]string{{"type": "text", "text": text}},
		"isError": false,
	}
}

func toolError(text string) map[string]any {
	return map[string]any{
		"content": []map[string]string{{"type": "text", "text": text}},
		"isError": true,
	}
}

func toolDefs() []map[string]any {
	return []map[string]any{
		{
			"name":        "speak",
			"description": "Speak one short line through the Pi speaker. Blocks until playback finishes. Use this for cron reminders and other unprompted speech.",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"text": map[string]any{"type": "string", "minLength": 1, "maxLength": 2000},
				},
				"required":             []string{"text"},
				"additionalProperties": false,
			},
		},
		{
			"name":        "play_sound",
			"description": "Play a built-in local earcon through the Pi speaker.",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"name": map[string]any{"type": "string", "enum": earcon.Names(), "default": "chime"},
				},
				"additionalProperties": false,
			},
		},
		{
			"name":        "set_volume",
			"description": "Set the Pi speaker volume to an absolute percent. This changes the media sink level and persists until changed again.",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"percent": map[string]any{"type": "integer", "minimum": 0, "maximum": 100},
				},
				"required":             []string{"percent"},
				"additionalProperties": false,
			},
		},
	}
}

func marshalResponse(resp rpcResponse) json.RawMessage {
	raw, _ := json.Marshal(resp)
	return raw
}

func writeRPCError(w http.ResponseWriter, id json.RawMessage, code int, message string) {
	w.Header().Set("Content-Type", "application/json")
	resp := rpcResponse{JSONRPC: "2.0", ID: id, Error: &rpcError{Code: code, Message: message}}
	if resp.ID == nil {
		resp.ID = json.RawMessage("null")
	}
	_ = json.NewEncoder(w).Encode(resp)
}
