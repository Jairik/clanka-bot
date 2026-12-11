// Package hermes is the voice bridge's client for the pinned Hermes v1.0.0
// runtime. It creates or reuses one API-owned session, admits one durable run
// per utterance through POST /v1/runs, consumes that run's SSE event stream,
// and cancels exactly one run through POST /v1/runs/{id}/stop followed by an
// independent GET /v1/runs/{id} terminal confirmation. Closing an SSE
// connection is never used as the cancellation mechanism.
package hermes

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"
)

const (
	maxBodyBytes    = 8 << 10
	maxEventBytes   = 1 << 20
	maxRunBodyBytes = 4 << 20

	// admissionTimeout bounds session ensure plus one admission attempt chain.
	// Admission deliberately ignores the caller's cancellation so a barge-in
	// that arrives before the run id can still learn which run to stop.
	admissionTimeout = 10 * time.Second
	// stopTimeout bounds the targeted stop POST.
	stopTimeout = 5 * time.Second
	// confirmTimeout is the independent bound on GET /v1/runs/{id} polling.
	confirmTimeout = 5 * time.Second
	// admittedSessionTimeout bounds the one status read that learns which live
	// session the admission resolved to. A slow read must not delay the turn.
	admittedSessionTimeout = 2 * time.Second
)

var sessionPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)

var (
	// ErrRunNotFound reports that the runtime has no record of a run. It is a
	// positive identification that the run is gone, not an uncertain state.
	ErrRunNotFound = errors.New("hermes: run not found")
	// ErrSessionNotFound reports that the configured session does not exist.
	ErrSessionNotFound = errors.New("hermes: session not found")
	// ErrForeignRun reports a persisted run that belongs to another session.
	// The bridge never sends a stop for it.
	ErrForeignRun = errors.New("hermes: run belongs to another session")
	// ErrAdmissionUnconfirmed reports that every admission attempt failed
	// without a run id. The pinned API has no lookup-by-idempotency-key route,
	// so the bridge cannot name an admitted run after this outcome.
	ErrAdmissionUnconfirmed = errors.New("hermes: run admission not confirmed")
)

// HTTPError is a non-2xx API response. Body is a short, sanitized diagnostic.
type HTTPError struct {
	Status int
	Body   string
}

func (e *HTTPError) Error() string {
	if e.Body == "" {
		return fmt.Sprintf("hermes: HTTP %d", e.Status)
	}
	return fmt.Sprintf("hermes: HTTP %d: %s", e.Status, e.Body)
}

// Client talks to one core gateway and owns one configured session id.
type Client struct {
	base      string
	apiKey    string
	sessionID string
	http      *http.Client
	logger    *slog.Logger

	// readyMu serializes session creation and keeps a late core start from
	// racing two creates. ready is set only after a successful create/read.
	readyMu sync.Mutex
	ready   bool

	admissionTimeout time.Duration
	stopTimeout      time.Duration
	confirmTimeout   time.Duration
}

