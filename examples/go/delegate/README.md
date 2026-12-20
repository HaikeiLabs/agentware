# Go delegation

A root agent makes one tool call that Kei checks, delegates once, and the child
agent makes one more. The two calls form a two-level run tree: a root run with
one child.

## Layout

- `main.go`: wiring. Connects to the kei-proxy socket and prints the run IDs
- `agent/agent.go`: the two calls that Kei checks and the `Delegate()` between them
- `agent/agent_test.go`: unit tests with a fake authorize client

## How it works

1. `middleware.NewCallerContext()` starts the root run and mints its
   `agent_run_id` (a UUIDv7).
2. `root.Delegate("")` returns the child's context: a new `agent_run_id`, with
   `parent_agent_run_id` set to the root's. The invoking user is unchanged.
3. `KeiProxyEvaluator` sends both IDs on each authorize call over the socket.
   The root call has `linkage=none` and the child call has `linkage=sdk`.
4. The `echo` tool runs only after an explicit allow. The example stops at the
   first denial.

The example always uses the socket. The `kei-proxy authorize` subprocess client
does not send run IDs.

## Run offline

From the repository root, start the shared fake socket in one terminal:

```bash
python3 fixtures/kei/fake-kei-proxy-socket.py ./.runtime.sock --audit ./.runtime-audit.jsonl
```

Then, in another terminal:

```bash
cd examples/go/delegate
KEI_RUNTIME_SOCKET_PATH=../../../.runtime.sock KEI_RUNTIME_TOKEN=offline-example-token go run .
```

The run IDs differ on every run:

```text
root  agent_run_id=01a28a59-f111-7b0c-a812-6e300a53fb18 parent_agent_run_id=none
      tool=echo decision=allow policy_id=fake-allow-echo reason_code= output="hello from the root agent"
child agent_run_id=01a28a59-f113-7dee-823b-f1fff7c5477d parent_agent_run_id=01a28a59-f111-7b0c-a812-6e300a53fb18
      tool=echo decision=allow policy_id=fake-allow-echo reason_code= output="hello from the child agent"
```

The fake socket ignores the run IDs, so this checks the example and not the
run tree.

## Run against a runtime installation

> **The run tree needs kei-proxy 0.21.1 or later.** It lists `trace_v1` in the
> session's features, and the SDK sends the run IDs only then. With an older
> kei-proxy the calls still work, but the run IDs are printed and never sent.

1. Follow the [runtime setup guide](../../../docs/getting-started/runtime-setup.md)
   for a runtime installation in your Kei organization (for example, the
   Soypete Tech org). Register the `echo` tool and allow it for a group your
   user is in. If the installation already has registered tools, set
   `"sync_mode": "merge"` in the manifest: the default, `replace`, removes them.
2. Start `kei-proxy serve`. Set `KEI_RUNTIME_SOCKET_PATH` to its socket, and
   have your secret manager supply `KEI_RUNTIME_TOKEN`.
3. Run the example as a user linked to the installation. `--source` and
   `--user` must match the linked identity, or the call is denied with
   `reason_code=subject_unlinked`:

```bash
cd examples/go/delegate
go run . --source SOURCE --user USER_ID
```

`--socket PATH` overrides `KEI_RUNTIME_SOCKET_PATH`.

Output of a run against kei-proxy 0.21.1, with the IDs replaced by example
values. The child's `parent_agent_run_id` is the root's `agent_run_id`:

```text
root  agent_run_id=01900000-0000-7000-8000-000000000001 parent_agent_run_id=none
      tool=echo decision=allow policy_id=00000000-0000-4000-8000-000000000001 reason_code= output="hello from the root agent"
child agent_run_id=01900000-0000-7000-8000-000000000002 parent_agent_run_id=01900000-0000-7000-8000-000000000001
      tool=echo decision=allow policy_id=00000000-0000-4000-8000-000000000001 reason_code= output="hello from the child agent"
```

### What to look for

In the Kei console, open **Agents** → **Runtime sessions** and choose the newest
session for the installation. It should show a root run with one child run:

- the child has `linkage=sdk`
- the two run IDs match the ones the example printed

Audit records are sent in batches, so allow a few minutes. kei-proxy assigns the
`trace_session_id` and does not return it to the SDK, so the example cannot
print it. Find the session by its time and run IDs.

## Tests

```bash
cd examples/go/delegate
go vet ./...
go test ./...
```
