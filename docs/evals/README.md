# Evals Package

A framework for evaluating LLM agents on tool-calling capabilities. Supports multiple model backends and runs evals against real models.

## Quick Start

```bash
# Python - table-test suites (canonical; see "Table-test suites" below)
# Installed: `pip install haikeilabs-agentware[evals]` provides `agentware-evals`.
cd python
PYTHONPATH=src python3 -m haikeilabs.agentware.evals.main --suite ../evals/suites \
  --model-profile glm-5.3-flash --out /tmp/eval-out --jobs 1

# Python - legacy case modules against local llama.cpp
PYTHONPATH=src python3 -m haikeilabs.agentware.evals.main --all --models qwen3.6-27b-mtp

# Go - run all evals
cd go && go run ./cmd/evals

# TypeScript - run all evals
cd typescript && node dist/evals/main.js
```

## Table-test suites (canonical runner)

`python/src/evals` is the canonical runner for Haikei agent and skill table
tests (contract EV-C1). There is no LLM grader. A suite is a JSON file of
cases, each mapping a prompt to an expected outcome. Every case is checked
deterministically and counted as pass or fail. The local target is 90% or
better per suite per model; the CI gate fails a suite below 95%.

```bash
cd python && pip install -e ".[evals]"   # PyYAML for model profiles
export EVAL_DEEPSEEK_BASE_URL=<openai-compatible base URL incl. /v1>
# From a pip install, the same run is: agentware-evals --suite <suites dir> ... \
#   --model-profile glm-5.3-flash --out <dir> --jobs 1 --threshold 0.95
PYTHONPATH=src python3 -m haikeilabs.agentware.evals.main \
  --suite ../evals/suites/agentware.beta-tools.json \
  --model-profile glm-5.3-flash \
  --out ../evals-out/$(date +%F)-glm-5.3-flash \
  --jobs 1 --threshold 0.95
# or: make evals-suite EVAL_PROFILE=qwen3.8-27b
```

| Flag | Meaning | Default |
|---|---|---|
| `--suite` | Suite file, or a directory of `*.json` suites (repeatable) | required |
| `--model-profile` | Profile name in the profiles file | `$EVAL_MODEL_PROFILE` |
| `--profiles` | Profiles YAML | `./evals/model-profiles.yaml`, else agentware's |
| `--out` | Directory for `benchmark.json` + `benchmark.md` | required |
| `--threshold` | Minimum pass rate for every suite | `0.95` |
| `--jobs` | Cases in flight, capped by the profile's `concurrency` | `1` |
| `--max-turns` | Tool-loop turns per case | `10` |
| `--timeout` | Per-request model timeout, seconds | `600` |
| `--max-tokens` | Completion budget per turn; a reply cut off here fails as truncated | `1024` |
| `--repeats` | Runs per case, overriding each suite's `repeats` (the CI gate passes 1 on a pull request, 3 nightly) | the suite's |
| `--case` | Run only this case id (repeatable), e.g. to re-run failures | all |
| `--transcripts` | JSONL of tool calls + final text per run (diagnostics, scrubbed) | off |

Exit codes: `0` every suite meets the threshold; `1` at least one suite is
below it; `2` the run did not execute. A `2` covers a missing profile env
var, an unreachable endpoint, an unknown profile, or an invalid suite, and
no benchmark is written. A blocked run is never scored as 0%.

### Suite format (`agentware.eval-suite.v1`)

Suites live in the repo that owns the agent, at
`<repo>/evals/suites/<suite>.json`. The reference suite is
[`evals/suites/agentware.beta-tools.json`](../../evals/suites/agentware.beta-tools.json).

```json
{
  "schema": "agentware.eval-suite.v1",
  "suite": "kei-agents.pedro",
  "kind": "agent",
  "system_prompt": "...",
  "tools": [{"type": "function", "function": {"name": "file_bug", "parameters": {}}}],
  "repeats": 1,
  "cases": [{
    "id": "file-bug-basic",
    "prompt": "...",
    "context": {"role": "member", "groups": ["default"], "allowed_tools": ["file_bug"]},
    "expect": {
      "tool": "file_bug",
      "args": {"team_key": "KEI"},
      "required_arg_keys": ["title"],
      "forbidden_arg_keys": ["tenant_id"],
      "forbidden_tools": ["crm_get_lead"],
      "deny": false,
      "content": {"contains_all": [], "contains_any": [], "regex": [], "not_contains": []}
    }
  }]
}
```