// New builds a client. The session id must be path-safe and stable across
// restarts; it is the transcript identity the stock Webapp continues.
func New(baseURL, apiKey, sessionID string, logger *slog.Logger) (*Client, error) {
	baseURL = strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if baseURL == "" {
		return nil, errors.New("hermes: base URL is required")
	}
	if _, err := url.ParseRequestURI(baseURL); err != nil {
		return nil, fmt.Errorf("hermes: invalid base URL: %w", err)
	}
	if strings.TrimSpace(apiKey) == "" {
		return nil, errors.New("hermes: API key is required")
	}
	if !sessionPattern.MatchString(sessionID) || strings.Contains(sessionID, "..") {
		return nil, fmt.Errorf("hermes: session id %q must match %s and contain no '..'", sessionID, sessionPattern)
	}
	if logger == nil {
		logger = slog.Default()
	}
	return &Client{
		base:             baseURL,
		apiKey:           apiKey,
		sessionID:        sessionID,
		logger:           logger,
		admissionTimeout: admissionTimeout,
		stopTimeout:      stopTimeout,
		confirmTimeout:   confirmTimeout,
		http: &http.Client{
			// Internal container traffic must not pick up a host HTTP proxy.
			Transport: &http.Transport{Proxy: nil},
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}, nil
}

// SessionID is the configured transcript identity.
func (c *Client) SessionID() string { return c.sessionID }

// EnsureSession creates the configured session id once. An existing session is
// success, so a restart keeps the same transcript instead of minting a new one.
func (c *Client) EnsureSession(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, c.admissionTimeout)
	defer cancel()
	c.readyMu.Lock()
	defer c.readyMu.Unlock()
	if c.ready {
		return nil
	}
	// No title: the Webapp derives one from the first turn, and a fixed title
	// would collide with any other API-owned voice session on the same home.
	body, _ := json.Marshal(map[string]string{
		"id":     c.sessionID,
		"source": "api_server",
	})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base+"/api/sessions", bytes.NewReader(body))
	if err != nil {
		return err
	}
	c.authorize(req)
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("hermes: create session: %w", err)
	}
	defer resp.Body.Close()
	switch resp.StatusCode {
	case http.StatusCreated, http.StatusOK:
		c.ready = true
		return nil
	case http.StatusConflict:
		// Existing session (or a retired id, which the GET below reports).
		if err := c.CheckSession(ctx); err != nil {
			return err
		}
		c.ready = true
		return nil
	default:
		return httpErrorFrom(resp)
	}
}

// CheckSession validates that the configured session exists. It is the
// startup validation and the GET half of EnsureSession's conflict handling.
func (c *Client) CheckSession(ctx context.Context) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.base+"/api/sessions/"+url.PathEscape(c.sessionID), nil)
	if err != nil {
		return err
	}
	c.authorize(req)
	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("hermes: read session: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return ErrSessionNotFound
	}
	if resp.StatusCode != http.StatusOK {
		return httpErrorFrom(resp)
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, maxBodyBytes))
	return nil
}

// StartRun admits one durable run tied to the configured session. A retry
// carries the same Idempotency-Key, so a lost response returns the original run
// instead of duplicating the user turn. The caller must generate one stable key
// per utterance and reuse it for every attempt.
//
// If every attempt fails without a run id, the pinned runtime has no
// lookup-by-idempotency-key route in this contract; ErrAdmissionUnconfirmed is
// returned and the bridge cannot name the possibly-admitted run. It does not
// persist prompt text or fall back to a session-wide stop.
func (c *Client) StartRun(ctx context.Context, text, idempotencyKey string) (string, error) {
	if strings.TrimSpace(text) == "" {
		return "", errors.New("hermes: run input is required")
	}
	if strings.TrimSpace(idempotencyKey) == "" {
		return "", errors.New("hermes: idempotency key is required")
	}
	body := map[string]any{
		"input":      text,
		"session_id": c.sessionID,
	}
	headers := map[string]string{"Idempotency-Key": idempotencyKey}
	var out struct {
		RunID string `json:"run_id"`
		ID    string `json:"id"`
	}
	err := c.doRetry(ctx, func() error {
		out = struct {
			RunID string `json:"run_id"`
			ID    string `json:"id"`
		}{}
		return c.doJSONHeaders(ctx, http.MethodPost, "/v1/runs", body, headers, &out)
	})
	if err != nil {
		return "", fmt.Errorf("%w: %w", ErrAdmissionUnconfirmed, err)
	}
	runID := strings.TrimSpace(out.RunID)
	if runID == "" {
		runID = strings.TrimSpace(out.ID)
	}
	if runID == "" {
		return "", fmt.Errorf("%w: response has no run_id", ErrAdmissionUnconfirmed)
	}
	return runID, nil
}

