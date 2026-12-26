//go:build !windows

package runtimesocket

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"reflect"
	"sort"
	"strings"
	"testing"

	"github.com/haikeilabs/agentware/go/kei/evaluator"
	"github.com/haikeilabs/agentware/go/middleware"
)

var (
	botPrincipal   = ServicePrincipalIdentity{Name: "example-bot"}
	botIDPrincipal = ServicePrincipalIdentity{ID: "0b6f7f0e-0000-4000-8000-000000000001"}
)

// sessAnswer is a PUT /v1/session answer for the given session id.
func sessAnswer(id string) fakeResponse {
	return jsonResponse(201, map[string]any{"schema": SessionSchema, "session_id": id})
}

// sessionNotFoundAnswer is a daemon answer that has lost the session.
var sessionNotFoundAnswer = jsonResponse(404, map[string]any{"error": map[string]any{"code": SessionNotFound}})

// principalBody is the /v1/session body a principal session sends: only its
// selector, never a user, source or external id.
func principalBody(p ServicePrincipalIdentity) map[string]any {
	body := map[string]any{"schema": SessionSchema}
	if p.Name != "" {
		body["service_principal_name"] = p.Name
	} else {
		body["service_principal_id"] = p.ID
	}
	return body
}

func TestServicePrincipalSessionSendsOnlyItsSelector(t *testing.T) {
	for _, tc := range []struct {
		identity ServicePrincipalIdentity
		body     map[string]any
	}{
		{botPrincipal, principalBody(botPrincipal)},
		{botIDPrincipal, principalBody(botIDPrincipal)},
	} {
		d := startDaemon(t, sessAnswer("sess-1"))
		c := &Client{Env: tokenEnv(d.path)}
		session, err := c.OpenSession(context.Background(), tc.identity)
		if err != nil {
			t.Fatal(err)
		}
		if session.SessionID != "sess-1" {
			t.Errorf("session id = %q, want sess-1", session.SessionID)
		}
		if !reflect.DeepEqual(session.ServicePrincipal, &tc.identity) {
			t.Errorf("session.ServicePrincipal = %v, want %v", session.ServicePrincipal, tc.identity)
		}
		if !reflect.DeepEqual(session.Subject(), tc.identity) {
			t.Errorf("session.Subject() = %v, want %v", session.Subject(), tc.identity)
		}
		if got := session.Identity(); got != (Identity{}) {
			t.Errorf("session.Identity() = %+v, want the zero Identity for a principal session", got)
		}
		reqs := d.requests()
		body, _ := reqs[0].Body.(map[string]any)
		if !reflect.DeepEqual(normalize(t, body), normalize(t, tc.body)) {
			t.Errorf("session body = %v, want %v", body, tc.body)
		}
		for _, k := range []string{"source", "external_id", "user_id", "email", "enrollment", "groups", "subject_token"} {
			if _, ok := body[k]; ok {
				t.Errorf("session body names %q: %v", k, body)
			}
		}
		if reqs[0].Authorization != "Bearer "+testToken {
			t.Errorf("authorization = %q", reqs[0].Authorization)
		}
	}
}

func TestServicePrincipalNeedsExactlyOneSelector(t *testing.T) {
	for _, p := range []ServicePrincipalIdentity{
		{}, {Name: " "}, {Name: "example-bot", ID: "abc"}, {Name: "", ID: ""},
	} {
		if err := p.validate(); !errors.Is(err, ErrInvalidServicePrincipal) {
			t.Errorf("validate(%+v) = %v, want ErrInvalidServicePrincipal", p, err)
		}
	}
	for _, p := range []ServicePrincipalIdentity{{Name: "example-bot"}, {ID: "abc"}} {
		if err := p.validate(); err != nil {
			t.Errorf("validate(%+v) = %v, want nil", p, err)
		}
	}
	// OpenSession refuses an invalid principal before any request.
	c := &Client{SocketPath: "/nonexistent/kei.sock", Env: map[string]string{}}
	if _, err := c.OpenSession(context.Background(), ServicePrincipalIdentity{}); !errors.Is(err, ErrInvalidServicePrincipal) {
		t.Errorf("open: %v", err)
	}
}

