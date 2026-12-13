# Kei tool manifest in Agentware

Agentware describes your tools to Kei in one format,
`kei.tool-manifest/v4`. You write `ToolSpec` values; the SDK builds the
manifest and sends it through `POST /v1/tools:register` on the kei-proxy
socket. You can also send a manifest file you wrote yourself.

> **Warning:** by default a sync replaces. Every tool this runtime
> installation registered that is not in the new manifest is removed. To keep
> them, [choose `merge`](tool-manifest-versions.md#choose-merge-in-an-sdk).

- A tool your harness runs has a `harness_executor` route and no `plan`.
- A tool that calls a Kei connector has a `connector_binding` route and must
  have a `plan`.

Registering a tool grants nothing. Policy still decides every call.

See [Tool manifest format (v4)](tool-manifest-versions.md) for the fields,
both `sync_mode` values and examples.

## Check a manifest file

The linters check the v4 rules, the sort order and the capability names of
known connectors. Run one from the root of this repository:

```bash
(cd go && go run ./cmd/lint-tools ../fixtures/kei/tool-manifest.v4.json)
PYTHONPATH=python/src python -m haikeilabs.agentware.lint_tools fixtures/kei/tool-manifest.v4.json
(cd typescript && npm ci && npm run build && node dist/tools/lint-cli.js ../fixtures/kei/tool-manifest.v4.json)
```

The output has `valid` and a list of `errors`. Rust has no command; call
`tools::lint::lint_kei_tool_manifest`.

The Python linter checks routes and plans, but not every field. For example, it
passes a tool without a `description`. Load the file with `load_manifest_v4` to
apply all the rules.

## v3 functions

The SDKs still have functions that read or write `kei.tool-manifest/v3`, so you
can load old files. They are deprecated. Do not use them to register tools; see
[Move a v2 or v3 manifest to v4](tool-manifest-v3.md).
