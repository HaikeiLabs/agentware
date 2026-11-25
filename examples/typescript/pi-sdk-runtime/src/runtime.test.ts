import assert from "node:assert/strict";
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import test from "node:test";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Action, keiProxyToolArgsDigest } from "@haikeilabs/agentware";
import type { CallerContext, Decision, LocalPolicyEvaluator } from "@haikeilabs/agentware";
import { createDemoRegistry } from "./demo-tool.js";
import { connectLocalKeiRuntime } from "./local-runtime.js";
import { createPiToolAdapters } from "./runtime.js";

const caller: CallerContext = {
  trusted: true,
  user_id: "user-123",
  invoking_subject: "user-123",
  session_id: "session-456",
};

function policyFor(decision: Decision, onEvaluate = () => {}): LocalPolicyEvaluator {
  return {
    evaluate() {
      onEvaluate();
      return decision;
    },
  };
}

function decision(action: Action): Decision {
  return {
    action,
    rule: "test-rule",
    reason: "test decision",
    timestamp: new Date(),
  };
}

async function invoke(tool: ReturnType<typeof createPiToolAdapters>["tools"][number]) {
  return tool.execute(
    "tool-call-1",
    { message: "private caller content" },
    undefined,
    undefined,
    {} as never,
  );
}

test("selected host tool executes after authorization and audits only a digest", async () => {
  const registry = createDemoRegistry();
  const { tools, auditor } = createPiToolAdapters({
    toolIds: ["demo.echo"],
    registry,
    policy: policyFor(decision(Action.ALLOW)),
    caller,
  });

  assert.deepEqual(tools.map((tool) => tool.name), ["demo.echo"]);
  const result = await invoke(tools[0]!);
  assert.equal(result.isError, false);
  assert.equal(JSON.stringify(result).includes("private caller content"), true);

  const records = auditor.query();
  assert.equal(records.length, 1);
  assert.deepEqual(records[0]?.args, {
    sha256: keiProxyToolArgsDigest({ message: "private caller content" }),
  });
  assert.equal(JSON.stringify(records).includes("private caller content"), false);
});

test("policy denial blocks host execution and strips one-time links from audit and result", async () => {
  let invoked = false;
  const registry = createDemoRegistry(() => { invoked = true; });
  const denyDecision: Decision = {
    ...decision(Action.DENY),
    connect: { url: "https://secret.example/connect" },
    enrollment: { url: "https://secret.example/enroll" },
    redacted_args: { message: "filtered content" },
  };
  const { tools, auditor } = createPiToolAdapters({
    toolIds: ["demo.echo"],
    registry,
    policy: policyFor(denyDecision),
    caller,
  });

  const result = await invoke(tools[0]!);
  assert.equal(result.isError, true);
  assert.equal(JSON.stringify(result).includes("secret.example"), false);
  assert.equal(invoked, false);
  assert.equal(JSON.stringify(auditor.query()).includes("secret.example"), false);
  assert.equal(JSON.stringify(auditor.query()).includes("filtered content"), false);
});

test("untrusted or unauthenticated callers fail closed before policy evaluation", async () => {
  for (const untrustedCaller of [
    { ...caller, trusted: false },
    { ...caller, invoking_subject: undefined, user_id: undefined },
    { ...caller, session_id: undefined },
  ]) {
    const registry = createDemoRegistry();
    let policyCalled = false;
    const { tools, auditor } = createPiToolAdapters({
      toolIds: ["demo.echo"],
      registry,
      policy: policyFor(decision(Action.ALLOW), () => { policyCalled = true; }),
      caller: untrustedCaller,
    });

    const result = await invoke(tools[0]!);
    assert.equal(result.isError, true);
    assert.equal(policyCalled, false);
    assert.equal(auditor.query()[0]?.decision.action, Action.DENY);
  }
});

test("policy errors fail closed", async () => {
  const registry = createDemoRegistry();
  const { tools } = createPiToolAdapters({
    toolIds: ["demo.echo"],
    registry,
    policy: { evaluate: async () => { throw new Error("policy unavailable"); } },
    caller,
  });

  const result = await invoke(tools[0]!);
  assert.equal(result.isError, true);
  assert.match(JSON.stringify(result.content), /denied by policy/);
});

test("local runtime adapter reads owner-only config without calling authorize", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  try {
    await writeFile(configPath, `runtime_token: test-only-secret
`, { mode: 0o600 });
    const runtime = await connectLocalKeiRuntime({
      identitySource: "custom",
      configPath,
      socketPath: join(directory, "runtime.sock"),
    });
    assert.equal(typeof runtime.policy.evaluate, "function");
    assert.equal(typeof runtime.listModels, "function");
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});

test("local runtime adapter refuses group/world-readable config", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  try {
    await writeFile(configPath, `runtime_token: test-only-secret
`, { mode: 0o600 });
    await chmod(configPath, 0o644);
    await assert.rejects(
      connectLocalKeiRuntime({ identitySource: "custom", configPath, socketPath: "/tmp/not-used.sock" }),
      /owner-only Kei runtime config/,
    );
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});

test("agent definitions cannot select tools absent from the host registry", () => {
  assert.throws(
    () => createPiToolAdapters({
      toolIds: ["demo.not-registered"],
      registry: createDemoRegistry(),
      policy: policyFor(decision(Action.ALLOW)),
      caller,
    }),
    /unregistered or non-schema host tool/,
  );
});
