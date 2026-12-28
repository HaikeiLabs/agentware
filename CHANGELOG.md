# Changelog

Notable changes to agentware (Go, Python, TypeScript and Rust). Releases use
one shared version across npm, PyPI, Go and crates.io.

## Unreleased

### Added

- Go: the runtime socket client opens service-principal sessions, matching Python. Pass `runtimesocket.ServicePrincipalIdentity{Name: ...}` or `{ID: ...}` to `OpenSession`, or `ServicePrincipal:` to `runtimesocket.AuthorizationClient` or `runtimesocket.SelectOptions`. A principal session sends only its name or id and runs with or without a user, as the principal. It needs the runtime socket and never falls back to the `kei-proxy authorize` subprocess.
- Go: `runtimesocket.Session.Subject()` returns who a session was opened for — the user for a user session, the service principal for a principal session — and `runtimesocket.Session.ServicePrincipal` is the principal a session was opened for (nil for a user session).
- Go: `runtimesocket.Client.SpawnEnv` returns the environment to start a spawned harness with, so the child's records land in the caller's trace session. It asks the daemon where the session's trace position is (`GET /v1/session`), removes `KEI_SESSION_ID` and every inherited `KEI_PARENT_*` variable from the base (a nil base means the process environment), and adds `KEI_PARENT_INSTALLATION_ID`, `KEI_PARENT_TRACE_SESSION_ID`, and `KEI_PARENT_AGENT_RUN_ID` when — and only when — the daemon returned a trace position. It never starts a process and never calls `delegate()`: the caller's own `AgentRunID` is handed on unchanged, and the child's run is minted by kei-proxy when the child harness authorizes its first call. An expired session is reopened once; a second miss, a malformed answer, or a partial trace position fails closed, and a caller without an `AgentRunID` while the daemon returned a trace position is refused with `ErrInvalidSpawnCaller`.
- Python: `KeiProxySocketAuthorizeClient.spawn_env(session, caller, base=None)` — the same spawned-harness environment helper as the Go one, with `ValueError` for the caller errors.
- TypeScript: `KeiProxySocketAuthorizeClient.spawnEnv(session, caller, base?)` — the same spawned-harness environment helper as the Go one, with `TypeError` for the caller errors, plus the exported `SESSION_ID_ENV`, `PARENT_INSTALLATION_ID_ENV`, `PARENT_TRACE_SESSION_ID_ENV`, `PARENT_AGENT_RUN_ID_ENV`, and `PARENT_ENV_PREFIX` names and a `SessionTrace` type.

### Changed

- Go: `runtimesocket.Client.OpenSession` and `ForgetSession` take a `runtimesocket.SessionIdentity` (an `Identity` or a `ServicePrincipalIdentity`) instead of an `Identity`. Direct callers that pass an `Identity` are unaffected, but a consumer interface or func type declared as `OpenSession(context.Context, Identity)` or `ForgetSession(Identity)` no longer compiles.
- Go: `runtimesocket.SelectAuthorizationClient` reads `KEI_SERVICE_PRINCIPAL_NAME` / `KEI_SERVICE_PRINCIPAL_ID` from the environment (or `SelectOptions.Env`) and runs every call as that service principal; with a principal set and no runtime socket configured it returns `runtimesocket.ErrNoSocket`.

## [0.22.0] - 2026-12-18

The minimum versions are unchanged: kei-proxy 0.17.0 and kei-cli 0.8.0.

### Breaking changes

- Python: the operation runner passes `agent_run_id` and `parent_agent_run_id` to the socket client. A custom `OperationSocketClient` must accept both keyword arguments on `authorize` and on `release_credential`.

### Added

- Agent run IDs (Go, Python, TypeScript). A caller context carries the ID of its agent run and of the parent run (`AgentRunID` / `ParentAgentRunID` in Go, `agent_run_id` / `parent_agent_run_id` in Python and TypeScript). A root context gets a fresh UUIDv7, and each delegation gets a new run whose parent is the delegating run. Go adds `middleware.NewCallerContext`.
- The runtime socket clients (Go, Python, TypeScript) send the agent run as `trace` on authorize and credential release, but only when kei-proxy lists `trace_v1` in the session's `features`. Other kei-proxy versions refuse the field, so the call goes ahead without it and nothing changes for them. If a request with `trace` is refused as `invalid_request`, the client reopens the session once and rebuilds the request; if the new session also accepts `trace`, a second refusal is an error. A session value you build yourself does not send `trace` unless you set `AcceptsTrace` (Go), `accepts_trace` (Python) or `acceptsTrace` (TypeScript). Rust has no agent run IDs yet.
- Tool calls that belong to one run share one ID. The Go inference executor uses one run per `Execute`, and the Go MCP server one per `Serve`. Python's `AuditedToolClient` sends no run ID for a call made without a `caller`; pass `caller` to name the run.

### Fixed

- The operation runners now tell a caller what the provider answered instead of a bare "Operation execution failed", so a caller can tell a 404 from a real failure without matching the message. A provider error status, or a request that fails before any status, raises a typed provider error with the same shape in every language: Python `OperationProviderError` (a `RuntimeError`), TypeScript `OperationProviderError` (extends `Error`), Go `*operations.OperationProviderError` (also `errors.Is(err, operations.ErrProviderError)`). Like the contract violation, each carries `kind`, the operation id, the HTTP status and `retryable`, never the response body or a credential. `kind` is the connector contract's error kind (`not_found`, `unauthorized`, `forbidden`, `invalid`, `conflict`, `rate_limited`, `unavailable` for 5xx, `unspecified`), or `transport` with no status (Python `None`, TypeScript `undefined`, Go `0`) when the request got no HTTP status. The message still starts with "Operation execution failed" (Go: "operation execution failed"), followed by the operation id, kind and status. The audit record is unchanged: `allow` / `error`.
  - Python: 0.21.1 added `OperationProviderError` for status errors with the message "Provider operation failed"; the message now starts with "Operation execution failed" again, and transport failures, which were the generic `RuntimeError`, are now typed too. Its `status` is `int | None`.
  - TypeScript: status and transport failures were the generic `Error("Operation execution failed")`.
  - Go: status and transport failures were the wrapped provider error. A status error still unwraps to the generated `*connection.Error`; a transport error now unwraps only to `context.DeadlineExceeded` or `context.Canceled` when that ended it, and no longer carries the provider address.

## [0.21.0] - 2026-12-14

### Breaking changes

This release requires kei-proxy 0.17.0 or later, and kei-cli 0.8.0 or later, which bundles it. The previous minimums were kei-proxy 0.13.0 and kei-cli 0.6.0. With kei-proxy 0.13.0 to 0.16.0, the control plane does not store the audit record when a credential is released to a named tool. kei-proxy 0.16.1 fixes that; records skipped before the upgrade are not sent again. See the kei-proxy changelog. `KEI_PROXY_VERSION` is v0.17.0.

