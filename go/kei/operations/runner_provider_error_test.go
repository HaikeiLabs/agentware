// Copyright 2026 Haikei Labs
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package operations

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"

	connection "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connection"
	github "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/github/v1"
	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/github/v1/githubops"
)

// A provider failure is an *OperationProviderError: a caller can tell a
// not_found from an outage without reading the message, and the error never
// carries the response body or the released credential.

const providerBody = "provider-body-DO-NOT-LEAK"

func runGetIssue(t *testing.T, ctx context.Context, baseURL string) ([]AuditRecord, error) {
	t.Helper()
	var audit []AuditRecord
	r := NewRunner(&fakeClient{}, "user-1", testConfig(baseURL),
		WithAuditSink(func(a AuditRecord) { audit = append(audit, a) }))
	req := &github.GetIssueRequest{Owner: "octo", Repository: "repo", IssueNumber: 42}
	_, err := Run(ctx, r, testCaller(), githubops.OpGetIssue,
		func(conn any) (*github.GetIssueResponse, error) {
			return githubops.New(conn.(connection.HTTP)).GetIssue(ctx, req)
		}, req)
	return audit, err
}

func statusServer(t *testing.T, status int) string {
	t.Helper()
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(status)
		_, _ = w.Write([]byte(providerBody + " " + r.Header.Get("Authorization")))
	}))
	t.Cleanup(s.Close)
	return s.URL
}

func assertNoLeak(t *testing.T, err error) {
	t.Helper()
	text := err.Error() + fmt.Sprintf(" %+v %#v", err, err)
	for e := errors.Unwrap(err); e != nil; e = errors.Unwrap(e) {
		text += " " + e.Error()
	}
	for _, secret := range []string{providerBody, syntheticReleasedToken} {
		if strings.Contains(text, secret) {
			t.Errorf("error carries %q: %s", secret, text)
		}
	}
}

func assertErrorAudit(t *testing.T, audit []AuditRecord) {
	t.Helper()
	want := AuditRecord{OperationID: "github.issues.get", Decision: "allow", Outcome: "error"}
	if len(audit) != 1 || audit[0] != want {
		t.Errorf("audit = %+v, want [%+v]", audit, want)
	}
}

func TestProviderStatusIsATypedProviderError(t *testing.T) {
	for _, tc := range []struct {
		status    int
		kind      string
		retryable bool
	}{
		{404, "not_found", false},
		{401, "unauthorized", false},
		{409, "conflict", false},
		{429, "rate_limited", true},
		{500, "unavailable", false},
		{503, "unavailable", true},
	} {
		t.Run(strconv.Itoa(tc.status), func(t *testing.T) {
			audit, err := runGetIssue(t, context.Background(), statusServer(t, tc.status))
			var pe *OperationProviderError
			if !errors.As(err, &pe) {
				t.Fatalf("err = %v (%T), want *OperationProviderError", err, err)
			}
			if !errors.Is(err, ErrProviderError) {
				t.Error("errors.Is(err, ErrProviderError) = false")
			}
			if pe.Kind != tc.kind || pe.OperationID != "github.issues.get" || pe.Status != tc.status || pe.Retryable != tc.retryable {
				t.Errorf("provider error = %+v", pe)
			}
			want := fmt.Sprintf("operation execution failed (github.issues.get): %s, status %d", tc.kind, tc.status)
			if got := err.Error(); got != want {
				t.Errorf("Error() = %q, want %q", got, want)
			}
			// The generated error stays reachable, as it was before.
			var ce *connection.Error
			if !errors.As(err, &ce) || ce.Status != tc.status {
				t.Errorf("errors.As(*connection.Error) = %v", ce)
			}
			assertNoLeak(t, err)
			assertErrorAudit(t, audit)
		})
	}
}

func TestTransportFailureIsATypedProviderErrorWithoutStatus(t *testing.T) {
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
	url := s.URL
	s.Close() // nothing listens: the request fails before any HTTP status

	audit, err := runGetIssue(t, context.Background(), url)
	var pe *OperationProviderError
	if !errors.As(err, &pe) {
		t.Fatalf("err = %v (%T), want *OperationProviderError", err, err)
	}
	if !errors.Is(err, ErrProviderError) {
		t.Error("errors.Is(err, ErrProviderError) = false")
	}
	if pe.Kind != "transport" || pe.OperationID != "github.issues.get" || pe.Status != 0 || pe.Retryable {
		t.Errorf("provider error = %+v", pe)
	}
	if got, want := err.Error(), "operation execution failed (github.issues.get): transport"; got != want {
		t.Errorf("Error() = %q, want %q", got, want)
	}
	if strings.Contains(err.Error(), "127.0.0.1") {
		t.Errorf("transport error carries the provider address: %q", err)
	}
	assertNoLeak(t, err)
	assertErrorAudit(t, audit)
}

func TestTransportTimeoutKeepsTheContextError(t *testing.T) {
	release := make(chan struct{})
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { <-release }))
	t.Cleanup(func() { close(release); s.Close() })
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()

	_, err := runGetIssue(t, ctx, s.URL)
	var pe *OperationProviderError
	if !errors.As(err, &pe) || pe.Kind != "transport" {
		t.Fatalf("err = %v (%T), want a transport *OperationProviderError", err, err)
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Error("errors.Is(err, context.DeadlineExceeded) = false")
	}
	assertNoLeak(t, err)
}

func TestUnrecognizedCallErrorIsNotAProviderError(t *testing.T) {
	r := NewRunner(&fakeClient{}, "user-1", testConfig("http://127.0.0.1:1"))
	_, err := Run(context.Background(), r, testCaller(), githubops.OpGetIssue,
		func(conn any) (*github.GetIssueResponse, error) {
			return nil, errors.New("decode failed")
		}, &github.GetIssueRequest{Owner: "octo", Repository: "repo", IssueNumber: 42})
	if errors.Is(err, ErrProviderError) {
		t.Errorf("err = %v, want a generic execution failure", err)
	}
	if err == nil || !strings.HasPrefix(err.Error(), "operation execution failed") {
		t.Errorf("err = %v", err)
	}
}
