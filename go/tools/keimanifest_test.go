package tools

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/haikeilabs/agentware/go/toolspec"
)

var sharedV4Manifest = filepath.Join("..", "..", "fixtures", "kei", "tool-manifest.v4.json")

// sharedPlan is the connector plan of the shared v4 manifest.
func sharedPlan(t *testing.T) map[string]any {
	t.Helper()
	doc, err := toolspec.LoadManifestV4(sharedV4Manifest)
	if err != nil {
		t.Fatal(err)
	}
	return doc.Tools[1].Plan
}

func harnessRegistration() KeiToolRegistration {
	return KeiToolRegistration{
		Service: "codex", Source: "codex", OperationClass: "write",
		Route: ToolRoute{HarnessExecutor: &HarnessExecutorRoute{Executor: "codex", Registration: "codex.shell"}},
	}
}

func connectorRegistration(t *testing.T) KeiToolRegistration {
	t.Helper()
	return KeiToolRegistration{
		Service: "github", Source: "github", OperationClass: "read",
		Route: ToolRoute{ConnectorBinding: &ConnectorBindingRoute{
			AgentID: "11111111-1111-4111-8111-111111111111", ConnectorID: "22222222-2222-4222-8222-222222222222",
		}},
		RequiredCapabilities: []string{"issue.read"},
		ResourceTypes:        []KeiResourceType{{Type: "issue", ParentType: "repository"}},
		Plan:                 sharedPlan(t),
	}
}

// sharedManifestRegistry registers the two tools of the shared v4 manifest.
func sharedManifestRegistry(t *testing.T) *ToolRegistry {
	t.Helper()
	r := NewToolRegistry()
	r.Register(&testTool{name: "github.get_issue", description: "Fetch an issue from a GitHub repository"}, connectorRegistration(t))
	r.Register(&testTool{name: "codex.shell", description: "Run a local harness action"}, harnessRegistration())
	return r
}

func exportManifest(t *testing.T, r *ToolRegistry) (raw []byte, doc map[string]any) {
	t.Helper()
	raw, err := r.ExportKeiToolManifest()
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	return raw, doc
}

func TestExportMatchesTheSharedV4Manifest(t *testing.T) {
	data, err := os.ReadFile(sharedV4Manifest)
	if err != nil {
		t.Fatal(err)
	}
	var want map[string]any
	if err := json.Unmarshal(data, &want); err != nil {
		t.Fatal(err)
	}
	if raw, got := exportManifest(t, sharedManifestRegistry(t)); !reflect.DeepEqual(got, want) {
		t.Fatalf("export differs from the shared manifest:\n%s", raw)
	}
}

// TestExportOfNothingRegisteredIsAnEmptyManifest: a tool without a
// registration is dispatchable but never exported.
func TestExportOfNothingRegisteredIsAnEmptyManifest(t *testing.T) {
	ungoverned := NewToolRegistry()
	ungoverned.Register(&testTool{name: "local_echo", description: "Echo"})
	want := map[string]any{"schema": toolspec.ManifestSchemaV4, "sync_mode": "replace", "tools": []any{}}
	for name, r := range map[string]*ToolRegistry{"empty": NewToolRegistry(), "ungoverned": ungoverned} {
		t.Run(name, func(t *testing.T) {
			if raw, got := exportManifest(t, r); !reflect.DeepEqual(got, want) {
				t.Fatalf("got %s", raw)
			}
		})
	}
}

func TestExportLeavesOutUnregisteredTools(t *testing.T) {
	r := sharedManifestRegistry(t)
	r.Register(&testTool{name: "local.hidden", description: "Not registered with Kei"})
	raw, doc := exportManifest(t, r)
	if len(doc["tools"].([]any)) != 2 || strings.Contains(string(raw), "local.hidden") {
		t.Fatalf("unexpected manifest: %s", raw)
	}
}

func TestConnectorRouteWinsOverTheLocalDispatchHandler(t *testing.T) {
	r := sharedManifestRegistry(t)
	if _, ok := r.Get("github.get_issue"); !ok {
		t.Fatal("the connector tool lost its local dispatch handler")
	}
	_, doc := exportManifest(t, r)
	route := doc["tools"].([]any)[1].(map[string]any)["route"].(map[string]any)
	if len(route) != 1 || route["connector_binding"] == nil {
		t.Fatalf("route = %v, want only connector_binding", route)
	}
}

