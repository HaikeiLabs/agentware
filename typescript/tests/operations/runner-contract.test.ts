import { create } from "@bufbuild/protobuf";
import { createServer, type Server } from "node:http";
import {
  OP_CREATE_ISSUE,
  LinearQueries,
} from "@haikeilabs/connector-contracts/kei/connectors/linear/v1/ops";
import { CreateIssueRequestSchema } from "@haikeilabs/connector-contracts/kei/connectors/linear/v1/issues_pb";
import { KeiProxySocketAuthorizeClient } from "../../src/kei/socketAuthorizeClient.js";
import {
  OperationContractViolation,
  OperationRunner,
  type OperationAudit,
  type OperationSocketClient,
} from "../../src/operations/index.js";

// A write operation that declares result_required (linear.issues.create
// requires success, issue.id and issue.identifier) and gets a 2xx response
// missing one of them did not happen as far as the contract can tell: the
// runner rejects with OperationContractViolation, never a result.

const session = { source: "test", externalId: "user", sessionId: "s" };
const caller = { trusted: false, parent_span: "p", delegation_depth: 1 };
const secret = "credential-DO-NOT-LEAK";
const createdIssue = { id: "issue-1", identifier: "ENG-1", title: "bug" };
const request = create(CreateIssueRequestSchema, { teamId: "team-1", title: "bug" });

// A harness passes the agentware socket client to the runner directly.
const socketClientSatisfiesTheRunnerProtocol: OperationSocketClient =
  {} as KeiProxySocketAuthorizeClient;
void socketClientSatisfiesTheRunnerProtocol;

let server: Server | undefined;
afterEach(async () => {
  if (server) await new Promise<void>((r) => server!.close(() => r()));
  server = undefined;
});

async function runCreate(payload: Record<string, unknown>) {
  let requests = 0;
  server = createServer((req, res) => {
    requests++;
    res.writeHead(req.headers.authorization === `Bearer ${secret}` ? 200 : 401, {
      "content-type": "application/json",
    });
    res.end(JSON.stringify({ data: { issueCreate: payload } }));
  });
  await new Promise<void>((r) => server!.listen(0, "127.0.0.1", r));
  const port = (server.address() as { port: number }).port;
  const client: OperationSocketClient = {
    authorize: async () => ({ decision: "allow" }),
    releaseCredential: async () => ({ decision: "permit", credential: { access_token: secret } }),
  };
  const audit: OperationAudit[] = [];
  const runner = new OperationRunner(
    client,
    session,
    {
      linear: {
        connectorId: "installed-linear",
        connectionName: "user_oauth",
        kind: "http_bearer",
        baseURL: `http://127.0.0.1:${port}`,
        operations: {
          [OP_CREATE_ISSUE.id]: {
            requestSchema: CreateIssueRequestSchema,
            queries: (conn) => new LinearQueries(conn),
          },
        },
      },
    },
    (record) => audit.push(record),
  );
  const result = runner.run<typeof request, { issue?: { identifier: string } }>(
    caller,
    OP_CREATE_ISSUE,
    request,
  );
  return { result, audit, requests: () => requests };
}

describe("OperationRunner write result contract", () => {
  it("returns a write that carries its proof fields", async () => {
    const x = await runCreate({ success: true, issue: createdIssue });
    expect((await x.result).issue?.identifier).toBe("ENG-1");
  });

  it.each([
    ["success_false", { success: false, issue: createdIssue }],
    ["missing_issue", { success: true }],
    ["empty_identifier", { success: true, issue: { ...createdIssue, identifier: "" } }],
    ["missing_id", { success: true, issue: { identifier: "ENG-1", title: "bug" } }],
  ])("rejects %s with a typed contract_violation", async (_, payload) => {
    const x = await runCreate(payload);
    const error = await x.result.catch((e: unknown) => e);
    expect(error).toBeInstanceOf(OperationContractViolation);
    const violation = error as OperationContractViolation;
    expect(violation.name).toBe("OperationContractViolation");
    expect(violation.kind).toBe("contract_violation");
    expect(violation.operationId).toBe("linear.issues.create");
    expect(violation.status).toBe(200);
    expect(violation.message).toBe("Operation contract violation (linear.issues.create)");
    expect(JSON.stringify([violation.message, String(violation)])).not.toContain(secret);
    expect(x.requests()).toBe(1);
    expect(x.audit).toEqual([
      { operationId: "linear.issues.create", decision: "allow", outcome: "error" },
    ]);
  });
});
