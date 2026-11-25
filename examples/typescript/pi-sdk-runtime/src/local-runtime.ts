import { constants } from "node:fs";
import { open } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import {
  KeiProxyEvaluator,
  KeiProxySocketAuthorizationClient,
  KeiProxySocketAuthorizeClient,
} from "@haikeilabs/agentware";
import type { LocalPolicyEvaluator } from "@haikeilabs/agentware";
import { parse } from "yaml";

export interface LocalKeiRuntimeOptions {
  /** Identity namespace registered for this harness, e.g. a Kei harness kind. */
  identitySource: string;
  /** Defaults to ~/.config/kei.yaml; contents are never logged or returned. */
  configPath?: string;
  /** Defaults to KEI_RUNTIME_SOCKET_PATH or the platform's local runtime path. */
  socketPath?: string;
}

export interface LocalKeiRuntimeConnection {
  policy: LocalPolicyEvaluator;
  /** Safe model IDs/names published by the runtime; no provider credentials. */
  listModels(): Promise<Array<{ id: string; name?: string }>>;
}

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
  const configPath = options.configPath ?? join(homedir(), ".config", "kei.yaml");
  const runtimeToken = await readRuntimeToken(configPath);
  const socketPath = resolveSocketPath(options.socketPath);
  const socketClient = new KeiProxySocketAuthorizeClient({
    socketPath,
    env: { KEI_RUNTIME_TOKEN: runtimeToken },
  });
  const authorizationClient = new KeiProxySocketAuthorizationClient(
    options.identitySource,
    socketClient,
  );
  return {
    policy: new KeiProxyEvaluator(authorizationClient),
    async listModels() {
      const models = await socketClient.listModels();
      return models.map((model) => ({
        id: model.id as string,
        ...(typeof model.name === "string" ? { name: model.name } : {}),
      }));
    },
  };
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
