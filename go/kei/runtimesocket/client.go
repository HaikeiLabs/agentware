package runtimesocket

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/haikeilabs/agentware/go/kei/evaluator"
)

// Names and values shared with the Python and TypeScript clients.
const (
	DefaultSocketPath        = "/run/kei-proxy/runtime.sock"
	SocketPathEnv            = "KEI_RUNTIME_SOCKET_PATH"
	ServicePrincipalNameEnv  = "KEI_SERVICE_PRINCIPAL_NAME"
	ServicePrincipalIDEnv    = "KEI_SERVICE_PRINCIPAL_ID"
	SessionHeader            = "X-Kei-Session"
	SessionSchema            = "kei.session/v2"
	AuthorizeRequestSchema   = "kei.authorize-request/v1"
	AuthorizeResponseSchema  = "kei.authorize-response/v1"
	PolicyBundleStatusSchema = "kei.policy-bundle-status/v1"
	// CredentialReleaseRequestSchema is the schema for POST /v1/credentials:release requests.
	CredentialReleaseRequestSchema = "kei.credential-release-request/v1"
	// CredentialReleaseResponseSchema is the schema for POST /v1/credentials:release responses.
	CredentialReleaseResponseSchema = "kei.credential-release-response/v1"
	// SessionNotFound is the daemon code for a session it no longer knows.
	SessionNotFound = "session_not_found"
	// InvalidRequest is the daemon code for a request it refuses to decode.
	InvalidRequest = "invalid_request"
	// TraceFeature is the session feature of a daemon that accepts trace on
	// authorize and credential release.
	TraceFeature = "trace_v1"

	// DefaultTimeout bounds session, authorize, model-list and status calls.
	DefaultTimeout = 10 * time.Second
	// DefaultModelTimeout bounds a chat completion, and is the idle limit
	// between lines of a streamed one.
	DefaultModelTimeout = 120 * time.Second
)

// ReleaseRequest is the request body for POST /v1/credentials:release.
// Exactly one of Tool or ConnectorID+Capability must be set. Resource is
// required when a credential is requested.
type ReleaseRequest struct {
	// Tool is the harness tool name.
	Tool string
	// ConnectorID is the connector to release a credential for. For a
	// registered connector_binding tool, leave it and Capability empty and
	// set Tool and ToolArgs: kei-proxy 0.12.0 or later derives the connector
	// from the tool's binding and the capability from its plan, and the
	// request carries no connector object. ConnectorID and Capability are
	// set together or not at all.
	ConnectorID string
	// Capability is the capability on that connector, e.g. "read".
	Capability string
	// Resource is the resource the provider call targets.
	Resource string

	// Audit context (optional, as in /v1/authorize).
	SpanID          string
	ParentSpan      string
	DelegationDepth int
	// AgentRunID and ParentAgentRunID name the agent run, as on authorize.
	AgentRunID       string
	ParentAgentRunID string
	Framework        string
	ToolArgsDigest   string
	// ToolArgs and ToolContext are local-only inputs for complete plan checks.
	ToolArgs    map[string]any
	ToolContext map[string]any
}

// Credential is a released connector credential value. It is short-lived
// and must never be logged or printed.
type Credential struct {
	ConnectorID  string `json:"connector_id"`
	Issuer       string `json:"issuer"`
	Resource     string `json:"resource"`
	AccountModel string `json:"account_model"`
	AccessToken  string `json:"access_token"`
	ExpiresAt    string `json:"expires_at"`
}

// ReleaseResult is the parsed response from POST /v1/credentials:release.
// On allow, Credential is non-nil. On deny, ReasonCode is set and Credential
// is nil. Transport failures are returned as error, never a ReleaseResult.
type ReleaseResult struct {
	Decision    string      `json:"decision"`
	ReasonCode  string      `json:"reason_code,omitempty"`
	Reason      string      `json:"reason,omitempty"`
	Credential  *Credential `json:"credential,omitempty"`
	PolicyID    string      `json:"policy_id,omitempty"`
	BundleState string      `json:"bundle_state"`
}

