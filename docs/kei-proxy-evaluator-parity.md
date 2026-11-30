# KeiProxyEvaluator parity

`KeiProxyEvaluator` is the fail-closed policy evaluator that asks
`kei-proxy authorize` before a tool call runs (a `PolicyEvaluator` in Python,
Go and Rust; in TypeScript `evaluate` returns a `Promise<Decision>`). Harnesses in every SDK language
need the same answer for the same proxy output. One table holds them to that.

See `docs/fail-closed-design.md` for the design principles: the
decision table, `KEI_PROXY_DISABLED` as fail-closed (never an allow switch),
the split between protected tool calls and local calls that Kei doesn't
check, and testing patterns that
inject a fake evaluator.

## The shared table

| File | Role |
| --- | --- |
| `fixtures/kei/policy.v1.json` | Seeded, synthetic policy: one org, one workspace, one agent, three users (linked member, linked admin, unlinked chat user), three GitHub tools and their allow, deny and enrollment rules. |
| `fixtures/kei/authorize-cases.v1.json` | The parity table. Each case gives a tool call, the fake proxy's stdout, stderr and exit code, and the expected action, reason class, rule, enrollment, and any `reason_code` / `hint` (null means absent). Some cases also pin the exact argv. |
| `fixtures/kei/fake-kei-proxy.sh` | The fake kei-proxy. A test copies it into a temp dir next to the case's `stdout`, `stderr` and `exit_code` files (plus `hang` for the timeout case). It prints the canned answer and records its `argv` and `env`; in `hang` mode it backgrounds a grandchild and records its pid in `hang_pid`. It uses absolute command paths because the child has no PATH. It makes no network calls. |

Every language reads these files from the repo root; there are no mirrored
copies to drift. A change to any of them is a contract change: update all
four ports in the same stack.

## The contract

The kei-proxy authorize output:
stdout is one JSON object, `decision` plus optional `reason`, `reason_code`,
`hint`, `service`, `credential` and `enrollment`. The SDK carries `reason_code`
and `hint` onto `Decision` unchanged when present. For remediation wording,
see the deny reason table in the kei-proxy README. It exits 0 for `allow` and
`enrollment_required`, and exits 1 for `deny`. Every error also exits 1, with
nothing on stdout and a diagnostic on stderr.

| Proxy result | Action | Reason class | Enrollment | Connect |
| --- | --- | --- | --- | --- |
| `allow` / `permit` (any case), exit 0 | ALLOW | `allow` | — | — |
| `deny` | DENY | `deny` | carried when a JSON object | carried when a JSON object |
| `enrollment_required` (legacy) | DENY | `enrollment_required` | carried when a JSON object | carried when a JSON object |
| `decision` missing, null or `""` | DENY | `no_decision` | — | — |
| any other decision, or a non-string one | DENY | `unknown_decision` | — | — |
| `allow` with exit 1 | DENY | `exit_mismatch` | — | — |
| exit code other than 0 or 1 | DENY | `proxy_error` | — | — |
| exit 1 with empty stdout | DENY | `proxy_error` | — | — |
| exit 0 with empty stdout | DENY | `empty_response` | — | — |
| stdout not JSON, or JSON but not an object | DENY | `malformed_response` | — | — |
| binary missing or not executable | DENY | `proxy_unavailable` | — | — |
| no answer within the timeout | DENY | `proxy_timeout` | — | — |
| no `KEI_RUNTIME_TOKEN` (the proxy is not spawned) | DENY | `missing_token` | — | — |
| pinned binary drifted: digest mismatch, symlink, non-canonical path or not a regular file (the proxy is not spawned) | DENY | `pin_mismatch` | — | — |

Every reason reads `kei-proxy <class>` or `kei-proxy <class>: <detail>`.
`rule` is the output's `policy_id` (or `policy`) when present, else
`kei-proxy`.

When a proxy response includes a deny `reason_code` or `hint`, the evaluator
preserves both values on `Decision` (`ReasonCode` / `Hint` in Go,
`reason_code` / `hint` in Python and TypeScript). Existing responses without
these fields remain valid. Socket and binary start failures identify the
attempted path and include the proxy-only install command.

Invariants every port asserts on every case:

- **Fail closed.** Only an explicit affirmative with exit 0 allows.
- **No leaks.** The enrollment claim URL, the connect claim URL, the allow-path
  credential, stderr and the runtime token never appear in a Decision reason or
  in a log line. Stdout and stderr are never logged.
- **Token by env only.** `KEI_RUNTIME_TOKEN` reaches the child through its
  environment and never through argv. The child sees only the allowlisted
  parent variables (`child_env.allowlist`) plus explicit extra env. The allowlist includes
  `KEI_RUNTIME_VERSION`, which the harness sets for the runtime. `PATH`,
  `HOME`, secrets such as `DISCORD_TOKEN` and inherited `KEI_PROXY_*`
  identity variables are stripped. The client resolves the executable to an
  absolute path in the parent (a bare name is looked up in the absolute
  entries of the parent `PATH`), so the child needs no `PATH`.
