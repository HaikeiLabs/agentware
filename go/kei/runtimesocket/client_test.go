//go:build !windows

package runtimesocket

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"net/http"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/haikeilabs/agentware/go/kei/evaluator"
	"github.com/haikeilabs/agentware/go/middleware"
)

func tokenEnv(path string) map[string]string {
	return map[string]string{evaluator.RuntimeTokenEnv: testToken, SocketPathEnv: path}
}

var (
	sessionAnswer = jsonResponse(201, map[string]any{"schema": SessionSchema, "session_id": "sess-1"})
	permitAnswer  = jsonResponse(200, map[string]any{"schema": AuthorizeResponseSchema, "decision": "permit", "policy_id": "p-allow"})
)

func TestEvaluatorOverTheSocket(t *testing.T) {
	caller := middleware.CallerContext{UserID: "ada", Metadata: map[string]string{"agent_id": "agent-1"}}

	t.Run("permit allows and the session is reused", func(t *testing.T) {
		d := startDaemon(t, sessionAnswer, permitAnswer, permitAnswer)
		client, err := SelectAuthorizationClient("openwebui", SelectOptions{Env: tokenEnv(d.path)})
		if err != nil {
			t.Fatal(err)
		}
		e := evaluator.NewKeiProxyEvaluator(client)
		for i := 0; i < 2; i++ {
			if got := e.Evaluate("github.get_issue", nil, caller); got.Action != middleware.ActionAllow || got.Rule != "p-allow" {
				t.Fatalf("call %d: %s %q", i, got.Action, got.Reason)
			}
		}
		reqs := d.requests()
		if len(reqs) != 3 || reqs[0].Method != http.MethodPut || reqs[1].Session != "sess-1" || reqs[2].Session != "sess-1" {
			t.Errorf("requests %+v", reqs)
		}
		body, _ := reqs[1].Body.(map[string]any)
		for _, k := range []string{"user_id", "invoking_subject", "workspace_id", "resources", "agent_version", "agent_id"} {
			if _, ok := body[k]; ok {
				t.Errorf("authorize body names %q: %v", k, body)
			}
		}
	})

	t.Run("deny denies with its enrollment", func(t *testing.T) {
		d := startDaemon(t, sessionAnswer, jsonResponse(200, map[string]any{
			"schema": AuthorizeResponseSchema, "decision": "deny", "reason": "unlinked",
			"reason_code": "subject_missing", "hint": "Link your account in Kei.",
			"enrollment": map[string]any{"claim_url": "https://kei.example.test/claim/1"},
		}))
		client, _ := SelectAuthorizationClient("openwebui", SelectOptions{Env: tokenEnv(d.path)})
		got := evaluator.NewKeiProxyEvaluator(client).Evaluate("github.get_issue", nil, caller)
		if got.Action != middleware.ActionDeny || got.Reason != "kei-proxy deny: unlinked" || got.Enrollment == nil || got.ReasonCode != "subject_missing" || got.Hint != "Link your account in Kei." {
			t.Errorf("got %s %q %v", got.Action, got.Reason, got.Enrollment)
		}
	})

	t.Run("a daemon refusal denies without leaking the token", func(t *testing.T) {
		d := startDaemon(t, jsonResponse(401, map[string]any{
			"error": map[string]any{"code": "invalid_runtime_token", "message": "bad token " + testToken},
		}))
		client, _ := SelectAuthorizationClient("openwebui", SelectOptions{Env: tokenEnv(d.path)})
		got := evaluator.NewKeiProxyEvaluator(client).Evaluate("github.get_issue", nil, caller)
		if got.Action != middleware.ActionDeny || got.Reason != "kei-proxy proxy_error: runtime authentication failed (invalid_runtime_token)" {
			t.Errorf("got %s %q", got.Action, got.Reason)
		}
	})

	t.Run("a socket that is down denies and never falls back", func(t *testing.T) {
		var logs bytes.Buffer
		client, _ := SelectAuthorizationClient("openwebui", SelectOptions{Env: tokenEnv(shortSocketPath(t))})
		e := evaluator.NewKeiProxyEvaluator(client, evaluator.WithLogger(slog.New(slog.NewTextHandler(&logs, nil))))
		got := e.Evaluate("github.get_issue", nil, caller)
		if got.Action != middleware.ActionDeny || !strings.HasPrefix(got.Reason, "kei-proxy proxy_unavailable") {
			t.Errorf("got %s %q", got.Action, got.Reason)
		}
		if strings.Contains(got.Reason, testToken) || strings.Contains(logs.String(), testToken) {
			t.Error("the token leaked into the decision or the log")
		}
	})

	t.Run("no subject denies", func(t *testing.T) {
		client, _ := SelectAuthorizationClient("openwebui", SelectOptions{Env: tokenEnv(shortSocketPath(t))})
		got := evaluator.NewKeiProxyEvaluator(client).Evaluate("t", nil, middleware.CallerContext{})
		if got.Action != middleware.ActionDeny || got.Reason != "kei-proxy proxy_error: no invoking subject to open a session for" {
			t.Errorf("got %s %q", got.Action, got.Reason)
		}
	})
}

