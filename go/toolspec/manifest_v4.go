package toolspec

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
	"unicode"
)

// ManifestSchemaV4 identifies the v4 registration document.
const ManifestSchemaV4 = "kei.tool-manifest/v4"

// SyncMode controls how a registration updates the catalog.
type SyncMode string

const (
	// SyncModeReplace replaces the registered catalog.
	SyncModeReplace SyncMode = "replace"
	// SyncModeMerge updates only the tools in the document.
	SyncModeMerge SyncMode = "merge"
)

// ManifestV4 contains a validated registration document.
type ManifestV4 struct {
	Schema   string     `json:"schema"`
	SyncMode SyncMode   `json:"sync_mode"`
	Tools    []ToolSpec `json:"tools"`
}

// toolV4Error is a v4 rule broken by one tool. MarshalManifestV4 names the
// tool instead of its index.
type toolV4Error struct {
	index int
	err   error
}

func (e *toolV4Error) Error() string { return fmt.Sprintf("tool %d: %v", e.index, e.err) }
func (e *toolV4Error) Unwrap() error { return e.err }

// LoadManifestV4 reads and validates a v4 manifest.
func LoadManifestV4(path string) (ManifestV4, error) {
	b, e := os.ReadFile(path)
	if e != nil {
		return ManifestV4{}, e
	}
	return ParseManifestV4(b)
}

// ParseManifestV4 validates a v4 manifest and preserves its tools in order.
func ParseManifestV4(data []byte) (ManifestV4, error) {
	var root map[string]any
	d := json.NewDecoder(bytes.NewReader(data))
	d.UseNumber()
	if e := d.Decode(&root); e != nil || root == nil {
		return ManifestV4{}, fmt.Errorf("invalid manifest JSON")
	}
	var extra any
	if e := d.Decode(&extra); e != io.EOF {
		return ManifestV4{}, fmt.Errorf("trailing manifest data")
	}
	if e := fieldsV4(root, "schema", "sync_mode", "tools"); e != nil {
		return ManifestV4{}, e
	}
	if root["schema"] != ManifestSchemaV4 {
		return ManifestV4{}, fmt.Errorf("unsupported manifest schema")
	}
	mode := SyncModeReplace
	if v, ok := root["sync_mode"]; ok {
		s, ok := v.(string)
		if !ok || (s != "replace" && s != "merge") {
			return ManifestV4{}, fmt.Errorf("invalid sync_mode")
		}
		mode = SyncMode(s)
	}
	list, ok := root["tools"].([]any)
	if !ok || len(list) > 256 {
		return ManifestV4{}, fmt.Errorf("invalid tools")
	}
	names := map[string]bool{}
	for i, v := range list {
		if e := validateV4Tool(v, names); e != nil {
			return ManifestV4{}, &toolV4Error{index: i, err: e}
		}
	}
	var wire struct {
		Tools []ToolSpec `json:"tools"`
	}
	if e := json.Unmarshal(data, &wire); e != nil {
		return ManifestV4{}, e
	}
	for i := range wire.Tools {
		if wire.Tools[i].Enabled == nil {
			b := true
			wire.Tools[i].Enabled = &b
		}
	}
	return ManifestV4{ManifestSchemaV4, mode, wire.Tools}, nil
}

