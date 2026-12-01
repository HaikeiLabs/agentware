import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import { chmod, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import test from "node:test";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { Action, keiProxyToolArgsDigest } from "@haikeilabs/agentware";
import type { CallerContext, Decision, LocalPolicyEvaluator } from "@haikeilabs/agentware";
import { createDemoRegistry } from "./demo-tool.js";
import { createFilesystemToolRegistry, FILESYSTEM_READ_TOOL_ID, FILESYSTEM_WRITE_TOOL_ID } from "./filesystem-tools.js";
import { connectLocalKeiRuntime } from "./local-runtime.js";
import { createLocalModelProfileResolver, RUNTIME_ASSIGNED_DEFAULT } from "./model-profile.js";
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

async function invoke(
  tool: ReturnType<typeof createPiToolAdapters>["tools"][number],
  params: Record<string, unknown> = { message: "private caller content" },
) {
  return tool.execute(
    "tool-call-1",
    params,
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

test("Pi filesystem tools use host registration and authorize the normalized path before execution", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-files-test-"));
  const sourcePath = resolve(directory, "notes.txt");
  const destinationPath = resolve(directory, "nested", "created.txt");
  await writeFile(sourcePath, "read through Pi\n");
  const evaluated: Array<{ toolName: string; args: Record<string, unknown> }> = [];
  const registry = createFilesystemToolRegistry(directory);
  const { tools, auditor } = createPiToolAdapters({
    toolIds: [FILESYSTEM_READ_TOOL_ID, FILESYSTEM_WRITE_TOOL_ID],
    registry,
    policy: {
      evaluate(toolName, args) {
        evaluated.push({ toolName, args });
        return decision(Action.ALLOW);
      },
    },
    caller,
  });

  try {
    assert.deepEqual(tools.map((tool) => tool.name), [FILESYSTEM_READ_TOOL_ID, FILESYSTEM_WRITE_TOOL_ID]);
    const manifest = registry.exportKeiToolManifest();
    assert.equal(manifest.tools.find((tool) => tool.name === FILESYSTEM_READ_TOOL_ID)?.operation_class, "read");
    assert.equal(manifest.tools.find((tool) => tool.name === FILESYSTEM_WRITE_TOOL_ID)?.operation_class, "write");

    const readResult = await invoke(tools[0]!, { path: "./notes.txt" });
    assert.equal(readResult.isError, false);
    assert.equal(JSON.stringify(readResult.content).includes("read through Pi"), true);
    assert.equal(evaluated[0]?.toolName, FILESYSTEM_READ_TOOL_ID);
    assert.equal(evaluated[0]?.args.path, sourcePath);

    const writeResult = await invoke(tools[1]!, { path: "nested/created.txt", content: "written through Pi" });
    assert.equal(writeResult.isError, false);
    assert.equal(await readFile(destinationPath, "utf8"), "written through Pi");
    assert.equal(evaluated[1]?.toolName, FILESYSTEM_WRITE_TOOL_ID);
    assert.equal(evaluated[1]?.args.path, destinationPath);
    assert.equal(JSON.stringify(auditor.query()).includes("written through Pi"), false);
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});

test("denied filesystem writes do not create files and path filters cannot retarget a call", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-files-test-"));
  const targetPath = resolve(directory, "denied.txt");
  const redirectedPath = resolve(directory, "redirected.txt");
  try {
    const denied = createPiToolAdapters({
      toolIds: [FILESYSTEM_WRITE_TOOL_ID],
      registry: createFilesystemToolRegistry(directory),
      policy: policyFor(decision(Action.DENY)),
      caller,
    });
    const deniedResult = await invoke(denied.tools[0]!, { path: "denied.txt", content: "must not be written" });
    assert.equal(deniedResult.isError, true);
    await assert.rejects(readFile(targetPath, "utf8"));

    const filtered = createPiToolAdapters({
      toolIds: [FILESYSTEM_WRITE_TOOL_ID],
      registry: createFilesystemToolRegistry(directory),
      policy: policyFor({ ...decision(Action.FILTER), redacted_args: { path: redirectedPath } }),
      caller,
    });
    const filteredResult = await invoke(filtered.tools[0]!, { path: "denied.txt", content: "must not be redirected" });
    assert.equal(filteredResult.isError, true);
    await assert.rejects(readFile(redirectedPath, "utf8"));
    assert.equal(filtered.auditor.query()[0]?.decision.action, Action.DENY);
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});

test("local runtime model config reads the credential only from the authenticated local socket", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  const socketPath = join(directory, "runtime.sock");
  const requests: Array<{ path: string; authorization?: string }> = [];
  const server = createServer((request, response) => {
    requests.push({ path: request.url ?? "", authorization: request.headers.authorization });
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({
      agent_id: "00000000-0000-0000-0000-000000000041",
      profile_id: "00000000-0000-0000-0000-000000000042",
      is_default: true,
      model: "model-test",
      endpoint: "https://provider.example/v1",
      credential: "provider-test-secret",
    }));
  });
  try {
    await writeFile(configPath, "runtime_token: runtime-test-secret\n", { mode: 0o600 });
    const listening = once(server, "listening");
    server.listen(socketPath);
    await listening;

    const runtime = await connectLocalKeiRuntime({
      identitySource: "custom",
      configPath,
      socketPath,
    });
    assert.deepEqual(await runtime.getAssignedModelConfig(), {
      agentId: "00000000-0000-0000-0000-000000000041",
      profileId: "00000000-0000-0000-0000-000000000042",
      isDefault: true,
      model: "model-test",
      endpoint: "https://provider.example/v1",
      credential: "provider-test-secret",
    });
    assert.deepEqual(requests, [{
      path: "/v1/model-config",
      authorization: "Bearer runtime-test-secret",
    }]);
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    await rm(directory, { recursive: true, force: true });
  }
});

test("host model selectors from environment choose an assigned agent and non-default profile", async () => {
  const previousAgentId = process.env.KEI_AGENT_ID;
  const previousProfileId = process.env.KEI_MODEL_PROFILE_ID;
  const agentId = "00000000-0000-0000-0000-000000000051";
  const profileId = "00000000-0000-0000-0000-000000000052";
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  const socketPath = join(directory, "runtime.sock");
  let requestPath = "";
  const server = createServer((request, response) => {
    requestPath = request.url ?? "";
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({
      agent_id: agentId,
      profile_id: profileId,
      is_default: false,
      model: "selected-model",
      endpoint: "https://provider.example/v1",
      credential: "provider-test-secret",
    }));
  });
  try {
    process.env.KEI_AGENT_ID = agentId;
    process.env.KEI_MODEL_PROFILE_ID = profileId;
    await writeFile(configPath, "runtime_token: runtime-test-secret\n", { mode: 0o600 });
    const listening = once(server, "listening");
    server.listen(socketPath);
    await listening;

    const runtime = await connectLocalKeiRuntime({ identitySource: "custom", configPath, socketPath });
    const selected = await runtime.getAssignedModelConfig();
    assert.equal(selected.agentId, agentId);
    assert.equal(selected.profileId, profileId);
    assert.equal(selected.isDefault, false);
    const parsed = new URL(requestPath, "http://local-runtime");
    assert.equal(parsed.pathname, "/v1/model-config");
    assert.equal(parsed.searchParams.get("agent_id"), agentId);
    assert.equal(parsed.searchParams.get("profile_id"), profileId);
  } finally {
    if (previousAgentId === undefined) delete process.env.KEI_AGENT_ID;
    else process.env.KEI_AGENT_ID = previousAgentId;
    if (previousProfileId === undefined) delete process.env.KEI_MODEL_PROFILE_ID;
    else process.env.KEI_MODEL_PROFILE_ID = previousProfileId;
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    await rm(directory, { recursive: true, force: true });
  }
});

