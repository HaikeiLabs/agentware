package toolspec_test

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/haikeilabs/agentware/go/internal/conformance"
	"github.com/haikeilabs/agentware/go/toolspec"
)

// manifestV4Fixtures is the shared v4 loader fixture set; its README.md is
// the loader contract every language must pass. Unlike the v3 suite, the v4
// fixtures mandate no error codes and no canonical serialization: valid
// cases assert only that parsing succeeds and preserves tool order and field
// values.
const manifestV4Fixtures = "../../fixtures/toolspec/manifest-v4"

func TestManifestV4LoaderFixtures(t *testing.T) {
	data, err := os.ReadFile(filepath.Join(manifestV4Fixtures, "index.json"))
	if err != nil {
		t.Fatal(err)
	}
	var index struct {
		Valid []struct {
			Name  string `json:"name"`
			Input string `json:"input"`
		} `json:"valid"`
		Invalid []struct {
			Name  string `json:"name"`
			Input string `json:"input"`
		} `json:"invalid"`
	}
	if err := json.Unmarshal(data, &index); err != nil {
		t.Fatal(err)
	}
	if len(index.Valid) == 0 || len(index.Invalid) == 0 {
		t.Fatalf("index must list valid and invalid cases: valid=%d invalid=%d", len(index.Valid), len(index.Invalid))
	}

	for _, tc := range index.Valid {
		t.Run("valid/"+tc.Name, func(t *testing.T) {
			conformance.Record(t, "toolspec/manifest-v4/index.json", "valid", tc.Name)
			doc, err := toolspec.LoadManifestV4(filepath.Join(manifestV4Fixtures, tc.Input))
			if err != nil {
				t.Fatalf("LoadManifestV4: %v", err)
			}
			if doc.Schema != toolspec.ManifestSchemaV4 {
				t.Errorf("schema = %q, want %q", doc.Schema, toolspec.ManifestSchemaV4)
			}
			wantMode := toolspec.SyncModeReplace
			if tc.Name == "sync-mode-merge" || tc.Name == "empty-tools" || tc.Name == "connector-resource-less" {
				wantMode = toolspec.SyncModeMerge
			}
			if doc.SyncMode != wantMode {
				t.Errorf("sync_mode = %q, want %q", doc.SyncMode, wantMode)
			}
			var raw struct {
				Tools []json.RawMessage `json:"tools"`
			}
			rawData, err := os.ReadFile(filepath.Join(manifestV4Fixtures, tc.Input))
			if err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal(rawData, &raw); err != nil {
				t.Fatal(err)
			}
			if len(doc.Tools) != len(raw.Tools) {
				t.Fatalf("loaded %d tools, file has %d", len(doc.Tools), len(raw.Tools))
			}
			for i, spec := range doc.Tools {
				if spec.Name == "" || spec.Description == "" || spec.Service == "" || spec.Source == "" {
					t.Errorf("tool %d missing required fields: %+v", i, spec)
				}
				if spec.OperationClass != "read" && spec.OperationClass != "write" {
					t.Errorf("tool %q operation_class = %q", spec.Name, spec.OperationClass)
				}
				if spec.Route == nil || (spec.Route.HarnessExecutor == nil) == (spec.Route.ConnectorBinding == nil) {
					t.Errorf("tool %q route is not exactly one kind", spec.Name)
				}
			}
			// A round trip through the v4 serializer must preserve the tools.
			out, err := toolspec.MarshalManifestV4(doc.Tools, doc.SyncMode)
			if err != nil {
				t.Fatalf("MarshalManifestV4: %v", err)
			}
			var sent struct {
				Tools []map[string]any `json:"tools"`
			}
			var original struct {
				Tools []map[string]any `json:"tools"`
			}
			if err := json.Unmarshal(rawData, &original); err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal(out, &sent); err != nil {
				t.Fatal(err)
			}
			for i, want := range original.Tools {
				for key, value := range want {
					if !reflect.DeepEqual(sent.Tools[i][key], value) {
						t.Errorf("tool %d field %s changed: got %v, want %v", i, key, sent.Tools[i][key], value)
					}
				}
			}
			doc2, err := toolspec.ParseManifestV4(out)
			if err != nil {
				t.Fatalf("round trip failed to parse: %v", err)
			}
			if !reflect.DeepEqual(doc2.Tools, doc.Tools) || doc2.SyncMode != doc.SyncMode {
				t.Errorf("round trip differs: got %+v, want %+v", doc2, doc)
			}
		})
	}

	for _, tc := range index.Invalid {
		t.Run("invalid/"+tc.Name, func(t *testing.T) {
			conformance.Record(t, "toolspec/manifest-v4/index.json", "invalid", tc.Name)
			data, err := os.ReadFile(filepath.Join(manifestV4Fixtures, tc.Input))
			if err != nil {
				t.Fatal(err)
			}
			if _, err = toolspec.ParseManifestV4(data); err == nil {
				t.Fatal("ParseManifestV4 accepted an invalid manifest")
			}
		})
	}
}

