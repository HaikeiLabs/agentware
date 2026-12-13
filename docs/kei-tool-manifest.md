# Kei tool manifest in Agentware

Agentware describes your tools to Kei in one format,
`kei.tool-manifest/v4`. You write `ToolSpec` values; the SDK builds the
manifest and sends it through `POST /v1/tools:register` on the kei-proxy
socket. You can also send a manifest file you wrote yourself.

> **Warning:** by default a sync replaces. Every tool this runtime
> installation registered that is not in the new manifest is removed. To keep
> them, set `sync_mode` to `merge`.

- A tool your harness runs has a `harness_executor` route and no `plan`.
- A tool that calls a Kei connector has a `connector_binding` route and must
  have a `plan`.

Registering a tool grants nothing. Policy still decides every call.

See [Tool manifest format (v4)](tool-manifest-versions.md) for the fields,
both `sync_mode` values and examples.
