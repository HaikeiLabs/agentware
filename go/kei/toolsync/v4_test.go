package toolsync

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/haikeilabs/agentware/go/toolspec"
)

// acknowledgeV4 sets the response headers a v4-aware control plane answers.
func acknowledgeV4(w http.ResponseWriter) {
	w.Header().Set("X-Kei-Tool-Manifest-Schema", "kei.tool-manifest/v4")
	w.Header().Set("X-Kei-Supported-Tool-Manifest-Schemas", "kei.tool-manifest/v3, kei.tool-manifest/v4")
}

// connectorTool is the connector tool of the shared v4 manifest, plan
// included, as a typed spec and as its wire object.
func connectorTool(t *testing.T) (toolspec.ToolSpec, map[string]any) {
	t.Helper()
	data, err := os.ReadFile("../../../fixtures/kei/tool-manifest.v4.json")
	if err != nil {
		t.Fatal(err)
	}
	doc, err := toolspec.ParseManifestV4(data)
	if err != nil {
		t.Fatal(err)
	}
	var wire struct {
		Tools []map[string]any `json:"tools"`
	}
	if err := json.Unmarshal(data, &wire); err != nil {
		t.Fatal(err)
	}
	return doc.Tools[1], wire.Tools[1]
}

// controlPlane answers every PUT with answer and keeps the last request.
type controlPlane struct {
	*httptest.Server
	hits   atomic.Int32
	header http.Header
	body   []byte
}

func newControlPlane(t *testing.T, answer http.HandlerFunc) *controlPlane {
	t.Helper()
	cp := &controlPlane{}
	cp.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cp.hits.Add(1)
		cp.header = r.Header.Clone()
		cp.body, _ = io.ReadAll(r.Body)
		answer(w, r)
	}))
	t.Cleanup(cp.Close)
	return cp
}

func (cp *controlPlane) config() Config {
	return Config{ControlPlaneURL: cp.URL, Token: testToken, Attempts: 3, Env: map[string]string{}, Sleep: noSleep}
}

func (cp *controlPlane) sentMode(t *testing.T) any {
	t.Helper()
	var doc map[string]any
	if err := json.Unmarshal(cp.body, &doc); err != nil {
		t.Fatalf("body %q: %v", cp.body, err)
	}
	return doc["sync_mode"]
}

func acknowledged(w http.ResponseWriter, _ *http.Request) { acknowledgeV4(w) }

func TestV4PutCarriesTheV4MediaType(t *testing.T) {
	cp := newControlPlane(t, acknowledged)
	doc := `{"schema":"kei.tool-manifest/v4","sync_mode":"merge","tools":[{}]}`
	if _, err := Sync(context.Background(), []byte(doc), cp.config(), true); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"Accept", "Content-Type"} {
		if got := cp.header.Get(name); got != "application/vnd.kei.tool-manifest.v4+json" {
			t.Errorf("%s = %q", name, got)
		}
	}
	if string(cp.body) != doc {
		t.Errorf("sent %s", cp.body)
	}
}

// TestUnacknowledgedV4FailsAfterOneAttempt: a control plane that does not
// understand v4 may have read the document as something else, so the PUT is
// neither repeated nor downgraded to v3.
func TestUnacknowledgedV4FailsAfterOneAttempt(t *testing.T) {
	const v3, v4 = "kei.tool-manifest/v3", "kei.tool-manifest/v4"
	for _, tc := range []struct{ name, schema, supported string }{
		{"no headers", "", ""},
		{"missing schema", "", v4},
		{"wrong schema", v3, v3 + ", " + v4},
		{"missing supported", v4, ""},
		{"v4 not supported", v4, v3},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cp := newControlPlane(t, func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("X-Kei-Tool-Manifest-Schema", tc.schema)
				w.Header().Set("X-Kei-Supported-Tool-Manifest-Schemas", tc.supported)
			})
			cfg := cp.config()
			cfg.Sleep = func(context.Context, time.Duration) error {
				t.Error("waited to retry")
				return nil
			}
			_, err := Sync(context.Background(), []byte(`{"schema":"kei.tool-manifest/v4","tools":[{}]}`), cfg, true)
			if !errors.Is(err, ErrNotAcknowledged) || !errors.Is(err, ErrSyncFailed) {
				t.Fatalf("got %v, want ErrNotAcknowledged", err)
			}
			if strings.Contains(err.Error(), testToken) {
				t.Errorf("error leaks the token: %v", err)
			}
			if n := cp.hits.Load(); n != 1 {
				t.Errorf("%d requests, want 1", n)
			}
		})
	}
}

func TestV4ServerErrorsAreStillRetried(t *testing.T) {
	var answered atomic.Int32
	cp := newControlPlane(t, func(w http.ResponseWriter, _ *http.Request) {
		if answered.Add(1) == 1 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		acknowledgeV4(w)
	})
	if _, err := Sync(context.Background(), []byte(`{"schema":"kei.tool-manifest/v4","tools":[{}]}`), cp.config(), true); err != nil {
		t.Fatal(err)
	}
	if n := cp.hits.Load(); n != 2 {
		t.Errorf("%d requests, want 2", n)
	}
}

