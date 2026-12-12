package tools

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"github.com/haikeilabs/agentware/go/toolspec"
)

func TestExportKeiToolManifestV4(t *testing.T) {
	r := NewToolRegistry()
	r.Register(&testTool{name: "local.echo", description: "Echo"}, KeiToolRegistration{Service: "local", Source: "local", OperationClass: "read", Route: ToolRoute{HarnessExecutor: &HarnessExecutorRoute{Executor: "local", Registration: "local.echo"}}})
	raw, err := r.ExportKeiToolManifest()
	if err != nil {
		t.Fatal(err)
	}
	var doc map[string]any
	if err = json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if doc["schema"] != "kei.tool-manifest/v4" || doc["sync_mode"] != "replace" || len(doc["tools"].([]any)) != 1 {
		t.Fatalf("unexpected document %s", raw)
	}
}
func TestExportKeiToolManifestRejectsConnectorWithoutPlan(t *testing.T) {
	r := NewToolRegistry()
	r.Register(&testTool{name: "github.read", description: "Read"}, KeiToolRegistration{Service: "github", Source: "github", OperationClass: "read", Route: ToolRoute{ConnectorBinding: &ConnectorBindingRoute{AgentID: "a", ConnectorID: "c"}}, RequiredCapabilities: []string{"read"}})
	if _, err := r.ExportKeiToolManifest(); err == nil {
		t.Fatal("connector without plan accepted")
	}
}

func TestExportConnectorPlan(t *testing.T) {
	data, err := os.ReadFile("../../fixtures/toolspec/manifest-v4/valid/connector-plan.json")
	if err != nil {
		t.Fatal(err)
	}
	doc, err := toolspec.ParseManifestV4(data)
	if err != nil {
		t.Fatal(err)
	}
	spec := doc.Tools[0]
	binding := spec.Route.ConnectorBinding
	r := NewToolRegistry()
	r.Register(&testTool{name: spec.Name, description: spec.Description}, KeiToolRegistration{Service: spec.Service, Source: spec.Source, OperationClass: spec.OperationClass, Route: ToolRoute{ConnectorBinding: &ConnectorBindingRoute{AgentID: binding.AgentID, ConnectorID: binding.ConnectorID}}, RequiredCapabilities: spec.RequiredCapabilities, ResourceTypes: []KeiResourceType{{Type: "issue", ParentType: "repository"}}, Plan: spec.Plan})
	raw, err := r.ExportKeiToolManifest()
	if err != nil {
		t.Fatal(err)
	}
	got, err := toolspec.ParseManifestV4(raw)
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got.Tools[0].Plan, spec.Plan) {
		t.Fatalf("plan changed: %s", raw)
	}
}

func TestExportKeiToolManifestExcludesUnregisteredTool(t *testing.T) {
	r := NewToolRegistry()
	r.Register(&testTool{name: "local.echo", description: "Echo"}, KeiToolRegistration{Service: "local", Source: "local", OperationClass: "read", Route: ToolRoute{HarnessExecutor: &HarnessExecutorRoute{Executor: "local", Registration: "local.echo"}}})
	r.Register(&testTool{name: "local.hidden", description: "Not registered with Kei"})
	raw, err := r.ExportKeiToolManifest()
	if err != nil {
		t.Fatal(err)
	}
	doc, err := toolspec.ParseManifestV4(raw)
	if err != nil {
		t.Fatal(err)
	}
	if len(doc.Tools) != 1 || doc.Tools[0].Name != "local.echo" {
		t.Fatalf("unexpected manifest: %s", raw)
	}
}

func TestExportKeiToolManifestEmptyRegistry(t *testing.T) {
	raw, err := NewToolRegistry().ExportKeiToolManifest()
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Schema string          `json:"schema"`
		Tools  json.RawMessage `json:"tools"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if doc.Schema != toolspec.ManifestSchemaV4 || string(doc.Tools) != "[]" {
		t.Fatalf("unexpected empty manifest: %s", raw)
	}
}
