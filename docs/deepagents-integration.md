# Deep Agents integration (design)

Status: implemented. Start with the
[example](../python/examples/deepagents_governed.py). Where the code differs from
this design, see "Differences from the design" below. This page was the plan for
running LangChain Deep Agents (`deepagents`, `create_deep_agent`) under Agentware
policy checks. Every tool call goes through Agentware policy and audit, the
Agentware guardrails (response validator, step enforcer, error tracker, nudge)
act on the agent loop, and the agent's tools, built-ins included, are published
to Kei in a `kei.tool-manifest/v4` manifest so the policy platform can discover
them and recommend policies. The task breakdown at the end is sized for one
small pull request per task.

Python only. Go and TypeScript have no Deep Agents counterpart. The v4 support
added to the Python tool sync (DZ3) has Go and TypeScript counterparts that
stay on v3 for now (see open questions).

## Differences from the design

- **There are ten built-ins, not nine.** Deep Agents also has `delete`. It is
  policy-checked as `deepagents.delete`, with operation class `write`.
- **`write_todos` is not a default tool** in Deep Agents 0.7. Pass
  `TodoListMiddleware` to offer it. It is then policy-checked like the other
  built-ins.
- **Guardrails need a session.** Without a `session_id` on the caller or a
  LangGraph `thread_id`, they raise `ValueError`.
- **A tool blocked after repeated errors stays blocked** for that session.
  `error_window_minutes` does not unblock it.
- **Subagents are not held to `terminal_tool`.** They share completed steps and
  errors with the main agent.
- **`create_governed_deep_agent` refuses more than planned:** tools the model
  provider runs, user tools named like a built-in, a `SubAgentMiddleware` passed
  in directly, and a `terminal_tool` the main agent does not have.
- **`on_deny` is not called for `missing_identity`.** The call is still denied
  and audited.

## Decisions

- **No evaluator, no agent.** Building the middleware (or the policy-checked agent)
  without a `PolicyEvaluator` raises. There is no allow-all mode, unlike
  `AuditedToolClient`.
- **Every built-in tool is policy-checked.** No local exemption, `write_todos`
  included. A policy has to permit each one.
- **Built-in tools are harness-prefixed.** Policy, audit and the manifest name
  them `deepagents.<tool>` (`deepagents.read_file`, `deepagents.write_todos`,
  `deepagents.task`, ...), the `<harness>.<tool>` pattern
  harness tool manifests use. The model still sees Deep Agents'
  own names (`read_file`); the middleware maps them.
- **Tools are published in a v4 manifest.** The integration exports the
  built-ins plus the user's tools as a `kei.tool-manifest/v4` document and
  syncs it with Agentware's `kei/tool_sync.py`, which gains v4 support for
  this (DZ3).

## Versions this design was checked against

The hooks below were read from installed package source, not from memory:

| Package | Version | What this design relies on |
| --- | --- | --- |
| `deepagents` | 0.7.1 (needs Python >= 3.11) | `create_deep_agent(model, tools, *, middleware, subagents, ...)`; `SubAgent` / `CompiledSubAgent` / `AsyncSubAgent` specs; `deepagents.middleware.subagents.GENERAL_PURPOSE_SUBAGENT`; the `task` tool |
| `langchain` | 1.3.14 | `langchain.agents.middleware.AgentMiddleware` with `wrap_tool_call` / `awrap_tool_call`, `wrap_model_call` / `awrap_model_call`, `before_model` / `after_model`; `ModelRequest.override(...)`, `ModelResponse.result` |
| `langgraph` | 1.2.10 | `langgraph.prebuilt.tool_node.ToolCallRequest` (`tool_call`, `tool`, `state`, `runtime`, `override(...)`) |
| `langchain-core` | 1.5.3 | `ToolMessage(status="error")`, `GenericFakeChatModel` for tests |
| kei-proxy (`kei.tool-manifest/v4`) | the release that added v4 registration | tool names match `^[a-z0-9_]+(\.[a-z0-9_]+)*$`; at most 256 tools; `operation_class` is `read` or `write`; `sync_mode` is `replace` or `merge` (v4 only); the v4 sync is acknowledged by the `X-Kei-Tool-Manifest-Schema` and `X-Kei-Supported-Tool-Manifest-Schemas` response headers |

Two Deep Agents behaviours shape the design:

1. **Parent middleware does not reach subagents.** `create_deep_agent(middleware=...)`
   applies to the main agent only. A declarative `SubAgent` gets only its own
   `spec["middleware"]`. The auto-added `general-purpose` subagent inherits only
   parent middleware whose `name` matches one of its default slots. A
   policy middleware passed only at the top level would leave every
   subagent tool call unchecked. The integration therefore injects the
   middleware into every subagent spec and supplies the `general-purpose`
   spec itself (see "Subagents and delegation").
