/**
 * Spawn-environment example: prepare the environment for a Pi harness that a
 * parent SDK run spawns, so the child's records land in the parent's trace
 * session.
 *
 * `spawnEnv` only returns the child's environment — it never starts a
 * process. Passing it to Pi (child_process.spawn with `{ env }`) is the
 * harness's job; this example prints the environment instead of running Pi.
 *
 * Prerequisites: a kei-proxy runtime socket reachable through
 * KEI_RUNTIME_SOCKET_PATH with a valid KEI_RUNTIME_TOKEN, a daemon that
 * advertises spawned runs, and the agent run id of the SDK run that spawns
 * the harness (SPAWN_AGENT_RUN_ID).
 */
import {
  KeiProxySocketAuthorizeClient,
  PARENT_AGENT_RUN_ID_ENV,
  PARENT_INSTALLATION_ID_ENV,
  PARENT_TRACE_SESSION_ID_ENV,
} from "@haikeilabs/agentware";

const agentRunId = process.env.SPAWN_AGENT_RUN_ID;
if (!agentRunId) {
  throw new Error("Set SPAWN_AGENT_RUN_ID to the SDK run that spawns the harness");
}

const client = new KeiProxySocketAuthorizeClient();
const session = await client.openSession({
  source: "example",
  externalId: "spawn-pi",
});

// The caller is the SDK run that spawns the harness. `spawnEnv` hands its
// agent_run_id on unchanged and does not call delegate(): the child's run is
// minted by kei-proxy when the child harness authorizes its first call.
const caller = { trusted: false, agent_run_id: agentRunId };

const childEnv = await client.spawnEnv(session, caller, process.env);
await client.closeSession(session);

// A daemon without spawned runs returns the base environment with the stale
// session and parent variables removed, and adds nothing.
console.log("Environment to start Pi with:");
for (const name of [
  PARENT_INSTALLATION_ID_ENV,
  PARENT_TRACE_SESSION_ID_ENV,
  PARENT_AGENT_RUN_ID_ENV,
])
  console.log(`  ${name}=${childEnv[name] ?? "(unset)"}`);
