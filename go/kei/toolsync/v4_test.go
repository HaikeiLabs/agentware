package toolsync

import (
	"context"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/haikeilabs/agentware/go/toolspec"
)

func TestV4SyncContract(t *testing.T) {
	for _, tc := range []struct {
		name, schema, supported, doc string
		want                         bool
	}{
		{"acknowledged", "kei.tool-manifest/v4", "kei.tool-manifest/v3, kei.tool-manifest/v4", `{"schema":"kei.tool-manifest/v4","sync_mode":"merge","tools":[{}]}`, true},
		{"missing schema", "", "kei.tool-manifest/v4", `{"schema":"kei.tool-manifest/v4","tools":[{}]}`, false},
		{"wrong schema", "kei.tool-manifest/v3", "kei.tool-manifest/v4", `{"schema":"kei.tool-manifest/v4","tools":[{}]}`, false},
		{"missing supported", "kei.tool-manifest/v4", "", `{"schema":"kei.tool-manifest/v4","tools":[{}]}`, false},
		{"wrong supported", "kei.tool-manifest/v4", "kei.tool-manifest/v3", `{"schema":"kei.tool-manifest/v4","tools":[{}]}`, false},
		{"bad mode", "kei.tool-manifest/v4", "kei.tool-manifest/v4", `{"schema":"kei.tool-manifest/v4","sync_mode":"bad","tools":[{}]}`, false},
		{"v3 rejected", "kei.tool-manifest/v4", "kei.tool-manifest/v4", `{"schema":"kei.tool-manifest/v3","tools":[{}]}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var hits atomic.Int32
			s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits.Add(1)
				if r.Header.Get("Accept") != "application/vnd.kei.tool-manifest.v4+json" || r.Header.Get("Content-Type") != "application/vnd.kei.tool-manifest.v4+json" {
					t.Error("wrong media type")
				}
				w.Header().Set("X-Kei-Tool-Manifest-Schema", tc.schema)
				w.Header().Set("X-Kei-Supported-Tool-Manifest-Schemas", tc.supported)
			}))
			defer s.Close()
			_, err := Sync(context.Background(), []byte(tc.doc), Config{ControlPlaneURL: s.URL, Token: testToken, Attempts: 1, Env: map[string]string{}}, true)
			if (err == nil) != tc.want {
				t.Fatalf("error %v", err)
			}
			if tc.name == "bad mode" || tc.name == "v3 rejected" {
				if hits.Load() != 0 {
					t.Fatal("sent invalid document")
				}
			} else if hits.Load() != 1 {
				t.Fatalf("sent %d requests", hits.Load())
			}
		})
	}
}

func TestTypedRegistrarsRejectInvalidModeWithoutSending(t *testing.T) {
	client := &captureToolManifest{}
	spec := toolspec.ToolSpec{Name: "local.echo", Description: "Echo", Service: "local", Source: "local", OperationClass: "read", Route: &toolspec.Route{HarnessExecutor: &toolspec.HarnessExecutor{Executor: "local", Registration: "local.echo"}}}
	if err := (SocketRegistrar{Client: client, SyncMode: "bad"}).Send(context.Background(), []toolspec.ToolSpec{spec}); err == nil || len(client.data) != 0 {
		t.Fatalf("socket error %v; sent %s", err, client.data)
	}
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { hits.Add(1) }))
	defer srv.Close()
	_, err := SyncSpecs(context.Background(), []toolspec.ToolSpec{spec}, Config{ControlPlaneURL: srv.URL, SyncMode: "bad"}, true)
	if err == nil || hits.Load() != 0 {
		t.Fatalf("sync error %v; sent %d", err, hits.Load())
	}
}