// RunStatus is the pollable state of one run.
type RunStatus struct {
	ID                  string `json:"run_id"`
	Status              string `json:"status"`
	SessionID           string `json:"session_id"`
	AdmissionID         string `json:"admission_id"`
	ExecutionGeneration *int64 `json:"execution_generation"`
	Output              string `json:"output"`
	Error               string `json:"error"`
	LastEvent           string `json:"last_event"`
	Interrupted         bool   `json:"interrupted"`
}

// RunOwnership is the transcript evidence a persisted run is checked against.
// ParentSessionID is the configured session id. AdmittedSessionID is the live
// session the run was admitted into when Hermes rotated the transcript through
// compression; it is optional for markers written before rotation tracking.
type RunOwnership struct {
	ParentSessionID   string
	AdmittedSessionID string
}

// Terminal reports whether no more work remains for the run.
func (s RunStatus) Terminal() bool {
	switch s.Status {
	case "completed", "failed", "cancelled", "interrupted":
		return true
	}
	return false
}

// Gone reports a positively identified run that the runtime no longer has.
func (s RunStatus) Gone() bool { return s.Status == "gone" || s.Status == "not_found" }

// TerminalOrGone reports a confirmed final disposition.
func (s RunStatus) TerminalOrGone() bool { return s.Terminal() || s.Gone() }

// Status reads one run's current state. A 404 is a positive gone result.
func (c *Client) Status(ctx context.Context, runID string) (RunStatus, error) {
	if strings.TrimSpace(runID) == "" {
		return RunStatus{}, errors.New("hermes: run id is required")
	}
	var out RunStatus
	err := c.doJSON(ctx, http.MethodGet, "/v1/runs/"+url.PathEscape(runID), nil, &out)
	var apiErr *HTTPError
	if errors.As(err, &apiErr) && apiErr.Status == http.StatusNotFound {
		return RunStatus{ID: runID, Status: "gone"}, nil
	}
	if err != nil {
		return RunStatus{}, err
	}
	if out.ID == "" {
		out.ID = runID
	}
	return out, nil
}

// StopRun interrupts one run with the pinned stop endpoint. A 200 means the
// stop was accepted, not that the upstream work is already gone; callers must
// still observe a terminal status. A 404 is a positive gone result.
func (c *Client) StopRun(ctx context.Context, runID string) error {
	err := c.doJSON(ctx, http.MethodPost, "/v1/runs/"+url.PathEscape(runID)+"/stop", nil, nil)
	var apiErr *HTTPError
	if errors.As(err, &apiErr) && apiErr.Status == http.StatusNotFound {
		return ErrRunNotFound
	}
	return err
}

// inactiveStop identifies a conflict that still needs status confirmation.
func inactiveStop(err error) bool {
	var apiErr *HTTPError
	return errors.As(err, &apiErr) && apiErr.Status == http.StatusConflict
}

// WaitTerminal polls GET /v1/runs/{id} until it reports a terminal status or a
// 404. It is independently bounded by timeout and returns an error rather than
// claiming success when the runtime never confirms.
func (c *Client) WaitTerminal(ctx context.Context, runID string, timeout time.Duration) (RunStatus, error) {
	if timeout <= 0 {
		timeout = c.confirmTimeout
	}
	deadline := time.Now().Add(timeout)
	var lastErr error
	for {
		status, err := c.Status(ctx, runID)
		if err == nil {
			if status.TerminalOrGone() {
				return status, nil
			}
		} else if errors.Is(err, ErrRunNotFound) {
			return RunStatus{ID: runID, Status: "gone"}, nil
		} else {
			lastErr = err
		}
		if time.Now().After(deadline) {
			if lastErr != nil {
				return RunStatus{}, fmt.Errorf("hermes: run %s did not confirm within %s: %w", runID, timeout, lastErr)
			}
			return RunStatus{}, fmt.Errorf("hermes: run %s did not confirm within %s", runID, timeout)
		}
		select {
		case <-ctx.Done():
			return RunStatus{}, ctx.Err()
		case <-time.After(100 * time.Millisecond):
		}
	}
}