test("profile-only selector chooses a profile assigned to the runtime default agent", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  const socketPath = join(directory, "runtime.sock");
  const profileId = "00000000-0000-0000-0000-000000000057";
  let requestPath = "";
  const server = createServer((request, response) => {
    requestPath = request.url ?? "";
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({
      agent_id: "00000000-0000-0000-0000-000000000056",
      profile_id: profileId,
      is_default: false,
      model: "selected-model",
      endpoint: "https://provider.example/v1",
      credential: "provider-test-secret",
    }));
  });
  try {
    await writeFile(configPath, "runtime_token: runtime-test-secret\n", { mode: 0o600 });
    const listening = once(server, "listening");
    server.listen(socketPath);
    await listening;
    const runtime = await connectLocalKeiRuntime({
      identitySource: "custom",
      configPath,
      socketPath,
      modelProfileId: profileId,
    });
    const selected = await runtime.getAssignedModelConfig();
    assert.equal(selected.profileId, profileId);
    const parsed = new URL(requestPath, "http://local-runtime");
    assert.equal(parsed.searchParams.get("agent_id"), null);
    assert.equal(parsed.searchParams.get("profile_id"), profileId);
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    await rm(directory, { recursive: true, force: true });
  }
});

test("local model config fails closed for missing profiles and insecure remote endpoints", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  const socketPath = join(directory, "runtime.sock");
  let responseBody: Record<string, unknown> = { status: "no_profile" };
  const server = createServer((_request, response) => {
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify(responseBody));
  });
  try {
    await writeFile(configPath, "runtime_token: runtime-test-secret\n", { mode: 0o600 });
    const listening = once(server, "listening");
    server.listen(socketPath);
    await listening;
    const runtime = await connectLocalKeiRuntime({ identitySource: "custom", configPath, socketPath });

    await assert.rejects(runtime.getAssignedModelConfig(), /no_profile/);
    responseBody = {
      agent_id: "00000000-0000-0000-0000-000000000041",
      profile_id: "00000000-0000-0000-0000-000000000042",
      is_default: false,
      model: "model-test",
      endpoint: "http://model.example/v1",
      credential: "provider-test-secret",
    };
    await assert.rejects(runtime.getAssignedModelConfig(), /HTTPS/);
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    await rm(directory, { recursive: true, force: true });
  }
});

