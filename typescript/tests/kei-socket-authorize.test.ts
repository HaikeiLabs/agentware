import { createServer, type Server } from "node:http";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  KeiProxyEvaluator,
  KeiProxySocketAuthorizeClient,
  createCallerContext,
} from "../src/index.js";
import type { KeiProxyAuthorizeRequest } from "../src/index.js";
import {
  registerToolSpecs,
  serializeManifestV3,
} from "../src/toolspec/index.js";

const request: KeiProxyAuthorizeRequest = {
  userId: "ignored-not-session-identity",
  tool: "github.read",
  action: "read",
  resource: "repo:x/y",
  spanId: "",
  invokingSubject: "",
  parentSpan: "",
  delegationDepth: 0,
  agentVersion: "",
  framework: "",
  toolArgsDigest: "",
  resources: [],
  workspaceId: "",
};
// @ts-expect-error caller agent identity is no longer part of authorize requests
const requestWithAgentId: KeiProxyAuthorizeRequest = {
  ...request,
  agentId: "caller-agent",
};
void requestWithAgentId;
const token = "socket-test-token";

// The run of the SDK that spawns the harness; spawnEnv hands it on unchanged.
const RUN = "0198f6a2-4c1b-7d2e-9a5f-3b8c1d4e6f70";
const traceBody = (sessionId: string, traceSessionId: string) => ({
  schema: "kei.session/v2",
  session_id: sessionId,
  user_id: "u-ada",
  status: "linked",
  trace: { installation_id: "inst-1", trace_session_id: traceSessionId },
});
const sessionNotFoundBody = {
  error: {
    code: "session_not_found",
    message: "session_not_found",
    type: "runtime_error",
  },
};