// A caller that sets no run ID still gets one by default, so against a proxy
// that does not accept trace it must be authorized without it.
func TestAuthorizeOmitsTheDefaultRunForAnOlderProxy(t *testing.T) {
	d := startDaemon(t, sessionAnswer, permitAnswer)
	client, err := SelectAuthorizationClient("openwebui", SelectOptions{Env: tokenEnv(d.path)})
	if err != nil {
		t.Fatal(err)
	}
	caller, _ := middleware.CallerFromContext(middleware.WithCallerContext(context.Background(), middleware.CallerContext{InvokingSubject: "ada"}))
	if got := evaluator.NewKeiProxyEvaluator(client).Evaluate("tool", nil, caller); got.Action != middleware.ActionAllow {
		t.Fatalf("decision = %+v, want allow", got)
	}
	if trace, ok := d.requests()[1].Body.(map[string]any)["trace"]; ok {
		t.Fatalf("sent trace %v to a proxy that does not accept it", trace)
	}
}

func TestAuthorizeRunTrace(t *testing.T) {
	traceSession := jsonResponse(201, map[string]any{"schema": SessionSchema, "session_id": "sess-1", "features": []string{"trace_v1"}})
	d := startDaemon(t, traceSession, permitAnswer, permitAnswer)
	client, err := SelectAuthorizationClient("openwebui", SelectOptions{Env: tokenEnv(d.path)})
	if err != nil {
		t.Fatal(err)
	}
	root := middleware.NewCallerContext()
	root.UserID = "ada"
	child := root.Delegate("")
	e := evaluator.NewKeiProxyEvaluator(client)
	e.Evaluate("tool", nil, root)
	e.Evaluate("tool", nil, child)
	reqs := d.requests()
	for i, want := range []map[string]any{{"agent_run_id": root.AgentRunID, "linkage": "none"}, {"agent_run_id": child.AgentRunID, "parent_agent_run_id": root.AgentRunID, "linkage": "sdk"}} {
		body := reqs[i+1].Body.(map[string]any)
		if !reflect.DeepEqual(body["trace"], want) {
			t.Fatalf("trace = %v, want %v", body["trace"], want)
		}
		if _, ok := body["agent_run_id"]; ok {
			t.Fatal("run ID outside trace")
		}
	}
}

func TestAuthorizeSendsLocalConnectorPlanInputs(t *testing.T) {
	d := startDaemon(t, sessionAnswer, permitAnswer)
	c := &Client{Env: tokenEnv(d.path)}
	sess, err := c.OpenSession(context.Background(), Identity{Source: "test", ExternalID: "ada"})
	if err != nil {
		t.Fatal(err)
	}
	_, err = c.Authorize(context.Background(), sess, evaluator.AuthorizeRequest{
		Tool: "github.get_issue", ToolArgs: map[string]any{"repository": "acme/kei", "issue_number": 7}, ToolContext: map[string]any{},
	})
	if err != nil {
		t.Fatal(err)
	}
	requests := d.requests()
	body := requests[1].Body.(map[string]any)
	if body["tool_args"].(map[string]any)["issue_number"] != float64(7) || body["tool_context"].(map[string]any) == nil {
		t.Fatalf("plan inputs missing from socket request: %v", body)
	}
}