test("local model config fails closed when the runtime returns a different selected agent", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  const socketPath = join(directory, "runtime.sock");
  let requests = 0;
  const server = createServer((_request, response) => {
    requests++;
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({
      agent_id: "00000000-0000-0000-0000-000000000061",
      profile_id: "00000000-0000-0000-0000-000000000062",
      is_default: true,
      model: "default-model",
      endpoint: "https://provider.example/v1",
      credential: "provider-test-secret",
    }));
  });
  try {
    await writeFile(configPath, "runtime_token: runtime-test-secret\n", { mode: 0o600 });
    const listening = once(server, "listening");
    server.listen(socketPath);
    await listening;
    const runtime = await connectLocalKeiRuntime({
      identitySource: "custom",
      configPath,
      socketPath,
      agentId: "00000000-0000-0000-0000-000000000071",
    });

    await assert.rejects(runtime.getAssignedModelConfig(), /different agent than requested/);
    assert.equal(requests, 1, "mismatch must not retry using the default agent");
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    await rm(directory, { recursive: true, force: true });
  }
});

test("local model config fails closed when the runtime returns a different selected profile", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  const socketPath = join(directory, "runtime.sock");
  let requests = 0;
  const server = createServer((_request, response) => {
    requests++;
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({
      agent_id: "00000000-0000-0000-0000-000000000081",
      profile_id: "00000000-0000-0000-0000-000000000082",
      is_default: true,
      model: "default-model",
      endpoint: "https://provider.example/v1",
      credential: "provider-test-secret",
    }));
  });
  try {
    await writeFile(configPath, "runtime_token: runtime-test-secret\n", { mode: 0o600 });
    const listening = once(server, "listening");
    server.listen(socketPath);
    await listening;
    const runtime = await connectLocalKeiRuntime({
      identitySource: "custom",
      configPath,
      socketPath,
      agentId: "00000000-0000-0000-0000-000000000081",
      modelProfileId: "00000000-0000-0000-0000-000000000083",
    });

    await assert.rejects(runtime.getAssignedModelConfig(), /different profile than requested/);
    assert.equal(requests, 1, "mismatch must not retry using another profile");
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    await rm(directory, { recursive: true, force: true });
  }
});