// TestV3DocumentsStillSync: the document's schema selects the media type, so
// a v3 manifest keeps working, without the v4 acknowledgment.
func TestV3DocumentsStillSync(t *testing.T) {
	cp := newControlPlane(t, func(http.ResponseWriter, *http.Request) {})
	doc, err := os.ReadFile("../../../fixtures/kei/tool-manifest.v3.json")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := Sync(context.Background(), doc, cp.config(), true); err != nil {
		t.Fatal(err)
	}
	if got := cp.header.Get("Content-Type"); got != "application/vnd.kei.tool-manifest.v3+json" {
		t.Errorf("Content-Type = %q", got)
	}
	if string(cp.body) != strings.TrimSpace(string(doc)) {
		t.Errorf("sent %s", cp.body)
	}
}

func TestUnsendableDocumentsAreRejectedBeforeAnyRequest(t *testing.T) {
	for _, tc := range []struct {
		name, doc string
		mode      toolspec.SyncMode
	}{
		{"unknown schema", `{"schema":"kei.tool-manifest/v5","tools":[{}]}`, ""},
		{"no schema", `{"tools":[{}]}`, ""},
		{"bad sync_mode", `{"schema":"kei.tool-manifest/v4","sync_mode":"bad","tools":[{}]}`, ""},
		{"null sync_mode", `{"schema":"kei.tool-manifest/v4","sync_mode":null,"tools":[{}]}`, ""},
		{"v3 with sync_mode", `{"schema":"kei.tool-manifest/v3","sync_mode":"replace","tools":[{}]}`, ""},
		// Config.SyncMode does not rewrite a document. Sending a replace when
		// the caller asked for a merge would remove tools.
		{"merge config, document without sync_mode", `{"schema":"kei.tool-manifest/v4","tools":[{}]}`, toolspec.SyncModeMerge},
		{"merge config, replace document", `{"schema":"kei.tool-manifest/v4","sync_mode":"replace","tools":[{}]}`, toolspec.SyncModeMerge},
		{"merge config, v3 document", `{"schema":"kei.tool-manifest/v3","tools":[{}]}`, toolspec.SyncModeMerge},
		{"replace config, merge document", `{"schema":"kei.tool-manifest/v4","sync_mode":"merge","tools":[{}]}`, toolspec.SyncModeReplace},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cp := newControlPlane(t, acknowledged)
			cfg := cp.config()
			cfg.SyncMode = tc.mode
			_, err := Sync(context.Background(), []byte(tc.doc), cfg, true)
			if !errors.Is(err, ErrInvalidManifest) || !errors.Is(err, ErrSyncFailed) {
				t.Errorf("got %v, want ErrInvalidManifest", err)
			}
			if n := cp.hits.Load(); n != 0 {
				t.Errorf("sent %d requests", n)
			}
		})
	}
}

// TestNoToolsIsDecidedBeforeTheSchema: a harness configured without tools may
// hand over an empty document; that is a skip, as it was before v4.
func TestNoToolsIsDecidedBeforeTheSchema(t *testing.T) {
	cp := newControlPlane(t, acknowledged)
	res, err := SyncDocument(context.Background(), nil, cp.config(), false)
	if err != nil || res.Sent {
		t.Errorf("got %+v, %v; want a skip", res, err)
	}
	if _, err := SyncDocument(context.Background(), nil, cp.config(), true); !errors.Is(err, ErrEmptyManifest) {
		t.Errorf("got %v, want ErrEmptyManifest", err)
	}
	if n := cp.hits.Load(); n != 0 {
		t.Errorf("sent %d requests", n)
	}
}

func TestSyncSpecsSendsTheConfiguredMode(t *testing.T) {
	for mode, want := range map[toolspec.SyncMode]string{"": "replace", toolspec.SyncModeReplace: "replace", toolspec.SyncModeMerge: "merge"} {
		cp := newControlPlane(t, acknowledged)
		cfg := cp.config()
		cfg.SyncMode = mode
		if _, err := SyncSpecs(context.Background(), specsFixture, cfg, true); err != nil {
			t.Fatal(err)
		}
		if got := cp.sentMode(t); got != want {
			t.Errorf("SyncMode %q sent %v, want %q", mode, got, want)
		}
	}
}

func TestSyncManifestFileSendsTheFilesOwnMode(t *testing.T) {
	for file, want := range map[string]any{"sync-mode-merge.json": "merge", "sync-mode-replace.json": "replace", "sync-mode-absent.json": nil} {
		cp := newControlPlane(t, acknowledged)
		path := filepath.Join("../../../fixtures/toolspec/manifest-v4/valid", file)
		if _, err := SyncManifestFile(context.Background(), path, cp.config(), true); err != nil {
			t.Fatal(err)
		}
		if got := cp.sentMode(t); got != want {
			t.Errorf("%s sent sync_mode %v, want %v", file, got, want)
		}
	}
}

func TestTypedRegistrarsRejectInvalidModeWithoutSending(t *testing.T) {
	client := &captureToolManifest{}
	if err := (SocketRegistrar{Client: client, SyncMode: "bad"}).Send(context.Background(), specsFixture); err == nil || len(client.data) != 0 {
		t.Fatalf("socket error %v; sent %s", err, client.data)
	}
	cp := newControlPlane(t, acknowledged)
	cfg := cp.config()
	cfg.SyncMode = "bad"
	if _, err := SyncSpecs(context.Background(), specsFixture, cfg, true); err == nil || cp.hits.Load() != 0 {
		t.Fatalf("sync error %v; sent %d", err, cp.hits.Load())
	}
}