// MarshalManifestV4 validates and serializes tool registration metadata.
func MarshalManifestV4(specs []ToolSpec, mode SyncMode) ([]byte, error) {
	if mode == "" {
		mode = SyncModeReplace
	}
	if mode != SyncModeReplace && mode != SyncModeMerge {
		return nil, fmt.Errorf("invalid sync_mode")
	}
	entries := make([]map[string]any, 0, len(specs))
	for _, s := range specs {
		if s.Route == nil {
			return nil, fmt.Errorf("tool %q: route is required", s.Name)
		}
		enabled := true
		if s.Enabled != nil {
			enabled = *s.Enabled
		}
		m := map[string]any{"name": s.Name, "service": s.Service, "source": s.Source, "operation_class": s.OperationClass, "route": s.Route, "description": s.Description, "enabled": enabled}
		if s.RequiredCapabilities != nil {
			m["required_capabilities"] = s.RequiredCapabilities
		}
		if s.ResourceTypes != nil {
			m["resource_types"] = s.ResourceTypes
		}
		if s.Plan != nil {
			m["plan"] = s.Plan
		}
		entries = append(entries, m)
	}
	b, e := json.Marshal(map[string]any{"schema": ManifestSchemaV4, "sync_mode": mode, "tools": entries})
	if e != nil {
		return nil, e
	}
	if _, e = ParseManifestV4(b); e != nil {
		var te *toolV4Error
		if errors.As(e, &te) {
			return nil, fmt.Errorf("tool %q: %w", specs[te.index].Name, te.err)
		}
		return nil, e
	}
	return b, nil
}
func fieldsV4(m map[string]any, allowed ...string) error {
	for k := range m {
		found := false
		for _, a := range allowed {
			if k == a {
				found = true
				break
			}
		}
		if !found {
			return fmt.Errorf("unknown field %s", k)
		}
	}
	return nil
}
func objV4(v any) (map[string]any, error) {
	m, ok := v.(map[string]any)
	if !ok || m == nil {
		return nil, fmt.Errorf("expected object")
	}
	return m, nil
}
func strV4(v any) (string, error) {
	s, ok := v.(string)
	if !ok || strings.TrimSpace(s) == "" {
		return "", fmt.Errorf("expected nonempty string")
	}
	return s, nil
}

var nameV4 = regexp.MustCompile(`^[a-z0-9_]+(\.[a-z0-9_]+)*$`)
var sourceV4 = regexp.MustCompile(`^[a-z][a-z0-9_]{0,63}$`)