func TestAuthorizeSerializesTheOptionalBindingVersion(t *testing.T) {
	openAndAuthorize := func(t *testing.T, d *fakeDaemon, req evaluator.AuthorizeRequest) map[string]any {
		t.Helper()
		c := &Client{Env: tokenEnv(d.path)}
		sess, err := c.OpenSession(context.Background(), Identity{Source: "test", ExternalID: "ada"})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := c.Authorize(context.Background(), sess, req); err != nil {
			t.Fatal(err)
		}
		return d.requests()[1].Body.(map[string]any)
	}

	t.Run("sent when set", func(t *testing.T) {
		d := startDaemon(t, sessionAnswer, permitAnswer)
		body := openAndAuthorize(t, d, evaluator.AuthorizeRequest{
			Tool: "github.get_issue", BindingVersion: "v0.20.0",
		})
		if body["binding_version"] != "v0.20.0" {
			t.Fatalf("binding_version = %v, want v0.20.0", body["binding_version"])
		}
	})

	t.Run("omitted, never empty, when unset", func(t *testing.T) {
		d := startDaemon(t, sessionAnswer, permitAnswer)
		body := openAndAuthorize(t, d, evaluator.AuthorizeRequest{Tool: "github.get_issue"})
		if _, ok := body["binding_version"]; ok {
			t.Fatalf("binding_version must be omitted when unset: %v", body)
		}
	})
}

func TestUnavailableSocketErrorIncludesPathAndInstallCommand(t *testing.T) {
	const socketPath = "/run/custom/kei-proxy.sock"
	client, err := SelectAuthorizationClient("openwebui", SelectOptions{
		SocketPath: socketPath,
		Env:        tokenEnv(socketPath),
	})
	if err != nil {
		t.Fatal(err)
	}
	decision := evaluator.NewKeiProxyEvaluator(client).Evaluate(
		"github.get_issue", nil, middleware.CallerContext{UserID: "ada"},
	)
	if !strings.Contains(decision.Reason, socketPath) || !strings.Contains(decision.Reason, "--proxy-only") {
		t.Errorf("reason %q must show the socket path and proxy-only install command", decision.Reason)
	}
}

func TestTheTokenIsReadOnEveryRequest(t *testing.T) {
	d := startDaemon(t, permitAnswer, permitAnswer)
	env := tokenEnv(d.path)
	c := &Client{Env: env}
	s := Session{Source: "s", ExternalID: "e", SessionID: "sess-1"}
	if _, err := c.Authorize(context.Background(), s, evaluator.AuthorizeRequest{Tool: "t"}); err != nil {
		t.Fatal(err)
	}
	env[evaluator.RuntimeTokenEnv] = "rotated"
	if _, err := c.Authorize(context.Background(), s, evaluator.AuthorizeRequest{Tool: "t"}); err != nil {
		t.Fatal(err)
	}
	reqs := d.requests()
	if reqs[0].Authorization != "Bearer "+testToken || reqs[1].Authorization != "Bearer rotated" {
		t.Errorf("authorization headers %q, %q", reqs[0].Authorization, reqs[1].Authorization)
	}
}

func TestAmbientProxyIsIgnored(t *testing.T) {
	t.Setenv("HTTP_PROXY", "http://127.0.0.1:1")
	t.Setenv("http_proxy", "http://127.0.0.1:1")
	d := startDaemon(t, jsonResponse(200, map[string]any{"schema": PolicyBundleStatusSchema}))
	if _, err := (&Client{Env: tokenEnv(d.path)}).PolicyBundleStatus(context.Background()); err != nil {
		t.Errorf("ambient proxy rerouted the socket request: %v", err)
	}
}

func TestRedirectsAreNotFollowed(t *testing.T) {
	path := startServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "/elsewhere", http.StatusTemporaryRedirect)
	}))
	_, err := (&Client{Env: tokenEnv(path)}).PolicyBundleStatus(context.Background())
	var se *Error
	if !errors.As(err, &se) || se.Class != evaluator.ReasonProxyError || se.Detail != "the daemon answered 307" {
		t.Errorf("got %v", err)
	}
}

