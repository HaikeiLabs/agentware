package tools

import (
	"sort"

	"github.com/haikeilabs/agentware/go/toolspec"
)

type ToolRegistry struct {
	tools         map[string]Tool
	registrations map[string]KeiToolRegistration
}

func NewToolRegistry() *ToolRegistry {
	return &ToolRegistry{tools: make(map[string]Tool), registrations: make(map[string]KeiToolRegistration)}
}

// Register associates optional trusted route metadata with the same entry used for dispatch.
func (r *ToolRegistry) Register(t Tool, registration ...KeiToolRegistration) {
	r.tools[t.Name()] = t
	delete(r.registrations, t.Name())
	if len(registration) > 0 {
		r.registrations[t.Name()] = registration[0]
	}
}

func (r *ToolRegistry) Get(name string) (Tool, bool) {
	t, ok := r.tools[name]
	return t, ok
}

// RegisteredAction returns the trusted operation class for an explicitly
// registered tool. Tool registration is metadata, not an authorization grant.
func (r *ToolRegistry) RegisteredAction(name string) (string, bool) {
	registration, ok := r.registrations[name]
	if !ok {
		return "", false
	}
	return registration.OperationClass, true
}

func (r *ToolRegistry) All() []Tool {
	names := r.Names()
	result := make([]Tool, 0, len(names))
	for _, name := range names {
		result = append(result, r.tools[name])
	}
	return result
}

func (r *ToolRegistry) Names() []string {
	names := make([]string, 0, len(r.tools))
	for name := range r.tools {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

func (r *ToolRegistry) Schemas() map[string]map[string]any {
	schemas := make(map[string]map[string]any)
	for _, t := range r.tools {
		if extended, ok := t.(ExtendedTool); ok {
			schemas[t.Name()] = extended.InputSchema()
		}
	}
	return schemas
}

// KeiToolRegistration is trusted route metadata stored alongside a dispatch entry.
type KeiToolRegistration struct {
	Service              string            `json:"service"`
	Source               string            `json:"source"`
	OperationClass       string            `json:"operation_class"`
	Route                ToolRoute         `json:"route"`
	RequiredCapabilities []string          `json:"required_capabilities,omitempty"`
	ResourceTypes        []KeiResourceType `json:"resource_types,omitempty"`
	Plan                 map[string]any    `json:"plan,omitempty"`
}

type ToolRoute struct {
	ConnectorBinding *ConnectorBindingRoute `json:"connector_binding,omitempty"`
	HarnessExecutor  *HarnessExecutorRoute  `json:"harness_executor,omitempty"`
}
type ConnectorBindingRoute struct {
	AgentID     string `json:"agent_id"`
	ConnectorID string `json:"connector_id"`
}
type HarnessExecutorRoute struct {
	Executor     string `json:"executor"`
	Registration string `json:"registration"`
}

// ExportKeiToolManifest exports registered tools as a v4 manifest in replace mode.
func (r *ToolRegistry) ExportKeiToolManifest() ([]byte, error) {
	names := make([]string, 0, len(r.registrations))
	for name := range r.registrations {
		names = append(names, name)
	}
	sort.Strings(names)
	specs := make([]toolspec.ToolSpec, 0, len(names))
	for _, name := range names {
		reg := r.registrations[name]
		route := &toolspec.Route{}
		if h := reg.Route.HarnessExecutor; h != nil {
			route.HarnessExecutor = &toolspec.HarnessExecutor{Executor: h.Executor, Registration: h.Registration}
		}
		if c := reg.Route.ConnectorBinding; c != nil {
			route.ConnectorBinding = &toolspec.ConnectorBinding{AgentID: c.AgentID, ConnectorID: c.ConnectorID}
		}
		var resources []toolspec.ResourceType
		if reg.ResourceTypes != nil {
			resources = make([]toolspec.ResourceType, 0, len(reg.ResourceTypes))
			for _, rt := range reg.ResourceTypes {
				resources = append(resources, toolspec.ResourceType{Type: rt.Type, ParentType: rt.ParentType})
			}
		}
		specs = append(specs, toolspec.ToolSpec{Name: name, Description: r.tools[name].Description(), Service: reg.Service, Source: reg.Source, OperationClass: reg.OperationClass, Route: route, RequiredCapabilities: reg.RequiredCapabilities, ResourceTypes: resources, Plan: reg.Plan})
	}
	return toolspec.MarshalManifestV4(specs, "")
}
