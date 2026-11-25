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
```

The tests use a deterministic local policy evaluator; they do not contact Kei, a model provider, or a connector.

## Host wiring sketch

```ts
const handle = await createPiAgentSession({
  definition: demoAgent,
  registry: createDemoRegistry(),
  policy: hostOwnedPolicyEvaluator, // Agentware policy adapter, injected by trusted host code
  caller: authenticatedCallerContext, // supplied by the invocation adapter
  modelProfiles: keiModelProfileResolver, // host-owned profile and credential resolution
  cwd: hostWorkingDirectory,
  agentDir: hostPiAgentDirectory,
});

await handle.session.prompt("Please echo the word hello.");
```

The model-profile resolver and caller context are injected by trusted host code. Never construct caller identity from agent instructions or user-provided tool arguments. `createDemoRegistry()` includes one harmless `demo.echo` implementation; its Agentware manifest registration is metadata, not a permission grant.

**Open integration mismatch:** the current TypeScript `KeiProxyEvaluator` derives `resource(s)` from tool arguments, while the harness contract says authorize by tool name only and let the catalog resolve resource patterns. This prototype keeps the policy evaluator injectable and does not wire a live proxy client until that contract is reconciled. The tests use a deterministic fake evaluator.

This slice does not implement a CLI/API/chat adapter, durable workflow state, scheduling, retries, checkpoint/resume, or deployment packaging. Those are separate ports/layers to define after validating this harness boundary.
