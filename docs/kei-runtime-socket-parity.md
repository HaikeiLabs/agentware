# kei-proxy runtime socket client: SDK parity

The `kei-proxy serve` daemon listens on a Unix socket. Each SDK ships the
same client for it, plus the tool-manifest sync a harness runs before it
serves. All four replay the shared cases in
[`testing/contracts/runtime-socket`](../testing/contracts/runtime-socket/README.md),
so the request and response shapes, error classes and fail-closed rules
cannot drift apart.

| | Python (`haikeilabs.agentware.kei`) | TypeScript (`@haikeilabs/agentware`) | Go (`kei/runtimesocket`, `kei/toolsync`) | Rust (`haikeilabs_agentware::runtimesocket`) |
| --- | --- | --- | --- | --- |
| Client | `KeiProxySocketAuthorizeClient(socket_path=, timeout=, model_timeout=, env=)` | `new KeiProxySocketAuthorizeClient({ socketPath, timeoutMs, modelTimeoutMs, env })` | `&runtimesocket.Client{SocketPath, Timeout, ModelTimeout, Env}` | `runtimesocket::Client::new(socket_path)` (fields `timeout`, `model_timeout`, `env`, `caller_timeout`) |
| Identity / session | `KeiProxySocketIdentity(source, external_id)`, `KeiProxySocketSession` | `{ source, externalId }`, `KeiProxySocketSession` | `runtimesocket.Identity{Source, ExternalID}`, `runtimesocket.Session` | `runtimesocket::Identity { source, external_id }`, `runtimesocket::Session` |
| Service-principal identity | `KeiProxyServicePrincipalIdentity(name= \| id=)`; env `KEI_SERVICE_PRINCIPAL_NAME` / `_ID` | not yet | `runtimesocket.ServicePrincipalIdentity{Name, ID}`; env `KEI_SERVICE_PRINCIPAL_NAME` / `_ID` | not yet |
| `PUT /v1/session` | `await open_session(identity)` | `await openSession(identity)` | `OpenSession(ctx, identity)` | `open_session(identity)` |
| `DELETE /v1/session` | `await close_session(session)` | `await closeSession(session)` | `CloseSession(ctx, session)` | `close_session(&session)` |
| Drop cached session | `forget_session(identity)` | `forgetSession(identity)` | `ForgetSession(identity)` | `forget_session(&identity)` |
| Spawned harness env (`GET /v1/session`) | `await spawn_env(session, caller, base=None)` | `await spawnEnv(session, caller, base?)` | `SpawnEnv(ctx, session, caller, base)` | not yet |
| `POST /v1/authorize` | `await authorize(session, tool=, action=, ...)` | `await authorize(session, { tool, action, ... })` | `Authorize(ctx, session, evaluator.AuthorizeRequest{...})` | `authorize(&session, &fields)` |
| `POST /v1/credentials:release` | `await release_credential(session, connector_id=, capability=, resource=, ...)` | `await releaseCredential(session, { connectorId, capability, resource, ... })` | `ReleaseCredential(ctx, session, ReleaseRequest{...})` | `release_credential(&session, &ReleaseRequest { .. })` |
| `GET /v1/agent-config` (kei-proxy 0.12.0+) | `await agent_config()` | `await agentConfig()` | `AgentConfig(ctx)` (`*runtimesocket.AgentConfig`) | `agent_config()` |
| `GET /v1/model-config` | `await model_config(agent_id=None, profile_id=None)` | `await modelConfig(agentId?, profileId?)` | `ModelConfig(ctx, agentID, profileID)` | `model_config(agent_id, profile_id)` |
| `GET /v1/model-profiles` | `await list_model_profiles(agent_id=None)` | `await listModelProfiles(agentId?)` | `ListModelProfiles(ctx, agentID)` | `list_model_profiles(agent_id)` |
| `GET /v1/models` | `await list_models(agent_id=None, profile_id=None)` | `await listModels(agentId?, profileId?)` | `ListModels(ctx, agentID, profileID)` | `list_models(agent_id, profile_id)` |
| `POST /v1/chat/completions` | `await chat_completion(session, payload)` | `await chatCompletion(session, payload)` | `ChatCompletion(ctx, session, payload)` | `chat_completion(&session, &payload)` |
| Streamed chat (SSE `data:` lines) | `async for line in stream_chat_completion(session, payload)` | `for await (const line of streamChatCompletion(session, payload))` | `StreamChatCompletion(ctx, session, payload, func(line string) error)` | `stream_chat_completion(&session, &payload, callback)` |
| `GET /v1/policy-bundle/status` | `await policy_bundle_status()` | `await policyBundleStatus()` | `PolicyBundleStatus(ctx)` | `policy_bundle_status()` |
| Refusal error | `KeiProxySocketError` (`reason_class`, `code`) ⊂ `KeiProxyAuthorizeError` | `KeiProxySocketError` (`reasonClass`, `code`) ⊂ `KeiProxyAuthorizeError` | `*runtimesocket.Error` (`Class`, `Code`), unwraps to `*evaluator.AuthorizeError` | `runtimesocket::SocketError` (`kind`, `code`) |
| Evaluator adapter | `KeiProxySocketAuthorizationClient(source, client, service_principal=)` | `new KeiProxySocketAuthorizationClient(source, client)` | `&runtimesocket.AuthorizationClient{Source, Socket}` or `{ServicePrincipal, Socket}` | `KeiProxyEvaluator::new(runtimesocket::Client)` / `with_client(evaluator::SocketAuthorizationClient { source, socket })` |
| Socket or CLI selector | `select_authorization_client(source, socket_path=, env=, ...)` | `selectAuthorizationClient(source, { socketPath, env, ... })` | `runtimesocket.SelectAuthorizationClient(source, runtimesocket.SelectOptions{...})` | `evaluator::select_authorization_client(source, &evaluator::SelectOptions { .. })` |
| CLI fallback | `KeiProxyAuthorizeClient` | `KeiProxyAuthorizeClient` | `evaluator.CLIClient` | `evaluator::CliClient` |
| Tool sync config | `ToolManifestSyncConfig.from_env(env)` | `ToolManifestSyncConfig.fromEnv(env)` | `toolsync.ConfigFromEnv(env)` | `toolsync::Config::from_env(env)` |
| Tool sync | `sync_tool_manifest(manifest, config, expect_tools=)` (v4, or the deprecated v3, by the document's `schema`; v4 acknowledged by response headers) | `await syncToolManifest(manifest, config, { expectTools })` (same) | `toolsync.Sync(ctx, manifest, cfg, expectTools)` / `toolsync.SyncDocument(...)` (same) | `toolsync::sync(manifest, config, expect_tools)` (v4 only) |
| Tool sync error | `ToolManifestSyncError` | `ToolManifestSyncError` | wraps `toolsync.ErrSyncFailed` (+ `ErrEmptyManifest`, `ErrInvalidManifest`, `ErrInvalidConfig`) | `toolsync::SyncError` |

## The shared contract

- **Socket path.** The explicit path, else `KEI_RUNTIME_SOCKET_PATH`, else
  `/run/kei-proxy/runtime.sock` (the `kei-proxy serve` default). The
  selectors use the socket only when a path is configured explicitly (the
  argument or `KEI_RUNTIME_SOCKET_PATH`). Otherwise they return the
  `kei-proxy authorize` subprocess client. A configured socket that is down
  is a refusal, never a silent fall back. A service principal (the argument,
  or `KEI_SERVICE_PRINCIPAL_NAME` / `_ID` in the environment) always uses the
  socket: it has no subprocess path, so a missing socket is a configuration
  error, not a refusal (`ErrNoSocket` in Go, `ValueError` in Python).
- **Sessions.** `kei.session/v2`, one cached per `(source, external_id)`, and
  one per service principal (by name or id). A service-principal session sends
  only `service_principal_name` or `service_principal_id`; it has no user,
  source or external id, and a call with no user still runs, as the principal.
  Requests in a session carry `X-Kei-Session` and never name the subject. A
  `session_not_found` answer (a 404 error code, or an authorize deny with
  that `reason_code`) reopens the session once. A second miss fails closed.
- **Agent runs.** `authorize` and `release_credential` send the caller's agent
  run as `trace` (`agent_run_id`, `parent_agent_run_id`, `linkage`) only when
  the session response listed `trace_v1` in `features`. An older kei-proxy
  refuses the field, so without the feature the call goes ahead without it. If
  a request that carried `trace` is answered `invalid_request`, the client
  reopens the session once and rebuilds the request for the new session, which
  covers a proxy rollback. A malformed run still fails closed. Rust has no
  agent run IDs yet and never sends `trace`.
- **Spawned harness environment.** `spawn_env` returns the environment to
  start a spawned harness with; it never starts a process and never calls
  `delegate()`. It asks the daemon where the session's trace position is
  (`GET /v1/session`), removes `KEI_SESSION_ID` and every inherited
  `KEI_PARENT_*` variable from the base (a missing base means the process
  environment), and adds `KEI_PARENT_INSTALLATION_ID`,
  `KEI_PARENT_TRACE_SESSION_ID`, and `KEI_PARENT_AGENT_RUN_ID` when — and only
  when — the daemon returned a trace position. Without one it adds nothing and
  still strips the stale values, and the caller needs no run id. The caller's
  own `agent_run_id` is handed on unchanged; the child's run is minted by
  kei-proxy when the child harness authorizes its first call. An expired
  session is reopened once, as authorize does; a second miss, a malformed
  session answer, or a trace position missing either field fails closed.
  A caller without a run id while the daemon returned a trace position is
  refused: kei-proxy ignores a partial parent set, so an environment that
  looks parented but is not is never returned. Only the three SDKs with the
  client replay these cases; Rust skips them.
- **Model profile selection.** `agent_id` and `profile_id` are query parameters on
  `GET /v1/model-config`, `/v1/model-profiles`, and `/v1/models`. The chat
  completion selector, when used, is supplied in the JSON request fields
  `agent_id` and `profile_id`; all four SDKs otherwise preserve caller payloads.
  Omitting `profile_id` selects the chosen agent's default. The profile-list
  response is `{"model_profiles": [...]}`. SDK model-config/list methods remove
  credential, API-key, and secret-reference fields before returning data; they
  never surface API keys.
- **Agent config.** `GET /v1/agent-config` (kei-proxy 0.12.0 or later,
  token-authenticated, Unix socket only) returns `kei.agent-config/v1`: the
  agent's assigned `model_profile` and the `connectors` bound to it, each with
  its connector_binding `tools` (`tool`, plan `operations`, `binding_version`,
  `resource_template`) and, when the platform projects them, `connection` and
  `base_url`. A wrong schema or a missing `connectors` list is
  `malformed_response`; credential and secret-reference fields are removed. An
  older daemon answers 404 and one without a fresh v2 bundle 503
  (`agent_config_unavailable`), both `proxy_error`. The operation runners'
  builders (`connector_config` / `connectorConfig` / `operations.ConnectorConfigs`)
  turn either into a typed `connectors_unavailable` refusal.
- **Connector target on authorize.** For a harness-executed tool, authorize may
  name the exact target: connector ID, capability and a non-empty resource. The
  operation runners send the same target on authorize and on release when the
  call has no tool arguments. With tool arguments they send none, because
  kei-proxy derives the connector from the registered plan and refuses one in
  the request.
- **Credential release without a connector.** For a registered
  connector_binding tool the release may omit `connector`: leave the connector
  ID and capability empty and send the tool with its `tool_args`, and
  kei-proxy 0.12.0 or later derives both from the tool's binding and plan. The
  connector ID and capability are given together or not at all, and a release
  without them needs the tool and its arguments; anything else is a caller
  error raised before any request.
- **Fail closed.** These all raise the socket error, so `KeiProxyEvaluator`
  denies with the matching reason:

  | Failure | Reason class |
  | --- | --- |
  | An unreachable daemon | `proxy_unavailable` |
  | A timeout | `proxy_timeout` |
  | A non-2xx answer | `proxy_error`, carrying the daemon's `code` |
  | A body that is not a JSON object, or the wrong schema | `malformed_response` |
  | No `KEI_RUNTIME_TOKEN` | `missing_token` |

  Only an explicit `permit`/`allow` is an allow. A deny is returned, not
  raised.
- **Token.** `KEI_RUNTIME_TOKEN` is read per request and sent only as
  `Authorization: Bearer`. It never appears in a log line, an error, a repr,
  `JSON.stringify`/`util.inspect`, or `String()`. Errors carry the daemon's
  error code, never its message or a body.
- **Ambient proxies never reroute socket requests.** Tool sync, which goes to
  the control plane over HTTP(S), routes through `KEI_PROXY_EGRESS_PROXY`
  unless `KEI_PROXY_NO_PROXY` bypasses the host. Without an egress proxy it
  uses `HTTPS_PROXY` / `HTTP_PROXY` and `NO_PROXY`. It refuses to `PUT` an
  empty manifest when tools are expected, because by default the PUT replaces
  the installation's tools.

## Platform and language notes

- **Go is Unix only.** On Windows every socket call refuses with
  `proxy_unavailable`, wrapping `runtimesocket.ErrUnsupportedPlatform`.
  `toolsync` works everywhere.
- **Rust is Unix only.** The socket client dials with
  `std::os::unix::net::UnixStream`, so the crate does not build on Windows.
  `toolsync` works everywhere. Rust's `kei-proxy authorize` CLI fallback
  (`evaluator::CliClient`) and socket-or-CLI selector
  (`evaluator::select_authorization_client`) match the other SDKs.
- **Python adapter.** `KeiProxySocketAuthorizationClient.authorize` is
  synchronous, because Python's `KeiProxyEvaluator` is. It runs the async
  client on a worker-thread event loop.
- **Go context.** A cancelled caller context is a refusal that wraps
  `ctx.Err()`: `proxy_unavailable`, or `proxy_timeout` when the caller's
  deadline passed.
- **Go service-principal differences from Python.** Go trims the
  service-principal selector before sending, caching and validating it (a
  whitespace-only name falls back to the id), and splits the session subject:
  `Session.Identity()` is the user (the zero `Identity` for a principal
  session) while `Session.Subject()` returns the user or the principal.