// TestParseManifestV4RejectsV3: a v3-schema document is rejected by the v4
// loader even though the server's dispatcher would route it to the v3 decoder.
func TestParseManifestV4RejectsV3(t *testing.T) {
	v3doc := []byte(`{"schema":"kei.tool-manifest/v3","tools":[]}`)
	if _, err := toolspec.ParseManifestV4(v3doc); err == nil {
		t.Fatal("ParseManifestV4 accepted a v3 document")
	}
}

// TestMarshalManifestV4SyncMode: an invalid sync_mode is a local error before
// any document is produced.
func TestMarshalManifestV4SyncMode(t *testing.T) {
	specs := []toolspec.ToolSpec{{
		Name: "local.echo", Description: "Echo", Service: "codex", Source: "codex",
		OperationClass: "write",
		Route:          &toolspec.Route{HarnessExecutor: &toolspec.HarnessExecutor{Executor: "codex", Registration: "local.echo"}},
	}}
	for _, mode := range []toolspec.SyncMode{"swap", "REPLACE", "replace "} {
		if _, err := toolspec.MarshalManifestV4(specs, mode); err == nil {
			t.Errorf("MarshalManifestV4 accepted sync_mode %q", mode)
		}
	}
	out, err := toolspec.MarshalManifestV4(specs, "")
	if err != nil {
		t.Fatalf("empty sync_mode should default to replace: %v", err)
	}
	var doc map[string]any
	if err := json.Unmarshal(out, &doc); err != nil {
		t.Fatal(err)
	}
	if doc["sync_mode"] != "replace" || doc["schema"] != toolspec.ManifestSchemaV4 {
		t.Errorf("document = %s", out)
	}
}

// TestManifestV4RejectsUnicodeSpaceInService: the server rejects any Unicode
// whitespace in service, not only ASCII.
func TestManifestV4RejectsUnicodeSpaceInService(t *testing.T) {
	for _, service := range []string{"git hub", "git\thub", "git\u00a0hub", "git\u2003hub"} {
		_, err := toolspec.MarshalManifestV4([]toolspec.ToolSpec{{
			Name: "local.echo", Description: "Echo", Service: service, Source: "codex", OperationClass: "write",
			Route: &toolspec.Route{HarnessExecutor: &toolspec.HarnessExecutor{Executor: "codex", Registration: "local.echo"}},
		}}, "")
		if err == nil {
			t.Errorf("accepted service %q", service)
		}
	}
}

// TestMarshalManifestV4NamesTheToolWithoutAPlan: the common v3-to-v4 upgrade
// error says which tool and what is missing. v3 has no plan, so the same spec
// still serializes as v3.
func TestMarshalManifestV4NamesTheToolWithoutAPlan(t *testing.T) {
	doc, err := toolspec.LoadManifestV4(filepath.Join(manifestV4Fixtures, "valid", "connector-plan.json"))
	if err != nil {
		t.Fatal(err)
	}
	doc.Tools[0].Plan = nil
	_, err = toolspec.MarshalManifestV4(doc.Tools, "")
	if err == nil || !strings.Contains(err.Error(), "github.get_issue") || !strings.Contains(err.Error(), "plan is required") {
		t.Errorf("error %v does not name the tool and the missing plan", err)
	}
	if _, err := toolspec.MarshalManifestV3(doc.Tools); err != nil {
		t.Errorf("v3: %v", err)
	}
}