describe("KeiProxySocketAuthorizeClient", () => {
  let server: Server;
  let dir: string;
  let socketPath: string;
  let client: KeiProxySocketAuthorizeClient;
  let sessions = 0;
  const sessionBodies: Record<string, unknown>[] = [];
  let authorizations = 0;
  let failStatus = 0;
  let malformed = false;
  let unauthorized = false;
  let decision = "permit";
  let credentialReleaseDecision: string | undefined;
  let credentialReleaseResponse: Record<string, unknown> | undefined;
  let credentialReleaseBody: any = null;
  let authorizeBody: any = null;
  let sessionMissingOnce = false;
  let stall = false;
  let features: string[] | undefined;
  let onAuthorize: ((req: any) => void) | undefined;
  let registrations: unknown[] = [];
  let modelRequests: string[] = [];
  let getSessionAnswers: { status: number; body: unknown }[] = [];
  let positionRequests = 0;

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), "kei-socket-test-"));
    socketPath = join(dir, "runtime.sock");
    sessions = 0;
    sessionBodies.length = 0;
    authorizations = 0;
    failStatus = 0;
    malformed = false;
    unauthorized = false;
    decision = "permit";
    credentialReleaseDecision = undefined;
    credentialReleaseResponse = undefined;
    credentialReleaseBody = null;
    authorizeBody = null;
    sessionMissingOnce = false;
    stall = false;
    features = undefined;
    onAuthorize = undefined;
    registrations = [];
    modelRequests = [];
    getSessionAnswers = [];
    positionRequests = 0;
    server = createServer((req, res) => {
      if (unauthorized || req.headers.authorization !== `Bearer ${token}`) {
        res.writeHead(401).end();
        return;
      }
      const chunks: Buffer[] = [];
      req.on("data", (chunk: Buffer) => chunks.push(chunk));
      req.on("end", () => {
        const rawBody = Buffer.concat(chunks).toString();
        const body = rawBody ? JSON.parse(rawBody) : {};
        if (req.url?.startsWith("/v1/model-config")) {
          modelRequests.push(req.url);
          res
            .writeHead(200, { "Content-Type": "application/json" })
            .end(
              JSON.stringify({
                model: "selected",
                endpoint: "https://model.example",
                credential: "hidden",
              }),
            );
          return;
        }
        if (req.url?.startsWith("/v1/model-profiles")) {
          modelRequests.push(req.url);
          res
            .writeHead(200, { "Content-Type": "application/json" })
            .end(
              JSON.stringify({
                model_profiles: [
                  { profile_id: "p1", is_default: false, secret_ref: "hidden" },
                ],
              }),
            );
          return;
        }
        if (req.method === "GET" && req.url === "/v1/session") {
          positionRequests++;
          const answer = getSessionAnswers.shift() ?? { status: 404, body: {} };
          res
            .writeHead(answer.status, { "Content-Type": "application/json" })
            .end(JSON.stringify(answer.body));
          return;
        }
        if (req.url === "/v1/session") {
          sessions++;
          sessionBodies.push(body);
          expect(req.method).toBe("PUT");
          expect(body).toMatchObject({
            schema: "kei.session/v2",
            source: "teams",
            external_id: expect.any(String),
          });
          res
            .writeHead(201, { "Content-Type": "application/json" })
            .end(
              JSON.stringify({
                schema: "kei.session/v2",
                session_id: `s${sessions}`,
                agent_id: body.agent_id ?? "agent-default",
                features,
              }),
            );
          return;
        }
        if (req.url === "/v1/tools:register") {
          registrations.push(body);
          res
            .writeHead(200, { "Content-Type": "application/json" })
            .end(JSON.stringify({ registered: body.tools.length }));
          return;
        }
        if (req.url === "/v1/credentials:release") {
          authorizations++;
          credentialReleaseBody = body;
          expect(req.headers["x-kei-session"]).toBeTruthy();
          if (stall) return;
          expect(req.method).toBe("POST");
          if (credentialReleaseDecision === "deny") {
            res.writeHead(200, { "Content-Type": "application/json" }).end(
              JSON.stringify({
                schema: "kei.credential-release-response/v1",
                decision: "deny",
                reason_code: "no_credential",
              }),
            );
            return;
          }
          res.writeHead(200, { "Content-Type": "application/json" }).end(
            JSON.stringify({
              schema: "kei.credential-release-response/v1",
              decision: credentialReleaseDecision ?? "permit",
              credential: credentialReleaseResponse ?? {
                connector_id: "github",
                issuer: "https://auth.example.com",
                resource: "repo:owner/name",
                account_model: "per_user",
                access_token: "ghs_secret",
                expires_at: "2026-10-17T10:00:00Z",
              },
            }),
          );
          return;
        }
        authorizations++;
        authorizeBody = body;
        expect(req.headers["x-kei-session"]).toBeTruthy();
        if (stall) return;
        onAuthorize?.(req);
        if (failStatus) {
          res
            .writeHead(failStatus, { "Content-Type": "application/json" })
            .end(JSON.stringify({ error: { code: "session_not_found" } }));
          return;
        }
        if (sessionMissingOnce) {
          sessionMissingOnce = false;
          res
            .writeHead(200, { "Content-Type": "application/json" })
            .end(
              JSON.stringify({
                schema: "kei.authorize-response/v1",
                decision: "deny",
                reason_code: "session_not_found",
              }),
            );
          return;
        }
        res
          .writeHead(200, { "Content-Type": "application/json" })
          .end(
            malformed
              ? "not-json"
              : JSON.stringify({
                  schema: "kei.authorize-response/v1",
                  decision,
                }),
          );
      });
    });
    await new Promise<void>((resolve) => server.listen(socketPath, resolve));
    client = new KeiProxySocketAuthorizeClient({
      socketPath,
      env: { KEI_RUNTIME_TOKEN: token },
    });
  });
  afterEach(async () => {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    rmSync(dir, { recursive: true, force: true });
  });

  test("creates/reuses named session and sends its header; explicit permit passes through", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    expect(
      await client.openSession({ source: "teams", externalId: "aad-id" }),
    ).toBe(session);
    onAuthorize = (req) =>
      expect(req.headers["x-kei-session"]).toBe(session.sessionId);
    expect((await client.authorize(session, request)).decision).toBe("permit");
    expect(sessions).toBe(1);
  });

  test("sends no default run to an older proxy", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    const evaluator = new KeiProxyEvaluator({
      authorize: (r) => client.authorize(session, r),
    });
    const decision = await evaluator.evaluate(
      "read",
      {},
      createCallerContext({ invoking_subject: "aad-id", trusted: false }),
    );
    expect(decision.action).toBe("allow");
    expect(authorizeBody).not.toHaveProperty("trace");
  });

  test("sends root and child run identifiers only inside trace", async () => {
    features = ["trace_v1"];
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    await client.authorize(session, { ...request, agentRunId: "root" });
    expect(authorizeBody.trace).toEqual({
      agent_run_id: "root",
      linkage: "none",
    });
    await client.authorize(session, {
      ...request,
      agentRunId: "child",
      parentAgentRunId: "root",
    });
    expect(authorizeBody.trace).toEqual({
      agent_run_id: "child",
      parent_agent_run_id: "root",
      linkage: "sdk",
    });
    expect(authorizeBody.agent_run_id).toBeUndefined();
  });

  test("pins a host-selected agent to a separate named authorization session", async () => {
    const agentId = "agent-selected";
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
      agentId,
    });
    expect(session.agentId).toBe(agentId);
    expect(sessionBodies[0]).toMatchObject({
      source: "teams",
      external_id: "aad-id",
      agent_id: agentId,
    });
    expect(
      (
        await client.openSession({
          source: "teams",
          externalId: "aad-id",
          agentId: "agent-other",
        })
      ).sessionId,
    ).not.toBe(session.sessionId);
    expect(sessions).toBe(2);
  });

  test("serializes the optional binding version", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    await client.authorize(session, { ...request, bindingVersion: "v2" });
    expect(authorizeBody.binding_version).toBe("v2");
    await client.authorize(session, request);
    expect(authorizeBody).not.toHaveProperty("binding_version");
  });

  test("releaseCredential allow returns credential", async () => {
    decision = "permit";
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    const result = await client.releaseCredential(session, {
      connectorId: "github",
      capability: "read",
      resource: "repo:owner/name",
    });
    expect(result.decision).toBe("permit");
    expect((result.credential as Record<string, unknown>).access_token).toBe(
      "ghs_secret",
    );
    expect((result.credential as Record<string, unknown>).connector_id).toBe(
      "github",
    );
    // Token must never appear in stringified output
    expect(JSON.stringify(result)).not.toContain(token);
  });

  test("releaseCredential deny returns reason_code", async () => {
    credentialReleaseDecision = "deny";
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    const result = await client.releaseCredential(session, {
      connectorId: "github",
      capability: "read",
      resource: "repo:owner/name",
    });
    expect(result.decision).toBe("deny");
    expect((result as Record<string, unknown>).reason_code).toBe(
      "no_credential",
    );
    expect((result as Record<string, unknown>).credential).toBeUndefined();
  });

  test("releaseCredential transport failure rejects", async () => {
    const down = new KeiProxySocketAuthorizeClient({
      socketPath: join(dir, "missing.sock"),
      timeoutMs: 100,
      env: { KEI_RUNTIME_TOKEN: token },
    });
    const downError = await down
      .releaseCredential(
        { source: "teams", externalId: "aad-id", sessionId: "s1" },
        { connectorId: "github", capability: "read", resource: "repo:x" },
      )
      .catch((error: unknown) =>
        error instanceof Error ? error : new Error("unexpected success"),
      );
    expect(downError).toMatchObject({ reasonClass: "proxy_unavailable" });
  });

  test("authorize sends local connector plan inputs", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    await client.authorize(session, {
      tool: "github.get_issue",
      toolArgs: { repository: "acme/kei", issue_number: 7 },
      toolContext: {},
    });
    expect(authorizations).toBe(1);
    expect(authorizeBody.tool_args).toEqual({
      repository: "acme/kei",
      issue_number: 7,
    });
    expect(authorizeBody.tool_context).toEqual({});
  });

  test("authorize sends an exact connector target", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    await client.authorize(session, {
      tool: "github.get_issue",
      resource: "repos/o/r",
      connectorId: "conn-1",
      capability: "github.issues.get",
    });
    expect(authorizeBody.connector).toEqual({
      connector_id: "conn-1",
      capability: "github.issues.get",
    });
    expect(authorizeBody.resource).toBe("repos/o/r");
  });

  test.each([
    { connectorId: "conn-1", resource: "repos/o/r" },
    { capability: "github.issues.get", resource: "repos/o/r" },
    { connectorId: "conn-1", capability: "github.issues.get" },
  ])("authorize refuses an incomplete connector target %j", async (target) => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    await expect(
      client.authorize(session, { tool: "github.get_issue", ...target }),
    ).rejects.toBeInstanceOf(TypeError);
    expect(authorizations).toBe(0);
  });

  test("releaseCredential sends correct request body", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    await client.releaseCredential(session, {
      connectorId: "github",
      capability: "read",
      resource: "repo:owner/name",
      spanId: "span-1",
      framework: "jest",
      tool: "github.get_issue",
      toolArgs: { repository: "owner/name", issue_number: 7 },
      toolContext: {},
    });
    expect(credentialReleaseBody).not.toBeNull();
    expect(credentialReleaseBody.schema).toBe(
      "kei.credential-release-request/v1",
    );
    expect(credentialReleaseBody.connector).toEqual({
      connector_id: "github",
      capability: "read",
    });
    expect(credentialReleaseBody.resource).toBe("repo:owner/name");
    expect(credentialReleaseBody.span_id).toBe("span-1");
    expect(credentialReleaseBody.framework).toBe("jest");
    expect(credentialReleaseBody.tool_args).toEqual({
      repository: "owner/name",
      issue_number: 7,
    });
    expect(credentialReleaseBody.tool_context).toEqual({});
  });

  test("selects model profiles and never returns credential metadata", async () => {
    const config = await client.modelConfig("agent 1", "profile/2");
    const profiles = await client.listModelProfiles("agent 1");
    expect(config).toEqual({
      model: "selected",
      endpoint: "https://model.example",
    });
    expect(profiles).toEqual([{ profile_id: "p1", is_default: false }]);
    expect(modelRequests).toEqual([
      "/v1/model-config?agent_id=agent+1&profile_id=profile%2F2",
      "/v1/model-profiles?agent_id=agent+1",
    ]);
  });

  test("registers a v4 tool manifest over the runtime socket", async () => {
    const specs = [
      {
        name: "sample.read",
        description: "Read a sample",
        parameters: { type: "object" },
        service: "sample",
        source: "sample",
        operation_class: "read" as const,
        route: {
          harness_executor: { executor: "sample", registration: "sample.read" },
        },
      },
    ];
    await expect(registerToolSpecs(specs, client)).resolves.toEqual({
      registered: 1,
    });
    expect(registrations).toEqual([
      {
        schema: "kei.tool-manifest/v4",
        sync_mode: "replace",
        tools: [
          {
            name: "sample.read",
            service: "sample",
            source: "sample",
            operation_class: "read",
            route: {
              harness_executor: {
                executor: "sample",
                registration: "sample.read",
              },
            },
            description: "Read a sample",
            enabled: true,
          },
        ],
      },
    ]);
    await registerToolSpecs(specs, client, { syncMode: "merge" });
    expect(registrations[1]).toMatchObject({
      schema: "kei.tool-manifest/v4",
      sync_mode: "merge",
    });
    await expect(
      registerToolSpecs(specs, client, { syncMode: "upsert" as "merge" }),
    ).rejects.toThrow("sync_mode must be replace or merge");
    expect(registrations).toHaveLength(2);
  });

  test("still registers an explicit v3 manifest and refuses other schemas", async () => {
    const manifest = serializeManifestV3([
      {
        name: "sample.read",
        description: "Read a sample",
        parameters: {},
        service: "sample",
        source: "sample",
        operation_class: "read",
        route: {
          harness_executor: { executor: "sample", registration: "sample.read" },
        },
      },
    ]);
    await client.registerToolManifest(manifest);
    expect(registrations).toEqual([manifest]);
    await expect(
      client.registerToolManifest({
        ...manifest,
        schema: "kei.tool-manifest/v2",
      } as never),
    ).rejects.toThrow("unsupported tool manifest schema");
    expect(registrations).toHaveLength(1);
  });

  test("does not infer identity and denies missing identity/token", async () => {
    await expect(
      client.openSession({ source: "", externalId: "x" }),
    ).rejects.toThrow();
    const noToken = new KeiProxySocketAuthorizeClient({ socketPath, env: {} });
    await expect(
      noToken.openSession({ source: "teams", externalId: "x" }),
    ).rejects.toThrow(/KEI_RUNTIME_TOKEN/);
    expect(sessions).toBe(0);
  });

  test("keeps denials explicit", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    decision = "deny";
    expect((await client.authorize(session, request)).decision).toBe("deny");
  });

  test("reopens once when daemon reports a missing session", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    sessionMissingOnce = true;
    expect((await client.authorize(session, request)).decision).toBe("permit");
    expect(sessions).toBe(2);
    expect(authorizations).toBe(2);
  });

  test("fails closed on unauthorized, malformed response, and unavailable socket", async () => {
    unauthorized = true;
    await expect(
      client.openSession({ source: "teams", externalId: "x" }),
    ).rejects.toThrow();
    unauthorized = false;
    failStatus = 0;
    malformed = true;
    const session = await client.openSession({
      source: "teams",
      externalId: "x",
    });
    await expect(client.authorize(session, request)).rejects.toMatchObject({
      reasonClass: "malformed_response",
    });
    const down = new KeiProxySocketAuthorizeClient({
      socketPath: join(dir, "missing.sock"),
      timeoutMs: 100,
      env: { KEI_RUNTIME_TOKEN: token },
    });
    const downError = await down
      .openSession({ source: "teams", externalId: "x" })
      .catch((error: unknown) =>
        error instanceof Error ? error : new Error("unexpected success"),
      );
    expect(downError).toMatchObject({ reasonClass: "proxy_unavailable" });
    expect((downError as Error).message).not.toContain(token);
    stall = true;
    const fast = new KeiProxySocketAuthorizeClient({
      socketPath,
      timeoutMs: 20,
      env: { KEI_RUNTIME_TOKEN: token },
    });
    const fastSession = await fast.openSession({
      source: "teams",
      externalId: "timeout",
    });
    const timeoutError = await fast
      .authorize(fastSession, request)
      .catch((error: unknown) =>
        error instanceof Error ? error : new Error("unexpected success"),
      );
    expect(timeoutError).toMatchObject({ reasonClass: "proxy_timeout" });
    expect(timeoutError.message).not.toContain(token);
  });

  test("spawnEnv adds the parent variables and strips the session", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    getSessionAnswers = [
      { status: 200, body: traceBody(session.sessionId, "t-sess-1") },
    ];
    const base = {
      PATH: "/usr/bin:/bin",
      HOME: "/home/ada",
      KEI_SESSION_ID: "ks-stale",
      KEI_PARENT_TRACE_SESSION_ID: "t-sess-0",
      KEI_RUNTIME_TOKEN: "tok-child",
    };
    const env = await client.spawnEnv(
      session,
      { trusted: false, agent_run_id: RUN },
      base,
    );
    expect(env).toEqual({
      PATH: "/usr/bin:/bin",
      HOME: "/home/ada",
      KEI_RUNTIME_TOKEN: "tok-child",
      KEI_PARENT_INSTALLATION_ID: "inst-1",
      KEI_PARENT_TRACE_SESSION_ID: "t-sess-1",
      KEI_PARENT_AGENT_RUN_ID: RUN,
    });
    expect(base).toEqual({
      PATH: "/usr/bin:/bin",
      HOME: "/home/ada",
      KEI_SESSION_ID: "ks-stale",
      KEI_PARENT_TRACE_SESSION_ID: "t-sess-0",
      KEI_RUNTIME_TOKEN: "tok-child",
    });
  });

  test("spawnEnv without a trace position adds nothing", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    getSessionAnswers = [
      {
        status: 200,
        body: {
          schema: "kei.session/v2",
          session_id: session.sessionId,
          user_id: "u-ada",
          status: "linked",
        },
      },
    ];
    const env = await client.spawnEnv(
      session,
      { trusted: false, agent_run_id: RUN },
      {
        PATH: "/usr/bin:/bin",
        KEI_SESSION_ID: "ks-stale",
        KEI_PARENT_AGENT_RUN_ID: "stale-run",
      },
    );
    expect(env).toEqual({ PATH: "/usr/bin:/bin" });
  });

  test("spawnEnv reopens an expired session once", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    getSessionAnswers = [
      { status: 404, body: sessionNotFoundBody },
      { status: 200, body: traceBody("s2", "t-sess-2") },
    ];
    const env = await client.spawnEnv(
      session,
      { trusted: false, agent_run_id: RUN },
      { PATH: "/usr/bin:/bin" },
    );
    expect(env).toEqual({
      PATH: "/usr/bin:/bin",
      KEI_PARENT_INSTALLATION_ID: "inst-1",
      KEI_PARENT_TRACE_SESSION_ID: "t-sess-2",
      KEI_PARENT_AGENT_RUN_ID: RUN,
    });
    expect(sessions).toBe(2);
  });

  test("spawnEnv fails closed when the reopened session is also gone", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    getSessionAnswers = [
      { status: 404, body: sessionNotFoundBody },
      { status: 404, body: sessionNotFoundBody },
    ];
    await expect(
      client.spawnEnv(
        session,
        { trusted: false, agent_run_id: RUN },
        { PATH: "/usr/bin:/bin" },
      ),
    ).rejects.toMatchObject({
      reasonClass: "proxy_error",
      code: "session_not_found",
    });
  });

  test("spawnEnv refuses a partial or non-object trace position", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    getSessionAnswers = [
      {
        status: 200,
        body: {
          schema: "kei.session/v2",
          session_id: session.sessionId,
          trace: { installation_id: "inst-1" },
        },
      },
    ];
    await expect(
      client.spawnEnv(
        session,
        { trusted: false, agent_run_id: RUN },
        { PATH: "/usr/bin:/bin" },
      ),
    ).rejects.toMatchObject({ reasonClass: "malformed_response" });
    getSessionAnswers = [
      {
        status: 200,
        body: {
          schema: "kei.session/v2",
          session_id: session.sessionId,
          trace: "t-sess-1",
        },
      },
    ];
    await expect(
      client.spawnEnv(
        session,
        { trusted: false, agent_run_id: RUN },
        { PATH: "/usr/bin:/bin" },
      ),
    ).rejects.toMatchObject({ reasonClass: "malformed_response" });
  });

  test("spawnEnv refuses a caller without a run id after resolving the trace position", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    getSessionAnswers = [
      { status: 200, body: traceBody(session.sessionId, "t-sess-1") },
    ];
    await expect(
      client.spawnEnv(
        session,
        { trusted: false, agent_run_id: "" },
        { PATH: "/usr/bin:/bin" },
      ),
    ).rejects.toThrow(TypeError);
    expect(positionRequests).toBe(1);
  });

  test("spawnEnv needs an explicit named session and sends nothing without one", async () => {
    await expect(
      client.spawnEnv(
        { source: "", externalId: "", sessionId: "" },
        { trusted: false, agent_run_id: RUN },
        {},
      ),
    ).rejects.toThrow();
    expect(sessions).toBe(0);
    expect(positionRequests).toBe(0);
  });

  test("spawnEnv with no base starts from the process environment", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    getSessionAnswers = [
      { status: 200, body: traceBody(session.sessionId, "t-sess-1") },
    ];
    process.env.KEI_SESSION_ID = "ks-stale";
    process.env.SPAWN_ENV_PROBE = "1";
    try {
      const env = await client.spawnEnv(session, {
        trusted: false,
        agent_run_id: RUN,
      });
      expect(env.SPAWN_ENV_PROBE).toBe("1");
      expect(env.KEI_SESSION_ID).toBeUndefined();
      expect(env.KEI_PARENT_TRACE_SESSION_ID).toBe("t-sess-1");
    } finally {
      delete process.env.KEI_SESSION_ID;
      delete process.env.SPAWN_ENV_PROBE;
    }
  });

  test("spawnEnv does not mint a run", async () => {
    const session = await client.openSession({
      source: "teams",
      externalId: "aad-id",
    });
    getSessionAnswers = [
      { status: 200, body: traceBody(session.sessionId, "t-sess-1") },
      { status: 200, body: traceBody(session.sessionId, "t-sess-1") },
    ];
    const caller = { trusted: false, agent_run_id: RUN };
    const first = await client.spawnEnv(session, caller, {});
    const second = await client.spawnEnv(session, caller, {});
    expect(first.KEI_PARENT_AGENT_RUN_ID).toBe(RUN);
    expect(second.KEI_PARENT_AGENT_RUN_ID).toBe(RUN);
    expect(caller.agent_run_id).toBe(RUN);
    expect(caller.parent_agent_run_id).toBeUndefined();
  });
});
