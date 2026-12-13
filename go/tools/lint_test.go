package tools

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

var lintCapabilities = filepath.Join("..", "..", "fixtures", "kei", "connector-capabilities.v0.5.0.json")

// lintFixture decodes a shared fixture so a test can break one thing in it.
func lintFixture(t *testing.T, parts ...string) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(append([]string{"..", "..", "fixtures"}, parts...)...))
	if err != nil {
		t.Fatal(err)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	return doc
}

func lintTool(t *testing.T, doc map[string]any, index int) map[string]any {
	t.Helper()
	return doc["tools"].([]any)[index].(map[string]any)
}

func lintDoc(t *testing.T, doc map[string]any) []string {
	t.Helper()
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return LintKeiToolManifest(raw, lintCapabilities)
}

func TestLintAcceptsTheSharedManifests(t *testing.T) {
	for _, name := range []string{"tool-manifest.v4.json", "tool-manifest.v3.json"} {
		t.Run(name, func(t *testing.T) {
			if got := lintDoc(t, lintFixture(t, "kei", name)); len(got) != 0 {
				t.Fatalf("unexpected lint errors: %v", got)
			}
		})
	}
}

func TestLintAcceptsWhatTheRegistryExports(t *testing.T) {
	raw, err := sharedManifestRegistry(t).ExportKeiToolManifest()
	if err != nil {
		t.Fatal(err)
	}
	if got := LintKeiToolManifest(raw, lintCapabilities); len(got) != 0 {
		t.Fatalf("the linter rejects the SDK's own export: %v", got)
	}
}

func TestLintKeiToolManifestRejectsUnsupportedSchema(t *testing.T) {
	want := []string{"schema must be kei.tool-manifest/v4 (or the deprecated kei.tool-manifest/v3)"}
	if got := LintKeiToolManifest([]byte(`{"schema":"unsupported","tools":[]}`), ""); !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, want %v", got, want)
	}
}

func TestLintReportsAConnectorToolWithoutAPlan(t *testing.T) {
	want := []string{"tools[1] plan is required on a connector_binding route"}
	absent := lintFixture(t, "kei", "tool-manifest.v4.json")
	delete(lintTool(t, absent, 1), "plan")
	null := lintFixture(t, "kei", "tool-manifest.v4.json")
	lintTool(t, null, 1)["plan"] = nil
	for name, doc := range map[string]map[string]any{"absent": absent, "null": null} {
		if got := lintDoc(t, doc); !reflect.DeepEqual(got, want) {
			t.Errorf("%s plan: got %v, want %v", name, got, want)
		}
	}
}

func TestLintReportsConnectorFieldsOnAHarnessTool(t *testing.T) {
	connector := lintTool(t, lintFixture(t, "kei", "tool-manifest.v4.json"), 1)
	for _, field := range []string{"plan", "required_capabilities", "resource_types"} {
		t.Run(field, func(t *testing.T) {
			doc := lintFixture(t, "kei", "tool-manifest.v4.json")
			lintTool(t, doc, 0)[field] = connector[field]
			want := []string{"tools[0] harness route must not carry " + field}
			if got := lintDoc(t, doc); !reflect.DeepEqual(got, want) {
				t.Fatalf("got %v, want %v", got, want)
			}
		})
	}
}

// TestLintRejectsEveryInvalidV4Fixture: the linter applies the loader's rules,
// so a document the loader refuses never lints clean.
func TestLintRejectsEveryInvalidV4Fixture(t *testing.T) {
	files, err := filepath.Glob(filepath.Join("..", "..", "fixtures", "toolspec", "manifest-v4", "invalid", "*.json"))
	if err != nil || len(files) == 0 {
		t.Fatalf("no invalid fixtures: %v", err)
	}
	for _, file := range files {
		t.Run(filepath.Base(file), func(t *testing.T) {
			raw, err := os.ReadFile(file)
			if err != nil {
				t.Fatal(err)
			}
			if got := LintKeiToolManifest(raw, lintCapabilities); len(got) == 0 {
				t.Fatal("linted clean")
			}
		})
	}
}

func TestLintRejectsRetiredApprovalAndInvalidCapability(t *testing.T) {
	doc := lintFixture(t, "kei", "tool-manifest.v4.json")
	tool := lintTool(t, doc, 1)
	tool["required_capabilities"] = []any{"admin.raw_sql"}
	tool["resource_types"] = []any{map[string]any{"type": "repo:org/*"}}
	tool["allow"] = true
	got := strings.Join(lintDoc(t, doc), "\n")
	for _, want := range []string{
		`capability "admin.raw_sql" is not declared for source "github"`,
		"invalid resource type type: repo:org/*",
		"contains allow or a retired approval field",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("missing %q in:\n%s", want, got)
		}
	}
}