// TestExportSortsCapabilitiesAndResourceTypes: registration order must not
// change the document, and the linter requires sorted lists.
func TestExportSortsCapabilitiesAndResourceTypes(t *testing.T) {
	reg := connectorRegistration(t)
	reg.RequiredCapabilities = []string{"issue.read", "issue.comment"}
	reg.ResourceTypes = []KeiResourceType{{Type: "issue", ParentType: "repository"}, {Type: "comment", ParentType: "issue"}, {Type: "comment"}}
	operations := reg.Plan["operations"].([]any)
	second := map[string]any{}
	for k, v := range operations[0].(map[string]any) {
		second[k] = v
	}
	second["id"], second["capability"] = "comment", "issue.comment"
	reg.Plan["operations"] = append(operations, second)
	r := NewToolRegistry()
	r.Register(&testTool{name: "github.get_issue", description: "Issue"}, reg)

	_, doc := exportManifest(t, r)
	tool := doc["tools"].([]any)[0].(map[string]any)
	if want := []any{"issue.comment", "issue.read"}; !reflect.DeepEqual(tool["required_capabilities"], want) {
		t.Errorf("required_capabilities = %v, want %v", tool["required_capabilities"], want)
	}
	wantResources := []any{
		map[string]any{"type": "comment"},
		map[string]any{"type": "comment", "parent_type": "issue"},
		map[string]any{"type": "issue", "parent_type": "repository"},
	}
	if !reflect.DeepEqual(tool["resource_types"], wantResources) {
		t.Errorf("resource_types = %v, want %v", tool["resource_types"], wantResources)
	}
	if reg.RequiredCapabilities[0] != "issue.read" || reg.ResourceTypes[0].Type != "issue" {
		t.Error("the export reordered the caller's registration")
	}
}

func TestExportRejectsInvalidRegistrations(t *testing.T) {
	for _, tc := range []struct {
		name string
		reg  func(*testing.T) KeiToolRegistration
		want string
	}{
		{"connector without plan", func(t *testing.T) KeiToolRegistration {
			reg := connectorRegistration(t)
			reg.Plan = nil
			return reg
		}, "plan is required"},
		{"connector without agent_id", func(t *testing.T) KeiToolRegistration {
			reg := connectorRegistration(t)
			reg.Route.ConnectorBinding.AgentID = ""
			return reg
		}, "agent_id"},
		{"connector without capabilities", func(t *testing.T) KeiToolRegistration {
			reg := connectorRegistration(t)
			reg.RequiredCapabilities = nil
			return reg
		}, "capabilities"},
		{"empty service", func(*testing.T) KeiToolRegistration {
			reg := harnessRegistration()
			reg.Service = ""
			return reg
		}, "service"},
		{"empty source", func(*testing.T) KeiToolRegistration {
			reg := harnessRegistration()
			reg.Source = ""
			return reg
		}, "source"},
		{"no route", func(*testing.T) KeiToolRegistration {
			reg := harnessRegistration()
			reg.Route = ToolRoute{}
			return reg
		}, "route"},
		{"harness with plan", func(t *testing.T) KeiToolRegistration {
			reg := harnessRegistration()
			reg.Plan = sharedPlan(t)
			return reg
		}, "harness route must not carry plan"},
		{"harness with capabilities", func(*testing.T) KeiToolRegistration {
			reg := harnessRegistration()
			reg.RequiredCapabilities = []string{"issue.read"}
			return reg
		}, "harness route must not carry required_capabilities"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := NewToolRegistry()
			r.Register(&testTool{name: "some.tool", description: "Tool"}, tc.reg(t))
			_, err := r.ExportKeiToolManifest()
			if err == nil {
				t.Fatal("exported an invalid registration")
			}
			if !strings.Contains(err.Error(), tc.want) || !strings.Contains(err.Error(), "some.tool") {
				t.Errorf("error %q does not name the tool and %q", err, tc.want)
			}
		})
	}
}