// baseURL is the request URL host; the Unix-socket dialer ignores it.
const baseURL = "http://kei-proxy"

// maxResponseBytes bounds a non-streamed answer and one streamed line.
const maxResponseBytes = 8 << 20

// Identity is who a runtime session is for: a harness Source and the user's
// id there.
type Identity struct {
	Source     string
	ExternalID string
}

func (i Identity) sessionKey() [3]string {
	return [3]string{"user", i.Source, i.ExternalID}
}

func (i Identity) validate() error {
	if strings.TrimSpace(i.Source) == "" || strings.TrimSpace(i.ExternalID) == "" {
		return ErrInvalidIdentity
	}
	return nil
}

// sessionFields is the kei.session/v2 body fields a user session sends,
// beyond the schema.
func (i Identity) sessionFields() map[string]any {
	return map[string]any{"source": i.Source, "external_id": i.ExternalID}
}

// fillSubject puts the user into the session opened for it.
func (i Identity) fillSubject(s *Session) {
	s.Source, s.ExternalID = i.Source, i.ExternalID
}

// Session is a named daemon session, as PUT /v1/session returned it. A user
// session carries Source and ExternalID; a service-principal session leaves
// them empty and carries ServicePrincipal.
type Session struct {
	Source     string
	ExternalID string
	SessionID  string
	// AcceptsTrace reports that the daemon listed trace_v1 in the session's
	// features: only then are agent run IDs sent, because an older kei-proxy
	// refuses a request that carries them.
	AcceptsTrace bool
	// ServicePrincipal is the service principal the session was opened for,
	// when it was; nil for a user session.
	ServicePrincipal *ServicePrincipalIdentity
}

// Identity is the user the session was opened for, Source and ExternalID.
// A service-principal session has no user and returns the zero Identity.
// Use Subject() to forget or reopen any session.
func (s Session) Identity() Identity {
	return Identity{Source: s.Source, ExternalID: s.ExternalID}
}

// Subject is who the session was opened for: the user for a user session,
// the service principal for a service-principal session.
func (s Session) Subject() SessionIdentity {
	if s.ServicePrincipal != nil {
		p := *s.ServicePrincipal
		return p
	}
	return Identity{Source: s.Source, ExternalID: s.ExternalID}
}

// isNamed reports whether the session names its subject and has a daemon
// session id.
func (s Session) isNamed() bool {
	return s.SessionID != "" && s.Subject().validate() == nil
}

// Client talks to the kei-proxy daemon over its Unix socket. The zero value
// is usable; it is safe for concurrent use and must not be copied after first
// use. One session is cached per (source, external id), and one per service
// principal, as in the TypeScript SDK. Every failure is an *Error, never a
// partial answer.
type Client struct {
	// SocketPath is the daemon's socket. Default: KEI_RUNTIME_SOCKET_PATH
	// (read from Env), then DefaultSocketPath.
	SocketPath string
	// Timeout bounds session, authorize, model-list and status calls.
	// Default DefaultTimeout.
	Timeout time.Duration
	// ModelTimeout bounds a chat completion, and the wait for each line of a
	// streamed one. Default DefaultModelTimeout.
	ModelTimeout time.Duration
	// Env is where KEI_RUNTIME_TOKEN and KEI_RUNTIME_SOCKET_PATH are read.
	// Nil means the process environment. The token is read on every request.
	Env map[string]string

	mu       sync.Mutex
	sessions map[[3]string]Session

	httpOnce sync.Once
	http     *http.Client
}

// String names only the socket path.
func (c *Client) String() string {
	return fmt.Sprintf("runtimesocket.Client{SocketPath: %q}", c.ResolvedSocketPath())
}

// GoString names only the socket path.
func (c *Client) GoString() string { return c.String() }

// lookupEnv reads key from env; a nil env is the process environment.
func lookupEnv(env map[string]string, key string) string {
	if env != nil {
		return env[key]
	}
	return os.Getenv(key)
}