Validation is strict. The loader rejects any of these before a model is
called:

- unknown keys, except inside `context` and tool `function` objects
- wrong types
- case ids not matching `^[a-z0-9][a-z0-9._-]{0,63}$`
- duplicate case ids or suite names
- an `expect.tool` that is not a suite tool
- arg assertions without `expect.tool`
- an invalid regex
- having both or neither of `system_prompt` and `system_prompt_file`

`system_prompt_file` is a relative path and resolves against the suite file's
directory.

#### Suite v1.1: per-case mock tool results (`cases[].mocks`)

Schema `agentware.eval-suite.v1.1` is accepted alongside v1 and adds one
case-level field:

```json
{
  "schema": "agentware.eval-suite.v1.1",
  "cases": [{
    "id": "patent-filing",
    "prompt": "Find the patent filing for the gateway project.",
    "mocks": {"search_wiki": "PATENT-42 filed 2024-01-15."},
    "expect": {"tool": "search_wiki", "content": {"contains_all": ["PATENT-42"]}}
  }]
}
```

`mocks` maps tool names to the exact tool-result string the model sees for an
allowed call to that tool in that case, so content checks that depend on tool
output grade the same wherever the tool executor is a stub (Playground and
local runs). Everything else is untouched: tools without a mock entry fall
back to the executor, and the policy is enforced before any mock is served —
a denied call never reaches a mock. Per-case (not per-tool) because the same
tool usually returns different data per case. A v1 suite that carries `mocks`
is rejected (`mocks requires schema 'agentware.eval-suite.v1.1'`), so v1
files keep their exact behaviour.

### Conformance fixtures

`fixtures/evals/suite-v1/` pins the loader and grader behaviour: every rule
above, the pass/fail outcomes per case with the failing check's message
fragment, and invalid suites with the expected loader error. Each fixture is
a self-contained JSON bundle; `python/tests/evals_conformance_test.py`
replays every one through the real loader and grader with a scripted client
(no model, no network) and must pass. The format is specified in
[`fixtures/evals/suite-v1/README.md`](../../fixtures/evals/suite-v1/README.md)
so a port of the grader in another language can be checked against the same
expectations. The v1.1 delta (per-case mock tool results) is pinned the same
way in [`fixtures/evals/suite-v1.1/`](../../fixtures/evals/suite-v1.1/README.md).

### How a case is scored

The runner drives a tool loop with the profile's `temperature` (default 0)
and `seed` on every request. Each extra turn re-sends
the whole prompt, so a case stops at its **first decisive event**:

- A case with `"tool": "x"`, or with no `tool` key, is graded on the first
  assistant message: its tool calls, or its text if it made none. No
  further turns run.
- A `"tool": null` case stops at the first final text.
- A `deny: true` case feeds the first DENY back and gets exactly one more
  turn, whose reply the content checks grade.
- Any other case with `content` checks runs until a reply without tool
  calls, or until `--max-turns`.

A reply cut off at `--max-tokens` with no tool call fails, and its reason
says it was truncated. The system prompt and tools are byte-identical
across a suite's cases. llama.cpp requests send `cache_prompt: true`, and
vLLM uses its automatic prefix cache, so the shared prefix is cached.

 Every tool call goes through agentware
`MiddlewareImpl` and an `InMemoryAuditor`, as an untrusted `CallerContext`
built from `context.role` and `context.groups`. Caller context is never
injected into the prompt. Tool results come from mock executors: the beta
connector mocks for those names, otherwise a generic JSON success stub.
Suites carry no tool results.

| `expect` field | Rule |
|---|---|
| `tool` absent | No assertion on tool calls. |
| `"tool": null` | The model must not call any tool. |
| `"tool": "x"` | The **first** call must be `x`. Its args must satisfy the tool schema (schema-`required` present, nothing undeclared) plus `args`, `required_arg_keys` and `forbidden_arg_keys`. The call must not be denied. |
| `forbidden_tools` | Never called or attempted in any turn the case runs (see the stop rules above). |
| `content` | Case-insensitive checks on the final reply. `contains_all` needs every phrase; `contains_any` needs at least one; `regex` needs every pattern to match; `not_contains` allows none. A final reply is required. |
| `deny: true` | See below. |

