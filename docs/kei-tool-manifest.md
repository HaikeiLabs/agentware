# Kei tool manifest

The Python SDK exports and registers `kei.tool-manifest/v4` by default; the Go
and TypeScript registry exporters return `kei.tool-manifest/v3`. Each tool
definition has a name, service, source, operation class, route, description,
and enabled flag.

Connector routes use `connector_binding` with explicit `agent_id` and
`connector_id`, plus non-empty `required_capabilities`; `resource_types` are
optional. In v4 they also need a `plan`. Harness routes use `harness_executor`
with executor and registration identifiers and omit connector-only fields.
Registration metadata is explicit and does not grant permissions. The distributed proxy remains the connector
runtime and policy enforcement point; Kei receives metadata only.

The shared examples are `fixtures/kei/tool-manifest.v3.json` and
`fixtures/kei/tool-manifest.v4.json`. ToolSpec
registrars send this definition through `POST /v1/tools:register` over the
runtime socket. The HTTP sync helpers accept JSON text or an object, send it as
a whole manifest, and leave schema validation to the proxy.

v3 is deprecated in favor of v4. See
[Tool manifest v2, v3 and v4](tool-manifest-versions.md) for the differences.

## Validate the shared fixture

```bash
(cd go && go run ./cmd/lint-tools ../fixtures/kei/tool-manifest.v3.json)
PYTHONPATH=python/src python -m haikeilabs.agentware.lint_tools fixtures/kei/tool-manifest.v4.json
(cd typescript && npm run build && node dist/tools/lint-cli.js ../fixtures/kei/tool-manifest.v3.json)
```