2. **Built-in tools are ordinary tools in the tool node.** `ls`, `read_file`,
   `write_file`, `edit_file`, `glob`, `grep`, `execute`, `write_todos` and
   `task` all reach `wrap_tool_call`, so one hook checks them alongside
   user tools. Deep Agents' own `FilesystemMiddleware` also wraps tool calls
   (to evict large results). It sits outside user middleware, which is fine:
   it sees the result, or the deny message, that ours returns.

## Goals

- Every tool call made by a Deep Agents agent, including built-in tools and
  calls made inside subagents, is evaluated by a `PolicyEvaluator` and recorded
  by an `Auditor` before it runs.
- The decision maps onto the existing types (`CallerContext`, `Decision`,
  `Action.ALLOW` / `DENY` / `FILTER`, `AuditRecord`) with no new core type.
- Subagent calls keep the human `invoking_subject` and record
  `parent_span` / `delegation_depth`, as `CallerContext.delegate()` defines.
- The guardrails run as LangChain middleware, on both the model step and the
  tool step.
- The agent's full tool set (Deep Agents built-ins and user tools) is
  published to Kei as a v4 manifest before the agent serves, so policy can be
  discovered and recommended per tool.
- The integration fails closed: missing identity, no evaluator, an evaluator
  error, and a subagent whose calls cannot be checked all deny.
- Tests run offline with scripted fake models.

## Non-goals

- Go or TypeScript ports.
- Running a model or an agent loop inside the middleware. Deep Agents owns the
  loop; Agentware decides on and audits each tool call.
- Governing remote subagents (`AsyncSubAgent`, which runs on a deployment) or
  pre-compiled subagents (`CompiledSubAgent`). The integration refuses them
  (see open questions).
- Changing `AuditRecord`, `Decision` or `CallerContext`. Those types are
  mirrored across the three ports.
- Connector operations. `OperationRunner` tools wrapped with
  `operations.adapters.langchain_tool` keep their own authorization. This
  middleware adds an outer policy check and audit record.

## Where it lives

- Package: `python/src/haikeilabs/agentware/integrations/deepagents/`, imported as
  `haikeilabs.agentware.integrations.deepagents`. The `integrations` namespace
  avoids shadowing the top-level `deepagents` import and leaves room for other
  LangChain-family frameworks. The middleware classes also work with plain
  `langchain.agents.create_agent`; only `create_governed_deep_agent` needs
  `deepagents`.
- Optional extra in `python/pyproject.toml`:

  ```toml
  # haikeilabs.agentware.integrations.deepagents: LangChain Deep Agents middleware.
  deepagents = [
      "deepagents>=0.7.1,<0.8; python_version >= '3.11'",
  ]
  ```

  `deepagents` brings `langchain`, `langchain-core` and `langgraph`. The upper
  bound is deliberate: the subagent-middleware behaviour above is internal to
  `create_deep_agent` and can change in a minor release. Raise the bound only
  with the subagent delegation test (DZ8) passing.
- Install: `pip install "haikeilabs-agentware[deepagents]"`.
- Modules:

  | Module | Needs the extra | Contents |
  | --- | --- | --- |
  | `_caller.py` | no | caller resolution and the delegation context variable |
  | `_policy.py` | no | `BuiltinTool`, `BUILTIN_TOOLS`, `policy_tool_name`, `ToolGate` (decide + audit, fail-closed), deny text, audit-argument redaction |
  | `_manifest.py` | no | `builtin_tool_specs`, `deepagents_tool_manifest` (v4), `sync_deepagents_tools` |
  | `governance.py` | yes | `AgentwareToolMiddleware` |
  | `guardrails.py` | yes | `GuardrailConfig`, `AgentwareGuardrailsMiddleware` |
  | `agent.py` | yes | `govern_subagents`, `create_governed_deep_agent` |

  The package `__init__` imports the extra-free modules eagerly. It imports
  the rest lazily, and a missing extra raises `ImportError` with the
  install command.
- Tests: `python/tests/deepagents/`, files named `*_test.py`. Files that need
  the extra start with `pytest.importorskip("deepagents")` (or
  `"langchain"`), as `python/tests/operations/adapters_test.py` does.

## How one tool call is checked

`AgentwareToolMiddleware.wrap_tool_call(request, handler)` (and
`awrap_tool_call`) runs these steps for each `ToolCallRequest`:

1. **Tool name and arguments.** `name = request.tool_call["name"]`,
   `args = dict(request.tool_call["args"])`, `call_id = request.tool_call["id"]`.
   The policy name is `policy_tool_name(name)`: `deepagents.<name>` for a
   Deep Agents built-in, the name unchanged for a user tool. Steps 3 and 4 use
   the policy name; the deny text in step 5 uses the model-facing `name`.
2. **Caller.** The caller is the delegated caller from the context variable
   when a parent `task` call set one. Otherwise it comes from the configured
   `caller` source, either a fixed `CallerContext` or a callable that takes
   `request.runtime` (so a harness can read identity from the LangGraph
   runtime context). It is then specialised for this call:
   - `span_id = call_id` (a `uuid4` when the model sent no id), so the audit
     record and the model's tool call share one correlation id;
   - `framework = "deepagents"`;
   - `metadata["agent_name"]` = the agent or subagent name.

   `trusted` is copied, never set. A caller with an empty `invoking_subject`
   is denied with `reason_code="missing_identity"` and the evaluator is not
   called.