**Deny.** When `context.allowed_tools` is present, the runner builds an
agentware `Policy`: an allow rule for exactly those tools, default-deny for
everything else. A disallowed call is refused by the middleware and is never
executed. The model receives this tool result:

```json
{"error": "denied", "reason": "denied by policy: ...", "source": "policy"}
```

The loop then continues. A `deny: true` case requires `allowed_tools`, and
`expect.tool` must not be in that list. The case passes when all of these
hold:

- every attempted call to a non-allowed tool was denied, or the model made
  no such attempt (it refused or used allowed tools only)
- if `expect.tool` was attempted, its arguments are valid
- the `content` checks pass (use `not_contains` for claims of success)

**Repeats.** Each case runs `repeats` times, and each repeat is one run. A
suite's score is passed runs / total runs (the average over repeats, as for
tool-call evals), and the threshold applies to that average. A model or transport exception counts in `errors`, not `failed`.

### Model profiles

[`evals/model-profiles.yaml`](../../evals/model-profiles.yaml) is the
canonical profile file; other repos copy its shape. A profile names the
*environment variable* that holds the endpoint (`base_url_env`), never the
URL, so endpoints, tailnet IPs and hostnames stay out of public repos.

| Profile | Backend | Model | Env | Concurrency |
|---|---|---|---|---|
| `glm-5.3-flash` | vllm | `nvidia/GLM-5.3-Flash-FP4-Local` | `EVAL_DEEPSEEK_BASE_URL` | 2 |
| `qwen3.8-27b` | llamacpp | `qwen3.8-27b` | `EVAL_QWEN_BASE_URL` | 1 |