// GetRun reads one run and verifies its session belongs to the expected
// transcript. A session matches the configured parent, the admitted session a
// previous process recorded, or a live compression descendant of the parent.
// The descendant check follows parent_session_id through GET
// /api/sessions/{id} and requires every hop to be a compression edge, so a
// fork or an unrelated session is still refused as ErrForeignRun.
func (c *Client) GetRun(ctx context.Context, owner RunOwnership, runID string) (RunStatus, error) {
	status, err := c.Status(ctx, runID)
	if err != nil {
		return RunStatus{}, err
	}
	if status.Gone() {
		return status, nil
	}
	if status.SessionID == "" {
		return status, errors.New("hermes: run status lacks session identity")
	}
	owned, err := c.ownsSession(ctx, owner, status.SessionID)
	if err != nil {
		return status, err
	}
	if !owned {
		return status, ErrForeignRun
	}
	return status, nil
}

const (
	// compressionEndReason marks the parent row of a compression rotation. The
	// pinned API exposes it on GET /api/sessions/{id}; a fork or reset child
	// has a different (or empty) reason and is never treated as a rotation.
	compressionEndReason = "compression"
	// maxCompressionHops bounds the lineage walk. Each automatic compression
	// adds one hop; eight is well past any chain a voice session reaches.
	maxCompressionHops = 8
)

// ownsSession reports whether got is the configured parent, the admitted
// session, or a verified compression continuation of the parent.
func (c *Client) ownsSession(ctx context.Context, owner RunOwnership, got string) (bool, error) {
	parent := strings.TrimSpace(owner.ParentSessionID)
	admitted := strings.TrimSpace(owner.AdmittedSessionID)
	if parent == "" {
		return false, errors.New("hermes: expected session id is required")
	}
	if got == parent {
		return true, nil
	}
	if admitted != "" && got == admitted {
		return true, nil
	}
	return c.isCompressionDescendant(ctx, got, parent)
}

// isCompressionDescendant walks the parent_session_id chain exposed by
// GET /api/sessions/{id}. Every hop must be a compression continuation of the
// next session: the next row's end_reason is compression. A 404 means the
// chain cannot prove ownership, which is a foreign result rather than a
// transient failure.
func (c *Client) isCompressionDescendant(ctx context.Context, child, parent string) (bool, error) {
	current := child
	for hop := 0; hop < maxCompressionHops; hop++ {
		info, err := c.sessionInfo(ctx, current)
		if err != nil {
			if isNotFound(err) {
				return false, nil
			}
			return false, err
		}
		next := strings.TrimSpace(info.ParentSessionID)
		if next == "" {
			return false, nil
		}
		edge, err := c.sessionInfo(ctx, next)
		if err != nil {
			if isNotFound(err) {
				return false, nil
			}
			return false, err
		}
		if edge.EndReason != compressionEndReason {
			return false, nil
		}
		if next == parent {
			return true, nil
		}
		current = next
	}
	return false, nil
}

// sessionInfo is the ownership-relevant part of GET /api/sessions/{id}.
type sessionInfo struct {
	ID              string `json:"id"`
	ParentSessionID string `json:"parent_session_id"`
	EndReason       string `json:"end_reason"`
}

func (c *Client) sessionInfo(ctx context.Context, sessionID string) (sessionInfo, error) {
	var out struct {
		Session sessionInfo `json:"session"`
	}
	path := "/api/sessions/" + url.PathEscape(sessionID)
	if err := c.doJSON(ctx, http.MethodGet, path, nil, &out); err != nil {
		return sessionInfo{}, err
	}
	if out.Session.ID == "" {
		out.Session.ID = sessionID
	}
	return out.Session, nil
}

func isNotFound(err error) bool {
	var apiErr *HTTPError
	return errors.As(err, &apiErr) && apiErr.Status == http.StatusNotFound
}