// ResolvedSocketPath is the socket the client dials: SocketPath, else
// KEI_RUNTIME_SOCKET_PATH, else DefaultSocketPath.
func (c *Client) ResolvedSocketPath() string {
	if c.SocketPath != "" {
		return c.SocketPath
	}
	if p := lookupEnv(c.Env, SocketPathEnv); p != "" {
		return p
	}
	return DefaultSocketPath
}

func (c *Client) timeout() time.Duration {
	if c.Timeout > 0 {
		return c.Timeout
	}
	return DefaultTimeout
}

func (c *Client) modelTimeout() time.Duration {
	if c.ModelTimeout > 0 {
		return c.ModelTimeout
	}
	return DefaultModelTimeout
}

// OpenSession creates, or reuses, the daemon session for identity. An
// Identity opens a user session (source/external_id); a
// ServicePrincipalIdentity opens a service-principal session that sends only
// its name or id. A pointer form behaves like its value; a nil identity is
// ErrInvalidIdentity.
func (c *Client) OpenSession(ctx context.Context, identity SessionIdentity) (Session, error) {
	if nilIdentity(identity) {
		return Session{}, fmt.Errorf("open session: %w", ErrInvalidIdentity)
	}
	if err := identity.validate(); err != nil {
		return Session{}, fmt.Errorf("open session: %w", err)
	}
	key := identity.sessionKey()
	c.mu.Lock()
	cached, ok := c.sessions[key]
	c.mu.Unlock()
	if ok {
		return cached, nil
	}
	body := map[string]any{"schema": SessionSchema}
	for k, v := range identity.sessionFields() {
		body[k] = v
	}
	resp, err := c.send(ctx, http.MethodPut, "/v1/session", "", body, c.timeout())
	if err != nil {
		return Session{}, err
	}
	parsed, err := resp.object()
	if err != nil {
		return Session{}, err
	}
	sessionID, _ := parsed["session_id"].(string)
	if parsed["schema"] != SessionSchema || sessionID == "" {
		return Session{}, malformed("the daemon returned an invalid session")
	}
	features, _ := parsed["features"].([]any)
	session := Session{SessionID: sessionID, AcceptsTrace: slices.Contains(features, any(TraceFeature))}
	identity.fillSubject(&session)
	c.mu.Lock()
	if c.sessions == nil {
		c.sessions = make(map[[3]string]Session)
	}
	c.sessions[key] = session
	c.mu.Unlock()
	return session, nil
}

// PushTranscriptRecords appends SDK transcript records through the authenticated
// local serve socket. agentRunID and every record's trace.agent_run_id must
// match; the daemon enforces that invariant again.
func (c *Client) PushTranscriptRecords(ctx context.Context, agentRunID string, records []json.RawMessage) error {
	if len(records) == 0 {
		return errors.New("transcript records are required")
	}
	return c.pushTranscriptRequest(ctx, agentRunID, records, false)
}

// CloseTranscriptSession sends C10's close-only request after the caller has
// flushed all transcript records for this run.
func (c *Client) CloseTranscriptSession(ctx context.Context, agentRunID string) error {
	return c.pushTranscriptRequest(ctx, agentRunID, nil, true)
}

func (c *Client) pushTranscriptRequest(ctx context.Context, agentRunID string, records []json.RawMessage, sessionClosed bool) error {
	if agentRunID == "" || (len(records) == 0 && !sessionClosed) {
		return errors.New("agent_run_id and transcript records are required")
	}
	encodedRecords := make([]any, len(records))
	for i, record := range records {
		if !json.Valid(record) {
			return errors.New("transcript record is not valid JSON")
		}
		encodedRecords[i] = json.RawMessage(record)
	}
	body := map[string]any{"agent_run_id": agentRunID, "records": encodedRecords}
	if sessionClosed {
		body["session_closed"] = true
	}
	resp, err := c.send(ctx, http.MethodPost, "/v1/transcript-records", "", body, c.timeout())
	if err != nil {
		return err
	}
	return resp.check()
}

// CloseSession ends session on the daemon. A session the daemon already ended
// is not an error.
func (c *Client) CloseSession(ctx context.Context, session Session) error {
	c.forget(session)
	resp, err := c.send(ctx, http.MethodDelete, "/v1/session", session.SessionID, nil, c.timeout())
	if err != nil {
		return err
	}
	if resp.status == http.StatusNotFound && errorCode(resp.body) == SessionNotFound {
		return nil
	}
	return resp.check()
}

