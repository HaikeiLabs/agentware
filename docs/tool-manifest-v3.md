# Tool manifest v3 connector route contract

V3 connector routes require explicit `agent_id` and `connector_id` values:

```json
{
  "route": {
    "connector_binding": {
      "agent_id": "<agent UUID>",
      "connector_id": "<connector UUID>"
    }
  },
  "required_capabilities": ["issue.read"]
}
```

At sync, Kei uses only the authenticated runtime installation, organization, and workspace scope. It requires the named agent to be assigned to that installation and the named connector to exist in the same workspace. It does not use a default agent, the caller's identity, or any-agent lookup. Missing, malformed, or unassigned routes are rejected before persistence.

Harness-native routes remain `{ "harness_executor": { "executor": "...", "registration": "..." } }` and omit connector-only fields, including `required_capabilities` and `resource_types`. Rejection is fail-closed and occurs before tool sync writes.

The shared wire example is `fixtures/kei/tool-manifest.v3.json` in the Agentware SDK repository. The catalog persists route metadata, but this registration is not itself a grant; policy enforcement and provider execution remain separate boundaries.

v3 is deprecated. New harnesses should send v4; see [Tool manifest v2, v3 and v4](tool-manifest-versions.md).
