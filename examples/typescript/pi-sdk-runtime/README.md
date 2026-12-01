# Pi SDK runtime prototype

A small Kei-owned Node.js host that embeds Pi's SDK and uses Agentware for the closed tool catalog plus fail-closed authorization/auditing. It is an example, not a production runtime or a final contract.

## Shape

- `AgentDefinition` contains only declarative instructions, a model-profile reference, and host tool IDs.
- `ToolRegistry` contains host-implemented tools. Definitions can select registered tools; they cannot add implementations or grant permissions.
- `createPiAgentSession` resolves the model profile and creates an ephemeral Pi session. It disables Pi's built-in tools and ambient extensions, skills, prompts, themes, and project context.
- Each Pi tool call goes through Agentware's `AuditedToolClient` and injected policy evaluator before the host handler runs. Missing/untrusted caller identity, policy errors, and denials fail closed.
- The demo auditor retains only an argument digest and decision metadata in a bounded in-process buffer. It strips one-time connect/enrollment URLs, free-form reasons, hints, and filtered arguments.

The agent definition is passed to the host as a value here; this prototype deliberately does not decide where Kei should persist full instructions. That boundary remains open. Prompts and tool results are not sent to the Kei control plane by this example.

## Run checks

Requires Node.js 22.19+ (Pi SDK requirement).

```sh
npm --prefix ../../../typescript ci
npm --prefix ../../../typescript run build
npm ci
npm test
npm run runtime:models
```

`runtime:models` is a legacy read-only discovery check, not an inference route. The adapter reads assigned config from the local runtime's `/v1/model-config` and calls the provider directly. Tests use a mock Unix socket and a local fake OpenAI-compatible provider; they do not contact Kei, a real model provider, or a connector.

To inspect the assigned model without making an inference request, run:

```sh
npm run runtime:assigned-model
```

On failure it reports a sanitized reason (for example, missing profile, runtime HTTP status, or unreadable local config); it never prints the provider credential or response body.

For a **live, no-tools smoke test**, start the local runtime with an active default model profile, then run from this directory:

```sh
printf 'Reply with READY.' | npm run runtime:prompt
```

This prints the assigned model ID, then sends the prompt directly to that provider; it may incur provider charges. Failures report the stage without printing credentials or raw provider errors. It exposes no tools, performs no tool authorization, and does not pin agent/profile IDs; use only for a prototype check, not a pilot.

## Connect to a local Kei runtime

`connectLocalKeiRuntime()` reads `~/.config/kei.yaml` only if it is a regular, owner-only file, retains the runtime token in memory, and calls the local daemon over its Unix socket. On macOS it uses `$TMPDIR/kei-proxy/runtime.sock`; `KEI_RUNTIME_SOCKET_PATH` can override that. The connection exposes a factory for Agentware evaluators bound to trusted tool registrations, legacy model discovery, and `getAssignedModelConfig()`. The model resolver reads the host-selected assignment from `/v1/model-config`, verifies the returned agent/profile IDs, then Pi calls the provider directly. The credential-bearing config is held in memory, not persisted. See [MODEL-ADAPTER-DECISIONS.md](MODEL-ADAPTER-DECISIONS.md) for the prototype identity and audit limitations.

```ts
const runtime = await connectLocalKeiRuntime({
  identitySource: registeredHarnessIdentitySource,
});
const modelProfiles = createLocalModelProfileResolver(runtime);
const registry = createFilesystemToolRegistry(hostWorkingDirectory);
const policy = runtime.createPolicyEvaluator(registry);

const handle = await createPiAgentSession({
  definition: filesystemAgent,
  registry,
  policy,
  caller: authenticatedCallerContext, // from a trusted invocation adapter
  modelProfiles,
  cwd: hostWorkingDirectory,
  agentDir: hostPiAgentDirectory,
});

await handle.session.prompt("Read the project README and summarize it.");
```

The model-profile resolver and caller context are injected by trusted host code. Never construct caller identity from agent instructions or user-provided tool arguments. Optional host-only `KEI_AGENT_ID` selects an agent for the whole Pi run; otherwise Kei's runtime default agent is used. Optional `KEI_MODEL_PROFILE_ID` selects an active profile assigned to that same agent; otherwise the agent's default profile is used. Either selector can also be passed as `agentId` / `modelProfileId` to `connectLocalKeiRuntime()`. The runtime validates the selected agent against installation assignments when opening the authorization session and resolves the profile for that agent. Invalid or unassigned selections fail closed without fallback. These values are host configuration only—never populate them from prompts or model tool arguments. `identitySource` must match the registered harness identity namespace. Bind the evaluator with `runtime.createPolicyEvaluator(registry)` so its authorization action and tool resource come from the same trusted registry used for dispatch; model arguments cannot choose them, and unregistered tools fail closed before the socket call. `createDemoRegistry()` includes one harmless `demo.echo` implementation; its Agentware manifest registration is metadata, not a permission grant. `createFilesystemToolRegistry(cwd)` exposes `filesystem.read` and `filesystem.write` by wrapping Pi's own file-tool implementations. The example `filesystemAgent` selects those registered tools. Each call still passes through Agentware authorization and auditing; the local connection does not register tools or change policies, and the tools remain denied without an explicit allow policy.

The host makes the requested file path absolute before policy evaluation and passes that same path to the Pi implementation. A policy `FILTER` decision cannot retarget a file operation. This is lexical path normalization, not a filesystem sandbox or symlink-safe path authorization. Kei already has typed `path:<glob>` policy targets and shared matching support, but this Pi prototype does not yet connect a trusted canonical file resource to that policy scope. The authorization-input change intentionally does not infer a path resource from model arguments, so the allow here remains tool-level; the process can access any path permitted by its OS identity. Limit filesystem access at the deployment boundary if that is not acceptable. The test suite exercises reads and writes only in disposable temporary directories with a fake evaluator; it does not use live policy grants or contact the runtime for authorization. The resolver accepts only `runtime-assigned-default`; it does not let an agent definition override the provider, endpoint, or model.

**Authorization boundary:** Agentware's `KeiProxyEvaluator` authorizes by registered tool name, so Kei uses trusted registration metadata to determine the operation. It does not take the action or permission resource from model arguments. This fixes the authorization-input mismatch for tool-level checks, but does not add path-scoped enforcement. The prototype does not bind a canonical file target to `path:<glob>`, so filesystem authorization remains tool-level and the process can access any path allowed by its OS identity. Any future resource-aware path must follow the same-target requirement in [`harness-contract.md`](../../../docs/harness-contract.md#future-resource-aware-authorization). Tests use fake policy, socket, and provider components; no live Kei tool authorization was exercised. A separate no-tools live prompt returned `READY` during prototype validation and did not exercise tools.

This slice does not implement a CLI/API/chat adapter, durable workflow state, scheduling, retries, checkpoint/resume, or deployment packaging. Those are separate ports/layers to define after validating this harness boundary.