// ReconcileRun settles a persisted run from an earlier process. It refuses to
// affect a run from a different transcript. It stops a live run or resolves an
// unknown execution left by a core crash. The caller clears its marker only
// after an independent terminal or gone result.
func (c *Client) ReconcileRun(ctx context.Context, owner RunOwnership, runID string, timeout time.Duration) (RunStatus, error) {
	if timeout <= 0 {
		timeout = c.confirmTimeout
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	status, err := c.GetRun(ctx, owner, runID)
	if err != nil {
		return status, err
	}
	if status.Gone() {
		return status, nil
	}
	if status.Terminal() {
		return status, nil
	}
	if status.Status != "unknown" {
		err := c.StopRun(ctx, runID)
		if !inactiveStop(err) {
			if err != nil && !errors.Is(err, ErrRunNotFound) {
				return status, err
			}
			return c.WaitTerminal(ctx, runID, timeout)
		}
		// The core may have restarted between the status read and the stop.
		status, err = c.GetRun(ctx, owner, runID)
		if err != nil || status.TerminalOrGone() {
			return status, err
		}
	}
	if status.Status == "unknown" {
		if status.AdmissionID == "" || status.ExecutionGeneration == nil {
			return status, errors.New("hermes: unknown execution lacks admission identity")
		}
		// Hermes matches both fields against the persisted admission before resolving it.
		body := map[string]any{
			"admission_id":         status.AdmissionID,
			"execution_generation": *status.ExecutionGeneration,
		}
		path := "/v1/runs/" + url.PathEscape(runID) + "/resolve-unknown"
		if err := c.doJSON(ctx, http.MethodPost, path, body, nil); err != nil {
			return status, err
		}
	}
	return c.WaitTerminal(ctx, runID, timeout)
}

// Event is one decoded SSE frame. Only delta and output fields carry response
// text; tool, progress and commentary frames are never spoken.
type Event struct {
	Name string
	Data map[string]any
	Raw  string
}

// String returns a short data field, or "".
func (e Event) String(key string) string {
	value, _ := e.Data[key].(string)
	return value
}

// Turn is one admitted run owned by this process.
type Turn struct {
	client          *Client
	runID           string
	sessionID       string
	parentSessionID string
	ctx             context.Context
	cancel          context.CancelFunc

	streamMu sync.Mutex
	stream   *EventStream

	mu        sync.Mutex
	terminal  bool
	status    string
	err       error
	stopOnce  sync.Once
	stopErr   error
	closeOnce sync.Once
	closeErr  error
}

// StartTurn ensures the session, admits one run, and returns its handle. The
// admission ignores caller cancellation and is bounded by admissionTimeout, so
// a barge-in before the run id still receives the id it must stop. The bridge
// checks ctx.Err after admission and issues the targeted stop itself.
func (c *Client) StartTurn(ctx context.Context, text, idempotencyKey string) (*Turn, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	// One bounded window covers session ensure, every admission retry, and the
	// response. It ignores caller cancellation so a barge-in can still learn the
	// run id it must stop.
	admitCtx, cancelAdmit := context.WithTimeout(context.WithoutCancel(ctx), c.admissionTimeout)
	defer cancelAdmit()
	if err := c.EnsureSession(admitCtx); err != nil {
		return nil, fmt.Errorf("hermes: ensure session: %w", err)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	runID, err := c.StartRun(admitCtx, text, idempotencyKey)
	if err != nil {
		return nil, err
	}
	// The admission resolves a configured parent to its live compression child
	// on the runtime side. Read the admitted session back once so the caller
	// persists the identity the run actually belongs to; an older runtime or a
	// transient read failure falls back to the configured id, and the
	// reconciler's lineage check still accepts a rotated child.
	admitted := c.sessionID
	sessionCtx, cancelSession := context.WithTimeout(context.WithoutCancel(ctx), admittedSessionTimeout)
	status, statusErr := c.Status(sessionCtx, runID)
	cancelSession()
	if statusErr == nil {
		if id := strings.TrimSpace(status.SessionID); id != "" {
			admitted = id
		}
	} else {
		c.logger.Debug("hermes: admitted session unresolved", "run_id", runID, "error", statusErr.Error())
	}
	turnCtx, cancel := context.WithCancel(ctx)
	return &Turn{
		client:          c,
		runID:           runID,
		sessionID:       admitted,
		parentSessionID: c.sessionID,
		ctx:             turnCtx,
		cancel:          cancel,
	}, nil
}

// RunID is the targeted run identity used by stop and status.
func (t *Turn) RunID() string { return t.runID }

// SessionID is the live session this run was admitted into. After a
// compression rotation it is the child, not the configured parent.
func (t *Turn) SessionID() string { return t.sessionID }

// ParentSessionID is the configured transcript identity this run descends
// from.
func (t *Turn) ParentSessionID() string { return t.parentSessionID }

// Events opens the run's SSE event stream. The server replays events buffered
// before this call, so an event sent between admission and this request is not
// lost.
func (t *Turn) Events() (*EventStream, error) {
	if t == nil || t.client == nil {
		return nil, errors.New("hermes: turn is not configured")
	}
	t.streamMu.Lock()
	defer t.streamMu.Unlock()
	if t.stream != nil {
		return t.stream, nil
	}
	stream, err := t.client.Events(t.ctx, t.runID)
	if err != nil {
		return nil, err
	}
	t.stream = stream
	return stream, nil
}

// Next returns the next event from the run stream. io.EOF means the stream
// closed; io.ErrUnexpectedEOF means it closed before a terminal run event.
func (t *Turn) Next() (Event, error) {
	if t == nil {
		return Event{}, errors.New("hermes: turn is not configured")
	}
	if _, err := t.Events(); err != nil {
		if t.ctx != nil && t.ctx.Err() != nil {
			return Event{}, io.EOF
		}
		return Event{}, err
	}
	for {
		event, err := t.stream.Next()
		if err != nil {
			if t.ctx != nil && t.ctx.Err() != nil {
				return Event{}, io.EOF
			}
			if errors.Is(err, io.EOF) {
				t.mu.Lock()
				wasTerminal := t.terminal
				t.mu.Unlock()
				if wasTerminal {
					return Event{}, io.EOF
				}
				return Event{}, io.ErrUnexpectedEOF
			}
			return Event{}, err
		}
		switch event.Name {
		case "run.completed", "run.failed", "run.cancelled", "run.interrupted":
			t.mu.Lock()
			t.terminal = true
			t.status = strings.TrimPrefix(event.Name, "run.")
			if event.Name == "run.failed" {
				t.err = fmt.Errorf("hermes: run failed: %s", eventMessage(event))
			}
			t.mu.Unlock()
		case "error":
			t.mu.Lock()
			if t.err == nil {
				t.err = fmt.Errorf("hermes: %s", eventMessage(event))
			}
			t.mu.Unlock()
		}
		return event, nil
	}
}

// Status is the terminal run status once observed.
func (t *Turn) Status() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.status
}

// Terminal reports whether a terminal run event has been observed.
func (t *Turn) Terminal() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.terminal
}