Review these kei-proxy changes before you upgrade from 0.13.0:

- Upgrade a self-hosted control plane first. It must accept `kei.tool-manifest/v4`, accept `subject_source`, `connector_id` and `connector_capability` on decision records, and serve connector credential locations to the runtime. An older one rejects tool registrations or decision records, and kei-proxy drops the rejected records.
- An agent that uses the runtime without its own sign-in acts as the installation owner. Policies for the owner's Kei groups, both permits and denies, now apply to its calls to registered tools.
- kei-proxy sends every tool registration to the control plane as v4. It upgrades a v3 manifest from an older harness, but refuses a v3 tool with a `connector_binding` route, because v4 needs a plan.
- If your organization has an active audit encryption key, decision records now carry shell commands, encrypted to that key. Without a key, commands are still not recorded.
- The shell policy parser accepts newlines between commands and trailing comments, which it denied before. Each line is still checked against policy. Shell deny reasons now start with the stage that decided them, so update anything that matches their text.

`kei.tool-manifest/v4` is now the default tool manifest in all four SDKs: export, serialize, sync, socket registration and lint. See `docs/tool-manifest-versions.md`. v4 needs a control plane that acknowledges it.

All languages:

- Connector tools need a `plan`: exporting or serializing a `connector_binding` tool without one is an error before anything is sent. Harness tools must not carry `plan`, `required_capabilities` or `resource_types`.
- Names are stricter. A tool name must match `^[a-z0-9_]+(\.[a-z0-9_]+)*$` and a `source` must match `^[a-z][a-z0-9_]{0,63}$`, so `my-harness` becomes `my_harness`. A changed `source` is a changed registration value: check anything that refers to the old one.
- The default `sync_mode`, `replace`, removes this installation's registered tools that are not in the manifest, as v3 always did. Use `merge` to keep them.
- The HTTP sync of a v4 manifest succeeds only if the response headers acknowledge v4. Otherwise it fails at once, with no retry and no fallback to v3.

Python:

- `serialize_tool_specs`, `sync_tool_specs`, `register_tool_specs` and `ToolRegistry.export_kei_tool_manifest()` produce v4. For v3, call `serialize_tool_specs_v3` or `sync_tool_specs(..., schema="v3")`, which refuses `sync_mode="merge"`.
- `export_kei_tool_manifest(version=3)` and `operations` on a registry registration raise `ValueError`. Declare operations in the plan.
- `sync_manifest_path` and `lint_manifest` accept v4 documents only. `lint_manifest` applies every rule the v4 loader applies, so a manifest that passed an earlier linter can fail now.

TypeScript:

- `serializeToolSpecs`, `syncToolSpecs`, `registerToolSpecs` and `ToolRegistry.exportKeiToolManifest()` produce v4, and `exportKeiToolManifest(3)` throws. For v3, pass the result of `serializeManifestV3` to `syncToolManifest` or the socket client's `registerToolManifest`.
- `operations` is gone from `KeiToolRegistration`, and a registration that still has it is refused. Declare operations in the plan.
- The `KeiToolManifestV3` type is removed. Use `ToolManifestV4`, or `ToolManifestV3` for legacy documents.

Go:

- `ExportKeiToolManifest`, `toolsync.SyncSpecs` and `toolsync.SocketRegistrar` produce v4. For v3, pass the result of `toolspec.MarshalManifestV3` to `toolsync.Sync` or the socket client's `SendTools`.
- Removed from `tools`: `ManifestVersion`, `ManifestV3`, the version argument of `ExportKeiToolManifest`, and `KeiToolRegistration.Operations` (declare operations in the plan).
- `toolsync.ManifestMediaType` is now the v4 media type. The v3 one is `ManifestMediaTypeV3`.
- `toolsync.Sync` refuses a non-empty manifest whose `schema` is missing or is not v3 or v4, and one with an invalid `sync_mode`.
- `ToolSpec`, `KeiToolRegistration`, `toolsync.Config` and `toolsync.SocketRegistrar` have new fields, so unkeyed struct literals no longer compile. Specs from `calltemplate.ToToolSpecs` have no plan: set one before registering them.

Rust:

- `ToolRegistry::export_kei_tool_manifest`, `toolsync::sync_specs` and `toolsync::register` produce v4, and `toolsync::MANIFEST_MEDIA_TYPE` is the v4 media type.
- `ToolSpec` and `KeiToolRegistration` have a new public `plan` field, which struct literals must set (`None` for harness tools).
- Removed: `tools::ManifestVersion`, `tools::MANIFEST_V3` and the version argument of `export_kei_tool_manifest`.
- `toolsync::sync` and the linter accept v4 only. To register a v3 manifest over the runtime socket, pass the result of `marshal_manifest_v3` to `Client::send_tools`. There is no v3 HTTP sync or registry export.
- Manifest error messages start with `tool manifest:` instead of `tool manifest v3:`. The error codes are unchanged.

Custom operation clients:

- The operation runners now name the connector on authorize (see Fixed). A custom Python `OperationSocketClient` must accept `connector_id` and `capability` on `authorize`, and a custom Go or TypeScript client must forward the new fields.

### Added

- v4 manifest loaders and serializers in every language, which validate the whole document including connector plans: Python `parse_manifest_v4`, `load_manifest_v4` and `serialize_tool_specs_v4`; TypeScript `parseManifestV4`, `loadManifestV4` and `serializeToolSpecsV4`; Go `toolspec.ParseManifestV4`, `LoadManifestV4` and `MarshalManifestV4`; Rust `parse_manifest_v4`, `load_manifest_v4` and `marshal_manifest_v4`. Shared fixtures in `fixtures/toolspec/manifest-v4` run in all four.
- `merge` sync mode for tool specs: Python `sync_mode="merge"` on `sync_tool_specs` and `register_tool_specs`; TypeScript `{ syncMode: "merge" }` on `syncToolSpecs` and `registerToolSpecs`; Go `SyncMode: toolspec.SyncModeMerge` on `toolsync.Config` and `toolsync.SocketRegistrar`; Rust `sync_specs_with_mode` and `register_with_mode` with `SYNC_MODE_MERGE`. The registry export always writes `replace`.
- Python: LangChain Deep Agents integration, `haikeilabs.agentware.integrations.deepagents`, with the new extra `haikeilabs-agentware[deepagents]` (Python 3.11 or later, `deepagents>=0.7.1,<0.8`). See `docs/deepagents-integration.md` and `python/examples/deepagents_governed.py`.
  - `create_governed_deep_agent` builds an agent whose tool calls, and those of its subagents, each get a policy decision and an audit record. Subagent calls keep the human `invoking_subject` and record the delegation. It refuses what it cannot govern: precompiled or remote subagents (`UngovernedSubagentError`), tools with no `ToolSpec`, and tools the model provider runs. `govern_subagents` does the subagent part alone.
  - `AgentwareToolMiddleware` with `GovernanceConfig` governs one agent's tool calls. It fails closed: a missing evaluator is refused at construction, and a missing identity or an evaluator error denies the call. Built-in tools are named `deepagents.<name>` in policy, and file contents are hashed in audit records.
  - `AgentwareGuardrailsMiddleware` with `GuardrailConfig` adds the step enforcer, error tracker, response validator and nudges to the agent loop.
  - `deepagents_tool_manifest` and `sync_deepagents_tools` publish the built-in tools and your own specs as a v4 manifest.