func TestAWhitespaceNameFallsBackToTheID(t *testing.T) {
	for _, tc := range []struct {
		in   ServicePrincipalIdentity
		want ServicePrincipalIdentity
		body map[string]any
	}{
		{
			in:   ServicePrincipalIdentity{Name: " ", ID: "abc"},
			want: ServicePrincipalIdentity{ID: "abc"},
			body: map[string]any{"schema": SessionSchema, "service_principal_id": "abc"},
		},
		{
			in:   ServicePrincipalIdentity{Name: " bot "},
			want: ServicePrincipalIdentity{Name: "bot"},
			body: map[string]any{"schema": SessionSchema, "service_principal_name": "bot"},
		},
	} {
		d := startDaemon(t, sessAnswer("sess-1"))
		c := &Client{Env: tokenEnv(d.path)}
		sess, err := c.OpenSession(context.Background(), tc.in)
		if err != nil {
			t.Fatal(err)
		}
		body, _ := d.requests()[0].Body.(map[string]any)
		if !reflect.DeepEqual(normalize(t, body), normalize(t, tc.body)) {
			t.Errorf("session body = %v, want %v", body, tc.body)
		}
		if !reflect.DeepEqual(sess.ServicePrincipal, &tc.want) {
			t.Errorf("session principal = %+v, want %+v", sess.ServicePrincipal, tc.want)
		}
	}
	if got := (ServicePrincipalIdentity{Name: " ", ID: "abc"}).String(); got != `service_principal_id="abc"` {
		t.Errorf("String = %q", got)
	}
}

func TestTheExplicitAndEnvSelectorsShareOneSession(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"))
	c := &Client{Env: tokenEnv(d.path)}
	fromEnv, err := servicePrincipalFromEnv(map[string]string{ServicePrincipalNameEnv: " bot "})
	if err != nil || fromEnv == nil || fromEnv.Name != "bot" {
		t.Fatalf("env principal = %+v (%v)", fromEnv, err)
	}
	explicit, err := c.OpenSession(context.Background(), ServicePrincipalIdentity{Name: " bot "})
	if err != nil {
		t.Fatal(err)
	}
	if again, err := c.OpenSession(context.Background(), *fromEnv); err != nil || again.SessionID != explicit.SessionID {
		t.Fatalf("explicit and env selectors did not share a session: %q vs %q (%v)", again.SessionID, explicit.SessionID, err)
	}
	body, _ := d.requests()[0].Body.(map[string]any)
	if body["service_principal_name"] != "bot" {
		t.Errorf("session body = %v, want the trimmed name", body)
	}
}

func TestPointerIdentitiesBehaveLikeValues(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"), sessAnswer("sess-2"))
	c := &Client{Env: tokenEnv(d.path)}
	user, err := c.OpenSession(context.Background(), &Identity{Source: "openwebui", ExternalID: "ada"})
	if err != nil {
		t.Fatal(err)
	}
	if user.Source != "openwebui" || user.ExternalID != "ada" || user.SessionID != "sess-1" {
		t.Errorf("user session = %+v", user)
	}
	if again, err := c.OpenSession(context.Background(), Identity{Source: "openwebui", ExternalID: "ada"}); err != nil || again.SessionID != user.SessionID {
		t.Fatalf("pointer and value user sessions differ: %q vs %q (%v)", again.SessionID, user.SessionID, err)
	}
	bot := ServicePrincipalIdentity{Name: "bot"}
	p, err := c.OpenSession(context.Background(), &bot)
	if err != nil {
		t.Fatal(err)
	}
	if again, err := c.OpenSession(context.Background(), bot); err != nil || again.SessionID != p.SessionID {
		t.Fatalf("pointer and value principal sessions differ: %q vs %q (%v)", again.SessionID, p.SessionID, err)
	}
	reqs := d.requests()
	if len(reqs) != 2 {
		t.Fatalf("requests = %d, want 2 (one per distinct identity)", len(reqs))
	}
	if body, _ := reqs[1].Body.(map[string]any); !reflect.DeepEqual(normalize(t, body), normalize(t, principalBody(bot))) {
		t.Errorf("principal session body = %v, want %v", body, principalBody(bot))
	}
}

