import { createServer, type Server } from "node:http";
import { connect, type AddressInfo, type Socket } from "node:net";
import { inspect } from "node:util";
import {
  KeiProxyAuthorizeClient,
  KeiProxySocketAuthorizationClient,
  KeiProxySocketAuthorizeClient,
  TOOL_MANIFEST_V3_MEDIA_TYPE,
  TOOL_MANIFEST_V4_MEDIA_TYPE,
  ToolManifestSyncConfig,
  bypassesProxy,
  manifestToolCount,
  selectAuthorizationClient,
  syncToolManifest,
  syncToolSpecs,
  type ToolSpec,
} from "../src/index.js";

const TOKEN = "kei_rt_unit-canary-token-0123456789";
const MANIFEST = { schema: "kei.tool-manifest/v4", tools: [{ name: "github.get_issue" }] };

function listen(server: Server): Promise<string> {
  return new Promise((resolve) =>
    server.listen(0, "127.0.0.1", () => resolve(`127.0.0.1:${(server.address() as AddressInfo).port}`)),
  );
}

function close(server: Server): Promise<void> {
  server.closeAllConnections();
  return new Promise((r) => server.close(() => r()));
}

describe("tool sync through an egress proxy", () => {
  let controlPlane: Server;
  let proxy: Server;
  let tunnels: string[];
  let puts: string[];

  beforeEach(() => {
    tunnels = [];
    puts = [];
    controlPlane = createServer((req, res) => {
      puts.push(`${req.method} ${req.url} ${req.headers.authorization}`);
      req.resume();
      req.on("end", () => res.writeHead(200, { "Content-Type": "application/json", "X-Kei-Tool-Manifest-Schema": "kei.tool-manifest/v4", "X-Kei-Supported-Tool-Manifest-Schemas": "kei.tool-manifest/v4" }).end('{"updated":1}'));
    });
    // A minimal CONNECT proxy: records the authority and pipes bytes through.
    proxy = createServer((_req, res) => res.writeHead(405).end());
    proxy.on("connect", (req, client: Socket, head: Buffer) => {
      tunnels.push(`${req.url} ${req.headers["proxy-authorization"] ?? ""}`);
      const [host, port] = String(req.url).split(":");
      const upstream = connect(Number(port), host, () => {
        client.write("HTTP/1.1 200 Connection Established\r\n\r\n");
        upstream.write(head);
        upstream.pipe(client);
        client.pipe(upstream);
      });
      upstream.on("error", () => client.destroy());
      client.on("error", () => upstream.destroy());
    });
  });
  afterEach(async () => {
    await close(controlPlane);
    await close(proxy);
  });

  it("tunnels the PUT through KEI_PROXY_EGRESS_PROXY with its credentials", async () => {
    const target = await listen(controlPlane);
    const via = await listen(proxy);
    const config = ToolManifestSyncConfig.fromEnv({
      KEI_RUNTIME_CONTROL_PLANE_URL: `http://${target}`,
      KEI_RUNTIME_TOKEN: TOKEN,
      KEI_PROXY_EGRESS_PROXY: `http://user:p%40ss@${via}`,
    });
    const result = await syncToolManifest(MANIFEST, config);
    expect(result).toEqual({ sent: true, toolCount: 1, counts: { updated: 1 } });
    expect(tunnels).toEqual([`${target} Basic ${Buffer.from("user:p@ss").toString("base64")}`]);
    expect(puts).toEqual([`PUT /api/v1/runtime/tools Bearer ${TOKEN}`]);
  });

  it("goes direct when KEI_PROXY_NO_PROXY bypasses the control plane", async () => {
    const target = await listen(controlPlane);
    const via = await listen(proxy);
    const config = ToolManifestSyncConfig.fromEnv({
      KEI_RUNTIME_CONTROL_PLANE_URL: `http://${target}`,
      KEI_RUNTIME_TOKEN: TOKEN,
      KEI_PROXY_EGRESS_PROXY: `http://${via}`,
      KEI_PROXY_NO_PROXY: "127.0.0.1",
    });
    await syncToolManifest(MANIFEST, config);
    expect(tunnels).toEqual([]);
    expect(puts).toHaveLength(1);
  });

  it("uses the ambient HTTP_PROXY when no egress proxy is set", async () => {
    const target = await listen(controlPlane);
    const via = await listen(proxy);
    const config = new ToolManifestSyncConfig({
      controlPlaneUrl: `http://${target}`,
      token: TOKEN,
      env: { HTTP_PROXY: `http://${via}` },
    });
    await syncToolManifest(MANIFEST, config);
    expect(tunnels).toEqual([`${target} `]);
  });

  it("retries when the proxy refuses the tunnel, and never logs the token", async () => {
    const target = await listen(controlPlane);
    proxy.removeAllListeners("connect");
    proxy.on("connect", (_req, client: Socket) => client.end("HTTP/1.1 403 Forbidden\r\n\r\n"));
    const via = await listen(proxy);
    const logs: string[] = [];
    const config = new ToolManifestSyncConfig({
      controlPlaneUrl: `http://${target}`,
      token: TOKEN,
      egressProxy: `http://${via}`,
      attempts: 2,
    });
    await expect(
      syncToolManifest(MANIFEST, config, { sleep: async () => undefined, logger: (l, m) => logs.push(`${l} ${m}`) }),
    ).rejects.toThrow("network error: PROXY_403");
    expect(logs).toHaveLength(1);
    expect(logs.join("\n")).not.toContain(TOKEN);
    expect(puts).toEqual([]);
  });
});