- Python: the runtime socket client opens service-principal sessions, so a headless bot can act as a Kei service principal instead of a user. Pass `KeiProxyServicePrincipalIdentity(name=...)` or `(id=...)` to `open_session`, or `service_principal=` to `KeiProxySocketAuthorizationClient` or `select_authorization_client`, which also reads `KEI_SERVICE_PRINCIPAL_NAME` or `KEI_SERVICE_PRINCIPAL_ID`. It needs the runtime socket and never falls back to the `kei-proxy authorize` subprocess. Go, TypeScript and Rust do not have this yet.
- The operation runners (Go, Python, TypeScript) execute Snowflake queries. For a SQL operation (`database.query.run`) over the database connector's `snowflake_key_pair` connection, the runner authorizes and releases as usual, parses the released key pair, mints a short-lived JWT in the harness, and hands the call a Snowflake SQL API connection. When the platform sends no base URL, it comes from the account. A malformed key pair fails before any provider call with an error that never contains the credential. SQL over a DSN is still `unsupported_connection`. Go's `connectors/snowflake` adds `ParseKeyPair`, `KeyPair.AccountURL`, `KeyPair.JWT` and `KeyPair.TokenSource`. The connector contracts pin moves to 0.22.0 in all three.
- Python evals: the runner retries a model request rate limited with HTTP 429. It waits for the server's `Retry-After`, otherwise for an exponential backoff with full jitter (at most 60 seconds per wait), and gives up after 6 requests in all. Only 429 is retried: every other status, including the other 4xx, and every transport error fails at once, as before. The HTTP clients raise `ModelHTTPError` (a `RuntimeError` with the same `HTTP <status>: <body>` message) carrying `status` and `retry_after`. The benchmark counts retries in the additive v1 fields `results[].retries` and `results[].cases[].retries`.
- Python evals: a model profile can set `reasoning_effort` (`none`, `minimal`, `low`, `medium`, `high` or `xhigh`), which the OpenAI, vLLM, LM Studio and llama.cpp clients send on every request. An Anthropic or Ollama profile that sets it is refused. The OpenAI client now also sends `thinking` through `chat_template_kwargs` when the profile sets it.

### Deprecated

- The v3 manifest functions in every language. Use the v4 ones. In Python, `parse_manifest_v3`, `load_manifest_v3`, `serialize_tool_specs_v3` and `ToolSpec.to_wire` now emit a `DeprecationWarning`. `sync_tool_specs(..., schema="v3")` is deprecated too, without a warning.

### Fixed

- The operation runners (Go, Python, TypeScript) name the connector on authorize for a call without tool arguments: the same connector ID, capability and resource that the credential release sends. A permit that names a connector can now match a harness-executed tool; before, it never did, because authorize sent no connector. With tool arguments nothing changes: kei-proxy derives the connector from the registered plan. The Go and TypeScript socket clients accept the target on authorize as Python already did (Go `AuthorizeRequest.ConnectorID` and `Capability`, TypeScript `connectorId` and `capability`), and refuse an incomplete one before any request (Go `ErrInvalidAuthorize`). A custom Python `OperationSocketClient` must accept `connector_id` and `capability` on `authorize`, and a custom Go or TypeScript client must forward the new fields.
- Python and TypeScript: the operation runners send the fixed headers that the connector contract declares. Notion operations failed without the required `Notion-Version` header.
- Guardrails (all languages): a tool blocked after repeated errors is offered again once those errors leave the error window (5 minutes by default). Before, it stayed blocked for the rest of the session. `get_error_count` still counts every stored error.
- Python: the response validator no longer raises `TypeError` on a plain answer that contains JSON whose `name` is an object or a list.
- TypeScript: `@haikeilabs/agentware` no longer depends on `minimatch`. The package declared it but never imported it, and the pinned 10.2.3 is affected by GHSA-g3hv-75wg-m249 and GHSA-c859-jr93-m5j4, which are fixed only in 11.x (Node 20 or later, while the package supports Node 18). The development lockfile also moves `cross-spawn` to 7.1.2 (GHSA-ghv9-86vm-4v8m, GHSA-m6qr-m48x-3xhh, GHSA-w3gc-668g-rf8f) and `@typescript-eslint` to 8.75, which brings `minimatch` 11.0.12. The pi SDK runtime example moves to `@earendil-works/pi-coding-agent` 1.8.0, which pins the patched `cross-spawn` and `minimatch`.

## [0.20.0] - 2026-12-03

### Added

- Read a model profile's API key by its secret reference: `resolve_model_credential(secret_ref)` in Python (`haikeilabs.agentware.kei`), `modelcredential.ResolveModelCredential(ctx, secretRef)` in Go (`go/kei/modelcredential`) and `resolveModelCredential(secretRef)` in TypeScript. The runtime's listings return where an `api_key` profile's key is stored (`secret_ref`) rather than the key, and the harness reads it with its own cloud identity: AWS Secrets Manager (`aws-secrets-manager://<region>/<secret-id>`), Azure Key Vault (`https://<vault-host>/secrets/<name>[/<version>]`) or GCP Secret Manager (`projects/<project>/secrets/<name>[/versions/<n>]`), each through the cloud's standard SDK and default credential chain. The SDKs are optional: Python extras `[aws]`, `[azure]`, `[gcp]`; optional TypeScript peer dependencies; in Go, `go/kei/modelcredential` is its own module (tag `go/kei/modelcredential/v<version>`), so the core module and its consumers carry no cloud SDK. A reference is parsed with the runtime's grammar before any network call, and an empty, too long, secret-looking or unknown one fails with `unsupported_secret_ref`. Failures carry a closed code (`unsupported_secret_ref`, `secret_access_denied`, `secret_not_found`, `secret_backend_unavailable`, `secret_value_empty`) and never the value or the reference. New shared fixture `fixtures/kei/model-secret-refs.v1.json`, run by all three languages. See `docs/kei-model-credential.md`.
- The eval runner's `backend: kei` profiles read the model key by reference: when the runtime's model config names where the key is stored (`secret_ref`), the runner reads it with its own cloud identity through `resolve_model_credential`, and reads it again every 15 minutes. A runtime that does not return `secret_ref` yet still gives the key in the listing, which is used only then. A reference that cannot be read blocks the run, with no fallback to the listing's key; `auth_type: none` reads nothing; an `api_key` profile with neither fails with `model_secret_ref_missing`. Install the store's extra alongside `[evals]` (`[aws]`, `[azure]` or `[gcp]`).
- `KEI_PROXY_VERSION` is v0.13.0, the first kei-proxy release whose model listings (`GET /v1/model-config`) return where an `api_key` profile's key is stored (`secret_ref`), so the harness reads the key by reference with its own cloud identity instead of receiving it in the listing. `fixtures/kei/KEI_PROXY_SHA256` carries the verified kei-proxy 0.13.0 Linux x86_64, Linux arm64, macOS arm64 and macOS x86_64 checksums.

