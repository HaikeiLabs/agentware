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
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	connection "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connection"
	linear "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/linear/v1"
	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/linear/v1/linearops"
	contracts "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/contracts/v1"
	"github.com/haikeilabs/agentware/go/kei/runtimesocket"
)

// A harness passes the agentware socket client to NewRunner directly.
var _ Authorizer = (*runtimesocket.AuthorizationClient)(nil)

// A write operation that declares result_required (linear.issues.create
// requires success, issue.id and issue.identifier) and gets a 2xx response
// missing one of them did not happen as far as the contract can tell: Run
// returns an *OperationContractViolationError, never a result.

const createdIssue = `{"id": "issue-1", "identifier": "ENG-1", "title": "bug"}`

func runLinearCreate(t *testing.T, payload string) (*linear.CreateIssueResponse, []AuditRecord, error) {
	t.Helper()
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+syntheticReleasedToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data": {"issueCreate": ` + payload + `}}`))
	}))
	t.Cleanup(provider.Close)
	cfg := ConnectorConfig{
		ConnectorID:    "linear",
		ConnectionName: "user_oauth",
		Conn:           &contracts.Connection{Kind: contracts.ConnectionKind_CONNECTION_KIND_HTTP_BEARER},
		BaseURL:        provider.URL,
	}
	var audit []AuditRecord
	r := NewRunner(&fakeClient{}, "user-1", cfg, WithAuditSink(func(a AuditRecord) { audit = append(audit, a) }))
	resp, err := Run(context.Background(), r, testCaller(), linearops.OpCreateIssue,
		func(conn any) (*linear.CreateIssueResponse, error) {
			return linearops.New(conn.(connection.HTTP)).CreateIssue(context.Background(),
				&linear.CreateIssueRequest{TeamId: "team-1", Title: "bug"})
		}, &linear.CreateIssueRequest{TeamId: "team-1", Title: "bug"})
	return resp, audit, err
}

func TestWriteWithItsProofFieldsSucceeds(t *testing.T) {
	resp, _, err := runLinearCreate(t, `{"success": true, "issue": `+createdIssue+`}`)
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if got := resp.GetIssue().GetIdentifier(); got != "ENG-1" {
		t.Errorf("identifier = %q, want ENG-1", got)
	}
}

func TestWriteMissingItsProofFieldIsAContractViolation(t *testing.T) {
	for name, payload := range map[string]string{
		"success_false":    `{"success": false, "issue": ` + createdIssue + `}`,
		"missing_issue":    `{"success": true}`,
		"empty_identifier": `{"success": true, "issue": {"id": "issue-1", "identifier": ""}}`,
		"missing_id":       `{"success": true, "issue": {"identifier": "ENG-1"}}`,
	} {
		t.Run(name, func(t *testing.T) {
			resp, audit, err := runLinearCreate(t, payload)
			if resp != nil {
				t.Errorf("Run returned a result for an unconfirmed write: %v", resp)
			}
			var cv *OperationContractViolationError
			if !errors.As(err, &cv) {
				t.Fatalf("err = %v (%T), want *OperationContractViolationError", err, err)
			}
			if !errors.Is(err, ErrContractViolation) {
				t.Errorf("errors.Is(err, ErrContractViolation) = false")
			}
			if cv.Kind != "contract_violation" || cv.OperationID != "linear.issues.create" || cv.Status != http.StatusOK {
				t.Errorf("violation = %+v", cv)
			}
			if got, want := err.Error(), "operation contract violation (linear.issues.create)"; got != want {
				t.Errorf("Error() = %q, want %q", got, want)
			}
			if strings.Contains(err.Error(), syntheticReleasedToken) {
				t.Error("error carries the released credential")
			}
			want := []AuditRecord{{OperationID: "linear.issues.create", Decision: "allow", Outcome: "error"}}
			if len(audit) != 1 || audit[0] != want[0] {
				t.Errorf("audit = %+v, want %+v", audit, want)
			}
		})
	}
}
