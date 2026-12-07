import { createServer, type Server } from "node:http";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  KeiProxySocketAuthorizeClient,
  KeiProxySocketAuthorizationClient,
} from "../src/kei/socketAuthorizeClient.js";
import type { KeiProxyAuthorizeRequest } from "../src/kei/evaluator.js";

const token = "session-agent-test-token";
const selectedAgent = "00000000-0000-0000-0000-000000000061";
const otherAgent = "00000000-0000-0000-0000-000000000062";

async function withDaemon(
  selectedResponseAgent: string,
  run: (socketPath: string, getCounts: () => { sessions: number; authorizations: number }, getSessionBody: () => Record<string, unknown> | undefined) => Promise<void>,
): Promise<void> {
  const directory = mkdtempSync(join(tmpdir(), "kei-session-agent-test-"));
  const socketPath = join(directory, "runtime.sock");
  let sessions = 0;
  let authorizations = 0;
  let sessionBody: Record<string, unknown> | undefined;
  const server: Server = createServer((request, response) => {
    const chunks: Buffer[] = [];
    request.on("data", (chunk: Buffer | string) => chunks.push(Buffer.from(chunk)));
    request.on("end", () => {
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>;
      if (request.method === "PUT" && request.url === "/v1/session") {
        sessions++;
        sessionBody = body;
        response.writeHead(201, { "content-type": "application/json" });
        response.end(JSON.stringify({
          schema: "kei.session/v2",
          session_id: "session-agent-test",
          agent_id: selectedResponseAgent,
        }));
        return;
      }
      if (request.method === "POST" && request.url === "/v1/authorize") {
        authorizations++;
        response.writeHead(200, { "content-type": "application/json" });
        response.end(JSON.stringify({ schema: "kei.authorize-response/v1", decision: "permit" }));
        return;
      }
      response.writeHead(404).end();
    });
  });
  await new Promise<void>((resolve) => server.listen(socketPath, resolve));
  try {
    await run(socketPath, () => ({ sessions, authorizations }), () => sessionBody);
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    rmSync(directory, { recursive: true, force: true });
  }
}

describe("host-selected agent in runtime socket sessions", () => {
  const request: KeiProxyAuthorizeRequest = {
    userId: "user-1",
    tool: "github.read",
    action: "read",
    resource: "repo:owner/name",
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

  test("validates and pins the selected agent when opening the session", async () => {
    await withDaemon(selectedAgent, async (socketPath, getCounts, getSessionBody) => {
      const client = new KeiProxySocketAuthorizeClient({
        socketPath,
        env: { KEI_RUNTIME_TOKEN: token },
      });
      const authorization = new KeiProxySocketAuthorizationClient("pi", client, selectedAgent);
      const result = await authorization.authorize(request);
      expect(result.decision).toBe("permit");
      expect(getSessionBody()).toMatchObject({
        schema: "kei.session/v2",
        source: "pi",
        external_id: "user-1",
        agent_id: selectedAgent,
      });
      expect(getCounts()).toEqual({ sessions: 1, authorizations: 1 });
    });
  });

  test("fails closed when the runtime returns a different selected agent", async () => {
    await withDaemon(otherAgent, async (socketPath, getCounts) => {
      const client = new KeiProxySocketAuthorizeClient({
        socketPath,
        env: { KEI_RUNTIME_TOKEN: token },
      });
      const authorization = new KeiProxySocketAuthorizationClient("pi", client, selectedAgent);
      await expect(authorization.authorize(request)).rejects.toThrow(/invalid session/);
      expect(getCounts()).toEqual({ sessions: 1, authorizations: 0 });
    });
  });
});
