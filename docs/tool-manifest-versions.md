# Tool manifest v2, v3 and v4

A harness tells Kei which tools it has by registering a tool manifest. With
Agentware you build `ToolSpec` values and register them over the kei-proxy
runtime socket (`POST /v1/tools:register`); see
[runtime setup](getting-started/runtime-setup.md#register-tools-over-the-runtime-socket).
You can also sync a file with `kei harness sync --manifest tools.json`.

Kei accepts three versions: `kei.tool-manifest/v2`, `kei.tool-manifest/v3`
and `kei.tool-manifest/v4`. Build new harnesses on v4. v2 and v3 are
deprecated and will be removed.

A manifest is metadata. It creates no policy and grants nothing. It carries no
credentials and no customer data.

## Fields

Every version rejects unknown fields. An unknown field, at the top level or
in a tool, rejects the whole manifest. All versions allow at most
256 tools and a 1 MiB body. Tool names must be unique and match
`^[a-z0-9_]+(\.[a-z0-9_]+)*$`.

Top level:

| Field | v2 | v3 | v4 |
| -- | -- | -- | -- |
| `schema` | Required | Required | Required |
| `tools` | Required (may be `[]`) | Required (may be `[]`) | Required (may be `[]`) |
| `sync_mode` | Rejected | Rejected | Optional: `replace` (default) or `merge` |

Each tool:

| Field | v2 | v3 | v4 |
| -- | -- | -- | -- |
| `name` | Required | Required | Required |
| `source` | Required | Required, `^[a-z][a-z0-9_]{0,63}$` | Required, `^[a-z][a-z0-9_]{0,63}$` |
| `operation_class` | Required, any value | Required, `read` or `write` | Required, `read` or `write` |
| `service` | Optional | Required | Required |
| `description` | Optional, 1024 bytes max | Optional, 1024 bytes max | Optional, 1024 bytes max |
| `enabled` | Optional, default `true` | Optional, default `true` | Optional, default `true` |
| `route` | Rejected | Required, one branch | Required, one branch |
| `required_capabilities` | Optional | Connector: required, non-empty. Harness: must be absent | Connector: required, non-empty. Harness: must be absent |
| `resource_types` | Optional | Connector: optional, non-empty if present. Harness: must be absent | Connector: required when an operation names a resource, otherwise absent. Harness: must be absent |
| `plan` | Rejected | Rejected | Connector: required. Harness: must be absent |

A v4 `plan` has `args_schema`, `context_schema` and 1 to 32 `operations`.
Both schemas are closed JSON Schema objects (`additionalProperties: false`).
Each operation has an `id`, a `capability`, an optional `resource`, a
`provider_resource_template` and `provider_input`. The operation capabilities
must match `required_capabilities` exactly. Kei checks the full rules at
sync.

## Routes

A route says who runs the tool. It has exactly one branch.

| Route | Fields | What Kei can do |
| -- | -- | -- |
| `harness_executor` | `executor`, `registration` | Allow or deny the call by tool name. The harness runs the tool itself. kei-proxy releases no credential for it. |
| `connector_binding` | `agent_id`, `connector_id` | Write rules per connector operation and resource, and let kei-proxy release the connector's credential for an allowed call. |

The operation-level part needs v4. The `plan` is what maps a call to a
connector operation, its capability and its resource. A v3 connector route
names the connector but has no plan, so Kei cannot scope it by operation.

At sync, Kei checks each `connector_binding` route
is valid: the agent must be assigned to the
calling runtime installation, and the connector must exist in the same
workspace. A failed check rejects the whole sync.

A route is metadata. Registering a tool creates no policy and grants nothing.

## Negotiation

The client names the version in the `Accept` header:

| Version | `Accept` |
| -- | -- |
| v2 | `application/vnd.kei.tool-manifest.v2+json` |
| v3 | `application/vnd.kei.tool-manifest.v3+json` |
| v4 | `application/vnd.kei.tool-manifest.v4+json` |

The server applies these rules in order:

1. An `Accept` that names none of the three types is `406`. Two exceptions:
   `application/json` and `*/*` are read as "no version named".
2. With no version named, only a v2 body is accepted. A v3 or v4 body is
   `400` with `explicit Accept negotiation is required for v3`. The message
   says v3 for v4 bodies too.
3. With a version named, the body's `schema` must be the same version.
   Otherwise the answer is `400` with
   `tool manifest protocol does not match request body`.

Every response carries `X-Kei-Supported-Tool-Manifest-Schemas`:
`kei.tool-manifest/v2, kei.tool-manifest/v3, kei.tool-manifest/v4`. A
successful sync also carries `X-Kei-Tool-Manifest-Schema` with the schema the
server decoded. These headers are sent for every version, not only v4. A v4
client should check that `X-Kei-Tool-Manifest-Schema` is
`kei.tool-manifest/v4` before it trusts the result.

## Example

A bot that runs its own tools registers them as `harness_executor` tools.
`"sync_mode": "merge"` updates only the listed tools and keeps the others the
installation registered before:

```json
{
  "schema": "kei.tool-manifest/v4",
  "sync_mode": "merge",
  "tools": [
    {
      "name": "deepagents.read_file",
      "service": "deepagents",
      "source": "example_bot",
      "operation_class": "read",
      "description": "Read a file from the agent filesystem backend.",
      "route": {
        "harness_executor": {
          "executor": "example-bot",
          "registration": "deepagents.read_file"
        }
      }
    },
    {
      "name": "deepagents.write_file",
      "service": "deepagents",
      "source": "example_bot",
      "operation_class": "write",
      "description": "Write a file in the agent filesystem backend; payload is hashed in audit records.",
      "route": {
        "harness_executor": {
          "executor": "example-bot",
          "registration": "deepagents.write_file"
        }
      }
    },
    {
      "name": "reddit.search",
      "service": "reddit",
      "source": "example_bot",
      "operation_class": "read",
      "description": "Search an allowlisted subreddit for posts that match a query.",
      "route": {
        "harness_executor": {
          "executor": "example-bot",
          "registration": "reddit.search"
        }
      }
    },
    {
      "name": "send_discord_message",
      "service": "discord",
      "source": "example_bot",
      "operation_class": "write",
      "description": "Post a message to the configured Discord channel.",
      "route": {
        "harness_executor": {
          "executor": "example-bot",
          "registration": "send_discord_message"
        }
      }
    }
  ]
}
```

A v4 `connector_binding` tool also carries capabilities, resource types and a
plan. For example:

```json
{
  "schema": "kei.tool-manifest/v4",
  "tools": [
    {
      "name": "github.get_issue",
      "service": "github",
      "source": "github",
      "operation_class": "read",
      "route": {
        "connector_binding": {
          "agent_id": "00000000-0000-0000-0000-000000000001",
          "connector_id": "00000000-0000-0000-0000-000000000002"
        }
      },
      "required_capabilities": ["issue.read"],
      "resource_types": [{ "type": "issue", "parent_type": "repository" }],
      "plan": {
        "args_schema": {
          "type": "object",
          "properties": { "issue_number": { "type": "integer" } },
          "required": ["issue_number"],
          "additionalProperties": false
        },
        "context_schema": {
          "type": "object",
          "properties": {
            "repository": { "type": "string", "minLength": 1, "maxLength": 256, "pattern": "^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$" }
          },
          "required": ["repository"],
          "additionalProperties": false
        },
        "operations": [
          {
            "id": "get-issue",
            "capability": "issue.read",
            "resource": {
              "type": "issue",
              "id": { "from": "args", "pointer": "/issue_number", "type": "integer" },
              "parent": { "type": "repository", "id": { "from": "context", "field": "repository", "type": "string" } }
            },
            "provider_resource_template": "repos/{parent.id}/issues/{resource.id}",
            "provider_input": {}
          }
        ]
      }
    }
  ]
}
```

## What each harness sends today

| Harness | Version |
| -- | -- |
| Claude Code, Codex, OpenCode, Cursor | No manifest yet. `kei harness sync` writes Kei policy into their native permission config. v4 registration is planned. |
| Pi | v4 |
| Open WebUI (`openwebui-kei`) | v3. Moving to v4. |
| Agentware SDKs (Go, Python, TypeScript) | Python: v4 by default. Go and TypeScript: v3 by default, v4 follows. |
| `kei harness sync --manifest` | Older CLI releases send v2 only. A fix that negotiates v2, v3 and v4 is in progress. |

## Deprecation

v2 and v3 are deprecated. The plan:

1. **Deprecate.** v2 and v3 sync responses will carry `Deprecation` and
   `Sunset` headers. Nothing breaks.
2. **Move producers to v4.** The Agentware SDKs default to v4. v3 stays
   available behind an explicit option until removal.
3. **Remove.** After the sunset date, Kei rejects v2 and v3.

If you write a harness today, send v4 and check the
`X-Kei-Tool-Manifest-Schema` response header.
