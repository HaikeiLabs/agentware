import { jest } from "@jest/globals";
import { create } from "@bufbuild/protobuf";
import type { HTTP } from "@haikeilabs/connector-contracts/kei/connection/index";
import type { OperationSocketClient } from "../../src/operations/index.js";
import { createServer, type Server } from "node:http";
import {
  OP_GET_ISSUE,
  GithubQueries,
} from "@haikeilabs/connector-contracts/kei/connectors/github/v1/ops";
import { GetIssueRequestSchema } from "@haikeilabs/connector-contracts/kei/connectors/github/v1/issues_pb";
import {
  OperationRunner,
  OperationDenied,
  EnrollmentRequired,
  ConnectRequired,
  UnsupportedConnection,
  OperationProviderError,
} from "../../src/operations/index.js";

const session = { source: "test", externalId: "user", sessionId: "s" };
const caller = {
  trusted: false,
  parent_span: "p",
  delegation_depth: 1,
  agent_run_id: "run-child",
  parent_agent_run_id: "run-root",
};
const request = create(GetIssueRequestSchema, {
  owner: "acme",
  repository: "repo",
  issueNumber: 2n,
});
const secret = "credential-DO-NOT-LEAK";
let server: Server | undefined;
afterEach(async () => {
  if (server) await new Promise<void>((r) => server!.close(() => r()));
  server = undefined;
  jest.restoreAllMocks();
});
async function setup(status = 200, bindingVersion?: string) {
  let requests = 0;
  server = createServer((req, res) => {
    requests++;
    expect(req.headers.authorization).toBe(`Bearer ${secret}`);
    // Status 0 simulates a transport failure: the socket closes with no response.
    if (status === 0) {
      req.socket.destroy();
      return;
    }
    res.writeHead(status, { "content-type": "application/json" });
    res.end(
      status === 200 ? JSON.stringify({ number: 2, title: "issue" }) : secret,
    );
  });
  await new Promise<void>((r) => server!.listen(0, "127.0.0.1", r));
  const port = (server.address() as { port: number }).port;
  const client = {
    authorize: jest
      .fn<OperationSocketClient["authorize"]>()
      .mockResolvedValue({ decision: "allow" }),
    releaseCredential: jest
      .fn<OperationSocketClient["releaseCredential"]>()
      .mockResolvedValue({
        decision: "permit",
        credential: { access_token: secret },
      }),
  };
  const audit = jest.fn();
  const build = jest.fn((conn: HTTP) => new GithubQueries(conn));
  const connectors = {
    github: {
      connectorId: "installed-github",
      connectionName: "pat",
      kind: "http_bearer" as const,
      baseURL: `http://127.0.0.1:${port}`,
      operations: {
        [OP_GET_ISSUE.id]: {
          requestSchema: GetIssueRequestSchema,
          queries: build,
          ...(bindingVersion === undefined ? {} : { bindingVersion }),
        },
      },
    },
  };
  const runner = new OperationRunner(client, session, connectors, audit);
  return { runner, client, audit, build, requests: () => requests, connectors };
}
describe("OperationRunner", () => {
  it.each([undefined, "v2"])(
    "sends the configured binding version %s",
    async (version) => {
      const x = await setup(200, version);
      await x.runner.run(caller, OP_GET_ISSUE, request);
      const input = x.client.authorize.mock.calls[0][1];
      if (version === undefined)
        expect(input).not.toHaveProperty("bindingVersion");
      else expect(input).toHaveProperty("bindingVersion", version);
    },
  );
  it("denies a stale binding before releasing credentials or calling the provider", async () => {
    const x = await setup(200, "v2");
    x.client.authorize.mockResolvedValue({
      decision: "deny",
      reason_code: "binding_stale",
    });
    const error = await x.runner
      .run(caller, OP_GET_ISSUE, request)
      .catch((e) => e);
    expect(error).toBeInstanceOf(OperationDenied);
    expect((error as OperationDenied).reasonCode).toBe("binding_stale");
    expect(x.client.releaseCredential).not.toHaveBeenCalled();
    expect(x.requests()).toBe(0);
  });
  it("authorizes then releases and calls a generated operation", async () => {
    const x = await setup();
    const result = await x.runner.run<typeof request, { title: string }>(
      caller,
      OP_GET_ISSUE,
      request,
      { tool: "issue" },
    );
    expect(result.title).toBe("issue");
    expect(x.client.authorize).toHaveBeenCalledWith(
      session,
      expect.objectContaining({
        resource: "repos/acme/repo",
        tool: "issue",
        parentSpan: "p",
        delegationDepth: 1,
      }),
    );
    expect(x.client.releaseCredential).toHaveBeenCalledWith(
      session,
      expect.objectContaining({
        connectorId: "installed-github",
        capability: "github.issues.get",
        resource: "repos/acme/repo",
        tool: "issue",
        agentRunId: "run-child",
        parentAgentRunId: "run-root",
      }),
    );
    expect(x.requests()).toBe(1);
    expect(x.audit).toHaveBeenCalledWith({
      operationId: OP_GET_ISSUE.id,
      decision: "allow",
      outcome: "success",
    });
  });
  it("authorizes the resource from the generated Op constant, not the descriptor", async () => {
    const x = await setup();
    // The generated Op constant carries its own resourceTemplate. It differs
    // from the descriptor's ("repos/{owner}/{repository}"), so a runner that
    // still read the descriptor would authorize "repos/acme/widgets" instead
    // of the Op constant's "github:repo/acme/widgets".
    const op = {
      ...OP_GET_ISSUE,
      resourceTemplate: "github:repo/{owner}/{repository}",
    };
    const req = create(GetIssueRequestSchema, {
      owner: "acme",
      repository: "widgets",
      issueNumber: 2n,
    });
    await x.runner.run(caller, op, req);
    expect(x.client.authorize).toHaveBeenCalledWith(
      session,
      expect.objectContaining({ resource: "github:repo/acme/widgets" }),
    );
  });
  it.each(["deny", "enrollment_required", "connect_required"])(
    "%s never builds a connection",
    async (decision) => {
      const x = await setup();
      const enrollment = { url: "claim" };
      const connect = { url: "connect" };
      x.client.authorize.mockResolvedValue({
        decision,
        reason_code: "connector_not_named",
        ...(decision === "enrollment_required"
          ? { enrollment }
          : decision === "connect_required"
            ? { connect }
            : {}),
      });
      const error = await x.runner
        .run(caller, OP_GET_ISSUE, request)
        .catch((e) => e);
      expect(error).toBeInstanceOf(
        decision === "deny"
          ? OperationDenied
          : decision === "enrollment_required"
            ? EnrollmentRequired
            : ConnectRequired,
      );
      if (decision === "deny")
        expect((error as OperationDenied).reasonCode).toBe(
          "connector_not_named",
        );
      if (decision === "enrollment_required")
        expect((error as EnrollmentRequired).enrollment).toBe(enrollment);
      if (decision === "connect_required")
        expect((error as ConnectRequired).connect).toBe(connect);
      expect(x.client.releaseCredential).not.toHaveBeenCalled();
      expect(x.build).not.toHaveBeenCalled();
      expect(x.requests()).toBe(0);
    },
  );
  it.each(["deny", "timeout", "unavailable"])(
    "release %s fails closed before connection",
    async (failure) => {
      const x = await setup();
      if (failure === "deny")
        x.client.releaseCredential.mockResolvedValue({
          decision: "deny",
          reason_code: "no_credential",
        });
      else
        x.client.releaseCredential.mockRejectedValue(
          new Error(failure + secret),
        );
      await expect(
        x.runner.run(caller, OP_GET_ISSUE, request),
      ).rejects.toBeInstanceOf(OperationDenied);
      expect(x.build).not.toHaveBeenCalled();
      expect(x.requests()).toBe(0);
    },
  );
  it.each([401, 500])(
    "does not expose credential in logs, audit or errors for provider %s",
    async (status) => {
      const x = await setup(status);
      const logs: unknown[] = [];
      jest.spyOn(console, "log").mockImplementation((...a) => {
        logs.push(a);
      });
      jest.spyOn(console, "error").mockImplementation((...a) => {
        logs.push(a);
      });
      jest.spyOn(console, "warn").mockImplementation((...a) => {
        logs.push(a);
      });
      const error = await x.runner
        .run(caller, OP_GET_ISSUE, request)
        .catch((e) => e);
      expect(
        JSON.stringify([String(error), logs, x.audit.mock.calls]),
      ).not.toContain(secret);
      expect(x.requests()).toBe(1);
    },
  );
  it.each([
    [404, "not_found", false],
    [401, "unauthorized", false],
    [409, "conflict", false],
    [429, "rate_limited", true],
    [500, "unavailable", false],
    [503, "unavailable", true],
  ] as const)(
    "raises a typed provider error for HTTP %s",
    async (status, kind, retryable) => {
      const x = await setup(status);
      const error = await x.runner
        .run(caller, OP_GET_ISSUE, request)
        .catch((e: unknown) => e);
      expect(error).toBeInstanceOf(Error);
      expect(error).toBeInstanceOf(OperationProviderError);
      const e = error as OperationProviderError;
      expect(e.name).toBe("OperationProviderError");
      expect([e.operationId, e.kind, e.status, e.retryable]).toEqual([
        OP_GET_ISSUE.id,
        kind,
        status,
        retryable,
      ]);
      expect(e.message.startsWith("Operation execution failed")).toBe(true);
      expect(e.message).toContain(OP_GET_ISSUE.id);
      expect(e.message).toContain(kind);
      expect(e.message).toContain(String(status));
      expect(e.cause).toBeUndefined();
      expect(
        JSON.stringify([String(e), e.stack, { ...e }, x.audit.mock.calls]),
      ).not.toContain(secret);
      expect(x.audit).toHaveBeenCalledWith({
        operationId: OP_GET_ISSUE.id,
        decision: "allow",
        outcome: "error",
      });
    },
  );
  it("raises a typed transport error with no status", async () => {
    const x = await setup(0);
    const error = await x.runner
      .run(caller, OP_GET_ISSUE, request)
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(OperationProviderError);
    const e = error as OperationProviderError;
    expect([e.operationId, e.kind, e.status, e.retryable]).toEqual([
      OP_GET_ISSUE.id,
      "transport",
      undefined,
      false,
    ]);
    expect(e.message.startsWith("Operation execution failed")).toBe(true);
    expect(e.cause).toBeUndefined();
    expect(JSON.stringify([String(e), { ...e }])).not.toContain(secret);
    expect(x.audit).toHaveBeenCalledWith({
      operationId: OP_GET_ISSUE.id,
      decision: "allow",
      outcome: "error",
    });
    expect(x.requests()).toBe(1);
  });
  it("keeps an unrecognized provider failure generic", async () => {
    const x = await setup();
    x.build.mockImplementation(
      () =>
        ({
          getIssue: () => Promise.reject(new Error(secret)),
        }) as unknown as GithubQueries,
    );
    const error = await x.runner
      .run(caller, OP_GET_ISSUE, request)
      .catch((e: unknown) => e);
    expect(error).not.toBeInstanceOf(OperationProviderError);
    expect((error as Error).message).toBe("Operation execution failed");
  });
  it.each([
    ["transport", 404],
    ["not_found", undefined],
    ["server_error", 500],
    ["not_found", 404.5],
  ] as const)(
    "rejects inconsistent provider error metadata %s %s",
    (kind, status) => {
      expect(
        () =>
          new OperationProviderError("github.issues.get", kind, status, false),
      ).toThrow(TypeError);
    },
  );
  it("renders an explicit resource template override", async () => {
    const x = await setup();
    await x.runner.run(caller, OP_GET_ISSUE, request, {
      resourceTemplateOverride: "orgs/{owner}",
    });
    expect(x.client.authorize).toHaveBeenCalledWith(
      session,
      expect.objectContaining({ resource: "orgs/acme" }),
    );
  });
  it.each(["timeout", "unavailable"])(
    "authorization %s fails closed",
    async (kind) => {
      const x = await setup();
      x.client.authorize.mockRejectedValue(new Error(kind));
      await expect(
        x.runner.run(caller, OP_GET_ISSUE, request),
      ).rejects.toBeInstanceOf(OperationDenied);
      expect(x.client.releaseCredential).not.toHaveBeenCalled();
      expect(x.build).not.toHaveBeenCalled();
      expect(x.requests()).toBe(0);
    },
  );
  it("rejects SQL before building or releasing", async () => {
    const x = await setup();
    (x.connectors.github as any).kind = "sql_dsn";
    await expect(
      x.runner.run(caller, OP_GET_ISSUE, request),
    ).rejects.toBeInstanceOf(UnsupportedConnection);
    expect(x.build).not.toHaveBeenCalled();
    expect(x.requests()).toBe(0);
  });
});