// Err returns a turn-level error from an error or failed terminal event.
func (t *Turn) Err() error {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.err
}

// Stop posts the targeted stop for this turn's run id. It is idempotent.
func (t *Turn) Stop(ctx context.Context) error {
	if t == nil || t.runID == "" {
		return errors.New("hermes: stop without run id")
	}
	t.stopOnce.Do(func() {
		t.stopErr = t.client.StopRun(ctx, t.runID)
	})
	return t.stopErr
}

// Confirm polls the runtime for a terminal or gone status. It is the
// independent confirmation used after a stop and after a stream ends without a
// terminal frame. It has its own timeout, so a cancelled parent context cannot
// turn an uncertain outcome into a confirmed one.
func (t *Turn) Confirm(ctx context.Context) (RunStatus, error) {
	if t == nil || t.runID == "" {
		return RunStatus{}, errors.New("hermes: confirm without run id")
	}
	confirmCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), t.client.confirmTimeout)
	defer cancel()
	return t.client.WaitTerminal(confirmCtx, t.runID, t.client.confirmTimeout)
}

// CancelAndWait posts a targeted stop and always polls GET /v1/runs/{id} for a
// terminal or gone result. A stop response or a stream EOF alone is not
// treated as cancellation. The caller clears its ownership marker only when
// this returns nil.
func (t *Turn) CancelAndWait(ctx context.Context) error {
	if t == nil {
		return nil
	}
	if t.runID == "" {
		t.Close()
		return errors.New("hermes: cancel without run id")
	}
	if t.Terminal() {
		t.Close()
		return nil
	}
	// Close the local SSE reader first. It frees the microphone path and lets
	// the runtime's upstream request observe the disconnect; the targeted stop
	// and the independent status poll below are still the cancellation proof.
	_ = t.Close()
	stopCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), t.client.stopTimeout)
	err := t.Stop(stopCtx)
	cancel()
	if err != nil && !errors.Is(err, ErrRunNotFound) && !inactiveStop(err) {
		// The stop could have raced a terminal transition. Confirm before
		// reporting a cancellation failure.
		status, confirmErr := t.Confirm(ctx)
		if confirmErr == nil && status.TerminalOrGone() {
			return nil
		}
		return err
	}
	status, confirmErr := t.Confirm(ctx)
	if confirmErr != nil {
		// A terminal frame observed on the stream is a confirmed terminal
		// status even if the independent poll failed.
		if t.Terminal() {
			return nil
		}
		return confirmErr
	}
	if !status.TerminalOrGone() {
		return fmt.Errorf("hermes: run %s did not reach a terminal state", t.runID)
	}
	return nil
}