// ForgetSession drops the cached session for identity; the next OpenSession
// opens a new one. A nil identity does nothing.
func (c *Client) ForgetSession(identity SessionIdentity) {
	if nilIdentity(identity) {
		return
	}
	c.mu.Lock()
	delete(c.sessions, identity.sessionKey())
	c.mu.Unlock()
}

// forget drops session from the cache, unless it was already replaced.
func (c *Client) forget(session Session) {
	key := session.Subject().sessionKey()
	c.mu.Lock()
	if cached, ok := c.sessions[key]; ok && cached.SessionID == session.SessionID {
		delete(c.sessions, key)
	}
	c.mu.Unlock()
}

func (c *Client) reopen(ctx context.Context, stale Session) (Session, error) {
	c.forget(stale)
	return c.OpenSession(ctx, stale.Subject())
}

// setTrace puts the agent run in body for session, or removes it when the
// session's daemon does not accept trace, and reports whether it is there. It
// runs before every attempt, because a reopened session can differ.
func setTrace(body map[string]any, session Session, runID, parentRunID string) bool {
	if runID == "" || !session.AcceptsTrace {
		delete(body, "trace")
		return false
	}
	trace := map[string]string{"agent_run_id": runID, "linkage": "none"}
	if parentRunID != "" {
		trace["parent_agent_run_id"] = parentRunID
		trace["linkage"] = "sdk"
	}
	body["trace"] = trace
	return true
}

// needsReopen reports whether err can be cured by a new session: the daemon
// lost this one, or it refused a request that carried trace, which is what a
// proxy rolled back to a version without trace does.
func needsReopen(err error, sentTrace bool) bool {
	var se *Error
	return errors.As(err, &se) && (se.Code == SessionNotFound || (sentTrace && se.Code == InvalidRequest))
}

func validSession(s Session) error {
	if !s.isNamed() {
		return ErrInvalidSession
	}
	return nil
}

// Authorize asks the daemon for one decision in session.
//
// It returns the kei.authorize-response/v1 object (decision plus reason_code,
// reason, policy_id, enrollment ...). Only permit/allow is an allow; a deny is
// returned, not an error. The request names no user or agent: UserID,
// InvokingSubject, AgentVersion, Resources and WorkspaceID are not
// sent because the daemon takes identity from the authenticated session,
// derives workspace scope from the token, and rejects unknown fields.
func (c *Client) Authorize(ctx context.Context, session Session, req evaluator.AuthorizeRequest) (map[string]any, error) {
	if err := validSession(session); err != nil {
		return nil, fmt.Errorf("authorize: %w", err)
	}
	if (req.ConnectorID == "") != (req.Capability == "") || (req.ConnectorID != "" && req.Resource == "") {
		return nil, fmt.Errorf("authorize: %w", ErrInvalidAuthorize)
	}
	body := map[string]any{"schema": AuthorizeRequestSchema, "tool": req.Tool}
	if req.ConnectorID != "" {
		body["connector"] = map[string]string{"connector_id": req.ConnectorID, "capability": req.Capability}
	}
	for k, v := range map[string]string{
		"action":           req.Action,
		"resource":         req.Resource,
		"span_id":          req.SpanID,
		"parent_span":      req.ParentSpan,
		"framework":        req.Framework,
		"tool_args_digest": req.ToolArgsDigest,
		"binding_version":  req.BindingVersion,
	} {
		if v != "" {
			body[k] = v
		}
	}
	if req.DelegationDepth > 0 {
		body["delegation_depth"] = req.DelegationDepth
	}
	if req.ToolArgs != nil {
		body["tool_args"] = req.ToolArgs
	}
	if req.ToolContext != nil {
		body["tool_context"] = req.ToolContext
	}

	for attempt := 0; attempt < 2; attempt++ {
		sentTrace := setTrace(body, session, req.AgentRunID, req.ParentAgentRunID)
		resp, err := c.send(ctx, http.MethodPost, "/v1/authorize", session.SessionID, body, c.timeout())
		var answer map[string]any
		if err == nil {
			answer, err = resp.object()
		}
		if err != nil {
			if attempt == 0 && needsReopen(err, sentTrace) {
				if session, err = c.reopen(ctx, session); err != nil {
					return nil, err
				}
				continue
			}
			return nil, err
		}
		if _, ok := answer["decision"].(string); !ok || answer["schema"] != AuthorizeResponseSchema {
			return nil, malformed("the daemon returned an invalid authorize response")
		}
		if attempt == 0 && answer["reason_code"] == SessionNotFound {
			if session, err = c.reopen(ctx, session); err != nil {
				return nil, err
			}
			continue
		}
		return answer, nil
	}
	return nil, refusal(evaluator.ReasonProxyError, "socket authorize failed closed")
}