### Security

- TypeScript `KeiProxyEvaluator` no longer lets tool-call arguments choose the authorization action: `args.action` is ignored. The new `registry` option (`ToolRegistry` implements it through its new `registeredAction(name)`) authorizes by tool name: the action is the registered `operation_class`, the resource is the tool name rather than a path or repo from the arguments, and a tool that is not registered is denied with `reason_code` `tool_not_registered` without calling kei-proxy. Without a registry the action is `defaultAction` (default `execute`). `defaultAction` and the argument-derived resource are deprecated: pass a `registry`. See `docs/kei-proxy-evaluator-parity.md` "Action and resource". Python, Go and Rust are unchanged for now.

### Fixed

- Go: the OpenAI-compatible backend no longer sends max_tokens: 0 when no limit is set. Previously the field was always included, and vLLM rejects it with HTTP 400 (`max_tokens must be at least 1, got 0`); it is now omitted when `Request.MaxTokens` is 0 and sent as-is when a limit is configured. Found by the Playground builder paste test.
- The operation runners no longer return an unconfirmed write as a result. When a write operation declares `result_required` (for example `linear.issues.create` requires `success`, `issue.id` and `issue.identifier`) and the provider answers 2xx without one of those fields, the runner raises a typed contract violation with the same shape in every language: Python `OperationContractViolationError`, TypeScript `OperationContractViolation`, Go `*operations.OperationContractViolationError` (also `errors.Is(err, operations.ErrContractViolation)`). Each carries `kind` `contract_violation`, the operation id and the HTTP status, never the response body or a credential; the audit record is `allow` / `error`. Before this, Python and TypeScript raised a generic "Operation execution failed" error and Go wrapped the provider error. The connector contracts pin moves to 0.21.1 (Python, TypeScript and Go), the release that adds the response check.
- Python: `KeiProxySocketAuthorizeClient` now satisfies the `OperationSocketClient` protocol under mypy strict (checked with mypy 2.4.1), so a harness passes it to `OperationRunner` directly without an adapter. The protocol now requires `tool` on `authorize` and `resource` on `release_credential`, as the client does; the runner always sends both. A fake written against the old protocol, with defaults for those arguments, still satisfies it. Type-level tests cover the same pairing in TypeScript and Go.

## [0.19.0] - 2026-11-29

### Added

- Platform-delivered connector config for the operation runners. The socket client reads `GET /v1/agent-config` (kei-proxy 0.12.2 or later) in every language: Python `agent_config()`, TypeScript `agentConfig()`, Go `AgentConfig(ctx)`, Rust `agent_config()`; metadata only, credential and secret-reference fields removed. `connector_config(client, bindings)` (Python), `connectorConfig(client, bindings)` (TypeScript) and `operations.ConnectorConfigs(ctx, client, tools)` (Go) build the runner's config from it, keyed by the bound tool: the connection name and base URL come from the platform, the kind and header from the contracts `Connection` of that name, and the harness names no connector ID. When kei-proxy cannot answer (404 from an older daemon, 503 `agent_config_unavailable`, unreachable, malformed) they fail closed with a typed `connectors_unavailable` error. New shared socket parity cases in `testing/contracts/runtime-socket/client-cases.json`.
- Credential release without a connector for a registered connector_binding tool: the socket clients omit the `connector` object when the connector ID and capability are both empty and the tool and its `tool_args` are set (kei-proxy 0.12.0 derives the connector from the tool binding). The runners release this way for a platform-built entry (Python/TypeScript: an empty `connector_id`; Go: `ConnectorConfig.DeriveConnector`). An explicit connector entry keeps working unchanged, and the runners also look an entry up by tool name before the contract connector prefix.
- `KEI_PROXY_VERSION` is v0.12.2. Platform-delivered connector config needs kei-proxy 0.12.2 or later, the first release whose `GET /v1/agent-config` returns each connector's connection and base URL (do not use 0.12.1, which shipped without them). `fixtures/kei/KEI_PROXY_SHA256` carries the verified kei-proxy 0.12.2 and 0.12.0 Linux x86_64 checksums.
- GPT-OSS Harmony format for raw `/v1/completions` in Python, Go, TypeScript and Rust, opt-in: `get_formatter` and the executor dispatchers do not select it, so GPT-OSS ids keep the OpenAI formatter for chat completions. `HarmonyFormatter` (family `gpt-oss`) renders tool definitions as the developer message's TypeScript-style `functions` namespace, parses calls addressed `to=functions.NAME` on the commentary channel (the recipient after the role or after the channel, with or without `<|constrain|>json`, ending at `<|call|>` or at the end of the text when the server strips the stop sequence), and renders results as a `functions.NAME` tool message. Calls whose arguments are not a JSON object are left out and reported by `validate_format`. A prompt renderer (`render_harmony_prompt` / `RenderHarmonyPrompt` / `renderHarmonyPrompt` / `render_harmony_prompt`) renders a whole conversation with the system message (reasoning effort, valid channels), the developer message and the messages on their channels, and drops finished analysis the way the reference renderer does. `parse_harmony_completion` (and its counterparts) returns the messages, the analysis channel as `reasoning`, the final channel as `content`, and the tool calls. `HARMONY_STOP_TOKENS` lists the stop sequences. The rendering matches openai/harmony byte for byte; the new shared fixture `fixtures/toolformat/harmony-cases.json` replays its test-data and the Agentware course sample. Object properties render in schema order in every port; in Go the order comes from a tool's schema JSON text through the new `toolformat.OrderedSchemaTool` interface, and a schema that exists only as a map renders required properties first, then the rest by name.

### Changed

- The OpenAI formatter is now named `OpenAIFormatter` in Go, Python and TypeScript, matching Rust. `get_formatter` / `GetFormatter` / `getFormatter` return it for GPT, o1 and o3 model ids. The old, misspelled `OpenAIFOrmatter` still works as an alias of the same class or type, so existing imports and `isinstance` / `instanceof` / type-assertion checks keep passing.

### Deprecated

- `OpenAIFOrmatter` (Go type alias with a `Deprecated:` comment, Python name that emits a `DeprecationWarning` when accessed or imported, TypeScript `@deprecated` export). Use `OpenAIFormatter`; the alias will be removed in a future release.

### Fixed

