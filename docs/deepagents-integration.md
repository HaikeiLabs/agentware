# Deep Agents integration (design)

Status: design, not implemented. This page is the plan for running LangChain
Deep Agents (`deepagents`, `create_deep_agent`) under Agentware governance. Every
tool call goes through Agentware policy and audit, and the Agentware guardrails
(response validator, step enforcer, error tracker, nudge) act on the agent
loop. The task breakdown at the end is sized for one small pull request per
task.

Python only. Go and TypeScript have no Deep Agents counterpart, so this needs
no cross-port change.

## Versions this design was checked against

The hooks below were read from installed package source, not from memory:

| Package | Version | What this design relies on |
| --- | --- | --- |
| `deepagents` | 0.7.1 (needs Python >= 3.11) | `create_deep_agent(model, tools, *, middleware, subagents, ...)`; `SubAgent` / `CompiledSubAgent` / `AsyncSubAgent` specs; `deepagents.middleware.subagents.GENERAL_PURPOSE_SUBAGENT`; the `task` tool |
| `langchain` | 1.3.14 | `langchain.agents.middleware.AgentMiddleware` with `wrap_tool_call` / `awrap_tool_call`, `wrap_model_call` / `awrap_model_call`, `before_model` / `after_model`; `ModelRequest.override(...)`, `ModelResponse.result` |
| `langgraph` | 1.2.10 | `langgraph.prebuilt.tool_node.ToolCallRequest` (`tool_call`, `tool`, `state`, `runtime`, `override(...)`) |
| `langchain-core` | 1.5.3 | `ToolMessage(status="error")`, `GenericFakeChatModel` for tests |

Two Deep Agents behaviours shape the design:

1. **Parent middleware does not reach subagents.** `create_deep_agent(middleware=...)`
   applies to the main agent only. A declarative `SubAgent` gets only its own
   `spec["middleware"]`. The auto-added `general-purpose` subagent inherits only
   parent middleware whose `name` matches one of its default slots. A
   governance middleware passed only at the top level would leave every
   subagent tool call ungoverned. The integration therefore injects the
   middleware into every subagent spec and supplies the `general-purpose`
   spec itself (see "Subagents and delegation").
2. **Built-in tools are ordinary tools in the tool node.** `ls`, `read_file`,
   `write_file`, `edit_file`, `glob`, `grep`, `execute`, `write_todos` and
   `task` all reach `wrap_tool_call`, so one hook governs them alongside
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
- The integration fails closed: missing identity, no evaluator, an evaluator
  error, and a subagent that cannot be governed all deny.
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
  with the subagent delegation test (DZ6) passing.
- Install: `pip install "haikeilabs-agentware[deepagents]"`.
- Modules:

  | Module | Needs the extra | Contents |
  | --- | --- | --- |
  | `_caller.py` | no | caller resolution and the delegation context variable |
  | `_policy.py` | no | `ToolGate` (decide + audit, fail-closed), deny text, audit-argument redaction, `BUILTIN_TOOLS` |
  | `governance.py` | yes | `AgentwareToolMiddleware` |
  | `guardrails.py` | yes | `GuardrailConfig`, `AgentwareGuardrailsMiddleware` |
  | `agent.py` | yes | `govern_subagents`, `create_governed_deep_agent` |

  The package `__init__` imports the extra-free modules eagerly. It imports
  the rest lazily, and a missing extra raises `ImportError` with the
  install command.
- Tests: `python/tests/deepagents/`, files named `*_test.py`. Files that need
  the extra start with `pytest.importorskip("deepagents")` (or
  `"langchain"`), as `python/tests/operations/adapters_test.py` does.

## How one tool call is governed

`AgentwareToolMiddleware.wrap_tool_call(request, handler)` (and
`awrap_tool_call`) runs these steps for each `ToolCallRequest`:

1. **Tool name and arguments.** `name = request.tool_call["name"]`,
   `args = dict(request.tool_call["args"])`, `call_id = request.tool_call["id"]`.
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
3. **Decision.** `evaluator.evaluate(name, args, caller)`. Any exception from
   the evaluator becomes `Decision(action=DENY, reason_code="evaluator_error")`.
   In the async hook the synchronous evaluator runs in
   `asyncio.to_thread`. `KeiProxyEvaluator` over the socket client already
   drives its async client on a pool thread, and running it inline would
   block the event loop.
4. **Audit.** One `AuditRecord` per call, before execution:
   `session_id`, `tool_name`, `args` (after the `audit_args` sanitizer),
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

All built-in tools are governed. There is no local exemption list, so a
policy has to permit them by name. `_policy.BUILTIN_TOOLS` maps each tool to
an operation class for policy writers and for a later tool manifest:

| Tool | Class | Notes |
| --- | --- | --- |
| `ls`, `read_file`, `glob`, `grep` | `read` | Backend-scoped. The default `StateBackend` keeps files in agent state, not on disk |
| `write_file`, `edit_file` | `write` | Payload arguments are hashed in audit records |
| `execute` | `execute` | Only does anything with a sandbox backend; deny it unless one is intended |
| `write_todos` | `state` | Agent planning state only |
| `task` | `delegate` | Arguments `description`, `subagent_type`. A policy can restrict which `subagent_type` may be started |