describe("ToolManifestSyncConfig", () => {
  it("keeps the token out of JSON and inspect", () => {
    const config = ToolManifestSyncConfig.fromEnv({
      KEI_RUNTIME_CONTROL_PLANE_URL: "https://kei.example.test",
      KEI_RUNTIME_TOKEN: TOKEN,
    });
    expect(JSON.stringify(config)).not.toContain(TOKEN);
    expect(inspect(config, { showHidden: true, depth: 5 })).not.toContain(TOKEN);
    expect(String(Object.values(config))).not.toContain(TOKEN);
  });

  it("matches NO_PROXY entries by host or domain suffix only", () => {
    expect(bypassesProxy("kei.example.test", "example.test")).toBe(true);
    expect(bypassesProxy("kei.example.test", ".example.test:443")).toBe(true);
    expect(bypassesProxy("kei.example.test", "ample.test")).toBe(false);
    expect(bypassesProxy("kei.example.test", "")).toBe(false);
  });

  it("counts manifest tools", () => {
    expect(manifestToolCount(MANIFEST)).toBe(1);
    expect(manifestToolCount('{"tools": []}')).toBe(0);
    expect(manifestToolCount({})).toBe(0);
  });
});

describe("selectAuthorizationClient", () => {
  it("falls back to the kei-proxy subprocess client when no socket is configured", () => {
    expect(selectAuthorizationClient("teams", { env: {} })).toBeInstanceOf(KeiProxyAuthorizeClient);
  });

  it("uses the socket for an explicit path or KEI_RUNTIME_SOCKET_PATH", () => {
    const explicit = selectAuthorizationClient("teams", { socketPath: "/tmp/a.sock", env: {} });
    expect(explicit).toBeInstanceOf(KeiProxySocketAuthorizationClient);
    expect((explicit as KeiProxySocketAuthorizationClient).client.socketPath).toBe("/tmp/a.sock");
    const fromEnv = selectAuthorizationClient("teams", { env: { KEI_RUNTIME_SOCKET_PATH: "/tmp/b.sock" } });
    expect((fromEnv as KeiProxySocketAuthorizationClient).client.socketPath).toBe("/tmp/b.sock");
  });

  it("refuses an empty source and a call without a subject", async () => {
    expect(() => new KeiProxySocketAuthorizationClient(" ")).toThrow(TypeError);
    const adapter = new KeiProxySocketAuthorizationClient(
      "teams",
      new KeiProxySocketAuthorizeClient({ socketPath: "/tmp/none.sock", env: { KEI_RUNTIME_TOKEN: TOKEN } }),
    );
    await expect(adapter.authorize({ userId: "", tool: "t" } as never)).rejects.toMatchObject({
      reasonClass: "proxy_error",
    });
  });

  it("defaults the client socket path to /run/kei-proxy/runtime.sock", () => {
    expect(new KeiProxySocketAuthorizeClient({ env: {} }).socketPath).toBe("/run/kei-proxy/runtime.sock");
  });
});

