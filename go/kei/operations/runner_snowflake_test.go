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
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	connection "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connection"
	database "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/database/v1"
	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/database/v1/databaseops"
	contracts "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/contracts/v1"
	"github.com/haikeilabs/agentware/go/kei/runtimesocket"
	"github.com/haikeilabs/agentware/go/middleware"
	"google.golang.org/protobuf/types/known/structpb"
)

const snowflakeEnvelope = `{"statementHandle":"h","resultSetMetaData":{"rowType":[
  {"name":"ID","type":"fixed","precision":38,"scale":0},{"name":"NAME","type":"text"}],
  "partitionInfo":[{"rowCount":2}]},
  "data":[["99999999999999999999999999999999999999","Synthetic"],["1",null]]}`

// snowflakeKeyPair is a synthetic key_pair document around the test-only
// key in fixtures/snowflake (it authorizes nothing).
func snowflakeKeyPair(t *testing.T) string {
	t.Helper()
	pemBytes, err := os.ReadFile(filepath.Join("..", "..", "..", "fixtures", "snowflake", "test-rsa-2048.p8.pem"))
	if err != nil {
		t.Fatal(err)
	}
	doc, _ := json.Marshal(map[string]string{
		"account": "myorg-myaccount", "user": "svc_reader", "role": "KEI_READER",
		"warehouse": "KEI_WH", "database": "KEI_DB", "private_key": string(pemBytes),
	})
	return string(doc)
}

func snowflakeConnection(t *testing.T) *contracts.Connection {
	t.Helper()
	c, ok := contracts.LookupConnector("database")
	if !ok {
		t.Fatal("contracts database connector not linked")
	}
	for _, conn := range c.GetConnections() {
		if conn.GetName() == "snowflake_key_pair" {
			return conn
		}
	}
	t.Fatal("contracts database connector has no snowflake_key_pair connection")
	return nil
}

func snowflakeConfig(t *testing.T, baseURL string) ConnectorConfig {
	return ConnectorConfig{ConnectorID: "database", ConnectionName: "snowflake_key_pair", Conn: snowflakeConnection(t), BaseURL: baseURL}
}

func releasing(doc string) func(context.Context) (*runtimesocket.ReleaseResult, error) {
	return func(context.Context) (*runtimesocket.ReleaseResult, error) {
		return &runtimesocket.ReleaseResult{Decision: "allow", Credential: &runtimesocket.Credential{ConnectorID: "database", AccessToken: doc}}, nil
	}
}

// snowflakeAPI is a fake SQL API v2: it records the bearer token and the
// statement body and answers one result set.
type snowflakeAPI struct {
	*httptest.Server
	mu    sync.Mutex
	hits  int
	token string
	body  map[string]any
}

func newSnowflakeAPI(t *testing.T) *snowflakeAPI {
	t.Helper()
	s := &snowflakeAPI{}
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.mu.Lock()
		defer s.mu.Unlock()
		s.hits++
		if r.Method != http.MethodPost || r.URL.Path != "/api/v2/statements" ||
			r.Header.Get("X-Snowflake-Authorization-Token-Type") != "KEYPAIR_JWT" {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		s.token = strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		_ = json.NewDecoder(r.Body).Decode(&s.body)
		_, _ = w.Write([]byte(snowflakeEnvelope))
	}))
	t.Cleanup(s.Close)
	return s
}

func runQuery(ctx context.Context, r *Runner) (*database.RunQueryResponse, error) {
	maxRows := int64(10)
	req := &database.RunQueryRequest{Dialect: database.Dialect_DIALECT_SNOWFLAKE, Sql: "SELECT ID, NAME FROM T WHERE ID > ?", Params: []*structpb.Value{structpb.NewNumberValue(0)}, MaxRows: &maxRows}
	return Run(ctx, r, middleware.CallerContext{}, databaseops.OpRunQuery, func(conn any) (*database.RunQueryResponse, error) {
		return databaseops.New(conn.(connection.SQL)).RunQuery(ctx, req)
	}, req)
}

func TestSnowflakeAllowReleasesKeyPairAndRunsTheQuery(t *testing.T) {
	api := newSnowflakeAPI(t)
	doc := snowflakeKeyPair(t)
	client := &fakeClient{release: releasing(doc)}
	var logs bytes.Buffer
	var audit []AuditRecord
	r := NewRunner(client, "user-1", snowflakeConfig(t, api.URL),
		WithHTTPClient(api.Client()),
		WithLogger(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug}))),
		WithAuditSink(func(a AuditRecord) { audit = append(audit, a) }))

	resp, err := runQuery(context.Background(), r)
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if got := resp.GetRows()[0].GetValues()[0].GetStringValue(); got != "99999999999999999999999999999999999999" {
		t.Errorf("NUMBER(38) cell = %q, want the exact string", got)
	}
	if _, isNull := resp.GetRows()[1].GetValues()[1].GetKind().(*structpb.Value_NullValue); !isNull {
		t.Errorf("null cell = %v", resp.GetRows()[1].GetValues()[1])
	}
	if len(client.authorizeReqs) != 1 || client.authorizeReqs[0].Resource != "query" {
		t.Errorf("authorize = %+v, want one call on resource query", client.authorizeReqs)
	}
	if len(client.releaseReqs) != 1 || client.releaseReqs[0].Capability != "database.query.run" || client.releaseReqs[0].ConnectorID != "database" {
		t.Errorf("release = %+v", client.releaseReqs)
	}
	if api.body["role"] != "KEI_READER" || api.body["warehouse"] != "KEI_WH" || api.body["database"] != "KEI_DB" {
		t.Errorf("statement context = %v", api.body)
	}
	parts := strings.Split(api.token, ".")
	if len(parts) != 3 {
		t.Fatalf("bearer is not a JWT")
	}
	claims, _ := base64.RawURLEncoding.DecodeString(parts[1])
	if !strings.Contains(string(claims), `"sub":"MYORG-MYACCOUNT.SVC_READER"`) {
		t.Errorf("JWT claims = %s", claims)
	}
	if len(audit) != 1 || audit[0] != (AuditRecord{OperationID: "database.query.run", Decision: "allow", Outcome: "success"}) {
		t.Errorf("audit = %+v", audit)
	}
	for _, secret := range []string{api.token, "PRIVATE KEY", "MII"} {
		if strings.Contains(logs.String(), secret) {
			t.Errorf("logs carry a credential: %s", logs.String())
		}
	}
}