func TestAnOversizedAnswerIsMalformed(t *testing.T) {
	path := startServer(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"schema":"` + strings.Repeat("x", maxResponseBytes) + `"}`))
	}))
	_, err := (&Client{Env: tokenEnv(path)}).PolicyBundleStatus(context.Background())
	var se *Error
	if !errors.As(err, &se) || se.Class != evaluator.ReasonMalformedResponse {
		t.Errorf("got %v", err)
	}
}

func TestCallerCancellationIsARefusalWrappingTheContext(t *testing.T) {
	d := startDaemon(t, fakeResponse{Stall: true})
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(50*time.Millisecond, cancel)
	_, err := (&Client{Env: tokenEnv(d.path)}).PolicyBundleStatus(ctx)
	var se *Error
	if !errors.As(err, &se) || se.Class != evaluator.ReasonProxyUnavailable || !errors.Is(err, context.Canceled) {
		t.Errorf("got %v", err)
	}
}

func TestStreamStopsWhenYieldFails(t *testing.T) {
	raw := "data: 1\n\ndata: 2\n\ndata: [DONE]\n\n"
	d := startDaemon(t, fakeResponse{Status: 200, Raw: &raw, ContentType: "text/event-stream"})
	stop := errors.New("stop")
	var lines []string
	err := (&Client{Env: tokenEnv(d.path)}).StreamChatCompletion(context.Background(), Session{SessionID: "sess-1"}, nil,
		func(line string) error {
			lines = append(lines, line)
			return stop
		})
	if !errors.Is(err, stop) || len(lines) != 1 {
		t.Errorf("got %v after %v", err, lines)
	}
}

// streamServer writes first, flushes, then holds or drops the connection.
func streamServer(t *testing.T, drop bool) string {
	t.Helper()
	release := make(chan struct{})
	var once sync.Once
	t.Cleanup(func() { once.Do(func() { close(release) }) })
	return startServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: first\n\n"))
		w.(http.Flusher).Flush()
		if drop {
			conn, _, err := http.NewResponseController(w).Hijack()
			if err == nil {
				_ = conn.Close()
			}
			return
		}
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
}

func TestStreamIdleTimeoutIsAProxyTimeout(t *testing.T) {
	path := streamServer(t, false)
	var lines []string
	c := &Client{Env: tokenEnv(path), ModelTimeout: 200 * time.Millisecond}
	err := c.StreamChatCompletion(context.Background(), Session{SessionID: "sess-1"}, nil, func(l string) error {
		lines = append(lines, l)
		return nil
	})
	var se *Error
	if !errors.As(err, &se) || se.Class != evaluator.ReasonProxyTimeout || len(lines) != 1 {
		t.Errorf("got %v after %v", err, lines)
	}
}

func TestStreamTransportErrorIsUnavailable(t *testing.T) {
	path := streamServer(t, true)
	var lines []string
	err := (&Client{Env: tokenEnv(path)}).StreamChatCompletion(context.Background(), Session{SessionID: "sess-1"}, nil, func(l string) error {
		lines = append(lines, l)
		return nil
	})
	var se *Error
	if !errors.As(err, &se) || se.Class != evaluator.ReasonProxyUnavailable || len(lines) != 1 {
		t.Errorf("got %v after %v", err, lines)
	}
}

func TestConcurrentAuthorizeIsSafe(t *testing.T) {
	responses := []fakeResponse{sessionAnswer}
	for i := 0; i < 16; i++ {
		responses = append(responses, sessionAnswer, permitAnswer)
	}
	d := startDaemon(t, responses...)
	a := &AuthorizationClient{Source: "openwebui", Socket: &Client{Env: tokenEnv(d.path)}}
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, _ = a.Authorize(context.Background(), evaluator.AuthorizeRequest{UserID: "ada", Tool: "t"})
		}()
	}
	wg.Wait()
}

func TestModelProfileSelectionAndSecretRedaction(t *testing.T) {
	d := startDaemon(t,
		jsonResponse(http.StatusOK, map[string]any{"model": "selected", "endpoint": "https://model.example", "credential": "hidden"}),
		jsonResponse(http.StatusOK, map[string]any{"model_profiles": []any{map[string]any{"profile_id": "p1", "is_default": false, "secret_ref": "hidden"}}}),
	)
	c := &Client{Env: tokenEnv(d.path)}
	config, err := c.ModelConfig(context.Background(), "agent 1", "profile/2")
	if err != nil {
		t.Fatal(err)
	}
	if config["model"] != "selected" || config["credential"] != nil {
		t.Fatalf("unsafe or unexpected model config: %#v", config)
	}
	profiles, err := c.ListModelProfiles(context.Background(), "agent 1")
	if err != nil {
		t.Fatal(err)
	}
	if len(profiles) != 1 || profiles[0]["profile_id"] != "p1" || profiles[0]["secret_ref"] != nil {
		t.Fatalf("unsafe or unexpected profile list: %#v", profiles)
	}
	reqs := d.requests()
	if reqs[0].Path != "/v1/model-config" || reqs[0].Query != "agent_id=agent+1&profile_id=profile%2F2" {
		t.Errorf("model config request: %+v", reqs[0])
	}
	if reqs[1].Path != "/v1/model-profiles" || reqs[1].Query != "agent_id=agent+1" {
		t.Errorf("model profiles request: %+v", reqs[1])
	}
}

func TestSendToolsPostsManifestToRuntimeSocket(t *testing.T) {
	manifest := []byte(`{"schema":"kei.tool-manifest/v3","tools":[{"name":"sample"}]}`)
	d := startDaemon(t, jsonResponse(http.StatusOK, map[string]any{"accepted": true}))
	client := &Client{Env: tokenEnv(d.path)}
	if err := client.SendTools(context.Background(), manifest); err != nil {
		t.Fatal(err)
	}
	reqs := d.requests()
	if len(reqs) != 1 || reqs[0].Method != http.MethodPost || reqs[0].Path != "/v1/tools:register" {
		t.Fatalf("requests: %+v", reqs)
	}
	if reqs[0].Authorization != "Bearer "+testToken {
		t.Fatal("runtime token was not sent as bearer auth")
	}
	body, ok := reqs[0].Body.(map[string]any)
	if !ok || body["schema"] != "kei.tool-manifest/v3" {
		t.Fatalf("body: %#v", reqs[0].Body)
	}
}

func TestAuthorizeConnectorTarget(t *testing.T) {
	d := startDaemon(t, sessionAnswer, jsonResponse(200, map[string]any{"schema": AuthorizeResponseSchema, "decision": "permit"}))
	c := &Client{Env: tokenEnv(d.path)}
	sess, err := c.OpenSession(context.Background(), Identity{Source: "test", ExternalID: "ada"})
	if err != nil {
		t.Fatal(err)
	}
	for _, bad := range []evaluator.AuthorizeRequest{
		{Tool: "github.get_issue", Resource: "repos/o/r", ConnectorID: "conn-1"},
		{Tool: "github.get_issue", Resource: "repos/o/r", Capability: "github.issues.get"},
		{Tool: "github.get_issue", ConnectorID: "conn-1", Capability: "github.issues.get"},
	} {
		if _, err := c.Authorize(context.Background(), sess, bad); !errors.Is(err, ErrInvalidAuthorize) {
			t.Errorf("Authorize(%+v) = %v, want ErrInvalidAuthorize", bad, err)
		}
	}
	if _, err := c.Authorize(context.Background(), sess, evaluator.AuthorizeRequest{
		Tool: "github.get_issue", Resource: "repos/o/r", ConnectorID: "conn-1", Capability: "github.issues.get",
	}); err != nil {
		t.Fatal(err)
	}
	reqs := d.requests()
	if len(reqs) != 2 {
		t.Fatalf("requests = %d, want the session and one authorize", len(reqs))
	}
	body, _ := reqs[1].Body.(map[string]any)
	if want := map[string]any{"connector_id": "conn-1", "capability": "github.issues.get"}; !reflect.DeepEqual(body["connector"], want) {
		t.Errorf("connector = %v, want %v", body["connector"], want)
	}
}

func TestReleaseCredential(t *testing.T) {
	t.Run("allow releases the credential", func(t *testing.T) {
		d := startDaemon(t,
			sessionAnswer,
			jsonResponse(200, map[string]any{
				"schema":   CredentialReleaseResponseSchema,
				"decision": "allow",
				"credential": map[string]any{
					"connector_id":  "github",
					"issuer":        "https://auth.example.com",
					"resource":      "repo:owner/name",
					"account_model": "per_user",
					"access_token":  "ghs_secret",
					"expires_at":    "2026-10-17T10:00:00Z",
				},
				"policy_id":    "pol_01J",
				"bundle_state": "ready",
			}),
		)
		c := &Client{Env: tokenEnv(d.path)}
		sess, err := c.OpenSession(context.Background(), Identity{Source: "test", ExternalID: "ada"})
		if err != nil {
			t.Fatal(err)
		}
		result, err := c.ReleaseCredential(context.Background(), sess, ReleaseRequest{
			ConnectorID: "github",
			Capability:  "read",
			Resource:    "repo:owner/name",
			Tool:        "github.get_issue",
			ToolArgs:    map[string]any{"repository": "owner/name", "issue_number": 7},
			ToolContext: map[string]any{},
		})
		if err != nil {
			t.Fatal(err)
		}
		if result.Decision != "allow" {
			t.Fatalf("expected allow, got %s", result.Decision)
		}
		if result.Credential == nil {
			t.Fatal("expected credential on allow")
		}
		if result.Credential.AccessToken != "ghs_secret" {
			t.Errorf("expected ghs_secret, got %s", result.Credential.AccessToken)
		}
		reqs := d.requests()
		if len(reqs) != 2 {
			t.Fatalf("expected 2 requests, got %d", len(reqs))
		}
		if reqs[1].Method != http.MethodPost || reqs[1].Path != "/v1/credentials:release" {
			t.Errorf("expected POST /v1/credentials:release, got %s %s", reqs[1].Method, reqs[1].Path)
		}
		if reqs[1].Authorization != "Bearer "+testToken {
			t.Error("runtime token was not sent as bearer auth")
		}
		body, ok := reqs[1].Body.(map[string]any)
		if !ok {
			t.Fatal("body is not a map")
		}
		if body["schema"] != CredentialReleaseRequestSchema {
			t.Errorf("expected schema %s, got %v", CredentialReleaseRequestSchema, body["schema"])
		}
		conn, ok := body["connector"].(map[string]any)
		if !ok || conn["connector_id"] != "github" || conn["capability"] != "read" {
			t.Errorf("unexpected connector: %v", body["connector"])
		}
		if body["resource"] != "repo:owner/name" {
			t.Errorf("expected resource repo:owner/name, got %v", body["resource"])
		}
		if body["tool_args"].(map[string]any)["issue_number"] != float64(7) || body["tool_context"].(map[string]any) == nil {
			t.Errorf("plan inputs missing from local release request: %v", body)
		}
		if body["span_id"] != nil {
			t.Errorf("span_id should be omitted when empty, got %v", body["span_id"])
		}
	})

	t.Run("deny returns reason_code without credential", func(t *testing.T) {
		d := startDaemon(t,
			sessionAnswer,
			jsonResponse(200, map[string]any{
				"schema":       CredentialReleaseResponseSchema,
				"decision":     "deny",
				"reason_code":  "credential_not_connected",
				"reason":       "the connector is not connected for this user",
				"bundle_state": "ready",
			}),
		)
		c := &Client{Env: tokenEnv(d.path)}
		sess, err := c.OpenSession(context.Background(), Identity{Source: "test", ExternalID: "ada"})
		if err != nil {
			t.Fatal(err)
		}
		result, err := c.ReleaseCredential(context.Background(), sess, ReleaseRequest{
			ConnectorID: "github",
			Capability:  "read",
			Resource:    "repo:owner/name",
		})
		if err != nil {
			t.Fatal(err)
		}
		if result.Decision != "deny" {
			t.Fatalf("expected deny, got %s", result.Decision)
		}
		if result.Credential != nil {
			t.Fatal("expected no credential on deny")
		}
		if result.ReasonCode != "credential_not_connected" {
			t.Errorf("expected reason_code credential_not_connected, got %s", result.ReasonCode)
		}
	})

	t.Run("transport failure is an error", func(t *testing.T) {
		c := &Client{Env: tokenEnv(shortSocketPath(t))}
		_, err := c.ReleaseCredential(context.Background(), Session{Source: "test", ExternalID: "ada", SessionID: "sess-1"}, ReleaseRequest{
			ConnectorID: "github",
			Capability:  "read",
			Resource:    "repo:owner/name",
		})
		if err == nil {
			t.Fatal("expected error for unreachable socket")
		}
	})

	t.Run("credential value never appears in error", func(t *testing.T) {
		d := startDaemon(t, jsonResponse(401, map[string]any{
			"error": map[string]any{"code": "invalid_runtime_token", "message": "bad token"},
		}))
		c := &Client{Env: tokenEnv(d.path)}
		_, err := c.ReleaseCredential(context.Background(), Session{SessionID: "sess-1"}, ReleaseRequest{
			ConnectorID: "github",
			Capability:  "read",
			Resource:    "repo:owner/name",
		})
		if err == nil {
			t.Fatal("expected error")
		}
		msg := err.Error()
		if strings.Contains(msg, "ghs_secret") || strings.Contains(msg, "secret") {
			t.Errorf("credential value leaked into error: %s", msg)
		}
	})
}