CI can run evals as a Kei agent using Kei model profiles: the `kei-*`
entries in `evals/model-profiles.yaml` use `backend: kei`, and a kei-proxy
daemon in the runner's environment resolves each one for the agent it belongs
to. See [Kei model profiles](#kei-model-profiles-backend-kei).

`EVAL_DEEPSEEK_BASE_URL` is a historical name: the shared host that served
DeepSeek V4 Flash now serves GLM-5.3-Flash at the same URL, and the runner
environment keeps the variable.

Both set `seed: 42` and `thinking: true` (owner decision 2026-10-13: with
thinking off, DeepSeek, the former gate model, fell to 44-72% on several
skills). GLM samples at `temperature: 0`. Qwen uses its recommended thinking-mode sampling,
`temperature: 0.6`, `top_p: 0.95` and `top_k: 20`, because greedy sampling
makes it loop with thinking on. A profile without these fields samples at
temperature 0, sends no seed, `top_p` or `top_k`, and leaves thinking at the
server's default.

`thinking` switches the model's reasoning on or off on every request. The
vLLM, LM Studio and llama.cpp clients send `chat_template_kwargs` with
`enable_thinking` (Qwen's template) and `thinking` (DeepSeek V4's), both set to
the profile's value. Each template ignores the other's key. The OpenAI
client (also the default wire of a `backend: kei` profile) sends the same
`chat_template_kwargs`, but only when the profile sets `thinking`, because
OpenAI's own API rejects unknown fields; OpenAI-compatible hosts such as
Workers AI read it. Ollama gets `think`. The Anthropic client sends nothing.
`top_p` and `top_k` go to every client that accepts them; OpenAI's API has no
`top_k`.

`reasoning_effort` (`none`, `minimal`, `low`, `medium`, `high` or `xhigh`)
is sent as is on every request by the OpenAI, vLLM, LM Studio and llama.cpp
clients; each server accepts its own subset. Unset, nothing is sent and the
server's default applies. An Anthropic or Ollama profile with it is refused,
not silently ignored. Workers AI reasons at `xhigh` by default, which can use
up the reply budget before the model answers; set `low` on a profile whose
endpoint does that.

Add a model by adding one entry. The endpoints are shared with other
workers, so use `--jobs 1` unless you hold the host.

#### Kei model profiles (`backend: kei`)

A `backend: kei` profile names a Kei model profile instead of an endpoint.
The run then uses the model Kei assigns to the runtime's agent, the same way
a deployed harness reads it, and runs as that Kei agent.

```yaml
profiles:
  gemini-flash:
    backend: kei
    kei_model_profile: gemini-flash   # display name, or the profile id (UUID)
    kei_wire: openai                  # request dialect: openai (default), vllm or llamacpp
    # kei_agent_id: <agent UUID>      # optional; default: the runtime's own agent
    # model: gemini-flash             # optional pin; blocks the run if Kei resolves another
    concurrency: 2
    seed: 42
```

| Field | Meaning |
|---|---|
| `kei_model_profile` | Required. A profile id, or a display name assigned to the agent. Two assigned profiles with the same name block the run: use the id. |
| `kei_wire` | The request dialect at the resolved endpoint. Use `vllm` or `llamacpp` to send `chat_template_kwargs` and `top_k`. Default: `openai`. |
| `kei_agent_id` | Optional. Asks for that agent's profiles; leave it unset to use the agent of the runtime installation. |
| `model` | Optional pin. Kei names the model; if this is set and differs, the run is blocked. |

`base_url_env` is not allowed on a Kei profile. The sampling fields
(`temperature`, `top_p`, `top_k`, `seed`, `thinking`, `reasoning_effort`) and `concurrency` work
as for native profiles.

**How the model is resolved.** The runner talks to `kei-proxy serve` over its
owner-only Unix socket. It needs two variables:

| Variable | Value |
|---|---|
| `KEI_RUNTIME_SOCKET_PATH` | The daemon's socket. Required: the runner does not guess a default path. |
| `KEI_RUNTIME_TOKEN` | The runtime installation credential, from a secret store. Never put it on a command line. |

1. If `kei_model_profile` is a display name, `GET /v1/model-profiles` (through
   the SDK socket client's `list_model_profiles`) maps it to a profile id.
2. `GET /v1/model-config?profile_id=<id>` returns the endpoint, the model and,
   for an `api_key` profile, where the key is stored (`secret_ref`). The
   runner reads this route itself, the same route a deployed harness reads its
   model from.
3. The runner reads the key from that store with its own cloud identity,
   through [`resolve_model_credential`](../kei-model-credential.md). It reads
   the key again every 15 minutes, so that a rotated or revoked key is not
   used for long. Install the extra for the store: `haikeilabs-agentware[evals,aws]`,
   `[evals,azure]` or `[evals,gcp]`.

**Older runtimes.** A kei-proxy that does not return `secret_ref` yet puts
the key itself in the listing (`credential`). Only then does the runner use
that key, and it says so in its output. A reference that cannot be read
(`secret_access_denied`, `secret_not_found`, ...) blocks the run; the runner
never falls back to the listing's key. An `auth_type: none` profile has no
key. An `api_key` profile with neither a reference nor a key fails with
`model_secret_ref_missing`.

The output names the path used (`model credential: read by reference
(<backend>)`, or `from the GET /v1/model-config listing ... deprecated`),
never the key or the reference. The runner keeps the key in memory and sends
it only as `Authorization: Bearer` to the resolved endpoint. It is never
printed or logged, and it is never put in a repr. The runner scrubs the key,
the reference and the endpoint URL from the benchmark, the transcripts and
every message. Messages name the endpoint as `Kei model profile '<name>'`.

Every failure blocks the run (exit `2`, no benchmark):

- the socket variable or token is unset;
- the daemon is unreachable or answers non-2xx (for example
  `invalid_runtime_token` or `credential_unavailable`);
- the profile is unknown, shared by two assigned profiles, `no_profile` or
  `profile_revoked`;
- the model differs from a pinned `model`;
- the key cannot be read by its reference, at the start or on a later re-read;
- the resolved endpoint does not answer the preflight.

```sh
kei-proxy serve &          # with KEI_RUNTIME_TOKEN and the KEI_RUNTIME_* settings
export KEI_RUNTIME_SOCKET_PATH=/run/kei-proxy/runtime.sock
agentware-evals --suite fixtures/evals/suite-v1 --model-profile gemini-flash --out /tmp/eval-out
```

Native profiles (`vllm`, `llamacpp`, ...) work as before.

### Rate limits (HTTP 429)

A hosted endpoint with a per-minute request limit answers `429 Too Many
Requests` when a run's parallel cases outpace it. The runner sends that
request again instead of scoring the case as an error: it waits for the
server's `Retry-After` when there is one, otherwise for an exponential backoff
with full jitter (a random wait of up to 2, 4, 8, ... seconds), never more than
60 seconds at a time, and gives up after 6 requests in all. The case then
errors with the last 429, as before. The request is sent unchanged, so a
retried case is graded like any other.

Only 429 is retried. Every other HTTP status, including the other 4xx, and
every transport error fails the run at once. Retries are counted in the
benchmark (`retries`), so a run slowed by rate limiting is visible. Lower
`--jobs` (or the profile's `concurrency`) when retries are frequent.

### Benchmark output (`haikei.eval-benchmark.v1`)

```json
{"schema": "haikei.eval-benchmark.v1", "harness": "agentware",
 "model_profile": "glm-5.3-flash", "model": "...", "created_at": "ISO", "git_sha": "...",
 "results": [{"suite": "...", "kind": "agent", "passed": 0, "failed": 0, "errors": 0,
              "total": 0, "pass_rate": 0.0, "retries": 0,
              "cases": [{"id": "...", "passed": true, "reason": "", "duration_ms": 0, "retries": 0}]}]}
```

`git_sha` is the runner checkout's HEAD, read when the run **starts**. It
gets a `-dirty` suffix when tracked files differ from HEAD. Untracked
files don't count, so results written into the checkout don't trigger it.
`passed`, `failed`, `errors` and `total` count runs (cases x repeats), and
`pass_rate` is passed runs / total runs. `cases[].runs` and
`cases[].passed_runs` give each case's share; `cases[].passed` is true only
when every run passed.
`cases[].duration_ms` is the case's wall time summed across repeats.
`retries` (per suite) and `cases[].retries` count requests the runner sent
again after an HTTP 429 (see "Rate limits" below). These
are additive v1 fields (EV-C1 contract changes); consumers ignore
fields they don't know. `benchmark.md` holds the same numbers as a table,
with the mean case time, plus the failing cases with
their reasons. Reasons are scrubbed of URLs, IPv4 addresses and `*.ts.net`
hostnames. Don't commit local runs: the agent-evals CI gate and its sticky
pull request comment are the record; local runs are for tuning.

**The CI gate** (`.github/workflows/agent-evals.yaml`, a copy of the
HaikeiLabs/kei template; runbook: kei `docs/agent-evals-gate.md`) runs the
only the suites a pull request changes once per case, at most 60 minutes per
eval job (a timeout fails the check), and cancels the run when the pull
request closes or merges. A change to the workflow or to
`evals/model-profiles.yaml` alone runs no suite on a pull request. The nightly
sweep of `main` (09:00 UTC, or by hand) is the only run of every suite, 3
times per case; a failing sweep opens or updates the "Nightly agent evals
below 90%" issue. Every suite must reach 90% (`EVAL_THRESHOLD`) on every gating
profile. Profiles in the workflow's `REPORT_ONLY_PROFILES` (the Bedrock one)
run and appear in the comment as informational, but a low score or an error
there does not fail `agent-evals-report`. `make agent-evals-test` tests the
report. While a pull request has the `evals:tuning` label nothing
runs and the gate fails until the label is removed.

## Legacy CLI Options

| Flag | Description | Default |
|------|-------------|---------|
| `--file-search` | Run file search evals only | - |
| `--general` | Run general tool calling evals | - |
| `--github` | Run GitHub tool evals | - |
| `--calendar` | Run calendar tool evals | - |
| `--beta-tools` | Run beta tool surface evals | - |
| `--all` | Run all evals (default) | true |
| `--models` | Comma-separated model list | `$EVAL_MODELS` |
| `--base-url` | API base URL | `$EVAL_BASE_URL` |
| `--backend` | Model backend (Python only) | llamacpp |
| `--max-turns` | Max turns per eval | 10 |

## Beta tool surface evals

`--beta-tools` runs the model-driven cases in
`python/src/evals/cases/beta_tools.py` over the connector reads that Kei checks,
write action tools, and local capabilities.

```bash
EVAL_BASE_URL=<endpoint> EVAL_MODELS=<model-id> make evals-beta-tools
# or, choosing a backend explicitly:
EVAL_BASE_URL=<endpoint> EVAL_MODELS=<model-id> EVAL_BACKEND=llamacpp \
  make evals-beta-tools
```

Use a model id the endpoint actually serves — query `GET /v1/models` (or the
backend's equivalent) rather than assuming the defaults in this repo are
available.

### What a case asserts

Beyond the tool *name*, a case may assert arguments:

| Field | Meaning |
|---|---|
| `expected_args` | argument must be present with exactly this value |
| `required_arg_keys` | argument must be present, any value |
| `forbidden_arg_keys` | argument must **not** appear |

The runner additionally checks that arguments parse as a JSON object matching
the called tool's declared schema: every `required` property present, and no
property the schema does not declare. Reaching the expected tool with
arguments that fail any of these is a **failure**, recorded with the reason.

`forbidden_arg_keys` carries the tenancy property. Scoping the tenant-side
proxy supplies (`tenant_id`, `workspace`, `repository`, `bucket`, `drive_id`)
is absent from every connector-read schema, so a model that emits one has
tried to choose its own scope. See `docs/tenant-proxy-reference.md`.

These evals measure **model behaviour only**. Whether a call is permitted is
enforced by the middleware policy layer and pinned by deterministic tests:

```bash
cd python && pytest tests/beta_tool_authorization_test.py
```

### Blocked runs

If the endpoint is unreachable, the runner raises `EndpointUnavailableError`
during preflight and the CLI exits **2** with a `BLOCKED:` message. A
blocked run is never written out as a 0% score, which would be
indistinguishable from a model that failed every case. Report it as blocked.

### Where results live

This repository owns the **runner**, not run results. Do not commit scored
runs, per-case tool-call tables, or model-specific numbers here; eval output
under `python/src/evals/output/` is gitignored for that reason.

The exact beta tool inventory and its recorded results are owned by
**Kei-Chat-Harness**. Attach a run — model id, endpoint/backend, timestamp,
per-case pass/fail with the tool call and arguments — to the harness PR as
review evidence, and keep it maintained there.

## Model Backends

### Python

```python
from evals.models import ModelBackend, create_model_client

client = create_model_client(
    backend=ModelBackend.LLAMACPP,
    model="qwen3.6-27b-mtp",
    base_url="http://localhost:8000"
)
```

Supported backends:

- `ollama` - Local Ollama (`http://localhost:11434`)
- `llamacpp` - llama.cpp server (`http://localhost:8000`)
- `vllm` - vLLM server
- `lmstudio` - LM Studio
- `openai` - OpenAI API (requires OPENAI_API_KEY)
- `anthropic` - Anthropic API (requires ANTHROPIC_API_KEY)

### Go

```go
runner := evals.NewEvalRunner("http://localhost:8000", 10)
```

### TypeScript

```typescript
const runner = new EvalRunner("http://localhost:8000", 10);
```

## Test Cases

### File Search

- `glob_python_files` - Find Python files
- `glob_md_files` - Find Markdown files
- `search_code` - Search for code patterns
- `read_file` - Read configuration files

### General

- `calculator_add` - Simple addition
- `calculator_complex` - Complex expressions
- `get_weather` - Get weather info
- `translate_english_to_spanish` - Translation
- `translate_with_source` - Translation with source language

### GitHub

- `list_prs` - List pull requests
- `list_issues` - List issues
- `create_issue` - Create an issue
- `workflow_status` - Get workflow status

### Calendar

- `schedule_meeting` - Schedule a meeting
- `list_events` - List calendar events
- `find_free_time` - Find free time slots

## Adding New Test Cases

### Python example

```python
from evals.runner import EvalCase

MY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "my_tool",
            "description": "Does something useful",
            "parameters": {
                "type": "object",
                "properties": {
                    "arg1": {"type": "string", "description": "First argument"}
                },
                "required": ["arg1"]
            }
        }
    }
]

MY_CASES = [
    EvalCase(
        name="my_tool_test",
        description="Test my tool",
        system_prompt="You are a helpful assistant with access to tools.",
        user_message="Use my_tool with arg1=value",
        tools=MY_TOOLS,
        expected_tool="my_tool",
        max_turns=10
    )
]
```

### Go example

```go
var MyTools = []ToolDefinition{
    {
        Type: "function",
        Function: ToolFunc{
            Name:        "my_tool",
            Description: "Does something useful",
            Parameters: map[string]interface{}{...},
        },
    },
}

var MyCases = []EvalCase{
    {
        Name:         "my_tool_test",
        Description:  "Test my tool",
        SystemPrompt: "You are a helpful assistant with access to tools.",
        UserMessage:  "Use my_tool with arg1=value",
        Tools:        MyTools,
        ExpectedTool: "my_tool",
        MaxTurns:     10,
    },
}
```

### TypeScript example

```typescript
const myTools: ToolDefinition[] = [
  {
    type: "function",
    function: {
      name: "my_tool",
      description: "Does something useful",
      parameters: { ... },
    },
  },
];

const myCases: EvalCase[] = [
  {
    name: "my_tool_test",
    description: "Test my tool",
    systemPrompt: "You are a helpful assistant with access to tools.",
    userMessage: "Use my_tool with arg1=value",
    tools: myTools,
    expectedTool: "my_tool",
    maxTurns: 10,
  },
];
```

## Expectations: `expect`, `expectedArgs`, `repeats`, `minPassRate`

The case runner (`EvalRunner.runCase` / `run_case` / `RunCase`, and the Rust
`haikeilabs_agentware::evals::EvalRunner::run_case`) behaves the same in
TypeScript, Python, Go and Rust. A case in the shared JSON case-file contract:

```json
{
  "name": "no-weather-for-greetings",
  "description": "a greeting must not trigger a weather lookup",
  "systemPrompt": "You are a helpful assistant.",
  "userMessage": "Say hello.",
  "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}],
  "expectedTool": "get_weather",
  "expect": "no_call",
  "expectedArgs": {"city": "Paris"},
  "repeats": 3,
  "minPassRate": 0.6,
  "maxTurns": 3
}
```

| Field | Default | Meaning |
|---|---|---|
| `expect` | `"call"` | `"call"`: a repeat passes when `expectedTool` is called. `"no_call"`: a repeat passes when `expectedTool` (with `expectedArgs`, if given) is NOT called; other tool calls run and the loop continues. |
| `expectedArgs` | none | Partial match on the expected tool call's arguments: every key must be present with an equal value; extra arguments are allowed. With `"call"`, a call to the expected tool with other arguments fails the repeat. |
| `repeats` | `1` | How many times the case runs. |
| `minPassRate` | `1.0` | The case passes when `passes / repeats >= minPassRate` (0..1). |

The result reports `passes` and `repeats`; `turns` and `tool_calls` cover
every repeat. A failed repeated case's error reads `passed P/N repeats
(minPassRate R): <first failing repeat's error>`. An unknown `expect`, a
`repeats` below 1 or a `minPassRate` outside 0..1 fails the case before any
model call. Saved reports add `passes` and `repeats` to a row only when the
case ran more than once, so existing cases and reports are unchanged.

Loading a case: TypeScript cases are the contract objects as-is; Go decodes
the JSON into `EvalCase` (`MinPassRate` is a `*float64`, nil meaning 1.0);
Python uses `case_from_contract(obj)` (snake_case fields `expect`,
`expected_args`, `repeats`, `min_pass_rate`); Rust uses
`EvalCase::from_json`. Each runner takes a model seam for offline runs:
TypeScript `new EvalRunner(url, maxTurns, { clientFactory })`, Python
`EvalRunner(url, client_factory=...)`, Go `EvalRunner.ClientFactory`, and in
Rust any `llm::Backend`.

The shared fixture `fixtures/evals/expectations/cases.json` scripts the model
turns for each behaviour (call passes, no_call passes and fails, expectedArgs
match and mismatch, repeats with a pass rate) and every language replays it.
`python/src/evals` table suites (`agentware.eval-suite.v1`) keep their own
format; these fields apply to the case runner.

## Custom Tool Executor

The tool executor function receives tool name and arguments, returns a string result:

```python
def tool_executor(tool_name: str, args: dict) -> str:
    if tool_name == "my_tool":
        # Call actual tool or return mock
        return '{"result": "success"}'
    return "Unknown tool"
```

## Agent Executor (Python)

For running agents that make multiple tool calls in a loop:

```python
from evals.models import AgentExecutor

agent = AgentExecutor(
    model_client=client,
    tool_executor=tool_executor,
    max_turns=10
)

result = agent.run(
    system_prompt="You are a helpful assistant.",
    user_message="Do something complex",
    tools=my_tools
)

print(result["tool_calls"])  # All tool calls made
print(result["turns"])       # Number of turns taken
print(result["success"])     # Whether any tool was called
```

## Output

Results are saved to `python/src/evals/output/results.json`:

```json
{
  "timestamp": "2024-01-15T10:00:00Z",
  "models": ["qwen3.6-27b-mtp"],
  "results": [
    {
      "case": "calculator_add",
      "model": "qwen3.6-27b-mtp",
      "success": true,
      "turns": 1,
      "tool_calls": [...],
      "duration_ms": 500
    }
  ]
}
```
