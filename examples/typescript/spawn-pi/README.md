# spawn-pi

Prepare the environment for a **Pi harness that a parent SDK run spawns**, so the
child's records land in the parent's trace session. It uses the Agentware
socket client's `spawnEnv`, which returns the child's environment and never
starts a process.

`spawnEnv` asks kei-proxy where the session's trace position is
(`GET /v1/session`), removes `KEI_SESSION_ID` and every inherited
`KEI_PARENT_*` variable from the base environment, and adds
`KEI_PARENT_INSTALLATION_ID`, `KEI_PARENT_TRACE_SESSION_ID`, and
`KEI_PARENT_AGENT_RUN_ID` when — and only when — the daemon returned a trace
position. The caller's own `agent_run_id` is handed on unchanged and
`delegate()` is not called: the child's run is minted by kei-proxy when the
child harness authorizes its first call.

## Run

Requires Node.js 22.18+.

```sh
npm --prefix ../../../typescript ci
npm --prefix ../../../typescript run build
npm install
SPAWN_AGENT_RUN_ID=<the SDK run that spawns the harness> npm start
```

`KEI_RUNTIME_SOCKET_PATH` and `KEI_RUNTIME_TOKEN` are read by the socket
client from the environment, as in any harness.

To actually start Pi, pass the returned environment to `child_process.spawn`:

```ts
import { spawn } from "node:child_process";

spawn("pi", args, { env: childEnv, stdio: "inherit" });
```

The example is not covered by CI.
