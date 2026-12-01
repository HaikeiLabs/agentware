import { constants } from "node:fs";
import { request as httpRequest } from "node:http";
import { open } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import {
  KeiProxyEvaluator,
  KeiProxySocketAuthorizationClient,
  KeiProxySocketAuthorizeClient,
} from "@haikeilabs/agentware";
import type { KeiProxyToolRegistrations, LocalPolicyEvaluator } from "@haikeilabs/agentware";
import { parse } from "yaml";

export interface LocalKeiRuntimeOptions {
  /** Identity namespace registered for this harness, e.g. a Kei harness kind. */
  identitySource: string;
  /** Host-selected agent for both model lookup and tool authorization; defaults to KEI_AGENT_ID. */
  agentId?: string;
  /** Optional host-controlled profile selector; defaults to KEI_MODEL_PROFILE_ID. */
  modelProfileId?: string;
  /** Defaults to ~/.config/kei.yaml; contents are never logged or returned. */
  configPath?: string;
  /** Defaults to KEI_RUNTIME_SOCKET_PATH or the platform's local runtime path. */
  socketPath?: string;
}

export interface AssignedModelConfig {
  agentId: string;
  profileId: string;
  isDefault: boolean;
  model: string;
  endpoint: string;
  /** Provider secret. Keep in memory and pass only to the provider client. */
  credential: string;
}

export interface LocalKeiRuntimeConnection {
  /** Create a fail-closed evaluator bound to this host's trusted registrations. */
  createPolicyEvaluator(registry: KeiProxyToolRegistrations): LocalPolicyEvaluator;
  /** Legacy read-only discovery; not an inference route. */
  listModels(): Promise<Array<{ id: string; name?: string }>>;
  /** Credential-bearing local config; never log or persist the returned value. */
  getAssignedModelConfig(): Promise<AssignedModelConfig>;
}

export type LocalKeiModelOptions = Pick<
  LocalKeiRuntimeOptions,
  "configPath" | "socketPath" | "agentId" | "modelProfileId"
>;

/**
 * Connect to the installed local kei-proxy daemon. The runtime token is read
 * from the owner-only `kei` config and retained only in process memory for
 * Authorization headers to the Unix socket.
 */
export async function connectLocalKeiRuntime(
  options: LocalKeiRuntimeOptions,
): Promise<LocalKeiRuntimeConnection> {
  if (!options.identitySource.trim()) {
    throw new Error("a registered Kei harness identity source is required");
  }
  const access = await readRuntimeAccess(options);
  const socketClient = createSocketClient(access);
  const authorizationClient = new KeiProxySocketAuthorizationClient(
    options.identitySource,
    socketClient,
    access.agentId,
  );
  return {
    createPolicyEvaluator(registry) {
      return new KeiProxyEvaluator(authorizationClient, { registry });
    },
    async listModels() {
      return safeModelList(socketClient, access.agentId, access.modelProfileId);
    },
    getAssignedModelConfig() {
      return requestAssignedModelConfig(access);
    },
  };
}

/** Read-only model discovery against the local runtime; no session or tool call. */
export async function listLocalKeiModels(
  options: LocalKeiModelOptions = {},
): Promise<Array<{ id: string; name?: string }>> {
  const access = await readRuntimeAccess(options);
  return safeModelList(createSocketClient(access), access.agentId, access.modelProfileId);
}

interface RuntimeAccess {
  socketPath: string;
  runtimeToken: string;
  agentId?: string;
  modelProfileId?: string;
}

async function readRuntimeAccess(options: LocalKeiModelOptions): Promise<RuntimeAccess> {
  const configPath = options.configPath ?? join(homedir(), ".config", "kei.yaml");
  return {
    socketPath: resolveSocketPath(options.socketPath),
    runtimeToken: await readRuntimeToken(configPath),
    agentId: optionalConfiguredUUID(options.agentId ?? process.env.KEI_AGENT_ID, "KEI_AGENT_ID"),
    modelProfileId: optionalConfiguredUUID(
      options.modelProfileId ?? process.env.KEI_MODEL_PROFILE_ID,
      "KEI_MODEL_PROFILE_ID",
    ),
  };
}

function createSocketClient(access: RuntimeAccess): KeiProxySocketAuthorizeClient {
  return new KeiProxySocketAuthorizeClient({
    socketPath: access.socketPath,
    env: { KEI_RUNTIME_TOKEN: access.runtimeToken },
  });
}

function requestAssignedModelConfig(access: RuntimeAccess): Promise<AssignedModelConfig> {
  const query = new URLSearchParams();
  if (access.agentId) query.set("agent_id", access.agentId);
  if (access.modelProfileId) query.set("profile_id", access.modelProfileId);
  const queryString = query.toString();
  const path = `/v1/model-config${queryString ? `?${queryString}` : ""}`;

  return new Promise((resolve, reject) => {
    let timedOut = false;
    const req = httpRequest({
      socketPath: access.socketPath,
      path,
      method: "GET",
      headers: {
        accept: "application/json",
        authorization: `Bearer ${access.runtimeToken}`,
      },
    }, (res) => {
      const chunks: Buffer[] = [];
      let size = 0;
      res.on("data", (chunk: Buffer | string) => {
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        size += buffer.length;
        if (size > 16 * 1024) {
          req.destroy();
          reject(new Error("local model config response exceeded its size limit"));
          return;
        }
        chunks.push(buffer);
      });
      res.on("end", () => {
        if (res.statusCode !== 200) {
          reject(new Error(`local runtime model config returned HTTP ${res.statusCode ?? "unknown"}`));
          return;
        }
        let body: unknown;
        try {
          body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
        } catch {
          reject(new Error("local runtime returned invalid model config JSON"));
          return;
        }
        try {
          resolve(parseAssignedModelConfig(body, access));
        } catch (error) {
          reject(error instanceof Error ? error : new Error("invalid local model config response"));
        }
      });
    });
    req.setTimeout(10_000, () => {
      timedOut = true;
      req.destroy();
    });
    req.on("error", () => reject(new Error(
      timedOut ? "local model config request timed out" : "unable to read assigned model config from local runtime",
    )));
    req.end();
  });
}