// ReleaseCredential pulls a session credential from the daemon over the Unix
// socket, after an allow decision. A deny is returned as a typed result (the
// reason_code), not an error. Transport failures return an error. The
// credential value must never be logged or printed.
func (c *Client) ReleaseCredential(ctx context.Context, session Session, req ReleaseRequest) (*ReleaseResult, error) {
	if err := validSession(session); err != nil {
		return nil, fmt.Errorf("release credential: %w", err)
	}
	if (req.ConnectorID == "") != (req.Capability == "") ||
		(req.ConnectorID == "" && (req.Tool == "" || req.ToolArgs == nil)) {
		return nil, fmt.Errorf("release credential: %w", ErrInvalidRelease)
	}
	body := map[string]any{
		"schema":   CredentialReleaseRequestSchema,
		"resource": req.Resource,
	}
	if req.ConnectorID != "" {
		body["connector"] = map[string]string{
			"connector_id": req.ConnectorID,
			"capability":   req.Capability,
		}
	}
	if req.Tool != "" {
		body["tool"] = req.Tool
	}
	for k, v := range map[string]string{
		"span_id":          req.SpanID,
		"parent_span":      req.ParentSpan,
		"framework":        req.Framework,
		"tool_args_digest": req.ToolArgsDigest,
	} {
		if v != "" {
			body[k] = v
		}
	}
	if req.DelegationDepth > 0 {
		body["delegation_depth"] = req.DelegationDepth
	}
	if req.ToolArgs != nil {
		body["tool_args"] = req.ToolArgs
	}
	if req.ToolContext != nil {
		body["tool_context"] = req.ToolContext
	}

	for attempt := 0; attempt < 2; attempt++ {
		sentTrace := setTrace(body, session, req.AgentRunID, req.ParentAgentRunID)
		resp, err := c.send(ctx, http.MethodPost, "/v1/credentials:release", session.SessionID, body, c.timeout())
		var data map[string]any
		if err == nil {
			data, err = resp.object()
		}
		if err != nil {
			if attempt == 0 && needsReopen(err, sentTrace) {
				if session, err = c.reopen(ctx, session); err != nil {
					return nil, err
				}
				continue
			}
			return nil, err
		}
		// Validate the response has the expected shape.
		dec, _ := data["decision"].(string)
		schema, _ := data["schema"].(string)
		if dec == "" || schema != CredentialReleaseResponseSchema {
			return nil, malformed("the daemon returned an invalid credential release response")
		}
		if attempt == 0 && data["reason_code"] == SessionNotFound {
			if session, err = c.reopen(ctx, session); err != nil {
				return nil, err
			}
			continue
		}
		result := &ReleaseResult{Decision: dec}
		if rc, ok := data["reason_code"].(string); ok {
			result.ReasonCode = rc
		}
		if r, ok := data["reason"].(string); ok {
			result.Reason = r
		}
		if pid, ok := data["policy_id"].(string); ok {
			result.PolicyID = pid
		}
		if bs, ok := data["bundle_state"].(string); ok {
			result.BundleState = bs
		}
		if credRaw, ok := data["credential"].(map[string]any); ok && credRaw != nil {
			cred := &Credential{}
			if v, _ := credRaw["connector_id"].(string); v != "" {
				cred.ConnectorID = v
			}
			if v, _ := credRaw["issuer"].(string); v != "" {
				cred.Issuer = v
			}
			if v, _ := credRaw["resource"].(string); v != "" {
				cred.Resource = v
			}
			if v, _ := credRaw["account_model"].(string); v != "" {
				cred.AccountModel = v
			}
			if v, _ := credRaw["access_token"].(string); v != "" {
				cred.AccessToken = v
			}
			if v, _ := credRaw["expires_at"].(string); v != "" {
				cred.ExpiresAt = v
			}
			result.Credential = cred
		}
		return result, nil
	}
	return nil, refusal(evaluator.ReasonProxyError, "socket credential release failed closed")
}