test("local model profile resolver accepts only the runtime-assigned default and keeps auth ephemeral", async () => {
  let reads = 0;
  const resolver = createLocalModelProfileResolver({
    async getAssignedModelConfig() {
      reads++;
      return {
        agentId: "00000000-0000-0000-0000-000000000081",
        profileId: "00000000-0000-0000-0000-000000000082",
        isDefault: true,
        model: "model-test",
        endpoint: "https://provider.example/v1",
        credential: "provider-test-secret",
      };
    },
  });

  await assert.rejects(resolver.resolve("arbitrary-profile"), /runtime-assigned default/);
  assert.equal(reads, 0);

  const resolved = await resolver.resolve(RUNTIME_ASSIGNED_DEFAULT);
  assert.equal(resolved.model.id, "model-test");
  assert.equal(resolved.model.api, "openai-completions");
  assert.equal(resolved.model.baseUrl, "https://provider.example/v1");
  assert.equal(resolved.modelRuntime.getProvider("kei-runtime-assigned")?.baseUrl, "https://provider.example/v1");
  assert.deepEqual(await resolved.modelRuntime.listCredentials(), []);
  const auth = await resolved.modelRuntime.getAuth(resolved.model);
  assert.equal(auth?.auth.apiKey, "provider-test-secret");
});

test("Pi streams model requests directly to the assigned provider", async () => {
  let requestPath = "";
  let authorization = "";
  let requestedModel = "";
  const server = createServer(async (request, response) => {
    requestPath = request.url ?? "";
    authorization = request.headers.authorization ?? "";
    const chunks: Buffer[] = [];
    for await (const chunk of request) chunks.push(Buffer.from(chunk));
    const payload = JSON.parse(Buffer.concat(chunks).toString("utf8")) as { model: string };
    requestedModel = payload.model;
    response.writeHead(200, { "content-type": "text/event-stream" });
    response.write(`data: ${JSON.stringify({
      id: "chatcmpl-test",
      object: "chat.completion.chunk",
      created: 1,
      model: "model-test",
      choices: [{ index: 0, delta: { content: "direct-provider" }, finish_reason: null }],
    })}\n\n`);
    response.write(`data: ${JSON.stringify({
      id: "chatcmpl-test",
      object: "chat.completion.chunk",
      created: 1,
      model: "model-test",
      choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
    })}\n\n`);
    response.end("data: [DONE]\n\n");
  });
  try {
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    const address = server.address();
    assert.ok(address && typeof address !== "string");
    const resolver = createLocalModelProfileResolver({
      async getAssignedModelConfig() {
        return {
          agentId: "00000000-0000-0000-0000-000000000091",
          profileId: "00000000-0000-0000-0000-000000000092",
          isDefault: true,
          model: "model-test",
          endpoint: `http://127.0.0.1:${address.port}/v1`,
          credential: "provider-test-secret",
        };
      },
    });
    const resolved = await resolver.resolve(RUNTIME_ASSIGNED_DEFAULT);
    const events = [];
    for await (const event of resolved.modelRuntime.streamSimple(resolved.model, {
      messages: [{ role: "user", content: "hello", timestamp: Date.now() }],
    })) events.push(event);

    assert.equal(requestPath, "/v1/chat/completions");
    assert.equal(authorization, "Bearer provider-test-secret");
    assert.equal(requestedModel, "model-test");
    assert.ok(events.some((event) => event.type === "text_delta" && event.delta === "direct-provider"));
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});

test("local runtime evaluator authorizes registered action and tool resource", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  const socketPath = join(directory, "runtime.sock");
  const agentId = "00000000-0000-0000-0000-000000000061";
  const authorizeRequests = new Map<string, Record<string, unknown>>();
  let sessionRequest: Record<string, unknown> | undefined;
  const server = createServer((request, response) => {
    const chunks: Buffer[] = [];
    request.on("data", (chunk: Buffer | string) => chunks.push(Buffer.from(chunk)));
    request.on("end", () => {
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>;
      if (request.method === "PUT" && request.url === "/v1/session") {
        sessionRequest = body;
        response.writeHead(201, { "content-type": "application/json" });
        response.end(JSON.stringify({ schema: "kei.session/v2", session_id: "session-test", agent_id: agentId }));
        return;
      }
      if (request.method === "POST" && request.url === "/v1/authorize") {
        authorizeRequests.set("authorize", body);
        response.writeHead(200, { "content-type": "application/json" });
        response.end(JSON.stringify({ schema: "kei.authorize-response/v1", decision: "allow" }));
        return;
      }
      response.writeHead(404);
      response.end();
    });
  });
  try {
    await writeFile(configPath, `runtime_token: runtime-test-secret
`, { mode: 0o600 });
    const listening = once(server, "listening");
    server.listen(socketPath);
    await listening;

    const runtime = await connectLocalKeiRuntime({ identitySource: "custom", agentId, configPath, socketPath });
    const registry = createFilesystemToolRegistry(directory);
    const policy = runtime.createPolicyEvaluator(registry);
    const unregistered = await policy.evaluate("filesystem.unregistered", {}, caller);
    assert.equal(unregistered.action, Action.DENY);
    assert.equal(unregistered.reason_code, "tool_not_registered");
    assert.equal(authorizeRequests.size, 0);

    const allowed = await policy.evaluate(
      FILESYSTEM_WRITE_TOOL_ID,
      { action: "read", path: resolve(directory, "target.txt") },
      caller,
    );
    assert.equal(allowed.action, Action.ALLOW);
    assert.equal(sessionRequest?.agent_id, agentId);
    const authorizeRequest = authorizeRequests.get("authorize");
    assert.ok(authorizeRequest);
    assert.equal(authorizeRequest.tool, FILESYSTEM_WRITE_TOOL_ID);
    assert.equal(authorizeRequest.action, "write");
    assert.equal(authorizeRequest.resource, FILESYSTEM_WRITE_TOOL_ID);
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    await rm(directory, { recursive: true, force: true });
  }
});