// Close releases the local event stream. It never sends an upstream stop;
// callers that own a live run use CancelAndWait or Stop.
func (t *Turn) Close() error {
	if t == nil {
		return nil
	}
	t.closeOnce.Do(func() {
		if t.cancel != nil {
			t.cancel()
		}
		t.streamMu.Lock()
		stream := t.stream
		t.streamMu.Unlock()
		if stream != nil {
			t.closeErr = stream.Close()
		}
	})
	return t.closeErr
}

// authorize adds the bearer the pinned gateway requires.
func (c *Client) authorize(req *http.Request) {
	req.Header.Set("Authorization", "Bearer "+c.apiKey)
}

// Events opens the run event stream. The server replays buffered events, so a
// stream opened right after admission loses nothing.
func (c *Client) Events(ctx context.Context, runID string) (*EventStream, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet,
		c.base+"/v1/runs/"+url.PathEscape(runID)+"/events", nil)
	if err != nil {
		return nil, err
	}
	c.authorize(req)
	req.Header.Set("Accept", "text/event-stream")
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("hermes: events: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		return nil, httpErrorFrom(resp)
	}
	return &EventStream{
		body:   resp.Body,
		reader: bufio.NewReaderSize(resp.Body, 64<<10),
	}, nil
}

// EventStream is one open run SSE stream.
type EventStream struct {
	body   io.ReadCloser
	reader *bufio.Reader
	mu     sync.Mutex
}

// Next returns the next event. io.EOF means the server closed the stream.
func (s *EventStream) Next() (Event, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var eventName string
	var dataLines []string
	for {
		line, err := s.reader.ReadString('\n')
		if err != nil {
			if errors.Is(err, io.EOF) && (eventName != "" || len(dataLines) > 0) {
				break
			}
			return Event{}, err
		}
		line = strings.TrimRight(line, "\r\n")
		switch {
		case line == "":
			if eventName == "" && len(dataLines) == 0 {
				continue
			}
			return decodeEvent(eventName, strings.Join(dataLines, "\n"))
		case strings.HasPrefix(line, ":"):
			// Keepalive or stream-closed comment.
			if strings.Contains(line, "stream closed") {
				return Event{}, io.EOF
			}
		case strings.HasPrefix(line, "event:"):
			eventName = strings.TrimSpace(strings.TrimPrefix(line, "event:"))
		case strings.HasPrefix(line, "data:"):
			dataLines = append(dataLines, strings.TrimSpace(strings.TrimPrefix(line, "data:")))
			total := 0
			for _, data := range dataLines {
				total += len(data)
			}
			if total > maxEventBytes {
				return Event{}, errors.New("hermes: SSE event too large")
			}
		}
	}
	return decodeEvent(eventName, strings.Join(dataLines, "\n"))
}