// ModelConfig returns the selected runtime model configuration. Selectors are
// query parameters; credential fields are always removed before returning.
func (c *Client) ModelConfig(ctx context.Context, agentID, profileID string) (map[string]any, error) {
	resp, err := c.send(ctx, http.MethodGet, modelRoute("/v1/model-config", agentID, profileID), "", nil, c.timeout())
	if err != nil {
		return nil, err
	}
	body, err := resp.object()
	if err != nil {
		return nil, err
	}
	return withoutModelSecrets(body).(map[string]any), nil
}

// ListModelProfiles returns assigned profile metadata, without credentials or secret references.
func (c *Client) ListModelProfiles(ctx context.Context, agentID string) ([]map[string]any, error) {
	resp, err := c.send(ctx, http.MethodGet, modelRoute("/v1/model-profiles", agentID, ""), "", nil, c.timeout())
	if err != nil {
		return nil, err
	}
	body, err := resp.object()
	if err != nil {
		return nil, err
	}
	entries, ok := body["model_profiles"].([]any)
	if !ok {
		return nil, malformed("the daemon returned no model profile list")
	}
	profiles := make([]map[string]any, 0, len(entries))
	for _, entry := range entries {
		profile, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		profiles = append(profiles, withoutModelSecrets(profile).(map[string]any))
	}
	return profiles, nil
}

func withoutModelSecrets(value any) any {
	switch v := value.(type) {
	case map[string]any:
		clean := make(map[string]any, len(v))
		for key, nested := range v {
			switch key {
			case "secret_ref", "credential", "api_key", "apiKey":
				continue
			}
			clean[key] = withoutModelSecrets(nested)
		}
		return clean
	case []any:
		clean := make([]any, len(v))
		for i, nested := range v {
			clean[i] = withoutModelSecrets(nested)
		}
		return clean
	default:
		return value
	}
}

func modelRoute(path, agentID, profileID string) string {
	query := url.Values{}
	if agentID != "" {
		query.Set("agent_id", agentID)
	}
	if profileID != "" {
		query.Set("profile_id", profileID)
	}
	if encoded := query.Encode(); encoded != "" {
		return path + "?" + encoded
	}
	return path
}

// ListModels returns the models the daemon advertises (GET /v1/models), each
// an object with a non-empty string id. Optional selectors are query params.
func (c *Client) ListModels(ctx context.Context, selectors ...string) ([]map[string]any, error) {
	var agentID, profileID string
	if len(selectors) > 0 {
		agentID = selectors[0]
	}
	if len(selectors) > 1 {
		profileID = selectors[1]
	}
	resp, err := c.send(ctx, http.MethodGet, modelRoute("/v1/models", agentID, profileID), "", nil, c.timeout())
	if err != nil {
		return nil, err
	}
	body, err := resp.object()
	if err != nil {
		return nil, err
	}
	data, ok := body["data"].([]any)
	if !ok {
		return nil, malformed("the daemon returned no model list")
	}
	models := make([]map[string]any, 0, len(data))
	for _, entry := range data {
		if m, ok := entry.(map[string]any); ok {
			if id, ok := m["id"].(string); ok && id != "" {
				models = append(models, m)
			}
		}
	}
	return models, nil
}