describe("v4 sync contract", () => {
  const V4_ACK = {
    "X-Kei-Tool-Manifest-Schema": "kei.tool-manifest/v4",
    "X-Kei-Supported-Tool-Manifest-Schemas": "kei.tool-manifest/v3, kei.tool-manifest/v4",
  };
  const V3_MANIFEST = { schema: "kei.tool-manifest/v3", tools: [{ name: "x" }] };
  const SPEC: ToolSpec = {
    name: "local.echo",
    description: "Echo",
    parameters: {},
    service: "local",
    source: "local",
    operation_class: "read",
    route: { harness_executor: { executor: "host", registration: "echo" } },
  };
  let server: Server;
  let config: ToolManifestSyncConfig;
  let headers: Record<string, string>;
  let requests: Array<{ accept?: string; type?: string; body: any }>;

  beforeEach(async () => {
    headers = V4_ACK;
    requests = [];
    server = createServer((req, res) => {
      let text = "";
      req.on("data", (chunk) => (text += chunk));
      req.on("end", () => {
        requests.push({ accept: req.headers.accept, type: req.headers["content-type"], body: JSON.parse(text) });
        res.writeHead(200, headers).end();
      });
    });
    const address = await listen(server);
    config = new ToolManifestSyncConfig({ controlPlaneUrl: `http://${address}`, token: TOKEN, attempts: 2, env: {} });
  });
  afterEach(() => close(server));

  it.each([
    ["missing acknowledgement", {}],
    ["wrong schema", { ...V4_ACK, "X-Kei-Tool-Manifest-Schema": "kei.tool-manifest/v3" }],
    ["unsupported schema", { ...V4_ACK, "X-Kei-Supported-Tool-Manifest-Schemas": "kei.tool-manifest/v3" }],
  ])("rejects a v4 answer with %s without retry", async (_name, answer) => {
    headers = answer;
    await expect(syncToolManifest(MANIFEST, config)).rejects.toThrow("v4 not acknowledged");
    expect(requests).toHaveLength(1);
  });

  it("sends a v4 document unchanged with the v4 media type", async () => {
    await syncToolManifest({ ...MANIFEST, sync_mode: "merge" }, config);
    expect(requests).toEqual([
      { accept: TOOL_MANIFEST_V4_MEDIA_TYPE, type: TOOL_MANIFEST_V4_MEDIA_TYPE, body: { ...MANIFEST, sync_mode: "merge" } },
    ]);
  });

  it("still sends a v3 document with the v3 media type and needs no acknowledgement", async () => {
    headers = {};
    await expect(syncToolManifest(V3_MANIFEST, config)).resolves.toMatchObject({ sent: true });
    expect(requests).toEqual([
      { accept: TOOL_MANIFEST_V3_MEDIA_TYPE, type: TOOL_MANIFEST_V3_MEDIA_TYPE, body: V3_MANIFEST },
    ]);
  });

  it.each([
    ["an unknown schema", { ...MANIFEST, schema: "kei.tool-manifest/v5" }, "unsupported tool manifest schema"],
    ["a bad sync_mode", { ...MANIFEST, sync_mode: "bogus" }, "sync_mode must be replace or merge"],
    ["a null sync_mode", { ...MANIFEST, sync_mode: null }, "sync_mode must be replace or merge"],
    ["sync_mode on v3", { ...V3_MANIFEST, sync_mode: "merge" }, "must not carry sync_mode"],
  ])("refuses %s before any request", async (_name, manifest, message) => {
    await expect(syncToolManifest(manifest, config)).rejects.toThrow(message);
    expect(requests).toEqual([]);
  });

  it.each([
    ["replace by default", undefined, "replace"],
    ["replace", { syncMode: "replace" as const }, "replace"],
    ["merge", { syncMode: "merge" as const }, "merge"],
  ])("syncToolSpecs sends %s", async (_name, options, expected) => {
    await syncToolSpecs([SPEC], config, options);
    expect(requests.map((r) => r.body)).toEqual([
      { schema: "kei.tool-manifest/v4", sync_mode: expected, tools: [expect.objectContaining({ name: "local.echo" })] },
    ]);
  });

  it("syncToolSpecs refuses a bad sync mode before any request", async () => {
    await expect(syncToolSpecs([SPEC], config, { syncMode: "upsert" as "merge" })).rejects.toThrow(
      "sync_mode must be replace or merge",
    );
    expect(requests).toEqual([]);
  });

  it("merge does not make an empty spec list sendable", async () => {
    await expect(syncToolSpecs([], config, { syncMode: "merge" })).rejects.toThrow("empty manifest");
    expect(requests).toEqual([]);
  });
});