it("runs a Snowflake query after releasing its key pair", async () => {
  const { readFileSync } = await import("node:fs");
  const { OP_RUN_QUERY, DatabaseQueries } =
    await import("@haikeilabs/connector-contracts/kei/connectors/database/v1/ops");
  const { RunQueryRequestSchema } =
    await import("@haikeilabs/connector-contracts/kei/connectors/database/v1/query_pb");
  const key = readFileSync(
    new URL(
      "../../../fixtures/snowflake/test-rsa-2048.p8.pem",
      import.meta.url,
    ),
    "utf8",
  );
  const credential = JSON.stringify({
    account: "myorg-myaccount",
    user: "svc_reader",
    private_key: key,
    role: "READER",
    warehouse: "WH",
    database: "DB",
  });
  let calls = 0;
  server = createServer((req, res) => {
    calls++;
    expect(req.headers["x-snowflake-authorization-token-type"]).toBe(
      "KEYPAIR_JWT",
    );
    res.writeHead(200, { "content-type": "application/json" });
    res.end(
      JSON.stringify({
        statementHandle: "h",
        resultSetMetaData: { rowType: [{ name: "N", type: "FIXED" }] },
        data: [["123"]],
      }),
    );
  });
  await new Promise<void>((r) => server!.listen(0, "127.0.0.1", r));
  const port = (server.address() as { port: number }).port;
  const client = {
    authorize: jest
      .fn<OperationSocketClient["authorize"]>()
      .mockResolvedValue({ decision: "allow" }),
    releaseCredential: jest
      .fn<OperationSocketClient["releaseCredential"]>()
      .mockResolvedValue({
        decision: "permit",
        credential: { access_token: credential },
      }),
  };
  const entry = {
    connectorId: "database",
    connectionName: "snowflake_key_pair",
    kind: "key_pair_jwt" as const,
    engine: "snowflake",
    baseURL: `http://127.0.0.1:${port}`,
    operations: {
      [OP_RUN_QUERY.id]: {
        requestSchema: RunQueryRequestSchema,
        queries: (
          conn: import("@haikeilabs/connector-contracts/kei/connection/index").SQL,
        ) => new DatabaseQueries(conn),
      },
    },
  };
  const runner = new OperationRunner(client, session, { database: entry });
  const response = await runner.run(
    caller,
    OP_RUN_QUERY,
    create(RunQueryRequestSchema, { sql: "select 123" }),
  );
  expect(response).toBeDefined();
  expect(calls).toBe(1);
});

