# TypeScript Middleware Usage Examples

This document provides examples of how to use the TypeScript middleware
(`@haikeilabs/agentware`) for policy enforcement and audit logging. It mirrors the
Go reference implementation in `go/middleware/`.

For the package artifact, release, and npm publishing contract, see the [npm distribution strategy](./npm-distribution-strategy.md).

## Installation

```bash
npm install @haikeilabs/agentware
```

## Quick start with Kei policies: socket client first

Start with the [TypeScript getting started guide](../getting-started/typescript.md)
and the [`examples/typescript/minimal-harness`](../../examples/typescript/minimal-harness)
example. It demonstrates an allow and deny through the `kei-proxy` socket.
The socket client is recommended. `KeiProxyAuthorizeClient`, which starts
`kei-proxy authorize` as a subprocess, is deprecated; use the socket client.

## Basic Usage

### Creating a Policy

`Policy` and `Rule` are interfaces; build them as plain objects and evaluate
with `SimplePolicyEvaluator`:

```typescript
import {
  Action,
  Operator,
  Policy,
  Rule,
  SimplePolicyEvaluator,
} from "@haikeilabs/agentware";

const policy: Policy = {
  default_deny: false,
  rules: [
    {
      name: "rate-limit-tools",
      tools: ["*"],
      action: Action.ALLOW,
    },
    {
      name: "deny-admin",
      tools: ["delete_database", "drop_table"],
      action: Action.DENY,
      conditions: [
        { field: "caller.trusted", operator: Operator.EQ, value: "false" },
      ],
    },
  ],
};

const evaluator = new SimplePolicyEvaluator(policy);
```

### Creating Middleware

```typescript
import {
  CallerContext,
  MiddlewareImpl,
  ToolExecutor,
} from "@haikeilabs/agentware";

const executor: ToolExecutor = {
  execute(toolName: string, args: Record<string, unknown>): [unknown, boolean, string] {
    // Your tool execution logic here
    return [{ output: `Executed ${toolName}` }, true, ""];
  },
};

const mw = new MiddlewareImpl(executor).withPolicy(evaluator);

// Call a tool through middleware
const [result, success, error] = mw.execute("read_file", { path: "/tmp/test.txt" }, {
  trusted: false,
});
```

### Using Caller Context

```typescript
// Create caller context with user information. trusted defaults to false
// (fail-closed) and must be set explicitly to true.
const caller: CallerContext = {
  trusted: true,
  role: "user",
  user_id: "user-123",
  session_id: "session-456",
  source: "cli",
};

const [result, success, error] = mw.execute("read_file", { path: "/tmp/test.txt" }, caller);
```

### Using Audit

```typescript
import { AuditFilter, InMemoryAuditor } from "@haikeilabs/agentware";

const auditor = new InMemoryAuditor();
const mw = new MiddlewareImpl(executor).withPolicy(evaluator).withAuditor(auditor);

// After tool calls, query the audit log
const records = auditor.query({ session_id: "session-456" } as AuditFilter);
for (const entry of records) {
  console.log(`Decision: ${entry.decision.action}, Tool: ${entry.tool_name}`);
}
```

`InMemoryAuditor` is process-local; see [Seeing protected tool calls in Kei](../audit-visibility.md).

## Condition Operators

| Operator | Description |
| --- | --- |
| `eq` | Field equals value |
| `not_eq` | Field does not equal value |
| `contains` | Field contains value |
| `not_contains` | Field does not contain value |
| `matches` | Field matches pattern |
| `not_matches` | Field does not match pattern |
| `exists` | Field exists |
| `not_exists` | Field does not exist |

## Field Resolution

Conditions can reference:

- `caller.role` - Caller's role
- `caller.user_id` - User ID
- `caller.session_id` - Session ID
- `caller.source` - Call source
- `caller.trusted` - Whether caller is trusted
- `args.<name>` - Tool argument values

## Fail-Closed Defaults

- `CallerContext.trusted` is a required field that callers must set explicitly;
  a caller that was never marked trusted is untrusted.
- A policy denial is an audited outcome, not a transport error.
- `KEI_PROXY_DISABLED` denies every protected call; it is never an allow switch.
  See `docs/fail-closed-design.md`.