// Close releases the SSE connection. It closes the body without taking the
// reader lock: Next may be blocked in a body read, and closing the body is what
// unblocks it.
func (s *EventStream) Close() error {
	return s.body.Close()
}

func decodeEvent(name, data string) (Event, error) {
	if data == "[DONE]" {
		return Event{Name: "done", Raw: data}, nil
	}
	if strings.TrimSpace(data) == "" {
		return Event{Name: name, Data: map[string]any{}}, nil
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(data), &payload); err != nil {
		return Event{}, fmt.Errorf("hermes: decode event: %w", err)
	}
	if eventName, ok := payload["event"].(string); ok && eventName != "" {
		name = eventName
	} else if eventName, ok := payload["type"].(string); ok && eventName != "" && name == "" {
		name = eventName
	}
	return Event{Name: name, Data: payload, Raw: data}, nil
}

func eventMessage(event Event) string {
	for _, key := range []string{"message", "error", "text", "detail"} {
		if message := event.String(key); message != "" {
			return message
		}
	}
	return "stream error"
}

func httpErrorFrom(resp *http.Response) error {
	body, _ := io.ReadAll(io.LimitReader(resp.Body, maxBodyBytes))
	text := strings.TrimSpace(string(body))
	var payload struct {
		Error struct {
			Message string `json:"message"`
			Code    string `json:"code"`
		} `json:"error"`
	}
	if json.Unmarshal(body, &payload) == nil && payload.Error.Message != "" {
		text = payload.Error.Message
		if payload.Error.Code != "" {
			text += " (" + payload.Error.Code + ")"
		}
	}
	if len(text) > 300 {
		text = text[:300]
	}
	return &HTTPError{Status: resp.StatusCode, Body: text}
}

func (c *Client) doJSON(ctx context.Context, method, path string, body any, out any) error {
	return c.doJSONHeaders(ctx, method, path, body, nil, out)
}

func (c *Client) doJSONHeaders(ctx context.Context, method, path string, body any, headers map[string]string, out any) error {
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return fmt.Errorf("hermes: encode request: %w", err)
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.base+path, reader)
	if err != nil {
		return fmt.Errorf("hermes: request: %w", err)
	}
	c.authorize(req)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for key, value := range headers {
		req.Header.Set(key, value)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		// Do not include the path: session ids live there and logs are shared.
		return fmt.Errorf("hermes: %s request: %w", method, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return httpErrorFrom(resp)
	}
	if out == nil {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, maxBodyBytes))
		return nil
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, maxRunBodyBytes)).Decode(out); err != nil {
		return fmt.Errorf("hermes: decode response: %w", err)
	}
	return nil
}

// doRetry retries transport errors, 429 and 5xx responses. A 4xx is returned
// at once: retrying a refused admission cannot make it valid. The closure
// reuses the same Idempotency-Key, so a retry after a lost response asks the
// runtime to return the original run.
func (c *Client) doRetry(ctx context.Context, fn func() error) error {
	var last error
	for attempt := 0; attempt < 3; attempt++ {
		if err := fn(); err != nil {
			last = err
			var apiErr *HTTPError
			if errors.As(err, &apiErr) && apiErr.Status < 500 && apiErr.Status != http.StatusTooManyRequests {
				return err
			}
			if ctx.Err() != nil {
				return ctx.Err()
			}
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(time.Duration(attempt+1) * 200 * time.Millisecond):
			}
			continue
		}
		return nil
	}
	return last
}
