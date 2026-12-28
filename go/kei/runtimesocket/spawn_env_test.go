//go:build !windows

package runtimesocket

import (
	"context"
	"errors"
	"reflect"
	"testing"

	"github.com/haikeilabs/agentware/go/middleware"
)

// The run of the SDK that spawns the harness; SpawnEnv hands it on unchanged.
var spawnRunID = "0198f6a2-4c1b-7d2e-9a5f-3b8c1d4e6f70"

func spawnCaller() middleware.CallerContext {
	return middleware.CallerContext{UserID: "ada", AgentRunID: spawnRunID}
}

func spawnSession() Session {
	return Session{Source: "test", ExternalID: "ada", SessionID: "sess-1"}
}

func traceAnswer(sessionID, traceSessionID string) fakeResponse {
	return jsonResponse(200, map[string]any{
		"schema": SessionSchema, "session_id": sessionID, "user_id": "u-ada", "status": "linked",
		"trace": map[string]any{"installation_id": "inst-1", "trace_session_id": traceSessionID},
	})
}

func TestSpawnEnvBuildsTheChildEnvironment(t *testing.T) {
	d := startDaemon(t, traceAnswer("sess-1", "t-sess-1"))
	c := &Client{Env: tokenEnv(d.path)}
	base := map[string]string{
		"PATH":                        "/usr/bin:/bin",
		"HOME":                        "/home/ada",
		"KEI_SESSION_ID":              "ks-stale",
		"KEI_PARENT_TRACE_SESSION_ID": "t-sess-0",
		"KEI_RUNTIME_TOKEN":           "kei_rt_canary-child",
	}
	env, err := c.SpawnEnv(context.Background(), spawnSession(), spawnCaller(), base)
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{
		"PATH":                  "/usr/bin:/bin",
		"HOME":                  "/home/ada",
		"KEI_RUNTIME_TOKEN":     "kei_rt_canary-child",
		ParentInstallationIDEnv: "inst-1",
		ParentTraceSessionIDEnv: "t-sess-1",
		ParentAgentRunIDEnv:     spawnRunID,
	}
	if !reflect.DeepEqual(env, want) {
		t.Fatalf("env = %v, want %v", env, want)
	}
	if _, ok := env[SessionIDEnv]; ok {
		t.Errorf("env keeps %s", SessionIDEnv)
	}
	if !reflect.DeepEqual(base, map[string]string{
		"PATH":                        "/usr/bin:/bin",
		"HOME":                        "/home/ada",
		"KEI_SESSION_ID":              "ks-stale",
		"KEI_PARENT_TRACE_SESSION_ID": "t-sess-0",
		"KEI_RUNTIME_TOKEN":           "kei_rt_canary-child",
	}) {
		t.Errorf("base was modified: %v", base)
	}
	req := d.requests()[0]
	if req.Method != "GET" || req.Path != "/v1/session" || req.Session != "sess-1" || req.Body != nil {
		t.Errorf("request = %+v, want GET /v1/session in sess-1 with no body", req)
	}
}

func TestSpawnEnvWithoutATracePositionAddsNothing(t *testing.T) {
	d := startDaemon(t, jsonResponse(200, map[string]any{
		"schema": SessionSchema, "session_id": "sess-1", "user_id": "u-ada", "status": "linked",
	}))
	c := &Client{Env: tokenEnv(d.path)}
	env, err := c.SpawnEnv(context.Background(), spawnSession(), spawnCaller(), map[string]string{
		"PATH":                    "/usr/bin:/bin",
		"KEI_SESSION_ID":          "ks-stale",
		"KEI_PARENT_AGENT_RUN_ID": "stale-run",
	})
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{"PATH": "/usr/bin:/bin"}
	if !reflect.DeepEqual(env, want) {
		t.Fatalf("env = %v, want %v", env, want)
	}
}