func validateV4Tool(v any, names map[string]bool) error {
	t, e := objV4(v)
	if e != nil {
		return e
	}
	if e = fieldsV4(t, "name", "source", "operation_class", "service", "description", "enabled", "route", "required_capabilities", "resource_types", "plan"); e != nil {
		return e
	}
	n, e := strV4(t["name"])
	if e != nil || len(n) > 128 || !nameV4.MatchString(n) || names[n] {
		return fmt.Errorf("invalid or duplicate name")
	}
	names[n] = true
	source, e := strV4(t["source"])
	if e != nil || !sourceV4.MatchString(source) {
		return fmt.Errorf("invalid source")
	}
	service, e := strV4(t["service"])
	if e != nil || len(service) > 64 || strings.ContainsFunc(service, unicode.IsSpace) {
		return fmt.Errorf("invalid service")
	}
	desc, ok := t["description"].(string)
	if !ok || len(desc) > 1024 {
		return fmt.Errorf("invalid description")
	}
	if t["operation_class"] != "read" && t["operation_class"] != "write" {
		return fmt.Errorf("invalid operation class")
	}
	if enabled, ok := t["enabled"]; ok {
		if _, ok = enabled.(bool); !ok {
			return fmt.Errorf("invalid enabled")
		}
	}
	route, e := objV4(t["route"])
	if e != nil {
		return e
	}
	if e = fieldsV4(route, "harness_executor", "connector_binding"); e != nil || len(route) != 1 {
		return fmt.Errorf("invalid route")
	}
	if v, ok := route["harness_executor"]; ok {
		h, e := objV4(v)
		if e != nil {
			return e
		}
		if e = fieldsV4(h, "executor", "registration"); e != nil {
			return e
		}
		if _, e = strV4(h["executor"]); e != nil {
			return e
		}
		if _, e = strV4(h["registration"]); e != nil {
			return e
		}
		for _, k := range []string{"plan", "required_capabilities", "resource_types"} {
			if _, ok := t[k]; ok {
				return fmt.Errorf("harness route must not carry %s", k)
			}
		}
		return nil
	}
	b, e := objV4(route["connector_binding"])
	if e != nil {
		return e
	}
	if e = fieldsV4(b, "agent_id", "connector_id"); e != nil {
		return e
	}
	if _, e = strV4(b["agent_id"]); e != nil {
		return fmt.Errorf("agent_id: %w", e)
	}
	if _, e = strV4(b["connector_id"]); e != nil {
		return fmt.Errorf("connector_id: %w", e)
	}
	return validateV4Plan(t)
}
func validateV4Schema(v any, depth int) error {
	if depth > 16 {
		return fmt.Errorf("schema depth exceeded")
	}
	s, e := objV4(v)
	if e != nil {
		return e
	}
	switch s["type"] {
	case "object":
		if s["additionalProperties"] != false {
			return fmt.Errorf("schema must be closed")
		}
		if p, ok := s["properties"]; ok {
			props, e := objV4(p)
			if e != nil || len(props) > 64 {
				return fmt.Errorf("invalid properties")
			}
			for _, child := range props {
				if e = validateV4Schema(child, depth+1); e != nil {
					return e
				}
			}
		}
	case "array":
		n, ok := s["maxItems"].(json.Number)
		if !ok {
			return fmt.Errorf("invalid maxItems")
		}
		i, e := n.Int64()
		if e != nil || i < 0 || i > 256 {
			return fmt.Errorf("invalid maxItems")
		}
		return validateV4Schema(s["items"], depth+1)
	case "string", "number", "integer", "boolean", "null":
	default:
		return fmt.Errorf("invalid schema type")
	}
	return nil
}
func boundedV4(v any, depth int, count *int) error {
	*count++
	if *count > 256 || depth > 16 {
		return fmt.Errorf("provider input exceeds bounds")
	}
	switch x := v.(type) {
	case map[string]any:
		for _, child := range x {
			if e := boundedV4(child, depth+1, count); e != nil {
				return e
			}
		}
	case []any:
		for _, child := range x {
			if e := boundedV4(child, depth+1, count); e != nil {
				return e
			}
		}
	}
	return nil
}
func referenceV4(v any, args, context map[string]any) error {
	r, e := objV4(v)
	if e != nil {
		return e
	}
	if e = fieldsV4(r, "from", "pointer", "field", "type"); e != nil {
		return e
	}
	var schema map[string]any
	var key string
	switch r["from"] {
	case "args":
		schema = args
		p, e := strV4(r["pointer"])
		if e != nil || !strings.HasPrefix(p, "/") || strings.Contains(p[1:], "/") {
			return fmt.Errorf("invalid pointer")
		}
		key = p[1:]
	case "context":
		schema = context
		key, e = strV4(r["field"])
		if e != nil {
			return e
		}
		required, ok := schema["required"].([]any)
		found := false
		if ok {
			for _, v := range required {
				if v == key {
					found = true
				}
			}
		}
		if !found {
			return fmt.Errorf("context reference must be required")
		}
	default:
		return fmt.Errorf("invalid reference source")
	}
	props, e := objV4(schema["properties"])
	if e != nil {
		return e
	}
	prop, e := objV4(props[key])
	if e != nil || prop["type"] != r["type"] || r["type"] == nil {
		return fmt.Errorf("reference type mismatch")
	}
	return nil
}
func validateV4Plan(t map[string]any) error {
	if t["plan"] == nil {
		return fmt.Errorf("plan is required on a connector_binding route")
	}
	capList, ok := t["required_capabilities"].([]any)
	if !ok || len(capList) == 0 {
		return fmt.Errorf("capabilities required")
	}
	caps := map[string]bool{}
	for _, v := range capList {
		s, e := strV4(v)
		if e != nil || caps[s] {
			return fmt.Errorf("invalid capability")
		}
		caps[s] = true
	}
	plan, e := objV4(t["plan"])
	if e != nil {
		return e
	}
	if e = fieldsV4(plan, "args_schema", "context_schema", "operations"); e != nil {
		return e
	}
	args, e := objV4(plan["args_schema"])
	if e != nil || args["type"] != "object" {
		return fmt.Errorf("invalid args schema")
	}
	context, e := objV4(plan["context_schema"])
	if e != nil || context["type"] != "object" {
		return fmt.Errorf("invalid context schema")
	}
	if e = validateV4Schema(args, 0); e != nil {
		return e
	}
	if e = validateV4Schema(context, 0); e != nil {
		return e
	}
	operations, ok := plan["operations"].([]any)
	if !ok || len(operations) < 1 || len(operations) > 32 {
		return fmt.Errorf("invalid operations")
	}
	var resources []any
	if v, ok := t["resource_types"]; ok {
		resources, ok = v.([]any)
		if !ok {
			return fmt.Errorf("invalid resource types")
		}
	}
	for _, v := range resources {
		r, e := objV4(v)
		if e != nil {
			return e
		}
		if e = fieldsV4(r, "type", "parent_type"); e != nil {
			return e
		}
		if _, e = strV4(r["type"]); e != nil {
			return e
		}
		if p, ok := r["parent_type"]; ok {
			if _, e = strV4(p); e != nil {
				return e
			}
		}
	}
	ids := map[string]bool{}
	used := map[string]bool{}
	hasResource := false
	for _, v := range operations {
		op, e := objV4(v)
		if e != nil {
			return e
		}
		if e = fieldsV4(op, "id", "capability", "resource", "provider_resource_template", "provider_input"); e != nil {
			return e
		}
		id, e := strV4(op["id"])
		if e != nil || ids[id] {
			return fmt.Errorf("invalid operation id")
		}
		ids[id] = true
		capability, e := strV4(op["capability"])
		if e != nil || !caps[capability] {
			return fmt.Errorf("undeclared capability")
		}
		used[capability] = true
		template, e := strV4(op["provider_resource_template"])
		if e != nil {
			return e
		}
		input, ok := op["provider_input"]
		if !ok {
			return fmt.Errorf("provider input required")
		}
		count := 0
		if e = boundedV4(input, 0, &count); e != nil {
			return e
		}
		rv, ok := op["resource"]
		if !ok {
			if strings.ContainsAny(template, "{}") {
				return fmt.Errorf("invalid literal template")
			}
			continue
		}
		hasResource = true
		r, e := objV4(rv)
		if e != nil {
			return e
		}
		if e = fieldsV4(r, "type", "id", "parent"); e != nil {
			return e
		}
		typ, e := strV4(r["type"])
		if e != nil {
			return e
		}
		_, hasID := r["id"]
		if hasID {
			if e = referenceV4(r["id"], args, context); e != nil {
				return e
			}
		}
		parentType := ""
		if p, ok := r["parent"]; ok {
			parent, e := objV4(p)
			if e != nil {
				return e
			}
			if e = fieldsV4(parent, "type", "id"); e != nil {
				return e
			}
			parentType, e = strV4(parent["type"])
			if e != nil {
				return e
			}
			if e = referenceV4(parent["id"], args, context); e != nil {
				return e
			}
		}
		found := false
		for _, v := range resources {
			entry := v.(map[string]any)
			pt, _ := entry["parent_type"].(string)
			if entry["type"] == typ && pt == parentType {
				found = true
			}
		}
		if !found {
			return fmt.Errorf("undeclared resource")
		}
		if strings.Contains(template, "{resource.id}") != hasID || strings.Contains(template, "{parent.id}") != (parentType != "") {
			return fmt.Errorf("invalid resource template")
		}
		rest := strings.ReplaceAll(strings.ReplaceAll(template, "{resource.id}", ""), "{parent.id}", "")
		if strings.ContainsAny(rest, "{}") {
			return fmt.Errorf("invalid resource template")
		}
	}
	if len(used) != len(caps) || (!hasResource && len(resources) > 0) {
		return fmt.Errorf("inconsistent plan")
	}
	return nil
}