function parseAssignedModelConfig(body: unknown, access: RuntimeAccess): AssignedModelConfig {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    throw new Error("invalid local model config response");
  }
  const config = body as Record<string, unknown>;
  if (config.status === "no_profile" || config.status === "profile_revoked") {
    throw new Error(`local runtime model profile unavailable: ${config.status}`);
  }
  if (
    typeof config.model !== "string" || !config.model.trim() ||
    typeof config.endpoint !== "string" || typeof config.credential !== "string" ||
    typeof config.is_default !== "boolean"
  ) {
    throw new Error("local runtime returned an incomplete model config");
  }
  const agentId = requiredUUID(config.agent_id, "agent_id");
  const profileId = requiredUUID(config.profile_id, "profile_id");
  if (access.agentId && agentId !== access.agentId) {
    throw new Error("local runtime returned a different agent than requested");
  }
  if (access.modelProfileId && profileId !== access.modelProfileId) {
    throw new Error("local runtime returned a different profile than requested");
  }
  const endpoint = validateProviderEndpoint(config.endpoint);
  if (!config.credential) throw new Error("assigned provider credential is unavailable");
  return {
    agentId,
    profileId,
    isDefault: config.is_default,
    model: config.model,
    endpoint,
    credential: config.credential,
  };
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function optionalConfiguredUUID(value: string | undefined, name: string): string | undefined {
  const normalized = value?.trim();
  if (!normalized) return undefined;
  if (!UUID_RE.test(normalized)) throw new Error(`${name} must be a UUID`);
  return normalized.toLowerCase();
}

function requiredUUID(value: unknown, name: string): string {
  if (typeof value !== "string" || !UUID_RE.test(value)) {
    throw new Error(`local runtime returned an invalid ${name}`);
  }
  return value.toLowerCase();
}

function validateProviderEndpoint(value: string): string {
  let endpoint: URL;
  try {
    endpoint = new URL(value);
  } catch {
    throw new Error("assigned provider endpoint is invalid");
  }
  const isLoopbackHttp = endpoint.protocol === "http:" &&
    ["localhost", "127.0.0.1", "[::1]"].includes(endpoint.hostname.toLowerCase());
  if (
    (endpoint.protocol !== "https:" && !isLoopbackHttp) ||
    endpoint.username || endpoint.password || endpoint.search || endpoint.hash
  ) {
    throw new Error("assigned provider endpoint must use HTTPS (or loopback HTTP) without embedded credentials or query data");
  }
  return endpoint.toString().replace(/\/+$/, "");
}

async function safeModelList(
  client: KeiProxySocketAuthorizeClient,
  agentId?: string,
  profileId?: string,
): Promise<Array<{ id: string; name?: string }>> {
  const models = await client.listModels(agentId, profileId);
  return models.map((model) => ({
    id: model.id as string,
    ...(typeof model.name === "string" ? { name: model.name } : {}),
  }));
}

export function resolveSocketPath(explicitPath?: string): string {
  if (explicitPath?.trim()) return explicitPath;
  if (process.env.KEI_RUNTIME_SOCKET_PATH?.trim()) {
    return process.env.KEI_RUNTIME_SOCKET_PATH;
  }
  if (process.platform === "darwin") return join(tmpdir(), "kei-proxy", "runtime.sock");
  if (process.platform === "linux") return "/run/kei-proxy/runtime.sock";
  throw new Error("set KEI_RUNTIME_SOCKET_PATH for this platform");
}

async function readRuntimeToken(configPath: string): Promise<string> {
  let file;
  try {
    if (constants.O_NOFOLLOW === undefined) throw new Error("no no-follow open support");
    file = await open(
      configPath,
      constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0),
    );
    const metadata = await file.stat();
    const uid = typeof process.getuid === "function" ? process.getuid() : undefined;
    if (
      !metadata.isFile() ||
      (uid !== undefined && metadata.uid !== uid) ||
      (metadata.mode & 0o077) !== 0 ||
      metadata.size > 64 * 1024
    ) {
      throw new Error("unsafe runtime config");
    }
    const config: unknown = parse(await file.readFile("utf8"));
    if (
      typeof config !== "object" ||
      config === null ||
      Array.isArray(config) ||
      !("runtime_token" in config) ||
      typeof config.runtime_token !== "string" ||
      !config.runtime_token.trim()
    ) {
      throw new Error("invalid runtime config");
    }
    return config.runtime_token;
  } catch {
    // YAML errors may include source excerpts, so never propagate parser text.
    throw new Error("unable to load a valid owner-only Kei runtime config");
  } finally {
    await file?.close().catch(() => {});
  }
}
