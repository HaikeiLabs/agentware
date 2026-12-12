# Tool-manifest v4 conformance fixtures

Shared, language-neutral test cases for the `kei.tool-manifest/v4` wire
format. Every Agentware port (Go, Python, TypeScript, Rust) must run every
case here; the equal-coverage gate (`scripts/conformance/gate.py`) fails when
a port skips a case that [`fixtures/EXCLUSIONS.md`](../../EXCLUSIONS.md) does
not list. See [`docs/testing.md`](../../../docs/testing.md).

## Layout

```
manifest-v4/
  index.json          the case list: valid[] and invalid[]
  valid/*.json        manifests every loader must accept
  invalid/*.json      manifests every loader must reject
```

`index.json` entries name each case, describe it, and point at its file with
a path relative to this directory. The `invalid` section adds a `defect`
field describing what is wrong; loaders are not required to report the defect
in any particular form — they only must reject the document. Where present,
`server_error_code` records the server HTTP error reason and does not change
the loader contract.

## The v4 wire format (normative summary)

The server-side decoder in `kei-policy-catalog` (`pkg/toolsync`,
`decodeV4`) is the source of truth. A v4 manifest is a single JSON object:

- `schema` — exactly `"kei.tool-manifest/v4"`.
- `sync_mode` — optional; `"replace"` or `"merge"` when present. Absent means
  replace (the server's default for a v4 manifest without an explicit mode).
- `tools` — an array of at most 256 tool entries, in file order.

Each tool entry:

- `name` — required; matches `^[a-z0-9_]+(\.[a-z0-9_]+)*$`, at most 128
  characters, unique within the manifest.
- `source` — required; matches `^[a-z][a-z0-9_]{0,63}$`.
- `operation_class` — required; `"read"` or `"write"`.
- `service` — required; non-empty, at most 64 characters, no whitespace.
- `description` — required; at most 1024 characters.
- `enabled` — optional boolean; absent means true.
- `route` — required; contains **exactly one** of:
  - `harness_executor`: `{executor, registration}`, both non-empty strings.
    The tool must then omit `required_capabilities`, `resource_types` and
    `plan`.
  - `connector_binding`: `{agent_id, connector_id}`, both non-empty strings.
    The tool must then carry a non-empty `required_capabilities` array and a
    bounded `plan`.
- `plan` — required on a connector route, forbidden on a harness route. An
  object with exactly three members:
  - `args_schema`, `context_schema` — closed JSON-Schema objects
    (`"type": "object"` with `"additionalProperties": false`), from the same
    bounded subset the v3 parameters schema uses (depth ≤ 16, at most 64
    properties, arrays need `maxItems` ≤ 256).
  - `operations` — 1 to 32 operations. Each has a unique non-empty `id`, a
    `capability` that appears in `required_capabilities`, and `provider_input`
    (bounded JSON, depth ≤ 16, ≤ 256 nodes). Across all operations the set of
    capabilities used must **exactly equal** `required_capabilities`.
    - Missing `provider_input` and unmatched braces in a resource template
      are rejected with server error reason `INVALID_ARGUMENT`.
    - An operation may carry a `resource`: `{type, id?, parent?}` where `id`
      and `parent.id` are references (`from: "args"` with a single-segment
      `pointer`, or `from: "context"` with a `field`) that must resolve to a
      matching property type in the plan schemas (context references must be
      required properties). A resource operation requires a
      `provider_resource_template` whose `{resource.id}` / `{parent.id}`
      placeholders match the resource shape, and the tool must declare the
      resource type (and parent type) in `resource_types`.
    - An operation without a `resource` requires a **literal**
      `provider_resource_template` (no `{...}` placeholders at all), and the
      tool must then declare no `resource_types`.

Unknown fields anywhere (top level, tool entry, route, plan, operation) are
rejected — the decoder disallows unknown fields at every level.

One deliberate non-case: a document whose `schema` says `kei.tool-manifest/v3`
is **not** in `invalid/`, because the server's dispatcher decodes it with the
v3 decoder and accepts it. This suite covers documents that declare v4; a port
that must reject a v3 document inside a v4 loader enforces that at its own API
boundary, not through these fixtures.

## Loader contract

A conforming loader exposes two functions per language:

1. **Parse** — take the raw bytes of one manifest file and return either the
   parsed tools (in file order) or a rejection error.
2. **Reject** — for each `invalid/*.json`, the parse must fail. The error may
   be any error type; the fixture does not mandate error codes, paths, or
   messages. (The v3 suite's `code`/`path` fields are v3-loader-specific and
   intentionally absent here.)

Valid cases assert only that parsing succeeds and preserves tool order and
field values; they do not mandate a canonical serialization. A port that also
implements normalization should check it against the server decoder, which is
the normative accept/reject authority for this suite.

## Adding a case

- One file per case under `valid/` or `invalid/`, named after the defect or
  feature.
- Add an entry to `index.json` in both places: the arrays are ordered; keep
  related cases together.
- Invalid cases must fail for exactly the stated `defect`; do not bundle two
  defects into one file.
- Run the case in every language port and record it via the conformance log
  (`AGENTWARE_CONFORMANCE_LOG`), or list an exclusion row with a reason and a
  removal PR.