it("denies a malformed Snowflake key pair without exposing it", async () => {
  const { OP_RUN_QUERY, DatabaseQueries } =
    await import("@haikeilabs/connector-contracts/kei/connectors/database/v1/ops");
  const { RunQueryRequestSchema } =
    await import("@haikeilabs/connector-contracts/kei/connectors/database/v1/query_pb");
  const secret = "bad-private-secret";
  const client = {
    authorize: jest
      .fn<OperationSocketClient["authorize"]>()
      .mockResolvedValue({ decision: "allow" }),
    releaseCredential: jest
      .fn<OperationSocketClient["releaseCredential"]>()
      .mockResolvedValue({
        decision: "permit",
        credential: { access_token: secret },
      }),
  };
  const audit = jest.fn();
  const runner = new OperationRunner(
    client,
    session,
    {
      database: {
        connectorId: "database",
        connectionName: "snowflake_key_pair",
        kind: "key_pair_jwt",
        engine: "snowflake",
        baseURL: "https://snowflake.test",
        operations: {
          [OP_RUN_QUERY.id]: {
            requestSchema: RunQueryRequestSchema,
            queries: (conn) => new DatabaseQueries(conn),
          },
        },
      },
    },
    audit,
  );
  const error = await runner
    .run(
      caller,
      OP_RUN_QUERY,
      create(RunQueryRequestSchema, { sql: "select 1" }),
    )
    .catch((e) => e);
  expect(String(error)).not.toContain(secret);
  expect(audit).toHaveBeenCalledWith({
    operationId: OP_RUN_QUERY.id,
    decision: "deny",
    outcome: "denied",
  });
});