- MiniMax M2 and M3 tool calls are rendered and parsed in the format the official MiniMax chat templates and vLLM's parsers use, in all four languages. Python and TypeScript gain a `MiniMaxFormatter` (they used `GenericFormatter` before). The Go and Rust `MiniMaxFormatter` are replaced. The selector in every port now routes `minimax-m2*` ids to the M2 version and `minimax-m3*` ids to the M3 version (case-insensitive); other MiniMax ids still fall through to `GenericFormatter`. The version (Python `version="m3"`, Go `Version: MiniMaxM3`, TypeScript `{ version: "m3" }`, Rust `MiniMaxVersion::M3`; default M2) only picks the tool-definition prompt. Parsing accepts both the M2 parameter tags and the M3 namespaced, nested elements, and argument values arrive as strings, as from vLLM without a request schema. A tool result is the result text in a `response` block, following the shared serialization rule; a failure is `{"error": ...}`. **Breaking for Go and Rust:** the old patterns (`function_call: name(args)`, a `tool_call` block with `tool_name` and `parameters` children, a bare JSON array of calls) are no longer parsed, because no MiniMax version emits them. The old result shape that carried the tool name is gone too. MiniMax M2 opens its think block in the prompt, so use the `implicit_open` reasoning option with it (see `docs/model-format-reference.md`). New shared fixture `fixtures/toolformat/minimax-cases.json`, replayed by all four ports; its `m3_format_definitions` section is checked by each port's MiniMax unit tests.

## [0.18.1] - 2026-11-26

### Changed

- The Python and TypeScript `InferenceExecutor` now send each tool message as the configured formatter's `format_tool_result` / `formatToolResult` output, passing the tool call id, as the Go and Rust executors already do. The tool message content changes from `Tool <name> result: <value>` to the formatter's shape (for example a Qwen `tool_response` block, an Anthropic `tool_result` block with `tool_use_id`, or `Error: <message>` for a generic failure). The formatter field is now optional: with none configured (Python `formatter=None`, TypeScript `formatter` omitted) the executor keeps the old plain text. The TypeScript `AgentLoop` gains the same optional `formatter`; when set, an executed tool's result, failure or policy denial goes through it, and without it the tool messages are unchanged. A Python formatter that `InferenceExecutor` calls must accept the `call_id` argument added in 0.18.0.

### Fixed

- Tool results serialize the same way in every formatter and every port. A string result is sent verbatim; a dict/object, list, number or boolean is compact JSON in key insertion order; no data is the empty string; errors keep each family's own convention. Before this, the Python generic, OpenAI, DeepSeek, GLM and Anthropic formatters sent a dict or list result as a Python repr (`{'temp': 22}`) and a boolean as `True`, and the Qwen formatter JSON-quoted a string result (`"Sunny, 22°C"`, which double-encoded a Go or Rust `Output` that already held JSON) and sorted dict keys in Python and TypeScript. Qwen now sends the result text as is between the `tool_response` tags, as the official Qwen chat template does. New `format_result` cases in every shared toolformat fixture pin the rule in all four ports.
- The inference loop's step enforcer now blocks in Python, Go and TypeScript. A response that calls a tool whose prerequisite steps are not complete used to come back as a success with the blocked call in it (the step nudge was appended but the attempt still returned). Now the attempt fails like a validation failure: the error tracker records it under the blocked tool as a permission error (and the session is no longer reset), and the loop retries with the failed assistant turn followed by the step nudge, or raises the retries-exhausted error when no attempts remain.

## [0.18.0] - 2026-11-25

### Added