func TestNilIdentitiesAreInvalidAndForgetNilDoesNothing(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"))
	c := &Client{Env: tokenEnv(d.path)}
	sess, err := c.OpenSession(context.Background(), botPrincipal)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.OpenSession(context.Background(), nil); !errors.Is(err, ErrInvalidIdentity) {
		t.Errorf("OpenSession(nil) = %v, want ErrInvalidIdentity", err)
	}
	var nilUser *Identity
	if _, err := c.OpenSession(context.Background(), SessionIdentity(nilUser)); !errors.Is(err, ErrInvalidIdentity) {
		t.Errorf("OpenSession((*Identity)(nil)) = %v, want ErrInvalidIdentity", err)
	}
	var nilPrincipal *ServicePrincipalIdentity
	if _, err := c.OpenSession(context.Background(), SessionIdentity(nilPrincipal)); !errors.Is(err, ErrInvalidIdentity) {
		t.Errorf("OpenSession((*ServicePrincipalIdentity)(nil)) = %v, want ErrInvalidIdentity", err)
	}
	c.ForgetSession(nil)
	c.ForgetSession(SessionIdentity(nilUser))
	c.ForgetSession(SessionIdentity(nilPrincipal))
	if again, _ := c.OpenSession(context.Background(), botPrincipal); again.SessionID != sess.SessionID {
		t.Errorf("ForgetSession(nil) dropped the cached session: %q vs %q", again.SessionID, sess.SessionID)
	}
}

func TestServicePrincipalAndUserSessionsAreCachedApart(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"), sessAnswer("sess-2"), sessAnswer("sess-3"), sessAnswer("sess-4"))
	c := &Client{Env: tokenEnv(d.path)}
	bot, err := c.OpenSession(context.Background(), botPrincipal)
	if err != nil {
		t.Fatal(err)
	}
	if again, _ := c.OpenSession(context.Background(), botPrincipal); again.SessionID != bot.SessionID {
		t.Errorf("reopened the cached principal session: %q vs %q", again.SessionID, bot.SessionID)
	}
	user, err := c.OpenSession(context.Background(), Identity{Source: "service_principal", ExternalID: "example-bot"})
	if err != nil {
		t.Fatal(err)
	}
	byID, err := c.OpenSession(context.Background(), botIDPrincipal)
	if err != nil {
		t.Fatal(err)
	}
	got := []string{bot.SessionID, user.SessionID, byID.SessionID}
	sort.Strings(got)
	if !reflect.DeepEqual(got, []string{"sess-1", "sess-2", "sess-3"}) {
		t.Fatalf("principal and user sessions not distinct: %v", got)
	}
	c.ForgetSession(botPrincipal)
	if fresh, _ := c.OpenSession(context.Background(), botPrincipal); fresh.SessionID != "sess-4" {
		t.Errorf("forgot principal did not reopen: %q", fresh.SessionID)
	}
	if cached, _ := c.OpenSession(context.Background(), botIDPrincipal); cached.SessionID != byID.SessionID {
		t.Errorf("forgetting one principal dropped another: %q vs %q", cached.SessionID, byID.SessionID)
	}
}

func TestServicePrincipalSessionAuthorizesAndReopensOnce(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"), sessionNotFoundAnswer, sessAnswer("sess-2"), permitAnswer)
	c := &Client{Env: tokenEnv(d.path)}
	sess, err := c.OpenSession(context.Background(), botPrincipal)
	if err != nil {
		t.Fatal(err)
	}
	answer, err := c.Authorize(context.Background(), sess, evaluator.AuthorizeRequest{Tool: "t"})
	if err != nil {
		t.Fatal(err)
	}
	if answer["decision"] != "permit" {
		t.Fatalf("decision = %v", answer["decision"])
	}
	reqs := d.requests()
	var sessions []string
	for _, r := range reqs {
		if r.Path == "/v1/authorize" {
			sessions = append(sessions, r.Session)
		}
	}
	if !reflect.DeepEqual(sessions, []string{"sess-1", "sess-2"}) {
		t.Errorf("authorize sessions = %v, want [sess-1 sess-2]", sessions)
	}
	var opens []any
	for _, r := range reqs {
		if r.Method == http.MethodPut && r.Path == "/v1/session" {
			opens = append(opens, normalize(t, r.Body))
		}
	}
	want := []any{normalize(t, principalBody(botPrincipal)), normalize(t, principalBody(botPrincipal))}
	if !reflect.DeepEqual(opens, want) {
		t.Errorf("session opens = %v, want %v", opens, want)
	}
	if again, _ := c.OpenSession(context.Background(), botPrincipal); again.SessionID != "sess-2" {
		t.Errorf("cached session after reopen = %q, want sess-2", again.SessionID)
	}
	if body, _ := reqs[1].Body.(map[string]any); body["user_id"] != nil || body["invoking_subject"] != nil {
		t.Errorf("authorize body names a user: %v", body)
	}
}