## Over the kei-proxy daemon socket

When `kei-proxy serve` runs beside the harness, talk to it over its Unix
socket (`KEI_RUNTIME_SOCKET_PATH`, default `/run/kei-proxy/runtime.sock`)
instead of spawning a process per call. `KeiProxySocketAuthorizeClient` opens a
`kei.session/v2` session per `(source, externalId)` and authorizes, lists
models and runs chat completions inside it. The request never names the user or
agent; the daemon decides identity from the authenticated runtime session.
Caller agent identity is not accepted in authorize requests. An unreachable
daemon, a non-2xx answer or a body that is not the expected JSON
rejects with
`KeiProxySocketError` (a `KeiProxyAuthorizeError` with a `reasonClass` and the
daemon's error `code`). A `session_not_found` session is reopened once.

```typescript
import {
  KeiProxyEvaluator,
  KeiProxySocketAuthorizeClient,
  selectAuthorizationClient,
} from "@haikeilabs/agentware";

const runtime = new KeiProxySocketAuthorizeClient();
const session = await runtime.openSession({ source: "teams", externalId: aadObjectId });
const answer = await runtime.authorize(session, { tool: "github.get_issue", action: "execute" });
const reply = await runtime.chatCompletion(session, { model: "gpt-4.1", messages });
for await (const line of runtime.streamChatCompletion(session, body)) {
  // SSE "data:" lines, "data: [DONE]" included
}
await runtime.closeSession(session);

// The evaluator uses the socket when one is configured, else `kei-proxy authorize`.
const evaluator = new KeiProxyEvaluator(selectAuthorizationClient("teams"));
```

When present, the proxy's `reason_code` and `hint` are available unchanged on
`Decision`; see the deny reason table in the kei-proxy README for remediation
wording.

Register the harness's tools before serving with `syncToolManifest`: it `PUT`s
the `kei.tool-manifest/v4` document to
`$KEI_RUNTIME_CONTROL_PLANE_URL/api/v1/runtime/tools` with `KEI_RUNTIME_TOKEN`.
By default this replaces the installation's tools, so it refuses to send an
empty manifest. To keep the tools you do not list, set `sync_mode` to `merge`
in the document. `syncToolSpecs` builds the document from `ToolSpec` values and
takes `{ syncMode: "merge" }`. See
[Tool manifest format (v4)](../tool-manifest-versions.md). It honours `KEI_PROXY_EGRESS_PROXY` and
`KEI_PROXY_NO_PROXY`, and otherwise `HTTPS_PROXY` / `NO_PROXY`.

```typescript
import { ToolManifestSyncConfig, syncToolManifest } from "@haikeilabs/agentware";

await syncToolManifest(manifest, ToolManifestSyncConfig.fromEnv(), { expectTools: packs.length > 0 });
```

The Python, TypeScript and Go clients are compared in
`docs/kei-runtime-socket-parity.md`.

## Connector operation errors

`OperationRunner.run()` rejects with an `OperationProviderError` (it extends
`Error`) when the provider answers with an error status or the request fails
before any status, so a caller can tell a missing resource from an outage
without matching the message:

```typescript
import { OperationProviderError } from "@haikeilabs/agentware";

try {
  issue = await runner.run(caller, OP_GET_ISSUE, request, { tool, toolArgs });
} catch (error) {
  if (error instanceof OperationProviderError && error.kind === "not_found") {
    issue = undefined; // an expected answer, not a failure
  } else throw error;
}
```

It carries `operationId`, `kind`, `status` and `retryable`. `kind` is the
connector contract's error kind for the HTTP status: `invalid` (400, 422),
`unauthorized` (401), `forbidden` (403), `not_found` (404), `conflict` (409),
`rate_limited` (429), `unavailable` (5xx) or `unspecified`, unless the
operation's contract maps that status differently. A request that got no
status has `kind` `transport` and `status` `undefined`. The message starts
with `Operation execution failed`, followed by the operation id, kind and
status; it never carries the response body, the original error or a
credential, and the error has no `cause`. A write that returns 2xx without its
proof fields is an `OperationContractViolation` instead. Any other failure is
still the generic `Error("Operation execution failed")`. The audit record is
`allow` / `error`.