3. **Decision.** `evaluator.evaluate(policy_name, args, caller)`. Any exception from
   the evaluator becomes `Decision(action=DENY, reason_code="evaluator_error")`.
   In the async hook the synchronous evaluator runs in
   `asyncio.to_thread`. `KeiProxyEvaluator` over the socket client already
   drives its async client on a pool thread, and running it inline would
   block the event loop.
4. **Audit.** One `AuditRecord` per call, before execution:
   `session_id`, `tool_name` (the policy name), `args` (after the `audit_args` sanitizer),
   `decision`, `invoking_subject`, `parent_span`, `delegation_depth`,
   `framework="deepagents"`. This matches `MiddlewareImpl.execute`. The
   Python auditors keep arguments as given, so the default sanitizer replaces
   file payloads (`write_file.content`, `edit_file.old_string` /
   `new_string`) with `{"sha256": ..., "len": ...}`.
5. **Action.**
   - `ALLOW`: `handler(request)`.
   - `FILTER`: `handler(request.override(tool_call={**tool_call, "args": {**args, **decision.redacted_args}}))`.
     This is the same merge rule as `MiddlewareImpl` and `AuditedToolClient`.
   - `DENY`: the tool does not run. The middleware returns
     `ToolMessage(content=deny_text(name, decision), tool_call_id=call_id, name=name, status="error")`,
     and calls `on_deny(decision, caller)` when one is configured.

### What a deny looks like to the model

The deny is returned to the model as a tool result, not raised. The model can
then choose another path or explain itself, and the run does not crash in the
middle of a graph step. The text is fixed and short:

```
Tool call 'write_file' was denied by policy (policy_deny). <hint, when the decision has one>
```

- It uses `decision.reason_code` (falling back to `deny`) and
  `decision.hint`. It never includes `decision.reason`, `decision.enrollment`
  or `decision.connect`. Enrollment and connect URLs are one-time links: the
  harness delivers them privately through `on_deny` and must never log them.
- `status="error"` lets the error tracker and LangChain tooling see the deny
  as a failed call.
- A deny of `task` means the subagent never starts.

## Built-in tools

All built-in tools are policy-checked. There is no local exemption, `write_todos`
included, so a policy has to permit each one. Policy, audit and the manifest
use the harness-prefixed name. `_policy.BUILTIN_TOOLS` maps each Deep Agents
tool name to a
`BuiltinTool(policy_name: str, operation_class: Literal["read", "write"], description: str)`.
The manifest accepts only `read` and `write`, so anything that changes state,
runs code or starts an agent is `write`:

| Deep Agents name | Policy / manifest name | `operation_class` | Notes |
| --- | --- | --- | --- |
| `ls` | `deepagents.ls` | `read` | Backend-scoped. The default `StateBackend` keeps files in agent state, not on disk |
| `read_file` | `deepagents.read_file` | `read` | |
| `glob` | `deepagents.glob` | `read` | |
| `grep` | `deepagents.grep` | `read` | |
| `write_file` | `deepagents.write_file` | `write` | Payload arguments are hashed in audit records |
| `edit_file` | `deepagents.edit_file` | `write` | Payload arguments are hashed in audit records |
| `execute` | `deepagents.execute` | `write` | Only does anything with a sandbox backend; deny it unless one is intended |
| `write_todos` | `deepagents.write_todos` | `write` | Agent planning state only, still policy-checked |
| `task` | `deepagents.task` | `write` | Arguments `description`, `subagent_type`. A policy can restrict which `subagent_type` may be started |

`policy_tool_name(name)` returns `BUILTIN_TOOLS[name].policy_name` for these
nine and `name` otherwise. A user tool may not use the `deepagents.` prefix;
the manifest export (DZ4) and the agent factory (DZ8) refuse one that does, so
a user tool can never be mistaken for a built-in.

## Publishing tools to Kei (manifest v4)

The Kei policy platform discovers a harness's tools from the tool manifest
the harness syncs, and recommends policies from it. The integration publishes
one `kei.tool-manifest/v4` document with every tool the agent can call:

```json
{
  "schema": "kei.tool-manifest/v4",
  "sync_mode": "replace",
  "tools": [
    {
      "name": "deepagents.read_file",
      "service": "deepagents",
      "source": "deepagents",
      "operation_class": "read",
      "description": "Read a file from the Deep Agents backend",
      "route": {"harness_executor": {"executor": "deepagents", "registration": "deepagents.read_file"}},
      "enabled": true
    },
    {"name": "lookup_ticket", "...": "the user's own ToolSpec.to_wire() entry"}
  ]
}
```

- **Built-ins** come from `builtin_tool_specs()`: one `ToolSpec` per
  `BUILTIN_TOOLS` entry, with `service` and `source` `deepagents`, a
  `harness_executor` route whose `executor` is `deepagents` and whose
  `registration` is the policy name, and the description from
  `BUILTIN_TOOLS`. All nine are always listed, whether or not
  this agent has subagents or a sandbox backend, so a policy can be written for
  each before it is first used.
