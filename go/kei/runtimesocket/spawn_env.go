package runtimesocket

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"

	"github.com/haikeilabs/agentware/go/kei/evaluator"
	"github.com/haikeilabs/agentware/go/middleware"
)

// Environment variables SpawnEnv manages. A spawned harness must not inherit
// its spawner's session, so SpawnEnv removes SessionIDEnv, then adds the
// three parent variables when the daemon returned a trace position. Every
// variable left over from an older spawn is removed too, so ParentEnvPrefix
// covers them all.
const (
	// SessionIDEnv names the harness session in the environment.
	SessionIDEnv = "KEI_SESSION_ID"
	// ParentInstallationIDEnv names the installation that spawned the harness.
	ParentInstallationIDEnv = "KEI_PARENT_INSTALLATION_ID"
	// ParentTraceSessionIDEnv names the trace session the harness records into.
	ParentTraceSessionIDEnv = "KEI_PARENT_TRACE_SESSION_ID"
	// ParentAgentRunIDEnv names the SDK run that spawned the harness.
	ParentAgentRunIDEnv = "KEI_PARENT_AGENT_RUN_ID"
	// ParentEnvPrefix covers every inherited parent variable.
	ParentEnvPrefix = "KEI_PARENT_"
)

// ErrInvalidSpawnCaller is a SpawnEnv call whose caller has no AgentRunID
// while the daemon returned a trace position. It is a caller error, raised
// only after the trace position is known: without one the harness runs
// unparented and no run id is needed.
var ErrInvalidSpawnCaller = errors.New("spawn env needs a caller with an agent run id when the daemon returned a trace position")

// SessionTrace is where the harness's records should land, as the daemon
// reported it for the spawner's session.
type SessionTrace struct {
	// InstallationID is the runtime installation that spawned the harness.
	InstallationID string
	// TraceSessionID is the trace session the harness records into.
	TraceSessionID string
}

// SpawnEnv returns the environment to start a spawned harness with, so its
// records land in the caller's trace session. It asks the daemon where the
// session's trace position is (GET /v1/session), removes SessionIDEnv and
// every inherited ParentEnvPrefix variable from base, and adds the three
// parent variables when — and only when — the daemon returned a trace
// position. A nil base means the process environment, as exec.Cmd does. The
// result is a fresh map; base is never modified.
//
// The helper starts no process and mints no run: the caller's own AgentRunID
// is handed on unchanged and Delegate is not called — the child's run is
// minted by kei-proxy when the child harness authorizes its first call. A
// caller without an AgentRunID while the daemon returned a trace position is
// refused with ErrInvalidSpawnCaller: kei-proxy ignores a partial parent set,
// so an environment that looks parented but is not is never returned.
//
// An expired session is reopened once, as authorize does. A second miss, a
// malformed session answer, or a trace position missing either field fails
// closed with an *Error.
func (c *Client) SpawnEnv(ctx context.Context, session Session, caller middleware.CallerContext, base map[string]string) (map[string]string, error) {
	if err := validSession(session); err != nil {
		return nil, fmt.Errorf("spawn env: %w", err)
	}
	child := make(map[string]string, len(base))
	if base == nil {
		for _, kv := range os.Environ() {
			if k, v, ok := strings.Cut(kv, "="); ok {
				child[k] = v
			}
		}
	} else {
		for k, v := range base {
			child[k] = v
		}
	}
	for k := range child {
		if k == SessionIDEnv || strings.HasPrefix(k, ParentEnvPrefix) {
			delete(child, k)
		}
	}
	trace, err := c.ResolveSessionTrace(ctx, session)
	if err != nil {
		return nil, err
	}
	if trace == nil {
		return child, nil
	}
	if caller.AgentRunID == "" {
		return nil, ErrInvalidSpawnCaller
	}
	child[ParentInstallationIDEnv] = trace.InstallationID
	child[ParentTraceSessionIDEnv] = trace.TraceSessionID
	child[ParentAgentRunIDEnv] = caller.AgentRunID
	return child, nil
}

// sessionTrace resolves the session's trace position with GET /v1/session,
// reopening the session once when the daemon no longer knows it (as authorize
// does). A nil trace with no error means the daemon returned no trace
// position: the harness runs unparented.
// ResolveSessionTrace returns the canonical trace identity assigned to a runtime session.
func (c *Client) ResolveSessionTrace(ctx context.Context, session Session) (*SessionTrace, error) {
	for attempt := 0; attempt < 2; attempt++ {
		resp, err := c.send(ctx, "GET", "/v1/session", session.SessionID, nil, c.timeout())
		if err != nil {
			return nil, err
		}
		body, err := resp.object()
		if err != nil {
			var se *Error
			if attempt == 0 && errors.As(err, &se) && se.Code == SessionNotFound {
				if session, err = c.reopen(ctx, session); err != nil {
					return nil, err
				}
				continue
			}
			return nil, err
		}
		return sessionTraceFromBody(body)
	}
	return nil, refusal(evaluator.ReasonProxyError, "socket spawn env failed closed")
}

// sessionTraceFromBody validates a GET /v1/session answer and returns its
// trace position, or nil when the daemon returned none. A position that is
// not an object, or that is missing either field, is a malformed response:
// kei-proxy ignores a partial parent set, so it must never be returned.
func sessionTraceFromBody(body map[string]any) (*SessionTrace, error) {
	if body["schema"] != SessionSchema {
		return nil, malformed("the daemon returned an invalid session")
	}
	if id, _ := body["session_id"].(string); id == "" {
		return nil, malformed("the daemon returned an invalid session")
	}
	raw, ok := body["trace"]
	if !ok || raw == nil {
		return nil, nil
	}
	obj, ok := raw.(map[string]any)
	if !ok {
		return nil, malformed("the daemon returned an invalid session trace")
	}
	trace := &SessionTrace{
		InstallationID: traceString(obj, "installation_id"),
		TraceSessionID: traceString(obj, "trace_session_id"),
	}
	if trace.InstallationID == "" || trace.TraceSessionID == "" {
		return nil, malformed("the daemon returned an invalid session trace")
	}
	return trace, nil
}

func traceString(obj map[string]any, key string) string {
	if v, ok := obj[key].(string); ok {
		return v
	}
	return ""
}