func TestSpawnEnvReopensAnExpiredSessionOnce(t *testing.T) {
	notFound := jsonResponse(404, map[string]any{
		"error": map[string]any{"code": "session_not_found", "message": "session_not_found", "type": "runtime_error"},
	})
	d := startDaemon(t, notFound,
		jsonResponse(201, map[string]any{"schema": SessionSchema, "session_id": "sess-2", "user_id": "u-ada", "status": "linked"}),
		traceAnswer("sess-2", "t-sess-2"),
	)
	c := &Client{Env: tokenEnv(d.path)}
	env, err := c.SpawnEnv(context.Background(), spawnSession(), spawnCaller(), map[string]string{"PATH": "/usr/bin:/bin"})
	if err != nil {
		t.Fatal(err)
	}
	if env[ParentTraceSessionIDEnv] != "t-sess-2" {
		t.Fatalf("env = %v, want the reopened session's trace position", env)
	}
	reqs := d.requests()
	if len(reqs) != 3 || reqs[0].Session != "sess-1" || reqs[1].Method != "PUT" || reqs[2].Session != "sess-2" {
		t.Errorf("requests = %+v, want GET sess-1, PUT, GET sess-2", reqs)
	}
}

func TestSpawnEnvSecondSessionNotFoundFailsClosed(t *testing.T) {
	notFound := jsonResponse(404, map[string]any{
		"error": map[string]any{"code": "session_not_found", "message": "session_not_found", "type": "runtime_error"},
	})
	d := startDaemon(t, notFound,
		jsonResponse(201, map[string]any{"schema": SessionSchema, "session_id": "sess-2", "user_id": "u-ada", "status": "linked"}),
		notFound,
	)
	c := &Client{Env: tokenEnv(d.path)}
	_, err := c.SpawnEnv(context.Background(), spawnSession(), spawnCaller(), map[string]string{"PATH": "/usr/bin:/bin"})
	var se *Error
	if !errors.As(err, &se) || se.Code != SessionNotFound {
		t.Fatalf("err = %v, want a socket error with code session_not_found", err)
	}
}

func TestSpawnEnvNeedsANamedSession(t *testing.T) {
	d := startDaemon(t)
	c := &Client{Env: tokenEnv(d.path)}
	if _, err := c.SpawnEnv(context.Background(), Session{}, spawnCaller(), nil); !errors.Is(err, ErrInvalidSession) {
		t.Fatalf("err = %v, want ErrInvalidSession", err)
	}
	if reqs := d.requests(); len(reqs) != 0 {
		t.Errorf("requests = %+v, want none", reqs)
	}
}

func TestSpawnEnvNilBaseUsesTheProcessEnvironment(t *testing.T) {
	t.Setenv("KEI_SESSION_ID", "ks-stale")
	t.Setenv("SPAWN_ENV_PROBE", "1")
	d := startDaemon(t, traceAnswer("sess-1", "t-sess-1"))
	c := &Client{Env: tokenEnv(d.path)}
	env, err := c.SpawnEnv(context.Background(), spawnSession(), spawnCaller(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if env["SPAWN_ENV_PROBE"] != "1" {
		t.Errorf("env = %v, want the process environment as base", env)
	}
	if _, ok := env[SessionIDEnv]; ok {
		t.Errorf("env keeps %s from the process environment", SessionIDEnv)
	}
	if env[ParentTraceSessionIDEnv] != "t-sess-1" {
		t.Errorf("env = %v, want the parent variables", env)
	}
}

func TestSpawnEnvDoesNotMintARun(t *testing.T) {
	d := startDaemon(t, traceAnswer("sess-1", "t-sess-1"), traceAnswer("sess-1", "t-sess-1"))
	c := &Client{Env: tokenEnv(d.path)}
	caller := spawnCaller()
	first, err := c.SpawnEnv(context.Background(), spawnSession(), caller, map[string]string{})
	if err != nil {
		t.Fatal(err)
	}
	second, err := c.SpawnEnv(context.Background(), spawnSession(), caller, map[string]string{})
	if err != nil {
		t.Fatal(err)
	}
	if first[ParentAgentRunIDEnv] != spawnRunID || second[ParentAgentRunIDEnv] != spawnRunID {
		t.Fatalf("run ids %q and %q, want the caller's own run handed on unchanged", first[ParentAgentRunIDEnv], second[ParentAgentRunIDEnv])
	}
	if caller.AgentRunID != spawnRunID || caller.ParentAgentRunID != "" {
		t.Errorf("caller was modified: %+v", caller)
	}
}