// ChatCompletion runs one non-streaming chat completion in session. The body
// is payload with "stream": false.
func (c *Client) ChatCompletion(ctx context.Context, session Session, payload map[string]any) (map[string]any, error) {
	body := maps.Clone(payload)
	if body == nil {
		body = map[string]any{}
	}
	body["stream"] = false
	call := func(sessionID string) (*response, error) {
		return c.send(ctx, http.MethodPost, "/v1/chat/completions", sessionID, body, c.modelTimeout())
	}
	resp, err := call(session.SessionID)
	if err != nil {
		return nil, err
	}
	if !resp.ok() && errorCode(resp.body) == SessionNotFound {
		if session, err = c.reopen(ctx, session); err != nil {
			return nil, err
		}
		if resp, err = call(session.SessionID); err != nil {
			return nil, err
		}
	}
	return resp.object()
}

// StreamChatCompletion runs a streaming chat completion in session and calls
// yield with each server-sent "data:" line, unchanged ("data: [DONE]"
// included); blank lines, comments and other fields are dropped. The body is
// payload with "stream": true. ModelTimeout bounds the wait for the answer and
// for each following line, not the whole stream. If yield returns an error the
// stream stops and that error is returned as is.
func (c *Client) StreamChatCompletion(ctx context.Context, session Session, payload map[string]any, yield func(line string) error) error {
	body := maps.Clone(payload)
	if body == nil {
		body = map[string]any{}
	}
	body["stream"] = true
	for attempt := 0; attempt < 2; attempt++ {
		retry, err := c.stream(ctx, session.SessionID, body, attempt == 0, yield)
		if !retry {
			return err
		}
		if session, err = c.reopen(ctx, session); err != nil {
			return err
		}
	}
	return refusal(evaluator.ReasonProxyError, "socket stream failed closed")
}

// stream runs one streaming attempt. It reports retry when the daemon said
// session_not_found and mayRetry is set.
func (c *Client) stream(ctx context.Context, sessionID string, body map[string]any, mayRetry bool, yield func(string) error) (retry bool, err error) {
	idle := c.modelTimeout()
	streamCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	var timedOut atomic.Bool
	timer := time.AfterFunc(idle, func() {
		timedOut.Store(true)
		cancel()
	})
	defer timer.Stop()

	req, err := c.request(streamCtx, http.MethodPost, "/v1/chat/completions", sessionID, body)
	if err != nil {
		return false, err
	}
	res, err := c.httpClient().Do(req)
	if err != nil {
		return false, transportError(ctx, err, timedOut.Load(), c.ResolvedSocketPath())
	}
	defer func() { _ = res.Body.Close() }()

	if res.StatusCode < 200 || res.StatusCode > 299 {
		errBody, _ := io.ReadAll(io.LimitReader(res.Body, maxResponseBytes))
		code := errorCode(errBody)
		if mayRetry && code == SessionNotFound {
			return true, nil
		}
		return false, statusError(res.StatusCode, code)
	}

	scanner := bufio.NewScanner(res.Body)
	scanner.Buffer(make([]byte, 0, 64<<10), maxResponseBytes)
	for {
		timer.Reset(idle)
		if !scanner.Scan() {
			break
		}
		line := scanner.Text()
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		if err := yield(line); err != nil {
			return false, err
		}
	}
	if err := scanner.Err(); err != nil {
		if errors.Is(err, bufio.ErrTooLong) {
			return false, malformed("a streamed line exceeds the size limit")
		}
		return false, transportError(ctx, err, timedOut.Load(), c.ResolvedSocketPath())
	}
	return false, nil
}

// PolicyBundleStatus returns the daemon's kei.policy-bundle-status/v1 (e.g.
// its bundle_schema).
func (c *Client) PolicyBundleStatus(ctx context.Context) (map[string]any, error) {
	resp, err := c.send(ctx, http.MethodGet, "/v1/policy-bundle/status", "", nil, c.timeout())
	if err != nil {
		return nil, err
	}
	body, err := resp.object()
	if err != nil {
		return nil, err
	}
	if body["schema"] != PolicyBundleStatusSchema {
		return nil, malformed("the daemon returned an invalid bundle status")
	}
	return body, nil
}

// Transport ---------------------------------------------------------------