func TestServicePrincipalSessionReopensOnAReleaseMiss(t *testing.T) {
	d := startDaemon(t,
		sessAnswer("sess-1"),
		sessionNotFoundAnswer,
		sessAnswer("sess-2"),
		jsonResponse(200, map[string]any{"schema": CredentialReleaseResponseSchema, "decision": "deny"}),
	)
	c := &Client{Env: tokenEnv(d.path)}
	sess, err := c.OpenSession(context.Background(), botPrincipal)
	if err != nil {
		t.Fatal(err)
	}
	result, err := c.ReleaseCredential(context.Background(), sess, ReleaseRequest{
		ConnectorID: "github", Capability: "read", Resource: "r",
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.Decision != "deny" {
		t.Fatalf("decision = %q", result.Decision)
	}
	opens := 0
	for _, r := range d.requests() {
		if r.Method == http.MethodPut && r.Path == "/v1/session" {
			opens++
		}
	}
	if opens != 2 {
		t.Errorf("session opens = %d, want 2", opens)
	}
}

func TestARefusedServicePrincipalFailsClosedWithoutTheToken(t *testing.T) {
	d := startDaemon(t, jsonResponse(400, map[string]any{"error": map[string]any{"code": "invalid_session"}}))
	c := &Client{Env: tokenEnv(d.path)}
	_, err := c.OpenSession(context.Background(), botPrincipal)
	var se *Error
	if !errors.As(err, &se) || se.Class != evaluator.ReasonProxyError || se.Code != "invalid_session" {
		t.Fatalf("got %v (class %s code %q)", err, se.Class, se.Code)
	}
	if strings.Contains(err.Error(), testToken) || strings.Contains(fmt.Sprintf("%#v", se), testToken) {
		t.Errorf("the token leaked into the error: %v", err)
	}
}

func TestTheEvaluatorDeniesARefusedServicePrincipal(t *testing.T) {
	d := startDaemon(t, jsonResponse(400, map[string]any{"error": map[string]any{"code": "invalid_session"}}))
	adapter := &AuthorizationClient{ServicePrincipal: &botPrincipal, Socket: &Client{Env: tokenEnv(d.path)}}
	decision := evaluator.NewKeiProxyEvaluator(adapter).Evaluate("t", nil, middleware.CallerContext{UserID: "ada"})
	if decision.Action != middleware.ActionDeny {
		t.Fatalf("action = %s, want deny", decision.Action)
	}
	if strings.Contains(decision.Reason, testToken) {
		t.Errorf("the token leaked into the reason: %s", decision.Reason)
	}
	for _, r := range d.requests() {
		if r.Method == http.MethodPost && r.Path == "/v1/authorize" {
			t.Fatal("authorized in a refused principal session")
		}
	}
}

func TestTheEvaluatorAllowsAsTheServicePrincipal(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"), permitAnswer, permitAnswer)
	adapter := &AuthorizationClient{ServicePrincipal: &botPrincipal, Socket: &Client{Env: tokenEnv(d.path)}}
	for _, caller := range []middleware.CallerContext{{UserID: "ada"}, {}} {
		if got := evaluator.NewKeiProxyEvaluator(adapter).Evaluate("t", nil, caller); got.Action != middleware.ActionAllow {
			t.Fatalf("caller %+v: %s %q", caller, got.Action, got.Reason)
		}
	}
	var opens []any
	for _, r := range d.requests() {
		if r.Method == http.MethodPut && r.Path == "/v1/session" {
			opens = append(opens, normalize(t, r.Body))
		}
	}
	if !reflect.DeepEqual(opens, []any{normalize(t, principalBody(botPrincipal))}) {
		t.Errorf("session opens = %v, want one principal session", opens)
	}
	if strings.Contains(fmt.Sprintf("%v", adapter), testToken) {
		t.Errorf("the token leaked into the adapter: %v", adapter)
	}
}

func TestTheAdapterTakesASourceOrAServicePrincipalNotBoth(t *testing.T) {
	c := &Client{SocketPath: "/nonexistent/kei.sock", Env: map[string]string{}}
	both := &AuthorizationClient{Source: "openwebui", ServicePrincipal: &botPrincipal, Socket: c}
	if _, err := both.Authorize(context.Background(), evaluator.AuthorizeRequest{UserID: "ada", Tool: "t"}); !errors.Is(err, ErrBothSourceAndServicePrincipal) {
		t.Errorf("both source and principal: %v, want ErrBothSourceAndServicePrincipal", err)
	}
	neither := &AuthorizationClient{Socket: c}
	if _, err := neither.Authorize(context.Background(), evaluator.AuthorizeRequest{UserID: "ada", Tool: "t"}); !errors.Is(err, ErrInvalidSource) {
		t.Errorf("neither source nor principal: %v, want ErrInvalidSource", err)
	}
}

func TestTheEnvironmentSelectsAServicePrincipal(t *testing.T) {
	for _, tc := range []struct {
		env    map[string]string
		expect ServicePrincipalIdentity
	}{
		{map[string]string{ServicePrincipalNameEnv: "example-bot"}, botPrincipal},
		{map[string]string{ServicePrincipalIDEnv: botIDPrincipal.ID}, botIDPrincipal},
	} {
		d := startDaemon(t, sessAnswer("sess-1"), permitAnswer)
		env := tokenEnv(d.path)
		for k, v := range tc.env {
			env[k] = v
		}
		client, err := SelectAuthorizationClient("openwebui", SelectOptions{Env: env})
		if err != nil {
			t.Fatal(err)
		}
		ac, ok := client.(*AuthorizationClient)
		if !ok || !reflect.DeepEqual(ac.ServicePrincipal, &tc.expect) {
			t.Fatalf("selected client = %#v, want a principal adapter for %v", client, tc.expect)
		}
		if got := evaluator.NewKeiProxyEvaluator(client).Evaluate("t", nil, middleware.CallerContext{UserID: "ada"}); got.Action != middleware.ActionAllow {
			t.Fatalf("decision = %s %q", got.Action, got.Reason)
		}
		var opens []any
		for _, r := range d.requests() {
			if r.Method == http.MethodPut && r.Path == "/v1/session" {
				opens = append(opens, normalize(t, r.Body))
			}
		}
		if !reflect.DeepEqual(opens, []any{normalize(t, principalBody(tc.expect))}) {
			t.Errorf("session opens = %v, want %v", opens, principalBody(tc.expect))
		}
	}
}

func TestAnExplicitServicePrincipalSelectsTheSocketClient(t *testing.T) {
	client, err := SelectAuthorizationClient("openwebui", SelectOptions{
		SocketPath: "/a.sock", Env: map[string]string{}, ServicePrincipal: &botPrincipal,
	})
	if err != nil {
		t.Fatal(err)
	}
	ac, ok := client.(*AuthorizationClient)
	if !ok || ac.ServicePrincipal == nil || ac.Source != "" {
		t.Fatalf("selected client = %#v, want a principal socket adapter", client)
	}
	if !strings.Contains(fmt.Sprintf("%v", ac), "example-bot") {
		t.Errorf("repr %q does not name the principal", fmt.Sprintf("%v", ac))
	}
}

func TestAServicePrincipalNeedsNoSource(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"), permitAnswer)
	client, err := SelectAuthorizationClient("", SelectOptions{Env: tokenEnv(d.path), ServicePrincipal: &botPrincipal})
	if err != nil {
		t.Fatal(err)
	}
	ac, ok := client.(*AuthorizationClient)
	if !ok || ac.ServicePrincipal == nil || ac.Source != "" {
		t.Fatalf("selected client = %#v, want a principal socket adapter", client)
	}
	if got := evaluator.NewKeiProxyEvaluator(client).Evaluate("t", nil, middleware.CallerContext{UserID: "ada"}); got.Action != middleware.ActionAllow {
		t.Fatalf("decision = %s %q", got.Action, got.Reason)
	}
	var opens []any
	for _, r := range d.requests() {
		if r.Method == http.MethodPut && r.Path == "/v1/session" {
			opens = append(opens, normalize(t, r.Body))
		}
	}
	if !reflect.DeepEqual(opens, []any{normalize(t, principalBody(botPrincipal))}) {
		t.Errorf("session opens = %v, want one principal session", opens)
	}
}

func TestSelectAuthorizationClientValidatesAnExplicitPrincipal(t *testing.T) {
	for _, p := range []*ServicePrincipalIdentity{{}, {Name: " ", ID: " "}, {Name: "example-bot", ID: "abc"}} {
		_, err := SelectAuthorizationClient("openwebui", SelectOptions{
			SocketPath: "/a.sock", Env: map[string]string{}, ServicePrincipal: p,
		})
		if !errors.Is(err, ErrInvalidServicePrincipal) {
			t.Errorf("principal %+v: %v, want ErrInvalidServicePrincipal", *p, err)
		}
	}
}

func TestServicePrincipalSelectionRefusesAmbiguityAndNoSocket(t *testing.T) {
	t.Setenv(SocketPathEnv, "")
	both, err := SelectAuthorizationClient("openwebui", SelectOptions{Env: map[string]string{
		SocketPathEnv:           "/a.sock",
		ServicePrincipalNameEnv: "example-bot",
		ServicePrincipalIDEnv:   "abc",
	}})
	if !errors.Is(err, ErrInvalidServicePrincipal) {
		t.Errorf("both selectors: %v, want ErrInvalidServicePrincipal (client %#v)", err, both)
	}
	noSocket, err := SelectAuthorizationClient("openwebui", SelectOptions{Env: map[string]string{
		ServicePrincipalNameEnv: "example-bot",
	}})
	if !errors.Is(err, ErrNoSocket) {
		t.Errorf("principal with no socket: %v, want ErrNoSocket (client %#v)", err, noSocket)
	}
}

func TestAnExplicitServicePrincipalOverridesTheEnvironment(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"), permitAnswer)
	env := tokenEnv(d.path)
	env[ServicePrincipalNameEnv] = "other-bot"
	client, err := SelectAuthorizationClient("openwebui", SelectOptions{Env: env, ServicePrincipal: &botPrincipal})
	if err != nil {
		t.Fatal(err)
	}
	ac, ok := client.(*AuthorizationClient)
	if !ok || !reflect.DeepEqual(ac.ServicePrincipal, &botPrincipal) {
		t.Fatalf("selected client = %#v, want the explicit principal", client)
	}
	if got := evaluator.NewKeiProxyEvaluator(client).Evaluate("t", nil, middleware.CallerContext{UserID: "ada"}); got.Action != middleware.ActionAllow {
		t.Fatalf("decision = %s %q", got.Action, got.Reason)
	}
	var opens []any
	for _, r := range d.requests() {
		if r.Method == http.MethodPut && r.Path == "/v1/session" {
			opens = append(opens, normalize(t, r.Body))
		}
	}
	if !reflect.DeepEqual(opens, []any{normalize(t, principalBody(botPrincipal))}) {
		t.Errorf("session opens = %v, want the explicit principal, not the env one", opens)
	}
}

func TestCloseSessionOnAPrincipalSessionClearsTheCache(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"), fakeResponse{Status: 204}, sessAnswer("sess-2"))
	c := &Client{Env: tokenEnv(d.path)}
	sess, err := c.OpenSession(context.Background(), botPrincipal)
	if err != nil {
		t.Fatal(err)
	}
	if err := c.CloseSession(context.Background(), sess); err != nil {
		t.Fatal(err)
	}
	fresh, err := c.OpenSession(context.Background(), botPrincipal)
	if err != nil {
		t.Fatal(err)
	}
	if fresh.SessionID != "sess-2" {
		t.Errorf("session id after close = %q, want sess-2 (a fresh session)", fresh.SessionID)
	}
	var deletes, opens int
	for _, r := range d.requests() {
		switch {
		case r.Method == http.MethodDelete && r.Path == "/v1/session":
			deletes++
		case r.Method == http.MethodPut && r.Path == "/v1/session":
			opens++
		}
	}
	if deletes != 1 || opens != 2 {
		t.Errorf("session requests = %d deletes, %d opens, want 1 delete and 2 opens", deletes, opens)
	}
}

func TestReleaseCredentialRunsAsThePrincipalWithoutAUser(t *testing.T) {
	d := startDaemon(t,
		sessAnswer("sess-1"),
		jsonResponse(200, map[string]any{
			"schema":   CredentialReleaseResponseSchema,
			"decision": "allow",
			"credential": map[string]any{
				"connector_id": "github",
				"access_token": "ghs_secret",
			},
		}),
	)
	c := &Client{Env: tokenEnv(d.path)}
	sess, err := c.OpenSession(context.Background(), botPrincipal)
	if err != nil {
		t.Fatal(err)
	}
	result, err := c.ReleaseCredential(context.Background(), sess, ReleaseRequest{
		ConnectorID: "github",
		Capability:  "read",
		Resource:    "repo:owner/name",
		Tool:        "github.get_issue",
		ToolArgs:    map[string]any{"repository": "owner/name", "issue_number": 7},
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.Decision != "allow" || result.Credential == nil || result.Credential.AccessToken != "ghs_secret" {
		t.Fatalf("release = %+v, want allow with the credential", result)
	}
	var releaseBody map[string]any
	found := false
	for _, r := range d.requests() {
		if r.Path == "/v1/credentials:release" {
			releaseBody, _ = r.Body.(map[string]any)
			found = true
		}
	}
	if !found {
		t.Fatal("no release request was sent")
	}
	for _, k := range []string{"source", "external_id", "user_id"} {
		if _, ok := releaseBody[k]; ok {
			t.Errorf("release body names %q: %v", k, releaseBody)
		}
	}
}

func TestTheAdapterReleasesAsThePrincipalWithoutAUser(t *testing.T) {
	d := startDaemon(t,
		sessAnswer("sess-1"),
		jsonResponse(200, map[string]any{
			"schema":   CredentialReleaseResponseSchema,
			"decision": "allow",
			"credential": map[string]any{
				"connector_id": "github",
				"access_token": "ghs_secret",
			},
		}),
	)
	c := &Client{Env: tokenEnv(d.path)}
	a := &AuthorizationClient{ServicePrincipal: &botPrincipal, Socket: c}
	result, err := a.ReleaseCredential(context.Background(), "", ReleaseRequest{
		ConnectorID: "github",
		Capability:  "read",
		Resource:    "repo:owner/name",
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.Decision != "allow" || result.Credential == nil || result.Credential.AccessToken != "ghs_secret" {
		t.Fatalf("release = %+v, want allow with the credential", result)
	}
	openBody, _ := d.requests()[0].Body.(map[string]any)
	if !reflect.DeepEqual(normalize(t, openBody), normalize(t, principalBody(botPrincipal))) {
		t.Errorf("session body = %v, want exactly the principal body", openBody)
	}
}

func TestAnEnvServicePrincipalNeedsNoSource(t *testing.T) {
	d := startDaemon(t, sessAnswer("sess-1"), permitAnswer)
	env := tokenEnv(d.path)
	env[ServicePrincipalNameEnv] = "example-bot"
	client, err := SelectAuthorizationClient("", SelectOptions{Env: env})
	if err != nil {
		t.Fatal(err)
	}
	ac, ok := client.(*AuthorizationClient)
	if !ok || ac.ServicePrincipal == nil || ac.Source != "" {
		t.Fatalf("selected client = %#v, want a principal socket adapter", client)
	}
	if got := evaluator.NewKeiProxyEvaluator(client).Evaluate("t", nil, middleware.CallerContext{UserID: "ada"}); got.Action != middleware.ActionAllow {
		t.Fatalf("decision = %s %q", got.Action, got.Reason)
	}
}