- An optional call id on the tool-result formatter in every language: Python `format_tool_result(name, result, call_id=None)`, Go `FormatToolResult(name, result, callID ...string)`, TypeScript `formatToolResult(name, result, callId?)`, and Rust `Formatter::format_tool_result_with_call_id(name, result, Option<&str>)` (a default method, so existing Rust implementations keep compiling). Only the Anthropic formatter uses it; the other families accept and ignore it. The Go and Rust inference executors now pass the id of the call they answer. Go code that implements `toolformat.ToolFormatter` itself must add the variadic parameter.
- OperationRunner in Python (`haikeilabs.agentware.operations`), Go (`kei/operations`) and TypeScript (`operations`): generated connector operations executed through kei-proxy. For one call the runner renders the operation's resource template from the generated op descriptor, asks the kei-proxy daemon for one decision on the tool call — the bare operation id (`github.pulls.list`) with the tool's arguments and context, so the daemon derives and decides the registered operation plan itself — and, on an explicit allow, releases the session credential for the bare operation id on the rendered resource before calling the generated operation with the released token. The runner sends the installed tool binding's `binding_version` on authorize (kei-proxy denies `binding_stale` on a mismatch, so the harness re-syncs the tool manifest), works against op grants that match with a trailing `.*` wildcard, and is fail-closed: anything that is not an explicit allow denies before any provider request, and errors carry reason codes only — never a credential or a provider payload.
- LangChain and Pydantic AI adapters (Python): `langchain_tool` builds a `langchain_core` BaseTool over the runner (args schema derived from the generated request message, every invocation authorized and audited in the caller's context, denies surface as `ToolException` with the reason code) and `register_pydantic_ai_tool` registers a plain tool on a pydantic_ai agent. New `langchain` / `pydantic-ai` extras; framework imports are lazy so each adapter stays usable without the other.
- The SDKs now depend on the published connector-contracts packages instead of vendoring generated code: `@haikeilabs/connector-contracts` (TypeScript), `haikeilabs-connector-contracts` (Python) and `github.com/HaikeiLabs/kei-connector-contracts/gen/go` (Go) supply the op descriptors, connection types and tool-manifest options the runners consume.
- Snowflake key-pair JWT helper for harness-side Snowflake SQL API auth, in Go (`connectors/snowflake`: `JWT`, `PublicKeyFingerprint`, `NormalizeAccountIdentifier`), Python (`haikeilabs.agentware.connectors.snowflake`, needs the new `snowflake` extra for `cryptography`) and TypeScript (`snowflakeJwt`, `snowflakePublicKeyFingerprint`, `normalizeSnowflakeAccountIdentifier`). The harness passes the private key PEM that the runtime releases; the helper mints an RS256 token with `exp` capped at one hour. It makes no network calls and refuses encrypted PEMs. The shared fixture `fixtures/snowflake/cases.v1.json` is replayed by all three languages.
- Shared reasoning-tag constants in Go (`reasoning.ThinkOpen` … `reasoning.TagPairs()`), Python (`haikeilabs.agentware.reasoning`: `THINK_OPEN` … `REASONING_TAG_PAIRS`), TypeScript (`THINK_OPEN` … `REASONING_TAG_PAIRS`) and Rust (`reasoning::THINK_OPEN` … `reasoning::REASONING_TAG_PAIRS`): open/close pairs for think, thinking and bracket THINK, each built from parts so no source file types a reasoning tag literally.
- The `mm:think` reasoning-tag pair (MiniMax M3 emits it inline in content) joins the shared constants in all four ports: Go `reasoning.MMThinkOpen`/`MMThinkClose`, Python `MMTHINK_OPEN`/`MMTHINK_CLOSE`, TypeScript `MMTHINK_OPEN`/`MMTHINK_CLOSE`, Rust `reasoning::MMTHINK_OPEN`/`reasoning::MMTHINK_CLOSE`. `TagPairs()`/`REASONING_TAG_PAIRS` now carry four pairs in the fixed order think, mm:think, thinking, bracket THINK, and the guardrails response validator strips the new pair as well (it builds from the same constants). New shared fixture `fixtures/reasoning/minimax-cases.json`, replayed by all four ports; its examples carry an optional per-example `options` field (today the only key is `implicit_open`).
- Opt-in close-tag-only reasoning (`implicit_open`; Go `Options{ImplicitOpen}`, Python `ReasoningOptions.implicit_open`, TypeScript `implicitOpen`, Rust `implicit_open`; default false): MiniMax M2 emits the closing tag without the opening one, and by default a stray close tag stays a fail-closed error. With the option on, everything before a leading think or mm:think close tag counts as reasoning; only those two closes may open implicitly, and only once per output — every other close tag (e.g. thinking) and a second stray close remains unbalanced and fails closed.

### Fixed

- Qwen tool formatting now uses Hermes JSON tool definitions and calls in all four languages. Tool results use a JSON value in a tool response block without the tool name. Legacy nested tool-tag parsing is deprecated and will be removed two minor releases after the release that introduces this change.
- Anthropic tool formatting now uses the Anthropic shapes in all four languages. Tool definitions are `{name, description, input_schema}` (they were OpenAI-style `{type: "function", function: {..., parameters}}`). `parse_tool_calls` reads `tool_use` blocks (one block or a content array) and keeps each block's `id` as the call id; malformed blocks are never returned as calls, and the `<function_calls><invoke>` form is still parsed when the response holds no `tool_use` block. Tool results are `tool_result` blocks with `tool_use_id`, `content` and, on failure, `is_error: true` (they were `<function_results>` XML with an `Error:` prefix). Without a call id, the result carries `tool_name` instead of `tool_use_id`. Validation checks `tool_use` blocks for an id, a name, an object input and duplicate ids.

- On a validation retry, the inference loop in Python, Go and TypeScript now appends the failed assistant turn before the retry nudge, so the next request ends with a user message. Current Claude models reject a request that ends with an assistant turn (they do not support assistant-message prefill), and a model otherwise reads the correction before the answer it corrects. The failed turn is kept only when it has presentable content; its tool calls are dropped (unanswered tool calls are rejected by the native APIs) and the nudge names the failed call instead. An empty or whitespace-only failed turn is skipped entirely.

- Pass TypeScript tool definitions to synchronous inference backends on every attempt.
- Tool input schemas are read one way in Python: the new public helper `haikeilabs.agentware.tools.schema_of(tool)` returns a tool's JSON schema whether it is declared as a dict attribute (`parameters` or `input_schema`, including a property) or a zero-argument method. `DefaultPromptGenerator.generate_tool_schemas`, `ToolRegistry.schemas` and the executor's tool mapping use it, so a method-style schema no longer crashes prompt generation with "Object of type method is not JSON serializable", an attribute-style schema is no longer rejected by `ToolRegistry.schemas` or silently replaced with an empty object in native tool calls, and the tool formatters now share the same lookup instead of a private copy. When a tool declares both `parameters` and `input_schema`, `parameters` wins, matching the formatters.
- The operation runner (Go `kei/operations`, Python `haikeilabs.agentware.operations`) now authorizes a connector_binding tool the way kei-proxy (proxy-v0.11.0 and later) decides it. Authorize sends the tool name and the tool call's `tool_args`/`tool_context`, and no `connector:<op>` action. The credential release capability is the bare operation id (`github.pulls.list`) and carries the same tool arguments. Before this fix, every planned call was denied `preflight_required` at authorize and `operation_plan_invalid` at release. Additive API: Python `OperationRunner.run(..., tool_args=, tool_context=)`; Go `Run(..., WithToolCall(tool, args, context))` and `ConnectorConfig.InstalledConnectorID`, the installed connector's bundle id for the release. Go now also sends the tool name on authorize and release. `fixtures/kei/fake-control-plane.py` gains an opt-in `operation-plan` bundle and the identity-mode credential route for end-to-end tests against a real `kei-proxy serve`.
- The reasoning adapter, in every language, now recognizes the plain think tag pair that Qwen3, QwQ and GLM emit when served without a reasoning parser; it previously handled only the thinking and bracket THINK pairs. The guardrails response validator now strips all three pairs too (it missed the thinking pair), across newlines (multi-line blocks were left in place), and the Rust validator's think pattern no longer has a stray newline that kept it from matching. Both paths use the shared constants. New shared fixtures: plain think cases in `fixtures/reasoning/{qwen,glm}-cases.json` and `fixtures/reasoning/validator-rescue.v1.json`.

## [0.17.0] - 2026-11-09

### Added

- Anthropic native Messages tool-use and tool-result formatting with signed and redacted thinking preservation in TypeScript, Python, Go and Rust.
- Gemini 3 thought signatures: OpenAI-compatible backends round-trip per-tool-call provider extras (extra_content) in TS, Python, Go and Rust.
- Eval runner expectations in TypeScript, Python, Go and Rust: `expect` (`"call"` | `"no_call"`), partial `expectedArgs`, `repeats` and `minPassRate`, with `passes`/`repeats` on each result, a model seam for offline runs, and the shared fixture `fixtures/evals/expectations` replayed by every language. Rust gains an `evals` module. Existing cases and reports are unchanged.

## [0.16.0] - 2026-11-08

### Added

- **Rust:** the runtime socket client reaches parity with Go, Python and
  TypeScript: `list_models`, `model_config` and `list_model_profiles` (with
  `agent_id`/`profile_id` selectors and secret-field stripping),
  `chat_completion`, `stream_chat_completion` and `release_credential`. The
  crate is now `haikeilabs-agentware` (import `haikeilabs_agentware`) at the
  shared version, checked by `make version-check`.
- **Contracts:** shared runtime-socket cases for model config, model
  profiles and credential release, replayed by Go, TypeScript and Rust.
- **Python:** a replay of every shared runtime-socket fixture (constants,
  client cases and tool-sync cases), so all four SDKs now run the same
  contract.

- **Rust:** toolformat for qwen, llama, minimax, mistral and nemotron, so every
  tool-call family now has Rust, Go, Python and TypeScript implementations and
  `fixtures/EXCLUSIONS.md` has no Rust rows (#282).
- **Rust:** the `kei-proxy authorize` CLI fallback (`evaluator::CliClient`),
  the socket-or-CLI selector (`evaluator::select_authorization_client`) and
  the shared authorize-cases replay
  (`rust/agentware-kei/tests/authorize_cases.rs`), reaching Go, Python and
  TypeScript evaluator parity.

### Fixed

- **Python:** the parsers now fail closed in four cases where they previously
  accepted bad input, matching Go: the generic formatter rejects an empty tool
  name and arguments that are not an object, the anthropic formatter rejects
  `<invoke tool="">`, and reasoning `strip()` raises `MalformedJSONError`
  rather than `UnicodeDecodeError` for undecodable bytes (#288).
- **Rust:** `tool_args_digest` now sorts object keys at every depth like Go,
  so digests match across SDKs.
- **Rust:** the evaluator follows Go's decision mapping: enrollment and
  connect are carried only as JSON objects, only on deny and
  enrollment_required.

### Tests

- **Python:** Hypothesis property tests for the tool-call, manifest-v3 and
  reasoning parsers, with a nightly high-count job (#288).

## [0.15.0] - 2026-10-30

### Added

- **Python:** exact connector-target authorization for Unix-socket requests and named-session credential release.
- **Python:** load and validate `kei.tool-manifest/v3` into ToolSpecs (#270).
- **Python, TypeScript:** reasoning adapters accept OpenAI Responses and Anthropic content parts (#275, #276).

## [0.14.0] - 2026-10-29

### Added

- **Go, TypeScript:** load and validate `kei.tool-manifest/v3` files into
  ToolSpecs (`LoadManifestV3`/`ParseManifestV3`,
  `loadManifestV3`/`parseManifestV3`), with toolsync entry points that register
  typed specs or a manifest file (#263, #264).
- Shared `kei.tool-manifest/v3` loader fixtures (#260).
- Verified GLM-5.3-Flash tool-call and reasoning fixtures (#259).

### Fixed

- **Go:** `GenericFormatter` and the nemotron formatter decode string-encoded
  tool-call arguments, as GLM-5.3 emits them (#266).

### Documentation

- Add `docs/audit-visibility.md`: how governed tool calls become visible in
  Kei (#261).

### CI

- Add the tier-1 fixture conformance matrix and the `fixtures/EXCLUSIONS.md`
  equal-coverage gate (#267).
- Move the eval gate from deepseek-v4-flash to glm-5.3-flash (HAI-896) (#257).
- Bump vulnerable npm dependencies, including deepmerge (#256, #258).

### Not yet in this release

- **Python:** the `kei.tool-manifest/v3` loader is in progress.
- **Rust:** the toolformat and manifest loader are in progress.

## [0.13.0] - 2026-10-26

### Breaking

- **Go, Python, TypeScript:** remove the `ManifestV1`/`ManifestV2`/`ManifestV4`
  selections (Go) and `version=1/2/4` export paths in `export_kei_tool_manifest`
  and `exportKeiToolManifest`; `ExportKeiToolManifest`, `export_kei_tool_manifest`,
  and `exportKeiToolManifest` now export v3 by default. Remove v2 linter support.
  Use v3 (HAI-727, HAI-875).

## [0.12.0] - 2026-10-22

### Added

- **Go, Python, TypeScript:** release a session credential through the
  kei-proxy Unix socket after an allow decision.
- **Python:** rescue Qwen XML tool calls in the response validator.
- **Go:** minimal harness example demonstrates a governed deny and verifies
  the denied handler does not run.

### Documentation

- Add a cold-start dry-run runbook and fill runtime setup gaps in the
  getting-started guides.
- Explain deny hints and policy bundle refresh after tool registration.
- Link the README's governed harness guides to the Agentware docs site.
- Correct ToolSpec examples to use a valid tool manifest source.

## [0.11.0] - 2026-10-19

### Breaking

- **Go, Python:** Removed the local middleware policy engines, including
  Python `Policy`, `Rule`, and `SimplePolicyEvaluator` and the Go middleware
  policy engine (#220). Only the `PolicyEvaluator` interface remains; callers
  provide their own evaluator.

### Added

- **Go, Python, TypeScript:** ToolSpec, where one object feeds the per-model
  toolformat formatters and runtime registration.
- **Go, Python, TypeScript:** registrars that post a
  `kei.tool-manifest/v3` manifest to `/v1/tools:register`.
- Shared ToolSpec fixture and fake-socket route for `/v1/tools:register`.

## [0.10.0] - 2026-10-17

### Breaking

- **Go:** module path changed to
  `github.com/haikeilabs/agentware/go`, so
  replace `github.com/soypete/pedro-agentware/go` in imports and `go.mod`.
- **Go, Python, TypeScript:** removed caller-provided `agent_id` / `AgentID` /
  `agentId` from Kei authorize request types and client APIs. The runtime token
  supplies authorization identity.

### Added

- **TypeScript:** asynchronous `AuditedToolClient` and
  `CallerContext.delegate()`.
- **Go, Python, TypeScript:** Unix socket clients for `kei-proxy serve` and
  minimal harness examples for each language.
- Surface deny `reason_code` and `hint` in authorization decisions.
- Guardrails facades in Go, Python, and TypeScript.
- Getting-started guides and a runtime setup runbook.
- Shared release versioning for npm, PyPI, and Go, driven by the
  `agentware-v<VERSION>` release tag.

### Documentation

- README install instructions use the published npm, PyPI, and Go packages and
  list the minimum kei-proxy and kei-cli versions for each SDK release.

## [0.9.0] - 2026-10-09

### Added

- **Go, Python, TypeScript:** v4 tool manifest plan exporters, including a
  shared fixture and language-specific registry support (#169).

## [0.8.0] - 2026-10-09

### Added

- **TypeScript:** opt-in `KeiProxySocketAuthorizeClient` for the `kei-proxy
  serve` daemon socket (#172). `openSession({ source, externalId })` opens a
  named `kei.session/v2` session (identity is always explicit, never inferred
  from `userId`); `authorize(session, request)` calls `POST /v1/authorize`
  with `X-Kei-Session`. Sessions are cached per identity and reopened once on
  `session_not_found`. Missing identity, socket errors, timeouts, `401`, and
  malformed responses fail closed. The runtime token is read from
  `KEI_RUNTIME_TOKEN` and sent only in the `Authorization` header. The
  one-shot `KeiProxyAuthorizeClient` is unchanged.
- Explicit typed routes in tool registries; connector manifest routes require
  agent identity, and connector routes take precedence over local handlers
  (#168).
- Kei tool manifest v2 and linter (HAI-279, #165).
- Model format parity for OpenAI, Anthropic, Qwen, DeepSeek and GLM in
  `toolformat` (#166).

### Changed

- Python evals are the canonical EV-C1 table-test runner (#170); agent-evals
  pull request gate added to CI (#171).

## [0.6.0] - 2026-09-29

### Changed

- **Breaking:** Removed all legacy `KEI_HARNESS_TOKEN` / legacy bootstrap-token
  handling across all SDKs (HAI-236). The environment names `KEI_HARNESS_TOKEN`,
  `LEGACY_BOOTSTRAP_SECRET_NAME`, and related legacy env vars are no longer read
  or rejected. Use `KEI_RUNTIME_TOKEN` exclusively.

### Fixed

- RuntimeLink heartbeat watchdog: the TypeScript watchdog now respects the
  configured interval, timeout, and grace window, eliminating the
  `runtime_unresponsive` → `runtime_crashloop` crash loop against a 60s
  `kei-proxy` heartbeat interval. All SDKs pass `--interval`, `--timeout`, and
  `--parent-stdin` to `kei-proxy runtime heartbeat` child processes.
  Requires `kei-proxy` ≥ 0.1.12.

## [0.5.0] - 2026-09-28

### Changed

- **Breaking (TypeScript):** `KeiProxyEvaluator.evaluate` now returns
  `Promise<Decision>`, and `KeiProxyAuthorizeClient.authorize` spawns
  `kei-proxy` asynchronously. The synchronous `spawnSync` path is **removed**,
  not deprecated: it blocked the Node event loop for up to `timeoutMs` on
  every Kei-gated call. `KeiProxyEvaluator` therefore no longer implements the
  synchronous `PolicyEvaluator`; await `evaluate` before running the tool.
  `KeiProxyAuthorizationClient.authorize` may return a value or a promise.

### Security

- kei-proxy authorize clients (TypeScript, Python, Go) no longer pass `PATH`
  or `HOME` to the child. The executable is resolved to an absolute path in the
  parent; a bare name is looked up in the absolute entries of the parent
  `PATH`. `AUTHORIZE_CHILD_ENV_ALLOWLIST` / `AuthorizeChildEnvAllowlist` drop
  both names.
- The kei-proxy child runs in its own process group (TypeScript `detached`,
  Python `start_new_session`, Go `Setpgid`), and a timeout SIGKILLs the whole
  group so no grandchild outlives the call.
- Optional binary pin: TypeScript `expectedSha256`, Python `expected_sha256=`,
  Go `CLIClient.ExpectedSHA256`. Before every spawn the path must equal its
  realpath, is opened with `O_NOFOLLOW`, must be a regular file, and is
  re-hashed and compared in constant time; any drift denies with the new
  reason class `pin_mismatch` without spawning.
- `fixtures/kei/authorize-cases.v1.json`: `pin_mismatch` reason class,
  `executable_pin` contract, three pinned-executable cases, `group_killed`
  on the timeout case, and `PATH`/`HOME` moved from `child_env.allowlist` to
  `child_env.stripped`.

### Added

- **KeiProxyEvaluator** — ported to Python (`pedro_agentware.kei`), TypeScript
  (`@haikeilabs/agentware/kei`), and Go (`go/kei/`), with a shared
  `authorize-cases` fixture table (`testing/contracts/kei-proxy/authorize/`)
  that every language tests against (HAI-155). The evaluator fails closed on
  every path that is not an explicit `permit`/`allow`.
  - Python: `KeiProxyEvaluator` with subprocess `kei-proxy authorize` client;
    table-driven tests against the shared fixture set.
  - TypeScript: `KeiProxyEvaluator` with dedicated CLI client module; add
    delegation fields (`delegate()`, `DelegationDepth`, `ParentSpan`) to
    `CallerContext` and `enrollment` to `Decision`.
  - Go: `KeiProxyEvaluator`, `Enrollment` added to `middleware.Decision`;
    completes the Go parity table.
  - All three: enrollment payload on DENY so the harness can show remediation
    even when a call is blocked.
  - Shared fixtures include `testing/contracts/kei-proxy/authorize/cases.json`
    and a fake proxy response harness.

- RuntimeLink: `RuntimeIdentity` exposes the installation's assigned agents
  from the runtime `identity` event (HAI-172). New fields: TypeScript
  `defaultAgentId?: string` and `agents: AssignedAgent[]`; Python
  `default_agent_id: str | None` and `agents: tuple[AssignedAgent, ...]`; Go
  `DefaultAgentID string` and `Agents []AssignedAgent`. A harness reads its
  agent from `link.identity()` and needs only `KEI_RUNTIME_TOKEN` — no
  agent-ID env var.
  - Tolerant of older runtimes: missing `agent_id` / `agents` parse as no
    default and an empty list.
  - Malformed `agent_id`, a non-list `agents`, or malformed entries are dropped
    and counted in `consecutive_fails` like other dropped child lines; the
    identity itself is still accepted.
  - When `agent_id` is absent, the first `is_default` entry supplies the
    default.
  - Parsers report the drop count: TypeScript `ChildEvent.droppedAgents`, Go
    `ChildEvent.DroppedAgents`, Python `parse_child_line_counted()`.
  - Shared contract fixture `testing/contracts/runtime-link/wire/child-events.json`
    gains agent cases; existing identity expectations now include
    `agent_id: ""` and `agents: []`.

## [0.4.0] - 2026-09-26

## [0.7.0] - 2026-09-30

### Added

- **Kei tool manifest export (HAI-271):** New `KeiScope` and `GovernedTool`
  types and `ExportKeiToolManifest` / `export_kei_tool_manifest` /
  `exportKeiToolManifest` in Go (`go/tools/tool.go`, `go/tools/registry.go`),
  Python (`pedro_agentware.tools/tool.py`, `pedro_agentware.tools/registry.py`),
  and TypeScript (`src/tools/tool.ts`, `src/tools/registry.ts`). Produces a
  structured manifest mapping tool definitions to their required scopes and
  connectors for Kei registration. Includes the shared manifest fixture and design doc
  `docs/kei-tool-manifest.md`.

- **`connect` field on `Decision` (HAI-266):** All SDKs now carry an opaque
  `connect` block from `kei-proxy` on `deny` and `enrollment_required`
  decisions, mirroring `enrollment`. The payload (url, provider,
  connector_id, expires_at, reason) is a one-time claim link — surface it to
  the user, never log it. `KeiProxyEvaluator` passes the field through in all
  three languages.

### Changed

- **Breaking:** Removed `approval_id` from the delegation envelope. The
  per-call approval field is no longer part of the delegation contract.
  The Kei call-approval protocol no longer exists — approvals grant access and
  are not per-call signals. The field is dropped from delegation-envelope
  fixtures (`fixtures/kei/delegation-envelope-v1.json`) and delegation-boundary
  tests in Go, Python, and TypeScript. Proxy boundary docs updated to describe
  the proxy as an authorization/execution boundary without the per-call
  approval concept.

### Documentation

- New `docs/fail-closed-design.md` covering the `KeiProxyEvaluator` decision
  table, `KEI_PROXY_DISABLED` (fail-closed — never an allow switch), the
  governed vs non-governed tool call distinction, and test injection patterns
  for all three language ports.

### Chores

- `typescript/`: untrack `node_modules/` from git, switch CI to `npm ci`.