- **Optional binary pin** (`executable_pin`). With an expected SHA-256, the
  client re-proves the binary before every spawn: the path must equal its
  realpath, it is opened with `O_NOFOLLOW`, `fstat` must say regular file, and
  the digest is streamed from that descriptor and compared in constant time.
  Any drift is `pin_mismatch` and nothing is spawned. The hash-then-exec race
  remains; close it by making the binary's directory and its ancestors
  writable only by the deploy owner.
- **Process-group kill.** The child starts in its own process group. On
  timeout the whole group is SIGKILLed, so a grandchild holding stdout cannot
  outlive the call (`expected.group_killed`).
- **Identity by flags.** `--user` is the invoking subject (the human). The
  delegation chain (`--parent-span`, `--delegation-depth`), agent version,
  framework, `--tool-args-digest` (SHA-256 of the sorted-key, ASCII-escaped,
  compact JSON of the args) and `--resources` are passed as flags. The argv
  is pinned by the table.
- **No `--agent-id`.** kei-proxy (0.1.11 and later) resolves the agent from the
  runtime installation, so no client sends `--agent-id` (`argv_forbidden`)
  even when the caller carries an agent id. Socket request serializers also
  omit `agent_id`; the authorize APIs do not accept caller-provided agent IDs.

## Action and resource

The tool-manifest contract authorizes by tool name: kei-proxy resolves the
tool's scope from its registered metadata, and an `action` the caller sends
must equal the registered one (`tool_action_mismatch` otherwise). So tool-call
arguments must never choose the action.

All ports can take trusted registrations through their evaluator registry
option/builder (`ToolRegistry` implements the registry contract). With a
registry:

- the action is the tool's registered `operation_class`, whatever
  `args.action` says;
- the resource is the tool name; path, repo and other arguments do not change
  it;
- a tool missing from the registry is denied without calling kei-proxy
  (reason class `deny`, `reason_code` `tool_not_registered`).

Without a registry (deprecated), the action is the configured default (`execute`),
never `args.action`, and the resource remains argument-derived for compatibility.
`--resources` stays argument-derived in both modes as audit lineage; the
one-shot `kei-proxy authorize` ignores it. Registration is trusted metadata,
not a permission grant: Kei policy remains authoritative.

TypeScript, Python, Go, and Rust tests cover registered action/resource
selection, unregistered-tool denial, and ignoring `args.action`. The shared
subprocess table continues to verify transport and response parity.

Gap: no resource contract exists for path-aware policies. Kei resolves scope
from the registration, not from per-call paths. Until a contract defines a
per-call resource, the SDK does not send one derived from model arguments.

## Ports

| Language | Evaluator | Subprocess client | Table test |
| --- | --- | --- | --- |
| Python | `haikeilabs.agentware.kei.KeiProxyEvaluator` | `KeiProxyAuthorizeClient` (`subprocess.Popen`, `start_new_session=True`, `expected_sha256=`) | `python/tests/kei/authorize_cases_test.py` |
| TypeScript | `KeiProxyEvaluator` (`typescript/src/kei/evaluator.ts`; async `evaluate`) | `KeiProxyAuthorizeClient` (`authorizeClient.ts`; async `spawn`, `detached`, `expectedSha256`) | `typescript/tests/kei-evaluator.test.ts` |
| Go | `evaluator.KeiProxyEvaluator` (`go/kei/evaluator`) | `evaluator.CLIClient` (`exec.CommandContext`, `Setpgid`, stderr discarded, `ExpectedSHA256`) | `go/kei/evaluator/evaluator_test.go` |
| Rust | `haikeilabs_agentware::evaluator::KeiProxyEvaluator` (`rust/agentware-kei/src/evaluator.rs`) | `evaluator::CliClient` (`std::process::Command`, `process_group(0)`, stderr discarded, `expected_sha256`) | `rust/agentware-kei/tests/authorize_cases.rs` |

Python-only tests (the injected-client seam: four-argument clients,
object-shaped results, arbitrary exceptions) stay in
`python/tests/kei/evaluator_test.py`. TypeScript reads `span_id`,
`agent_version`, `framework` and `workspace_id` from `CallerContext.metadata`
(its `CallerContext` has no such fields). Caller-provided agent ID is not part
of the evaluator request in any port. TypeScript also gained the optional
`invoking_subject`, `parent_span` and
`delegation_depth` fields and `Decision.enrollment`. The digest matches
Python byte for byte for strings, integers, booleans, null, arrays and
objects. Floats may serialise differently (`1.0` is `1` in JS).

Go reads the same `caller.Metadata` keys as TypeScript and adds
`Decision.Enrollment`. The table runs serially in every language. Each case
spawns a shell, and running them all at once can exceed the table timeout
(`timeout_ms`, 2s) on a loaded machine.

The fixture-integrity checks (every
derived case agrees with the seeded policy rule it names) run once, in
Python.