func TestSnowflakeDenyReleasesNothingAndCallsNothing(t *testing.T) {
	api := newSnowflakeAPI(t)
	client := &fakeClient{
		authorize: func(context.Context) (map[string]any, error) {
			return map[string]any{"decision": "deny", "reason_code": "policy_denied"}, nil
		},
		release: releasing(snowflakeKeyPair(t)),
	}
	r := NewRunner(client, "user-1", snowflakeConfig(t, api.URL), WithHTTPClient(api.Client()))
	_, err := runQuery(context.Background(), r)
	var denied *OperationDeniedError
	if !errors.As(err, &denied) {
		t.Fatalf("err = %v, want OperationDeniedError", err)
	}
	if len(client.releaseReqs) != 0 || api.hits != 0 {
		t.Errorf("release calls %d, provider hits %d; want none", len(client.releaseReqs), api.hits)
	}
}

func TestSnowflakeMalformedReleasedKeyPairFailsBeforeTheCall(t *testing.T) {
	api := newSnowflakeAPI(t)
	client := &fakeClient{release: releasing(`{"account":"myorg-myaccount","user":"svc","private_key":"not-a-pem-secret"}`)}
	var audit []AuditRecord
	r := NewRunner(client, "user-1", snowflakeConfig(t, api.URL), WithHTTPClient(api.Client()),
		WithAuditSink(func(a AuditRecord) { audit = append(audit, a) }))
	_, err := runQuery(context.Background(), r)
	if err == nil {
		t.Fatal("Run succeeded with a malformed key pair")
	}
	if strings.Contains(err.Error(), "not-a-pem-secret") {
		t.Errorf("error echoes the released credential: %v", err)
	}
	if api.hits != 0 {
		t.Errorf("provider hits = %d, want 0", api.hits)
	}
	if len(audit) != 1 || audit[0].Decision != "deny" {
		t.Errorf("audit = %+v, want one deny record", audit)
	}
}

// With no base URL from the platform, the SQL API origin comes from the
// key pair's account identifier.
func TestSnowflakeBaseURLDefaultsToTheAccountURL(t *testing.T) {
	var host string
	transport := roundTripFunc(func(r *http.Request) (*http.Response, error) {
		host = r.URL.Host
		return &http.Response{StatusCode: 200, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(snowflakeEnvelope)), Request: r}, nil
	})
	client := &fakeClient{release: releasing(snowflakeKeyPair(t))}
	r := NewRunner(client, "user-1", snowflakeConfig(t, ""), WithHTTPClient(&http.Client{Transport: transport}))
	if _, err := runQuery(context.Background(), r); err != nil {
		t.Fatalf("Run: %v", err)
	}
	if host != "myorg-myaccount.snowflakecomputing.com" {
		t.Errorf("request host = %q", host)
	}
}

// A SQL operation over the DSN connection is still unsupported: the runner
// opens no database pool.
func TestSQLOverDSNIsUnsupported(t *testing.T) {
	c, _ := contracts.LookupConnector("database")
	var dsn *contracts.Connection
	for _, conn := range c.GetConnections() {
		if conn.GetName() == "dsn" {
			dsn = conn
		}
	}
	client := &fakeClient{}
	r := NewRunner(client, "user-1", ConnectorConfig{ConnectorID: "database", ConnectionName: "dsn", Conn: dsn})
	_, err := runQuery(context.Background(), r)
	var denied *OperationDeniedError
	if !errors.As(err, &denied) || denied.ReasonCode != "unsupported_connection" {
		t.Fatalf("err = %v, want unsupported_connection", err)
	}
	if len(client.authorizeReqs) != 0 {
		t.Error("authorized an unsupported connection")
	}
}

func TestConnectorConfigsBuildsTheSnowflakeTool(t *testing.T) {
	src := fakeAgentConfig{cfg: &runtimesocket.AgentConfig{
		Schema: runtimesocket.AgentConfigSchema,
		Connectors: []runtimesocket.AgentConnector{{
			ConnectorID: "c-sf", Kind: "native", Connection: "snowflake_key_pair",
			Tools: []runtimesocket.AgentTool{{Tool: "snowflake.query", Operations: []string{"database.query.run"}, BindingVersion: "v1"}},
		}},
	}}
	cfgs, err := ConnectorConfigs(context.Background(), src, map[string][]connection.Op{"snowflake.query": {databaseops.OpRunQuery}})
	if err != nil {
		t.Fatal(err)
	}
	cfg, ok := cfgs["snowflake.query"]
	if !ok {
		t.Fatalf("configs = %#v", cfgs)
	}
	if cfg.ConnectorID != "database" || cfg.Conn.GetKind() != contracts.ConnectionKind_CONNECTION_KIND_KEY_PAIR_JWT ||
		cfg.Conn.GetEngine() != "snowflake" || cfg.BaseURL != "" || !cfg.DeriveConnector {
		t.Errorf("config = %+v (BaseURL stays empty: the runner derives it from the key pair)", cfg)
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
