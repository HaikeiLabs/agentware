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

`runtime:models` is a legacy read-only discovery check, not an inference test. It does not authorize a tool call or invoke a model. The checked runtime source's model-config route, rather than a daemon inference route, is the basis for the prototype model adapter. The tests use deterministic fake policy and local configuration; they do not contact Kei, a model provider, or a connector.

## Connect to a local Kei runtime

`connectLocalKeiRuntime()` reads `~/.config/kei.yaml` only if it is a regular, owner-only file, retains the token in memory, and calls the local daemon over its Unix socket. On macOS it uses `$TMPDIR/kei-proxy/runtime.sock`; `KEI_RUNTIME_SOCKET_PATH` can override that. The connection exposes Agentware policy evaluation plus a legacy read-only model-list helper. Do not use model discovery as inference routing. The direct model-config resolver is not yet wired into this example: the decision is to resolve the runtime-assigned default profile, then call its provider directly from the tenant-side host. See [MODEL-ADAPTER-DECISIONS.md](MODEL-ADAPTER-DECISIONS.md) for credential, identity, and audit limitations.

```ts
const runtime = await connectLocalKeiRuntime({ identitySource: registeredHarnessIdentitySource });
const modelProfiles = hostPiModelProfileResolver; // host-owned resolver; direct model-config adapter is pending

const handle = await createPiAgentSession({
  definition: demoAgent,
  registry: createDemoRegistry(),
  policy: runtime.policy,
  caller: authenticatedCallerContext, // from a trusted invocation adapter
  modelProfiles,
  cwd: hostWorkingDirectory,
  agentDir: hostPiAgentDirectory,
});

await handle.session.prompt("Please echo the word hello.");
```

The model-profile resolver and caller context are injected by trusted host code. Never construct caller identity from agent instructions or user-provided tool arguments. `identitySource` must match the registered harness identity namespace. `createDemoRegistry()` includes one harmless `demo.echo` implementation; its Agentware manifest registration is metadata, not a permission grant. The local connection does not register tools or change policies; a tool absent from the runtime registry or without an allow policy remains denied. The Pi model-profile resolver is still host-owned; this adapter only discovers model IDs/names.

**Open integration mismatch:** the current TypeScript `KeiProxyEvaluator` derives `resource(s)` from tool arguments, while the harness contract says authorize by tool name only and let the catalog resolve resource patterns. The local adapter uses Agentware's current socket/evaluator APIs, but this mismatch still needs reconciliation before trusting live decisions. No authorization or model-completion call is made by the tests.

This slice does not implement a CLI/API/chat adapter, durable workflow state, scheduling, retries, checkpoint/resume, or deployment packaging. Those are separate ports/layers to define after validating this harness boundary.