Policy names are the bare tool names (`read_file`). See the open questions on
namespacing.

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
LangChain, and DZ6 tests them end to end. If either test fails on a supported
version, the integration does not ship.

### Making sure every subagent is governed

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
  governance middleware attached. Deep Agents skips its own default when a
  spec of that name is present, so the default never runs ungoverned.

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
    **deep_agent_kwargs: Any,
) -> CompiledStateGraph
```

It builds the tool middleware (and the guardrails middleware, when
configured), puts them first in `middleware`, governs the subagents, and
calls `create_deep_agent`. Passing `AgentwareToolMiddleware` straight to
`create_deep_agent` still governs the main agent. The class docstring warns
that subagents then run ungoverned.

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
    evaluator: PolicyEvaluator | None
    auditor: Auditor
    caller: CallerContext | Callable[[Any], CallerContext]   # receives request.runtime
    agent_name: str = "main"
    allow_without_policy: bool = False      # evaluator=None raises ValueError unless True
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

A Kei-governed harness wires the evaluator in the usual way. Sync the tool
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
  guardrail cases in the table above.
- **Commands** (from `python/`): `pip install -e ".[dev,deepagents]"`, then
  `pytest tests/deepagents -q`, `ruff check src/`, `mypy src/`.
- **CI:** the Python workflow installs only `.[dev]`, so tests that need the
  extra are skipped there until the workflow also installs
  `.[dev,deepagents]` (see open questions).

## Eval idea

A small `agentware.eval-suite.v1` suite for a governed deep agent with one
custom read tool and one custom write tool, and a policy that permits the
read tool, `task`, `write_todos` and `read_file`. Cases:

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
`pip install -e ".[dev,deepagents]" && pytest tests/deepagents -q && ruff check src/ && mypy src/`.
"Test command" below names the focused test file.

**DZ1: extra, package skeleton, caller resolution.** No dependency.
- Files: `python/pyproject.toml` (the `deepagents` extra);
  `python/src/haikeilabs/agentware/integrations/__init__.py`;
  `.../integrations/deepagents/__init__.py`;
  `.../integrations/deepagents/_caller.py`;
  `python/tests/deepagents/__init__.py`;
  `python/tests/deepagents/caller_test.py`.
- Adds: `CallerSource` (type alias); `MissingCallerError`;
  `resolve_caller(source, runtime) -> CallerContext` (delegated variable
  first, then the source; empty `invoking_subject` raises
  `MissingCallerError`);
  `call_caller(base, *, tool_call_id, agent_name) -> CallerContext`;
  `delegated(caller, *, subagent) -> ContextManager[CallerContext]`;
  `current_delegated() -> CallerContext | None`.
- Tests (no extra needed): two-hop delegation keeps `invoking_subject` and
  increments depth; `parent_span` is the span of the call that delegated; the
  variable is reset on exit and after an exception; it is visible in
  `asyncio.create_task` and in a thread started with
  `contextvars.copy_context().run`; two sibling tasks that each set it do not
  see each other's value (parallel tool calls); `trusted` is never promoted.
- Test command: `pytest tests/deepagents/caller_test.py -q`.

**DZ2: ToolGate (decide, audit, deny text, redaction).** Depends on DZ1.
- Files: `.../integrations/deepagents/_policy.py`; `__init__.py` (exports);
  `python/tests/deepagents/policy_test.py`.
- Adds: `ToolGate(evaluator, auditor, *, allow_without_policy=False, audit_args=redact_builtin_payloads, on_deny=None)`
  with `decide(tool_name, args, caller) -> Decision`. It is fail-closed on
  missing identity and evaluator exceptions, writes one `AuditRecord` with
  `framework="deepagents"`, and calls `on_deny`. Also
  `deny_text(tool_name, decision) -> str`,
  `redact_builtin_payloads(tool_name, args) -> dict`, and
  `BUILTIN_TOOLS: Mapping[str, str]`.
- Tests (no extra needed): allow, deny, filter; a raising evaluator →
  `evaluator_error`; missing identity → `missing_identity` without calling
  the evaluator; `evaluator=None` without the flag → `ValueError`; audit
  fields; `deny_text` has no URL even when `enrollment` / `connect` carry
  one; payload hashing.
- Test command: `pytest tests/deepagents/policy_test.py -q`.

**DZ3: AgentwareToolMiddleware.** Depends on DZ2.
- Files: `.../integrations/deepagents/governance.py`; `__init__.py` (lazy
  export); `python/tests/deepagents/fakes.py` (`ScriptedChatModel`,
  `RecordingEvaluator`, `RaisingEvaluator`);
  `python/tests/deepagents/governance_test.py`.
- Adds: `GovernanceConfig`;
  `AgentwareToolMiddleware(config)` with `wrap_tool_call`, `awrap_tool_call`
  and `for_subagent(name)`. `task` runs its handler inside `delegated(...)`.
- Tests use `langchain.agents.create_agent` with one custom tool, through
  `invoke` and `ainvoke`: allow runs the tool, deny returns an error
  `ToolMessage` and the tool body never runs, filter merges the redacted
  arguments, and an audit record is written for each.
- Test command: `pytest tests/deepagents/governance_test.py -q`.

**DZ4: guardrails, tool side (step enforcer, error tracker).** Depends on DZ3.
- Files: `.../integrations/deepagents/guardrails.py`; `__init__.py`;
  `python/tests/deepagents/guardrails_tool_test.py`.
- Adds: `GuardrailConfig`;
  `AgentwareGuardrailsMiddleware(config, caller)` with `wrap_tool_call` /
  `awrap_tool_call` only: the prerequisite block with `prerequisite_nudge`,
  `mark_step_complete` on success, the error-tracker block and recording,
  and exception categorisation.
- Tests: a prerequisite is missing, then satisfied; an error-tracker block
  after N failures; an exception is recorded and re-raised; sync and async.
- Test command: `pytest tests/deepagents/guardrails_tool_test.py -q`.

**DZ5: guardrails, model side (response validator, nudges, retries).** Depends on DZ4.
- Files: `.../integrations/deepagents/guardrails.py` (add
  `wrap_model_call` / `awrap_model_call`);
  `python/tests/deepagents/guardrails_model_test.py`.
- Adds: rescue of text tool calls into `AIMessage.tool_calls`; an
  unknown-tool retry with `unknown_tool_nudge`; a terminal-step retry with
  `step_nudge` and rising tier; `RetriesExhaustedError` at the cap. A plain
  final text answer is **not** retried.
- Tests: Qwen XML text rescued into a tool call; a plain final answer
  returned unchanged; an unknown tool retried, then exhausted; a terminal
  nudge appears only in the retry request, not in the final state.
- Test command: `pytest tests/deepagents/guardrails_model_test.py -q`.

**DZ6: create_governed_deep_agent and subagent governance.** Depends on DZ3, DZ5.
- Files: `.../integrations/deepagents/agent.py`; `__init__.py`;
  `python/tests/deepagents/agent_test.py`.
- Adds: `UngovernedSubagentError`;
  `govern_subagents(subagents, tool_middleware, guardrails_middleware=None) -> list[SubAgent]`;
  `create_governed_deep_agent(...)` (signature above), including the
  explicit `general-purpose` spec.
- Tests use `create_governed_deep_agent` with scripted models: `write_todos`
  and `read_file` are audited at depth 0; `task` → a subagent tool call is
  audited at depth 1 with the same `invoking_subject` and
  `parent_span == task call id`, under both `invoke` and `ainvoke`; a denied
  `task` never calls the subagent's model; a `CompiledSubAgent` raises; the
  `general-purpose` subagent carries the governance middleware.
- Test command: `pytest tests/deepagents/agent_test.py -q`.

**DZ7: example and framework-integrations row.** Depends on DZ6.
- Files: `python/examples/deepagents_governed.py` (runs offline with the
  scripted model by default; an `--endpoint` flag switches to an
  OpenAI-compatible `/v1` model); `docs/framework-integrations.md` (a "Deep
  Agents | Python | python/src/haikeilabs/agentware/integrations/deepagents |
  ..." row); this page's status line changed to "implemented".
- Test command: `python examples/deepagents_governed.py` (offline mode exits
  0 and prints the audit records).

## Open questions for the owner

1. **No evaluator configured.** This design refuses to build the middleware
   without `allow_without_policy=True`. `AuditedToolClient` instead allows
   every call when no evaluator is set. Is the stricter default right here?
2. **Built-in tools with no exemptions.** `write_todos` and `ls` then need
   explicit permits. Should state-only tools (`write_todos`) be allowed
   locally (still audited) instead?
3. **Policy names for built-ins.** Bare names (`read_file`) can collide with
   a harness tool of the same name in the tool catalog. Keep them bare, or
   add a prefix option (for example `deepagents.read_file`)?
4. **Audit outcome.** `AuditRecord` records the decision, not whether the tool
   then succeeded. Adding a result-status field is a three-port change. Is
   that wanted, or is the error tracker enough?
5. **CI coverage.** The Python workflow installs `.[dev]` on 3.11, so the
   Deep Agents tests skip in CI. Can the owner add `.[dev,deepagents]` to the
   workflow (workflow files need an owner push)?
6. **Deny behaviour.** A deny is returned to the model as an error tool
   result. Should a harness be able to stop the run on the first deny instead
   (for example a `stop_on_deny` flag that raises)?
7. **Remote and compiled subagents** are refused. Is that acceptable for the
   first consumer, or is one of them needed?
8. **Tool manifest.** Should a helper export the built-in tools as
   `harness_executor` `ToolSpec`s, so kei-proxy can register and govern them
   by name?
9. **Version range.** Pin `deepagents>=0.7.1,<0.8`, and accept that the extra
   needs Python 3.11 while the core package supports 3.10?