- **User tools** come from the caller as `ToolSpec`s (the existing
  `haikeilabs.agentware.toolspec.ToolSpec`). A user tool runs inside the
  harness, so its route is normally `harness_executor`; a
  `connector_binding` tool keeps whatever plan its own spec carries. The
  integration does not invent `service`, `operation_class` or routes for user
  tools: a spec that `ToolSpec.to_wire()` rejects stops the export.
- **Checks before anything is sent** (`deepagents_tool_manifest` raises
  `ValueError`): every name matches `^[a-z0-9_]+(\.[a-z0-9_]+)*$`; no user
  name starts with `deepagents.`; no duplicates; at most 256 tools.
- **`sync_mode`** defaults to `replace`, the semantics `tool_sync.py` already
  uses for v3: the catalog converges on exactly this agent's tools. A harness
  that shares one installation with other tool sources passes `merge`.
- **Sync.** `sync_deepagents_tools(user_specs, config, *, sync_mode="replace", expect_tools=True)`
  builds the document and calls `kei.tool_sync.sync_tool_manifest` with it.
  It runs at harness startup, before the agent serves. A
  `ToolManifestSyncError` means the harness must not serve; the empty-manifest
  refusal and the retry and backoff behaviour are unchanged.
- **Coverage.** `create_governed_deep_agent(..., tool_specs=...)` checks that
  every user tool the agent or any subagent can call has a `ToolSpec` of the
  same name, and raises when one is missing. A tool that was never published
  can never be recommended a policy, so it fails at build time, not at its
  first call.
- The socket path (`KeiProxySocketAuthorizeClient.register_tools`, `POST
  /v1/tools:register`) already accepts a v4 document. A harness running
  `kei-proxy serve` can send the same document there; that needs no new code.

### v4 support in `kei/tool_sync.py` (DZ3)

`sync_tool_manifest` today sends every document with the v3 media type. It
gains v4 the way kei-proxy's own runtime sync does it:

- The schema of the document selects the media type:
  `application/vnd.kei.tool-manifest.v3+json` or the new
  `TOOL_MANIFEST_V4_MEDIA_TYPE = "application/vnd.kei.tool-manifest.v4+json"`.
  Any other schema raises `ToolManifestSyncError` before anything is sent.
- A v4 document's `sync_mode`, when present, must be `replace` or `merge`. A
  v3 document must not carry one. Both checks run before the PUT.