// httpClient dials the socket and nothing else: no ambient proxy, no
// redirects.
func (c *Client) httpClient() *http.Client {
	c.httpOnce.Do(func() {
		c.http = &http.Client{
			Transport: &http.Transport{
				// Ambient HTTP(S)_PROXY must never reroute a socket request.
				Proxy: nil,
				DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
					return dialSocket(ctx, c.ResolvedSocketPath())
				},
				MaxIdleConns:    4,
				IdleConnTimeout: 30 * time.Second,
			},
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		}
	})
	return c.http
}

// request builds one request with the token read now. A missing token is a
// missing_token refusal before anything is sent.
func (c *Client) request(ctx context.Context, method, path, sessionID string, body map[string]any) (*http.Request, error) {
	token := lookupEnv(c.Env, evaluator.RuntimeTokenEnv)
	if token == "" {
		return nil, refusal(evaluator.ReasonMissingToken, evaluator.RuntimeTokenEnv+" is not set")
	}
	var reader io.Reader
	if body != nil {
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(false)
		if err := enc.Encode(body); err != nil {
			return nil, fmt.Errorf("encode %s %s body: %w", method, path, err)
		}
		reader = bytes.NewReader(bytes.TrimRight(buf.Bytes(), "\n"))
	}
	req, err := http.NewRequestWithContext(ctx, method, baseURL+path, reader)
	if err != nil {
		return nil, fmt.Errorf("build %s %s: %w", method, path, err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if sessionID != "" {
		req.Header.Set(SessionHeader, sessionID)
	}
	return req, nil
}

// response is a fully read answer.
type response struct {
	status   int
	body     []byte
	overflow bool
}

// send runs one request bounded by timeout and reads the whole answer.
func (c *Client) send(ctx context.Context, method, path, sessionID string, body map[string]any, timeout time.Duration) (*response, error) {
	callCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	req, err := c.request(callCtx, method, path, sessionID, body)
	if err != nil {
		return nil, err
	}
	res, err := c.httpClient().Do(req)
	if err != nil {
		return nil, transportError(ctx, err, false, c.ResolvedSocketPath())
	}
	defer func() { _ = res.Body.Close() }()
	data, err := io.ReadAll(io.LimitReader(res.Body, maxResponseBytes+1))
	if err != nil {
		return nil, transportError(ctx, err, false, c.ResolvedSocketPath())
	}
	resp := &response{status: res.StatusCode, body: data}
	if len(data) > maxResponseBytes {
		resp.body, resp.overflow = data[:maxResponseBytes], true
	}
	return resp, nil
}

func (r *response) ok() bool { return r.status >= 200 && r.status <= 299 }

// check turns a non-2xx answer into a proxy_error carrying the daemon code.
func (r *response) check() error {
	if !r.ok() {
		return statusError(r.status, errorCode(r.body))
	}
	return nil
}

// object returns a 2xx answer's JSON object body ({} when empty).
func (r *response) object() (map[string]any, error) {
	if err := r.check(); err != nil {
		return nil, err
	}
	if r.overflow {
		return nil, malformed("the daemon's answer exceeds the size limit")
	}
	if r.status == http.StatusNoContent || len(bytes.TrimSpace(r.body)) == 0 {
		return map[string]any{}, nil
	}
	var parsed any
	if err := json.Unmarshal(r.body, &parsed); err != nil {
		return nil, malformed("the daemon's answer is not JSON")
	}
	obj, ok := parsed.(map[string]any)
	if !ok {
		return nil, malformed("the daemon's answer is not a JSON object")
	}
	return obj, nil
}

// SendTools posts a serialized tool manifest to the runtime socket's
// registration endpoint. The caller owns manifest validation and encoding.
func (c *Client) SendTools(ctx context.Context, manifest []byte) error {
	var body map[string]any
	if err := json.Unmarshal(manifest, &body); err != nil || body == nil {
		return malformed("tool manifest is not a JSON object")
	}
	resp, err := c.send(ctx, http.MethodPost, "/v1/tools:register", "", body, c.timeout())
	if err != nil {
		return err
	}
	return resp.check()
}
