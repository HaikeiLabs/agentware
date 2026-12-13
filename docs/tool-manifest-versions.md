# Tool manifest format (v4)

A tool manifest is a JSON document that tells Kei which tools your harness
has. Kei needs it before you can write a policy for a tool. The format is
`kei.tool-manifest/v4`.

`kei.tool-manifest/v2` and `kei.tool-manifest/v3` were sunset on 2026-12-11.
Send v4. If you still have an older file, see
[Move a v2 or v3 manifest to v4](tool-manifest-v3.md).

A manifest is metadata. It creates no policy and grants nothing. Keep
credentials and customer data out of it.

## Before you sync: replace or merge

`sync_mode` decides what happens to tools you registered earlier and did not
list this time.

| `sync_mode` | Tools in the manifest | Tools not in the manifest |
| -- | -- | -- |
| `replace` (the default) | Added or updated | **Removed**, if this installation registered them |
| `merge` | Added or updated | Kept |

If you leave `sync_mode` out, you get `replace`. A manifest that lists one
tool then removes every other tool this installation registered. Use `merge`
when you send only some of your tools, or when several programs share one
runtime installation.

Neither mode touches tools that another installation or an administrator
registered.

### Choose merge in an SDK

Every SDK uses `replace` unless you ask for `merge`:

| SDK | Through the kei-proxy socket | Straight to Kei over HTTPS |
| -- | -- | -- |
| Python | `await client.register_tools(serialize_tool_specs(specs, sync_mode="merge"))` | `sync_tool_specs(specs, config, sync_mode="merge")` |
| Go | `toolsync.SocketRegistrar` with `SyncMode: toolspec.SyncModeMerge` | `toolsync.SyncSpecs` with `Config.SyncMode` set to `toolspec.SyncModeMerge` |
| Rust | `toolsync::register_with_mode(client, specs, SYNC_MODE_MERGE)` | `toolsync::sync_specs_with_mode(specs, config, expect_tools, SYNC_MODE_MERGE)` |
| TypeScript | `registerToolSpecs(specs, client, { syncMode: "merge" })` | `syncToolSpecs(specs, config, { syncMode: "merge" })` |

Python's `register_tool_specs` and the registry exporters always write
`replace`. A manifest file or document you send yourself keeps its own
`sync_mode`. Go refuses one that disagrees with a `Config.SyncMode` you set.

## Example: a tool your harness runs

```json
{
  "schema": "kei.tool-manifest/v4",
  "sync_mode": "merge",
  "tools": [
    {
      "name": "reddit.search",
      "service": "reddit",
      "source": "example_bot",
      "operation_class": "read",
      "description": "Search a subreddit for posts that match a query.",
      "route": {
        "harness_executor": {
          "executor": "example-bot",
          "registration": "reddit.search"
        }
      }
    }
  ]
}
```

## Ways to send it

- From code: build `ToolSpec` values and register them over the kei-proxy
  socket. See
  [runtime setup](getting-started/runtime-setup.md#register-tools-over-the-runtime-socket).
- From a file: `kei harness sync --harness custom --manifest tools.json`. This
  needs `kei` 0.8.0 or later.

## Fields

Unknown fields are rejected, at the top level and in a tool. One invalid tool
rejects the whole manifest. A manifest holds at most 256 tools and 1 MiB.

Top level:

| Field | Rule |
| -- | -- |
| `schema` | Required. `kei.tool-manifest/v4` |
| `tools` | Required. Through the API, an empty list with `replace` removes all of this installation's tools. The kei-proxy socket refuses an empty list, and the SDKs' sync functions never send one |
| `sync_mode` | Optional. `replace` (default) or `merge` |

Each tool:

| Field | Rule |
| -- | -- |
| `name` | Required and unique. 128 characters at most, matching `^[a-z0-9_]+(\.[a-z0-9_]+)*$` |
| `service` | Required. 64 characters at most, no spaces |
| `source` | Required. Matches `^[a-z][a-z0-9_]{0,63}$`: a lowercase letter first, then lowercase letters, digits and `_`. No hyphens or dots |
| `operation_class` | Required. `read` or `write` |
| `route` | Required. Exactly one of the two routes below |
| `description` | 1024 bytes at most. The SDKs' v4 loaders reject a tool without a description. Kei accepts the tool |
| `enabled` | Optional. Default `true` |
| `required_capabilities` | `connector_binding` only, where it is required |
| `resource_types` | `connector_binding` only. Required when an operation names a resource; otherwise leave it out |
| `plan` | Required for `connector_binding`. Not allowed for `harness_executor` |

## Routes

A route says who runs the tool.

| Route | Fields | What Kei can do |
| -- | -- | -- |
| `harness_executor` | `executor`, `registration` | Allow or deny the call by tool name. Your harness runs the tool. kei-proxy releases no credential for it. |
| `connector_binding` | `agent_id`, `connector_id` | Apply rules to each connector operation and resource, and let kei-proxy release the connector's credential for an allowed call. |

For a `connector_binding` route, both IDs are UUIDs. The agent must be
assigned to the runtime installation that syncs, and the connector must be in
the same workspace. Otherwise the whole sync is rejected.

## Example: a connector tool with a plan

The `plan` maps a call to a connector operation, its capability and its
resource. It has:

- `args_schema` and `context_schema`: JSON Schema objects with
  `"additionalProperties": false`.
- `operations`: 1 to 32 entries. Each has an `id`, a `capability`, a
  `provider_resource_template`, a `provider_input` and, if it acts on a
  resource, a `resource`.

The capabilities used by the operations must be exactly the ones in
`required_capabilities`.

```json
{
  "schema": "kei.tool-manifest/v4",
  "tools": [
    {
      "name": "github.get_issue",
      "service": "github",
      "source": "github",
      "operation_class": "read",
      "description": "Read one GitHub issue.",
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

## If you call the API yourself

The SDKs, the `kei` CLI and kei-proxy do this for you. For
`PUT /api/v1/runtime/tools`:

1. Send `Accept: application/vnd.kei.tool-manifest.v4+json`. Without it, a v4
   manifest is rejected.
2. After a success, check that the `X-Kei-Tool-Manifest-Schema` response
   header is `kei.tool-manifest/v4`. If it is not, treat the sync as failed.