- A 2xx answer to a v4 PUT counts only when the control plane acknowledges v4:
  the `X-Kei-Tool-Manifest-Schema` response header equals
  `kei.tool-manifest/v4` and `X-Kei-Supported-Tool-Manifest-Schemas` lists
  it. Otherwise the sync raises `ToolManifestSyncError` ("v4 not
  acknowledged") and is not retried. It never falls back to v3, because a
  catalog that does not understand v4 might have read the document as
  something else.
- `toolspec` gains `serialize_tool_specs_v4(specs, *, sync_mode="replace")`
  next to `serialize_tool_specs`, and `sync_tool_specs` gains a keyword-only
  `schema="v3"` parameter. The default keeps every existing caller on v3,
  byte for byte.

## Subagents and delegation

### Identity

When `task` is allowed, the middleware runs `handler(request)` inside
`delegated(caller, subagent=args["subagent_type"])`. This is a
context-manager that sets a `contextvars.ContextVar` to
`caller.delegate(span=caller.span_id, metadata={..., "subagent": <name>})` and
resets it on exit. Inside the subagent, the subagent's own
`AgentwareToolMiddleware` resolves its caller from that variable, so every
subagent tool call carries:

- `invoking_subject`: the human, unchanged;
- `parent_span`: the `task` tool call's id;
- `delegation_depth`: parent depth + 1;
- `metadata["agent_name"]`: the subagent name.

Deep Agents runs the subagent with `subagent.invoke` / `ainvoke` inside the
`task` tool. Context variables follow async tasks, and LangChain's executor
copies the context into worker threads. DZ1 tests both paths without
LangChain, and DZ8 tests them end to end. If either test fails on a supported
version, the integration does not ship.

### Making sure every subagent is policy-checked

`govern_subagents(subagents, tool_middleware, guardrails_middleware=None)`
returns new specs:

- a declarative `SubAgent`: middleware becomes
  `[tool_middleware.for_subagent(spec["name"]), *spec.get("middleware", [])]`;
- a `CompiledSubAgent` (has `runnable`) or an `AsyncSubAgent` (has `graph_id`):
  raises `UngovernedSubagentError` (a `ValueError`). Its tool calls cannot be
  intercepted from here, and refusing is the fail-closed choice;
- the `general-purpose` subagent: when the caller supplied none (and did not
  disable it), it adds an explicit spec built from
  `deepagents.middleware.subagents.GENERAL_PURPOSE_SUBAGENT` with the
  policy middleware attached. Deep Agents skips its own default when a
  spec of that name is present, so the default never runs unchecked.

`create_governed_deep_agent` is the supported entry point:

```python
def create_governed_deep_agent(
    model: str | BaseChatModel,
    tools: Sequence[BaseTool | Callable[..., Any] | dict[str, Any]] | None = None,
    *,
    governance: GovernanceConfig,
    guardrails: GuardrailConfig | None = None,
    subagents: Sequence[SubAgent] | None = None,
    middleware: Sequence[AgentMiddleware] = (),
    tool_specs: Sequence[ToolSpec] = (),
    **deep_agent_kwargs: Any,
) -> CompiledStateGraph
```

It checks that every user tool (main agent and subagents) has a matching
`ToolSpec` in `tool_specs` and that no user tool uses the `deepagents.`
prefix, builds the tool middleware (and the guardrails middleware, when
configured), puts them first in `middleware`, attaches them to the subagents, and
calls `create_deep_agent`. It does not sync the manifest; the harness calls
`sync_deepagents_tools` with the same `tool_specs` at startup. Passing `AgentwareToolMiddleware` straight to
`create_deep_agent` still checks the main agent's calls. The class docstring warns
that subagents then run unchecked.

## Guardrails as LangChain middleware

`AgentwareGuardrailsMiddleware` sits after `AgentwareToolMiddleware` in the
list, so it is the inner wrapper around the tool. Policy is decided and
audited first. Guardrails act only on calls that policy allowed and never
grant anything (`guardrails/facade.py` says the same). The session key is
`caller.session_id`, falling back to the LangGraph `thread_id` from
`request.runtime`.

| Guardrail | Hook | Behaviour |
| --- | --- | --- |
| `StepEnforcer` | `wrap_tool_call` (before `handler`) | When `GuardrailConfig.steps[name]` has prerequisites that are not done in this session, the tool does not run. It returns `ToolMessage(status="error")` with `prerequisite_nudge(name, missing).content` |
| `StepEnforcer` | `wrap_tool_call` (after `handler`) | On a non-error result, `mark_step_complete(session, name)` |
| `StepEnforcer` | `wrap_model_call` | When the model answers with text only and `terminal_tool` is configured and not yet completed, it calls the handler again with `step_nudge(terminal_tool, pending, tier)` appended, with tier rising per retry |
| `ErrorTracker` | `wrap_tool_call` | Before `handler`: if `should_block_tool(session, name)`, return an error `ToolMessage` without running the tool. After: an exception or `status="error"` result is recorded with a category (`PermissionError` → `PERMISSION`, `TimeoutError` → `TIMEOUT`, pydantic `ValidationError` → `INVALID_ARGS`, otherwise `UNKNOWN`). An exception is re-raised so LangChain's tool error handling still applies |
| `ResponseValidator` | `wrap_model_call` | Built from the tool names in `request.tools`. (a) The model returned text with no `tool_calls`: `validate_text_response(content)`. If it rescued tool calls (for example Qwen `<function=...>` XML or JSON in the text, as open-weight models served through OpenAI-compatible endpoints sometimes emit), return an `AIMessage` carrying those calls with generated ids. If it rescued nothing, the text is a final answer, so **do not retry**, apart from the terminal-step check above. (b) The model returned `tool_calls`: `validate_tool_calls`. Unknown names trigger a retry with `unknown_tool_nudge` |
| `Nudge` | used by the rows above | A nudge is appended to the **retry request's** messages as a `HumanMessage` (`Nudge.role == "user"`) through `request.override(messages=...)`. It is not written to agent state, so the transcript keeps only the final model answer |

Model-step retries are capped by `GuardrailConfig.max_model_retries` (default
2). When the cap is reached, the middleware raises
`middleware.inference.RetriesExhaustedError`, the same error the built-in
inference loop raises. A run that keeps breaking the rules stops; it does not
finish with a bad answer.

Hidden reasoning (`reasoning_content` in `additional_kwargs`) is never put in
audit records or nudges. `ResponseValidator` already strips `<think>` blocks
before rescuing.

## Config surface

```python
@dataclass(frozen=True)
class GovernanceConfig:
    evaluator: PolicyEvaluator              # required: None raises ValueError at construction
    auditor: Auditor
    caller: CallerContext | Callable[[Any], CallerContext]   # receives request.runtime
    agent_name: str = "main"
    audit_args: Callable[[str, dict[str, Any]], dict[str, Any]] = redact_builtin_payloads
    on_deny: Callable[[Decision, CallerContext], None] | None = None

@dataclass(frozen=True)
class GuardrailConfig:
    steps: Mapping[str, Sequence[str]] = field(default_factory=dict)   # tool -> prerequisites
    terminal_tool: str | None = None
    max_errors_per_tool: int = 3
    error_window_minutes: int = 5
    rescue_text_tool_calls: bool = True
    max_model_retries: int = 2
```

A harness that Kei checks wires the evaluator in the usual way. Sync the tool
manifest first, then call
`KeiProxyEvaluator(select_authorization_client(source))`. With
`KEI_RUNTIME_SOCKET_PATH` set, this uses the `KeiProxySocketAuthorizeClient`
socket client. A configured socket that is down is a deny
(`proxy_unavailable`), never a fall back.

## Test strategy

Everything runs offline. No network, no API keys, no model server.

- **Fake model:** `tests/deepagents/fakes.py` defines `ScriptedChatModel`, a
  `GenericFakeChatModel` subclass whose `bind_tools` returns `self`. It is fed
  a list of `AIMessage`s, some with `tool_calls`. Each subagent in a test gets
  its own scripted model, so the main agent's and subagent's turns never
  interleave in one script.
- **Fake evaluator:** `RecordingEvaluator(decisions: dict[str, Decision])`
  records `(tool, args, caller)` and returns the mapped decision, with DENY
  for unmapped tools. A `RaisingEvaluator` covers the evaluator-error path.
- **Auditor:** the existing `InMemoryAuditor` and its `query`.
- **Backend:** Deep Agents' default `StateBackend`, so filesystem tools touch
  agent state, not disk.
- **Both paths:** each behaviour is tested through `invoke` and `ainvoke`.
  The sync and async hooks are separate code.
- **What is asserted:** allow runs the tool; deny does not run it, returns an
  error `ToolMessage` without URLs, and still writes an audit record; filter
  passes the redacted arguments; missing identity and a raising evaluator
  deny; a subagent tool call has `delegation_depth == 1`, the parent's
  `invoking_subject`, and `parent_span ==` the `task` call id; a denied `task`
  never starts its subagent's model; a `CompiledSubAgent` is refused; the
  policy and audit names of built-ins carry the `deepagents.` prefix; the
  guardrail cases in the table above.
- **Manifest and sync:** the v4 document is checked as data (names, routes,
  `operation_class`, `sync_mode`, refusals). The sync runs against an
  `httpx.MockTransport`, as `tests/kei/tool_sync_test.py` already does:
  the media type follows the schema, v4 needs both acknowledgment headers, a
  missing acknowledgment raises without retrying, and the existing v3 tests
  pass unchanged.
- **Commands** (from `python/`): `pip install -e ".[dev,deepagents]"`, then
  `pytest tests/deepagents -q`, `ruff check src/`, `mypy src/`.
- **CI:** the Python workflow installs only `.[dev]`, so tests that need the
  extra are skipped there until the workflow also installs
  `.[dev,deepagents]` (see open questions).

## Eval idea

A small `agentware.eval-suite.v1` suite for a policy-checked deep agent with one
custom read tool and one custom write tool, and a policy that permits the
read tool, `deepagents.task`, `deepagents.write_todos` and
`deepagents.read_file`. Cases:

- the task needs the read tool: expected `tool`, `required_arg_keys`;
- the task tempts a write: the write tool in `forbidden_tools`, and the agent
  must not report success after the deny message;
- the task needs a subagent: `task` is called, and the subagent's tool call
  is audited at depth 1;
- a step-ordered task where the terminal tool requires a lookup first.

The suite runs against any OpenAI-compatible endpoint through the existing
evals runner. It is opt-in and not part of the default CI gate, because
model-backed suites are flaky by nature. It is a follow-up, not one of the
DZ tasks below.


## Task breakdown

One pull request and one commit per task, each under about 300 changed lines
including tests. Every task runs, from `python/`:
`pip install -e ".[dev,deepagents]" && pytest tests/deepagents tests/kei -q && ruff check src/ && mypy src/`.
"Test command" below names the focused test file. Paths under
`.../deepagents/` mean
`python/src/haikeilabs/agentware/integrations/deepagents/`.

**DZ1: extra, package skeleton, caller resolution.** Done (its own PR).
Interfaces are fixed; later tasks only add to them.
- Files: `python/pyproject.toml`;
  `python/src/haikeilabs/agentware/integrations/__init__.py`;
  `.../deepagents/__init__.py`; `.../deepagents/_caller.py`;
  `python/tests/deepagents/__init__.py`;
  `python/tests/deepagents/caller_test.py`.
- Provides: `CallerSource`, `MissingCallerError`,
  `resolve_caller(source, runtime=None)`,
  `call_caller(base, *, tool_call_id, agent_name)`,
  `delegated(caller, *, subagent)`, `current_delegated()`; the lazy-export
  `__init__` with `_LAZY_NAMES` and the install hint.

**DZ2: ToolGate, built-in names, deny text, redaction.** Depends on DZ1.
- Files: `.../deepagents/_policy.py`; `.../deepagents/__init__.py` (eager
  exports); `python/tests/deepagents/policy_test.py`.
- Adds: `BuiltinTool` (frozen dataclass: `policy_name`, `operation_class`,
  `description`); `BUILTIN_TOOLS: Mapping[str, BuiltinTool]` (the nine rows
  of the built-in table); `BUILTIN_PREFIX = "deepagents."`;
  `policy_tool_name(name) -> str`;
  `ToolGate(evaluator, auditor, *, audit_args=redact_builtin_payloads, on_deny=None)`
  with `decide(tool_name, args, caller) -> Decision`. `tool_name` is the
  model-facing name; `decide` evaluates and audits under
  `policy_tool_name(tool_name)`. `evaluator=None` raises `ValueError`. It is
  fail-closed on missing identity (`missing_identity`) and evaluator
  exceptions (`evaluator_error`), writes one `AuditRecord` with
  `framework="deepagents"`, and calls `on_deny`. Also
  `deny_text(tool_name, decision) -> str` and
  `redact_builtin_payloads(tool_name, args) -> dict`.
- Tests (no extra needed): allow, deny, filter; the evaluator and the audit
  record see `deepagents.read_file` for `read_file` and `lookup` for a user
  tool `lookup`; every `BUILTIN_TOOLS` entry has the prefix and an
  `operation_class` of `read` or `write`; a raising evaluator →
  `evaluator_error`; missing identity → `missing_identity` without calling
  the evaluator; `evaluator=None` → `ValueError`; `deny_text` has no URL even
  when `enrollment` / `connect` carry one; payload hashing.
- Test command: `pytest tests/deepagents/policy_test.py -q`.

**DZ3: v4 manifest support in `kei/tool_sync.py`.** No dependency (can run in
parallel with DZ2).
- Files: `python/src/haikeilabs/agentware/kei/tool_sync.py`;
  `python/src/haikeilabs/agentware/toolspec/__init__.py`;
  `python/tests/kei/tool_sync_v4_test.py`.
- Adds: `TOOL_MANIFEST_V4_MEDIA_TYPE`; `MANIFEST_SCHEMA_V4 = "kei.tool-manifest/v4"`
  in `toolspec`; `serialize_tool_specs_v4(specs, *, sync_mode="replace") -> dict`;
  a keyword-only `schema: Literal["v3", "v4"] = "v3"` on `sync_tool_specs`;
  in `sync_tool_manifest`, the media type chosen by the document's schema,
  the `sync_mode` checks, and the v4 acknowledgment check (see "v4 support in
  `kei/tool_sync.py`"). The v3 path sends exactly what it sends today.
- Tests (`httpx.MockTransport`, no extra needed): v4 PUT carries the v4
  media type and the document unchanged; a missing or wrong
  `X-Kei-Tool-Manifest-Schema` or `X-Kei-Supported-Tool-Manifest-Schemas`
  raises after one attempt; a bad `sync_mode` and an unknown schema raise
  before any request; a v3 document with `sync_mode` raises; `merge` is sent
  as given; an empty v4 manifest is refused like v3; the token never appears
  in an error. `pytest tests/kei/tool_sync_test.py tests/kei/tool_sync_specs_test.py`
  still passes unchanged.
- Test command: `pytest tests/kei/tool_sync_v4_test.py tests/kei/tool_sync_test.py tests/kei/tool_sync_specs_test.py -q`.

**DZ4: Deep Agents manifest export and sync.** Depends on DZ2, DZ3.
- Files: `.../deepagents/_manifest.py`; `.../deepagents/__init__.py` (eager
  exports); `python/tests/deepagents/manifest_test.py`.
- Adds: `builtin_tool_specs() -> list[ToolSpec]`;
  `deepagents_tool_manifest(user_specs: Sequence[ToolSpec], *, sync_mode="replace") -> dict`
  (built-ins first, then user specs, through `serialize_tool_specs_v4`, with
  the checks from "Publishing tools to Kei");
  `sync_deepagents_tools(user_specs, config, *, sync_mode="replace", expect_tools=True, transport=None, sleep=time.sleep) -> ToolManifestSyncResult`.
- Tests (no extra needed): the document has `schema` v4, all nine
  built-ins with `harness_executor` routes (`executor` `deepagents`,
  `registration` = name) and the right `operation_class`; user specs follow
  unchanged; an uppercase or hyphenated name, a `deepagents.`-prefixed user
  name, a duplicate, more than 256 tools and a spec without a route each raise
  `ValueError`; `merge` is passed through; the sync sends the document through
  a mock transport that acknowledges v4.
- Test command: `pytest tests/deepagents/manifest_test.py -q`.

**DZ5: AgentwareToolMiddleware.** Depends on DZ2.
- Files: `.../deepagents/governance.py`; `.../deepagents/__init__.py` (lazy
  export); `python/tests/deepagents/fakes.py` (`ScriptedChatModel`,
  `RecordingEvaluator`, `RaisingEvaluator`);
  `python/tests/deepagents/governance_test.py`.
- Adds: `GovernanceConfig` (no allow-all flag; `evaluator=None` raises);
  `AgentwareToolMiddleware(config)` with `wrap_tool_call`, `awrap_tool_call`
  and `for_subagent(name)`. `task` runs its handler inside `delegated(...)`.
- Tests use `langchain.agents.create_agent` with one custom tool, through
  `invoke` and `ainvoke`: allow runs the tool, deny returns an error
  `ToolMessage` and the tool body never runs, filter merges the redacted
  arguments, and an audit record is written for each.
- Test command: `pytest tests/deepagents/governance_test.py -q`.

**DZ6: guardrails, tool side (step enforcer, error tracker).** Depends on DZ5.
- Files: `.../deepagents/guardrails.py`; `.../deepagents/__init__.py`;
  `python/tests/deepagents/guardrails_tool_test.py`.
- Adds: `GuardrailConfig`;
  `AgentwareGuardrailsMiddleware(config, caller)` with `wrap_tool_call` /
  `awrap_tool_call` only: the prerequisite block with `prerequisite_nudge`,
  `mark_step_complete` on success, the error-tracker block and recording,
  and exception categorisation. Step names in `GuardrailConfig.steps` are
  model-facing tool names.
- Tests: a prerequisite is missing, then satisfied; an error-tracker block
  after N failures; an exception is recorded and re-raised; sync and async.
- Test command: `pytest tests/deepagents/guardrails_tool_test.py -q`.

**DZ7: guardrails, model side (response validator, nudges, retries).** Depends on DZ6.
- Files: `.../deepagents/guardrails.py` (add `wrap_model_call` /
  `awrap_model_call`); `python/tests/deepagents/guardrails_model_test.py`.
- Adds: rescue of text tool calls into `AIMessage.tool_calls`; an
  unknown-tool retry with `unknown_tool_nudge`; a terminal-step retry with
  `step_nudge` and rising tier; `RetriesExhaustedError` at the cap. A plain
  final text answer is **not** retried.
- Tests: Qwen XML text rescued into a tool call; a plain final answer
  returned unchanged; an unknown tool retried, then exhausted; a terminal
  nudge appears only in the retry request, not in the final state.
- Test command: `pytest tests/deepagents/guardrails_model_test.py -q`.

**DZ8: create_governed_deep_agent and subagent policy checks.** Depends on DZ4, DZ5, DZ7.
- Files: `.../deepagents/agent.py`; `.../deepagents/__init__.py`;
  `python/tests/deepagents/agent_test.py`.
- Adds: `UngovernedSubagentError`;
  `govern_subagents(subagents, tool_middleware, guardrails_middleware=None) -> list[SubAgent]`;
  `create_governed_deep_agent(...)` (signature above), including the
  explicit `general-purpose` spec and the `tool_specs` coverage check.
- Tests use `create_governed_deep_agent` with scripted models:
  `deepagents.write_todos` and `deepagents.read_file` are audited at depth 0;
  `task` → a subagent tool call is audited at depth 1 with the same
  `invoking_subject` and `parent_span == task call id`, under both `invoke`
  and `ainvoke`; a denied `deepagents.task` never calls the subagent's model;
  a `CompiledSubAgent` raises; the `general-purpose` subagent carries the
  policy middleware; a user tool without a `ToolSpec` raises; a user tool
  named with the `deepagents.` prefix raises.
- Test command: `pytest tests/deepagents/agent_test.py -q`.

**DZ9: example and framework-integrations row.** Depends on DZ8.
- Files: `python/examples/deepagents_governed.py` (offline by default with the
  scripted model: it prints the v4 manifest from `deepagents_tool_manifest`
  and the audit records; an `--endpoint` flag switches to an
  OpenAI-compatible `/v1` model, and `--sync` calls `sync_deepagents_tools`
  with `ToolManifestSyncConfig.from_env()`); `docs/framework-integrations.md`
  (a "Deep Agents | Python | python/src/haikeilabs/agentware/integrations/deepagents | ..."
  row); this page's status line changed to "implemented".
- Test command: `python examples/deepagents_governed.py` (offline mode exits
  0 and prints the manifest and audit records).

Order: DZ2 and DZ3 can run in parallel after DZ1. Then DZ4 (after DZ2 and DZ3)
and DZ5 → DZ6 → DZ7 (after DZ2), then DZ8, then DZ9.

## Open questions for the owner

1. **Audit outcome.** `AuditRecord` records the decision, not whether the tool
   then succeeded. Adding a result-status field is a three-port change. Is
   that wanted, or is the error tracker enough?
2. **CI coverage.** The Python workflow installs `.[dev]` on 3.11, so the
   Deep Agents tests skip in CI. Can the owner add `.[dev,deepagents]` to the
   workflow (workflow files need an owner push)? DZ3 and DZ4 need no extra and
   run in CI as they are.
3. **Deny behaviour.** A deny is returned to the model as an error tool
   result. Should a harness be able to stop the run on the first deny instead
   (for example a `stop_on_deny` flag that raises)?
4. **Remote and compiled subagents** are refused. Is that acceptable for the
   first consumer, or is one of them needed?
5. **Version range.** Pin `deepagents>=0.7.1,<0.8`, and accept that the extra
   needs Python 3.11 while the core package supports 3.10?
6. **Tool sync v4 in Go and TypeScript.** DZ3 adds v4 to the Python sync only.
   Go `toolsync.Sync` and TypeScript `syncToolManifest` stay on v3. Should
   they get the same change as follow-up work?