test("local policy evaluation fails closed when the runtime selects a different session agent", async () => {
  const directory = await mkdtemp(join(tmpdir(), "kei-pi-runtime-test-"));
  const configPath = join(directory, "kei.yaml");
  const socketPath = join(directory, "runtime.sock");
  let authorizeCalls = 0;
  const server = createServer((request, response) => {
    const chunks: Buffer[] = [];
    request.on("data", (chunk: Buffer | string) => chunks.push(Buffer.from(chunk)));
    request.on("end", () => {
      if (request.method === "PUT" && request.url === "/v1/session") {
        response.writeHead(201, { "content-type": "application/json" });
        response.end(JSON.stringify({
          schema: "kei.session/v2",
          session_id: "wrong-agent-session",
          agent_id: "00000000-0000-0000-0000-000000000062",
        }));
        return;
      }
      if (request.method === "POST" && request.url === "/v1/authorize") authorizeCalls++;
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ schema: "kei.authorize-response/v1", decision: "allow" }));
    });
  });
  try {
    const agentId = "00000000-0000-0000-0000-000000000061";
    await writeFile(configPath, "runtime_token: runtime-test-secret\n", { mode: 0o600 });
    const listening = once(server, "listening");
    server.listen(socketPath);
    await listening;
    const runtime = await connectLocalKeiRuntime({ identitySource: "custom", agentId, configPath, socketPath });
    const policy = runtime.createPolicyEvaluator(createFilesystemToolRegistry(directory));
    const denied = await policy.evaluate(
      FILESYSTEM_WRITE_TOOL_ID,
      { action: "read", path: resolve(directory, "target.txt") },
      caller,
    );
    assert.equal(denied.action, Action.DENY);
    assert.equal(authorizeCalls, 0);
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    await rm(directory, { recursive: true, force: true });
  }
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
    assert.equal(typeof runtime.createPolicyEvaluator, "function");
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
