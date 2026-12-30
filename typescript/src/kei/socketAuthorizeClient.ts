/**
 * A client for the `kei-proxy serve` daemon over its Unix socket.
 *
 * TypeScript counterpart of `pedro_agentware.kei.runtime_socket` and Go's
 * `kei/runtimesocket`. All three replay the shared cases in
 * `testing/contracts/runtime-socket` (see `docs/kei-runtime-socket-parity.md`).
 *
 * - `PUT` / `DELETE /v1/session`: open and close a named `kei.session/v2`
 *   session for an explicit `source` / `externalId` identity, optionally pinned
 *   to a host-selected assigned agent. Requests in the session carry
 *   `X-Kei-Session` and never name the user themselves.
 * - `POST /v1/authorize`: one `kei.authorize-request/v1` decision.
 * - `GET /v1/models`, `POST /v1/chat/completions`: the model routes.
 * - `GET /v1/policy-bundle/status`: which bundle the daemon holds.
 *
 * Fail closed: an unreachable daemon, a timeout, a non-2xx answer, a body that
 * is not a JSON object, or a response with the wrong schema rejects with
 * `KeiProxySocketError`, a `KeiProxyAuthorizeError`, so `KeiProxyEvaluator`
 * turns each into a DENY with the matching reason class. A session the daemon
 * no longer knows (`session_not_found`) is reopened once.
 *
 * The runtime token (`KEI_RUNTIME_TOKEN`) is read per request and sent only in
 * the `Authorization` header. Errors carry the daemon's error code, never its
 * message or a response body.
 */
import { request as httpRequest, type IncomingMessage } from "node:http";
import { createInterface } from "node:readline";
import { KeiProxyAuthorizeClient } from "./authorizeClient.js";
import type { ToolManifestV3, ToolManifestV4 } from "../toolspec/index.js";
import type { CallerContext } from "../middleware/types.js";
import {
  KeiProxyAuthorizeError,
  type KeiProxyAuthorizationClient,
  type KeiProxyAuthorizeRequest,
  type KeiProxyReasonClass,
} from "./evaluator.js";

export const DEFAULT_RUNTIME_SOCKET_PATH = "/run/kei-proxy/runtime.sock";
export const RUNTIME_SOCKET_PATH_ENV = "KEI_RUNTIME_SOCKET_PATH";
export const SESSION_HEADER = "X-Kei-Session";
export const SESSION_SCHEMA = "kei.session/v2";
export const AUTHORIZE_REQUEST_SCHEMA = "kei.authorize-request/v1";
export const AUTHORIZE_RESPONSE_SCHEMA = "kei.authorize-response/v1";
export const POLICY_BUNDLE_STATUS_SCHEMA = "kei.policy-bundle-status/v1";
export const CREDENTIAL_RELEASE_REQUEST_SCHEMA =
  "kei.credential-release-request/v1";
export const CREDENTIAL_RELEASE_RESPONSE_SCHEMA =
  "kei.credential-release-response/v1";
export const AGENT_CONFIG_SCHEMA = "kei.agent-config/v1";

/** One registered connector_binding tool in `GET /v1/agent-config`. */
export interface KeiProxyAgentTool {
  tool: string;
  /** The tool plan's operation ids. */
  operations: string[];
  binding_version?: string;
  resource_template?: string;
}

/** A connector bound to the agent in `GET /v1/agent-config`. */
export interface KeiProxyAgentConnector {
  connector_id: string;
  name?: string;
  /** The descriptor kind (native, http_api, mcp), not the connection kind. */
  kind?: string;
  /** The contract connection the installation uses; absent until the platform projects it. */
  connection?: string;
  base_url?: string;
  tools: KeiProxyAgentTool[];
}

/**
 * `kei.agent-config/v1`: the platform configuration of the runtime's agent.
 * Metadata only: never a credential or a secret reference.
 */
export interface KeiProxyAgentConfig {
  schema: string;
  model_profile?: {
    profile_id: string;
    status: string;
    model?: string;
    endpoint?: string;
    is_default?: boolean;
  };
  connectors: KeiProxyAgentConnector[];
}
export const SESSION_NOT_FOUND = "session_not_found";
/** The daemon's code for a request it refuses to decode. */
const INVALID_REQUEST = "invalid_request";
/** Session feature of a daemon that accepts trace on authorize and credential release. */
const TRACE_FEATURE = "trace_v1";
/** Environment variable that names the harness session; `spawnEnv` removes it. */
export const SESSION_ID_ENV = "KEI_SESSION_ID";
/** Environment variable naming the installation that spawned the harness. */
export const PARENT_INSTALLATION_ID_ENV = "KEI_PARENT_INSTALLATION_ID";
/** Environment variable naming the trace session the harness records into. */
export const PARENT_TRACE_SESSION_ID_ENV = "KEI_PARENT_TRACE_SESSION_ID";
/** Environment variable naming the SDK run that spawned the harness. */
export const PARENT_AGENT_RUN_ID_ENV = "KEI_PARENT_AGENT_RUN_ID";
/** Prefix covering every inherited parent variable; `spawnEnv` removes them all. */
export const PARENT_ENV_PREFIX = "KEI_PARENT_";
export const DEFAULT_SOCKET_TIMEOUT_MS = 10_000;
export const DEFAULT_MODEL_TIMEOUT_MS = 120_000;

const RUNTIME_TOKEN_ENV = "KEI_RUNTIME_TOKEN";
const PROXY_INSTALL_COMMAND =
  'curl -fsSL https://haikeilabs.com/install.sh | sh -s -- --proxy-only -d "$HOME/.local/bin"';
/** Upper bound on a buffered (non-streaming) daemon answer. */
const MAX_BODY_BYTES = 8 * 1024 * 1024;

type Env = Readonly<Record<string, string | undefined>>;
type JsonObject = Record<string, unknown>;

/**
 * A daemon call that produced no usable answer. Callers fail closed.
 * `code` is the daemon's error code (`{"error": {"code": ...}}`) when it sent
 * one, e.g. `invalid_runtime_token` or `session_not_found`; otherwise `""`.
 */
export class KeiProxySocketError extends KeiProxyAuthorizeError {
  readonly code: string;
  readonly status: number;

  constructor(
    reasonClass: KeiProxyReasonClass,
    detail: string,
    code = "",
    status = 0,
  ) {
    super(reasonClass, detail);
    this.name = "KeiProxySocketError";
    this.code = code;
    this.status = status;
  }
}

export interface KeiProxySocketIdentity {
  source: string;
  externalId: string;
  /** Host-selected agent; the runtime validates it against installation assignments. */
  agentId?: string;
}

export interface KeiProxySocketSession extends KeiProxySocketIdentity {
  readonly sessionId: string;
  /**
   * The daemon listed `trace_v1` in the session's features. Only then are agent
   * run IDs sent: an older kei-proxy refuses a request that carries them.
   */
  readonly acceptsTrace?: boolean;
}

/**
 * The fields a socket authorize sends. Only `tool` is required; empty values
 * are left out. A full `KeiProxyAuthorizeRequest` is accepted: its user,
 * invoking subject, agent version, resources and workspace are not
 * sent, because the daemon takes identity from the authenticated session and
 * the workspace from the runtime token.
 */
export type KeiProxySocketAuthorizeRequest = Pick<
  KeiProxyAuthorizeRequest,
  "tool"
> &
  Partial<
    Pick<
      KeiProxyAuthorizeRequest,
      | "action"
      | "resource"
      | "spanId"
      | "parentSpan"
      | "delegationDepth"
      | "agentRunId"
      | "parentAgentRunId"
      | "framework"
      | "toolArgsDigest"
    >
  > & {
    /**
     * The exact connector target of a harness-executed tool call, with
     * `resource`. Set both or neither, and neither with `toolArgs`: kei-proxy
     * then derives the connector from the registered plan.
     */
    connectorId?: string;
    capability?: string;
    /** Version of the tool binding to authorize against. */
    bindingVersion?: string;
    /** Local-only inputs for the runtime's registered connector plan evaluator. */
    toolArgs?: Record<string, unknown>;
    toolContext?: Record<string, unknown>;
  };

/**
 * Fields for a credential release request. ``resource`` is always required.
 * ``connectorId`` and ``capability`` are set together or not at all: for a
 * registered connector_binding tool, leave both out and pass ``tool`` and
 * ``toolArgs``, and kei-proxy 0.12.0 or later derives the connector from the
 * tool's binding (the request then carries no ``connector`` object).
 */
export interface KeiProxySocketCredentialReleaseRequest {
  connectorId?: string;
  capability?: string;
  resource: string;
  tool?: string;
  spanId?: string;
  parentSpan?: string;
  delegationDepth?: number;
  agentRunId?: string;
  parentAgentRunId?: string;
  framework?: string;
  toolArgsDigest?: string;
  /** Local-only inputs for complete connector-plan authorization. */
  toolArgs?: Record<string, unknown>;
  toolContext?: Record<string, unknown>;
}

export interface KeiProxySocketAuthorizeClientOptions {
  /** The daemon's socket. Default `$KEI_RUNTIME_SOCKET_PATH`, then `/run/kei-proxy/runtime.sock`. */
  socketPath?: string;
  /** Milliseconds for session, authorize, model-list and status calls. Default 10s. */
  timeoutMs?: number;
  /** Idle milliseconds for chat completions. Default 120s. */
  modelTimeoutMs?: number;
  /** Where `KEI_RUNTIME_TOKEN` and the socket path are read. Default `process.env`. */
  env?: Env;
}

interface SendOptions {
  sessionId?: string;
  body?: JsonObject;
  timeoutMs?: number;
}

interface Buffered {
  status: number;
  body: Buffer;
}

/**
 * Client for the kei-proxy daemon's Unix socket. One session is cached per
 * `(source, externalId, agentId)`. Every method rejects with `KeiProxySocketError`
 * rather than resolving to a partial answer.
 */
export class KeiProxySocketAuthorizeClient {
  readonly socketPath: string;
  private readonly timeoutMs: number;
  private readonly modelTimeoutMs: number;
  private readonly env: Env;
  private readonly sessions = new Map<string, KeiProxySocketSession>();

  constructor(options: KeiProxySocketAuthorizeClientOptions = {}) {
    this.env = options.env ?? process.env;
    this.socketPath =
      options.socketPath ||
      this.env[RUNTIME_SOCKET_PATH_ENV] ||
      DEFAULT_RUNTIME_SOCKET_PATH;
    this.timeoutMs = options.timeoutMs ?? DEFAULT_SOCKET_TIMEOUT_MS;
    this.modelTimeoutMs = options.modelTimeoutMs ?? DEFAULT_MODEL_TIMEOUT_MS;
  }

  // Sessions ---------------------------------------------------------------

  /** Create, or reuse, the daemon session for an explicit source/external identity. */
  async openSession(
    identity: KeiProxySocketIdentity,
  ): Promise<KeiProxySocketSession> {
    const { source, externalId, agentId } = identity;
    if (typeof source !== "string" || !source.trim()) {
      throw new TypeError("a socket session needs a non-empty source");
    }
    if (typeof externalId !== "string" || !externalId.trim()) {
      throw new TypeError("a socket session needs a non-empty externalId");
    }
    if (
      agentId !== undefined &&
      (typeof agentId !== "string" || !agentId.trim())
    ) {
      throw new TypeError(
        "a socket session agentId must be non-empty when provided",
      );
    }
    const key = sessionKey(identity);
    const cached = this.sessions.get(key);
    if (cached) return cached;
    const body = jsonObject(
      await this.send("PUT", "/v1/session", {
        body: {
          schema: SESSION_SCHEMA,
          source,
          external_id: externalId,
          ...(agentId ? { agent_id: agentId } : {}),
        },
      }),
    );
    if (
      body.schema !== SESSION_SCHEMA ||
      typeof body.session_id !== "string" ||
      !body.session_id ||
      (agentId !== undefined &&
        (typeof body.agent_id !== "string" || body.agent_id !== agentId))
    ) {
      throw new KeiProxySocketError(
        "malformed_response",
        "the daemon returned an invalid session",
      );
    }
    const acceptsTrace =
      Array.isArray(body.features) && body.features.includes(TRACE_FEATURE);
    const session: KeiProxySocketSession = Object.freeze({
      source,
      externalId,
      agentId,
      sessionId: body.session_id,
      ...(acceptsTrace ? { acceptsTrace } : {}),
    });
    this.sessions.set(key, session);
    return session;
  }

  /** End `session` on the daemon. A session the daemon already ended is not an error. */
  async closeSession(session: KeiProxySocketSession): Promise<void> {
    this.forget(session);
    const response = await this.send("DELETE", "/v1/session", {
      sessionId: session.sessionId,
    });
    if (
      response.status === 404 &&
      errorCode(response.body) === SESSION_NOT_FOUND
    )
      return;
    checkStatus(response);
  }

  /** Drop the cached session for `identity`; the next call opens a new one. */
  forgetSession(identity: KeiProxySocketIdentity): void {
    this.sessions.delete(sessionKey(identity));
  }

  // SpawnEnv ---------------------------------------------------------------

  /**
   * Return the environment to start a spawned harness with, so its records
   * land in the caller's trace session. The helper asks the daemon where
   * `session`'s trace position is (`GET /v1/session`), removes
   * `SESSION_ID_ENV` and every inherited `PARENT_ENV_PREFIX` variable from
   * `base`, and adds the three parent variables when — and only when — the
   * daemon returned a trace position. A missing `base` means the process
   * environment, as child_process does. The result is a fresh object; `base`
   * is never modified.
   *
   * The helper starts no process and mints no run: the caller's own
   * `agent_run_id` is handed on unchanged and `delegate()` is not called —
   * the child's run is minted by kei-proxy when the child harness authorizes
   * its first call. A caller without an `agent_run_id` while the daemon
   * returned a trace position is refused: kei-proxy ignores a partial parent
   * set, so an environment that looks parented but is not is never returned.
   *
   * An expired session is reopened once, as authorize does. A second miss, a
   * malformed session answer, or a trace position missing either field fails
   * closed with a `KeiProxySocketError`.
   */
  async spawnEnv(
    session: KeiProxySocketSession,
    caller: CallerContext,
    base: Env = process.env,
  ): Promise<Record<string, string>> {
    if (!session?.source || !session.externalId || !session.sessionId) {
      throw new TypeError("spawn env needs an explicit named session");
    }
    const child: Record<string, string> = {};
    for (const [key, value] of Object.entries(base ?? {}))
      if (value !== undefined) child[key] = value;
    for (const key of Object.keys(child))
      if (key === SESSION_ID_ENV || key.startsWith(PARENT_ENV_PREFIX))
        delete child[key];
    const trace = await this.resolveSessionTrace(session);
    if (!trace) return child;
    if (!caller.agent_run_id) {
      throw new TypeError(
        "spawn env needs a caller with an agent_run_id when the daemon returned a trace position",
      );
    }
    child[PARENT_INSTALLATION_ID_ENV] = trace.installationId;
    child[PARENT_TRACE_SESSION_ID_ENV] = trace.traceSessionId;
    child[PARENT_AGENT_RUN_ID_ENV] = caller.agent_run_id;
    return child;
  }

  /**
   * Resolve where the session's trace position is, reopening the session once
   * when the daemon no longer knows it (as authorize does). `null` when the
   * daemon returned no trace position: the harness runs unparented.
   */
  /** Return the canonical trace identity assigned to a runtime session. */
  async resolveSessionTrace(
    session: KeiProxySocketSession,
  ): Promise<SessionTrace | null> {
    for (let attempt = 0; attempt < 2; attempt++) {
      let response: JsonObject;
      try {
        response = jsonObject(
          await this.send("GET", "/v1/session", {
            sessionId: session.sessionId,
          }),
        );
      } catch (error) {
        if (
          attempt === 0 &&
          error instanceof KeiProxySocketError &&
          error.code === SESSION_NOT_FOUND
        ) {
          session = await this.reopen(session);
          continue;
        }
        throw error;
      }
      return traceFromBody(response);
    }
    throw new KeiProxySocketError(
      "proxy_error",
      "socket spawn env failed closed",
    );
  }

  // Authorize --------------------------------------------------------------

  /**
   * Ask the daemon for one decision in `session`. Resolves to the
   * `kei.authorize-response/v1` object; only `permit`/`allow` is an allow, and
   * a deny resolves rather than rejects.
   */
  async authorize(
    session: KeiProxySocketSession,
    input: KeiProxySocketAuthorizeRequest,
  ): Promise<JsonObject> {
    if (!session?.source || !session.externalId || !session.sessionId) {
      throw new TypeError("socket authorize needs an explicit named session");
    }
    if (Boolean(input.connectorId) !== Boolean(input.capability)) {
      throw new TypeError(
        "connectorId and capability must be provided together",
      );
    }
    if (input.connectorId && !input.resource) {
      throw new TypeError(
        "an exact connector target requires a non-empty resource",
      );
    }
    const request: JsonObject = {
      schema: AUTHORIZE_REQUEST_SCHEMA,
      tool: input.tool,
    };
    if (input.connectorId)
      request.connector = {
        connector_id: input.connectorId,
        capability: input.capability,
      };
    const optional: JsonObject = {
      action: input.action,
      resource: input.resource,
      span_id: input.spanId,
      parent_span: input.parentSpan,
      delegation_depth: input.delegationDepth,
      framework: input.framework,
      tool_args_digest: input.toolArgsDigest,
      binding_version: input.bindingVersion,
    };
    for (const [key, value] of Object.entries(optional))
      if (value) request[key] = value;
    if (input.toolArgs !== undefined) request.tool_args = input.toolArgs;
    if (input.toolContext !== undefined)
      request.tool_context = input.toolContext;

    for (let attempt = 0; attempt < 2; attempt++) {
      const sentTrace = setTrace(request, session, input);
      let response: JsonObject;
      try {
        response = jsonObject(
          await this.send("POST", "/v1/authorize", {
            sessionId: session.sessionId,
            body: request,
          }),
        );
      } catch (error) {
        if (
          attempt === 0 &&
          error instanceof KeiProxySocketError &&
          needsReopen(error, sentTrace)
        ) {
          session = await this.reopen(session);
          continue;
        }
        throw error;
      }
      if (
        response.schema !== AUTHORIZE_RESPONSE_SCHEMA ||
        typeof response.decision !== "string"
      ) {
        throw new KeiProxySocketError(
          "malformed_response",
          "the daemon returned an invalid authorize response",
        );
      }
      if (attempt === 0 && response.reason_code === SESSION_NOT_FOUND) {
        session = await this.reopen(session);
        continue;
      }
      return response;
    }
    throw new KeiProxySocketError(
      "proxy_error",
      "socket authorize failed closed",
    );
  }

  // Credential release -----------------------------------------------------

  /**
   * Pull a session credential from the daemon after an allow decision.
   * A deny is returned as an object with ``reason_code``, not rejected.
   * Transport failures reject with ``KeiProxySocketError``. The credential
   * value must never be logged or printed.
   */
  async releaseCredential(
    session: KeiProxySocketSession,
    input: KeiProxySocketCredentialReleaseRequest,
  ): Promise<JsonObject> {
    if (!session?.source || !session.externalId || !session.sessionId) {
      throw new TypeError(
        "socket releaseCredential needs an explicit named session",
      );
    }
    if (Boolean(input.connectorId) !== Boolean(input.capability)) {
      throw new TypeError(
        "connectorId and capability must be provided together",
      );
    }
    if (!input.connectorId && (!input.tool || input.toolArgs === undefined)) {
      throw new TypeError(
        "a release without a connector needs the bound tool and its toolArgs",
      );
    }
    const request: JsonObject = {
      schema: CREDENTIAL_RELEASE_REQUEST_SCHEMA,
      resource: input.resource,
    };
    if (input.connectorId)
      request.connector = {
        connector_id: input.connectorId,
        capability: input.capability,
      };
    if (input.tool) request.tool = input.tool;
    const optional: JsonObject = {
      span_id: input.spanId,
      parent_span: input.parentSpan,
      delegation_depth: input.delegationDepth,
      framework: input.framework,
      tool_args_digest: input.toolArgsDigest,
    };
    for (const [key, value] of Object.entries(optional))
      if (value) request[key] = value;
    if (input.toolArgs !== undefined) request.tool_args = input.toolArgs;
    if (input.toolContext !== undefined)
      request.tool_context = input.toolContext;

    for (let attempt = 0; attempt < 2; attempt++) {
      const sentTrace = setTrace(request, session, input);
      let response: JsonObject;
      try {
        response = jsonObject(
          await this.send("POST", "/v1/credentials:release", {
            sessionId: session.sessionId,
            body: request,
          }),
        );
      } catch (error) {
        if (
          attempt === 0 &&
          error instanceof KeiProxySocketError &&
          needsReopen(error, sentTrace)
        ) {
          session = await this.reopen(session);
          continue;
        }
        throw error;
      }
      if (
        response.schema !== CREDENTIAL_RELEASE_RESPONSE_SCHEMA ||
        typeof response.decision !== "string"
      ) {
        throw new KeiProxySocketError(
          "malformed_response",
          "the daemon returned an invalid credential release response",
        );
      }
      if (attempt === 0 && response.reason_code === SESSION_NOT_FOUND) {
        session = await this.reopen(session);
        continue;
      }
      return response;
    }
    throw new KeiProxySocketError(
      "proxy_error",
      "socket credential release failed closed",
    );
  }

  // Agent config -----------------------------------------------------------

  /**
   * The platform configuration of this runtime's agent (`GET /v1/agent-config`,
   * kei-proxy 0.12.0 or later): the assigned model profile and the connectors
   * bound to the agent, each with its connector_binding tools. Credential and
   * secret-reference fields are removed. An older daemon answers 404 and one
   * without a fresh v2 bundle 503 (`agent_config_unavailable`); both reject
   * with a `proxy_error` KeiProxySocketError.
   */
  async agentConfig(): Promise<KeiProxyAgentConfig> {
    const body = jsonObject(await this.send("GET", "/v1/agent-config"));
    if (
      body.schema !== AGENT_CONFIG_SCHEMA ||
      !Array.isArray(body.connectors)
    ) {
      throw new KeiProxySocketError(
        "malformed_response",
        "the daemon returned an invalid agent config",
      );
    }
    return withoutModelSecrets(body) as unknown as KeiProxyAgentConfig;
  }

  // Model routes -----------------------------------------------------------

  /**
   * Fetch selected config using agent_id/profile_id query parameters.
   * Credential and API-key fields are removed before returning the config.
   */
  async modelConfig(agentId?: string, profileId?: string): Promise<JsonObject> {
    const query = new URLSearchParams();
    if (agentId) query.set("agent_id", agentId);
    if (profileId) query.set("profile_id", profileId);
    const suffix = query.size ? `?${query.toString()}` : "";
    const body = jsonObject(
      await this.send("GET", `/v1/model-config${suffix}`),
    );
    return withoutModelSecrets(body);
  }

  /** List assigned profile metadata without credentials or secret references. */
  async listModelProfiles(agentId?: string): Promise<JsonObject[]> {
    const query = new URLSearchParams();
    if (agentId) query.set("agent_id", agentId);
    const suffix = query.size ? `?${query.toString()}` : "";
    const body = jsonObject(
      await this.send("GET", `/v1/model-profiles${suffix}`),
    );
    if (!Array.isArray(body.model_profiles)) {
      throw new KeiProxySocketError(
        "malformed_response",
        "the daemon returned no model profile list",
      );
    }
    return body.model_profiles
      .filter(isObject)
      .map((profile) => withoutModelSecrets(profile));
  }

  /** List advertised models, selecting via agent_id/profile_id query parameters. */
  async listModels(
    agentId?: string,
    profileId?: string,
  ): Promise<JsonObject[]> {
    const query = new URLSearchParams();
    if (agentId) query.set("agent_id", agentId);
    if (profileId) query.set("profile_id", profileId);
    const suffix = query.size ? `?${query.toString()}` : "";
    const body = jsonObject(await this.send("GET", `/v1/models${suffix}`));
    if (!Array.isArray(body.data)) {
      throw new KeiProxySocketError(
        "malformed_response",
        "the daemon returned no model list",
      );
    }
    return body.data.filter(
      (m): m is JsonObject =>
        isObject(m) && typeof m.id === "string" && m.id !== "",
    );
  }

  /** One non-streaming chat completion in `session`. */
  async chatCompletion(
    session: KeiProxySocketSession,
    payload: JsonObject,
  ): Promise<JsonObject> {
    const body = { ...payload, stream: false };
    const call = (sessionId: string) =>
      this.send("POST", "/v1/chat/completions", {
        sessionId,
        body,
        timeoutMs: this.modelTimeoutMs,
      });
    let response = await call(session.sessionId);
    if (isError(response) && errorCode(response.body) === SESSION_NOT_FOUND) {
      session = await this.reopen(session);
      response = await call(session.sessionId);
    }
    return jsonObject(response);
  }

  /**
   * A streaming chat completion in `session`, as its server-sent `data:`
   * lines. Lines pass through unchanged, `data: [DONE]` included; blank lines,
   * comments and other fields are dropped.
   */
  async *streamChatCompletion(
    session: KeiProxySocketSession,
    payload: JsonObject,
  ): AsyncGenerator<string, void, undefined> {
    const body = { ...payload, stream: true };
    for (let attempt = 0; attempt < 2; attempt++) {
      const response = await this.open("POST", "/v1/chat/completions", {
        sessionId: session.sessionId,
        body,
        timeoutMs: this.modelTimeoutMs,
      });
      const status = response.statusCode ?? 0;
      if (status < 200 || status >= 300) {
        const code = errorCode(
          await readBody(response).catch(() => Buffer.alloc(0)),
        );
        if (attempt === 0 && code === SESSION_NOT_FOUND) {
          session = await this.reopen(session);
          continue;
        }
        throw statusError(status, code);
      }
      const lines = createInterface({ input: response, crlfDelay: Infinity });
      try {
        for await (const line of lines) {
          if (line.startsWith("data:")) yield line;
        }
      } catch (error) {
        throw transportError(error, this.socketPath);
      } finally {
        lines.close();
        response.destroy();
      }
      return;
    }
  }

  // Status -----------------------------------------------------------------

  /** The daemon's `kei.policy-bundle-status/v1` (e.g. its `bundle_schema`). */
  async policyBundleStatus(): Promise<JsonObject> {
    const body = jsonObject(await this.send("GET", "/v1/policy-bundle/status"));
    if (body.schema !== POLICY_BUNDLE_STATUS_SCHEMA) {
      throw new KeiProxySocketError(
        "malformed_response",
        "the daemon returned an invalid bundle status",
      );
    }
    return body;
  }

  /** Append SDK transcript records through C10's authenticated local route. */
  async pushTranscriptRecords(
    agentRunId: string,
    records: Record<string, unknown>[],
  ): Promise<void> {
    if (!this.isCanonicalRunId(agentRunId) || records.length === 0) {
      throw new TypeError(
        "canonical agentRunId and transcript records are required",
      );
    }
    const response = await this.send("POST", "/v1/transcript-records", {
      body: { agent_run_id: agentRunId, records } as JsonObject,
    });
    checkStatus(response);
  }

  /** Send C10's final close-only transcript request for one run. */
  async closeTranscriptSession(agentRunId: string): Promise<void> {
    if (!this.isCanonicalRunId(agentRunId))
      throw new TypeError("canonical agentRunId is required");
    const response = await this.send("POST", "/v1/transcript-records", {
      body: {
        agent_run_id: agentRunId,
        records: [],
        session_closed: true,
      },
    });
    checkStatus(response);
  }

  private isCanonicalRunId(agentRunId: string): boolean {
    return /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(
      agentRunId,
    );
  }

  /**
   * Register an explicit tool manifest with the runtime over this socket.
   * v3 manifests are still accepted but deprecated; use v4.
   */
  async registerToolManifest(
    manifest: ToolManifestV4 | ToolManifestV3,
  ): Promise<JsonObject> {
    if (
      manifest.schema !== "kei.tool-manifest/v4" &&
      manifest.schema !== "kei.tool-manifest/v3"
    )
      throw new Error(
        "unsupported tool manifest schema: expected kei.tool-manifest/v4 or kei.tool-manifest/v3",
      );
    return jsonObject(
      await this.send("POST", "/v1/tools:register", {
        body: manifest as unknown as JsonObject,
      }),
    );
  }

  // Transport --------------------------------------------------------------

  /** One buffered request; transport failures become `KeiProxySocketError`. */
  private async send(
    method: string,
    path: string,
    options: SendOptions = {},
  ): Promise<Buffered> {
    const response = await this.open(method, path, options);
    try {
      return {
        status: response.statusCode ?? 0,
        body: await readBody(response, MAX_BODY_BYTES),
      };
    } catch (error) {
      throw transportError(error, this.socketPath);
    }
  }

  /** Send a request and resolve once the response headers arrive. */
  private open(
    method: string,
    path: string,
    options: SendOptions,
  ): Promise<IncomingMessage> {
    const token = this.env[RUNTIME_TOKEN_ENV];
    if (!token) {
      return Promise.reject(
        new KeiProxySocketError(
          "missing_token",
          `${RUNTIME_TOKEN_ENV} is not set`,
        ),
      );
    }
    const payload =
      options.body === undefined ? undefined : JSON.stringify(options.body);
    const headers: Record<string, string> = {
      Authorization: `Bearer ${token}`,
    };
    if (payload !== undefined) {
      headers["Content-Type"] = "application/json";
      headers["Content-Length"] = String(Buffer.byteLength(payload));
    }
    if (options.sessionId) headers[SESSION_HEADER] = options.sessionId;
    return new Promise((resolve, reject) => {
      const req = httpRequest(
        { socketPath: this.socketPath, path, method, headers, agent: false },
        resolve,
      );
      req.setTimeout(options.timeoutMs ?? this.timeoutMs, () =>
        req.destroy(new SocketTimeout()),
      );
      req.on("error", (error) =>
        reject(transportError(error, this.socketPath)),
      );
      req.end(payload);
    });
  }

  private async reopen(
    stale: KeiProxySocketSession,
  ): Promise<KeiProxySocketSession> {
    this.forget(stale);
    return this.openSession({
      source: stale.source,
      externalId: stale.externalId,
      agentId: stale.agentId,
    });
  }

  /** Drop `session` from the cache, unless it was already replaced. */
  private forget(session: KeiProxySocketSession): void {
    const key = sessionKey(session);
    if (this.sessions.get(key)?.sessionId === session.sessionId)
      this.sessions.delete(key);
  }
}

/**
 * The socket client as a `KeiProxyAuthorizationClient` for
 * `KeiProxyEvaluator`. It opens, or reuses, the daemon session for
 * `(source, request.userId, host-selected agentId)` and authorizes in it.
 */
export class KeiProxySocketAuthorizationClient implements KeiProxyAuthorizationClient {
  readonly source: string;
  readonly client: KeiProxySocketAuthorizeClient;
  readonly agentId?: string;

  /**
   * @param source The session source for every subject, e.g. `teams` or
   *   `openwebui`: the identity namespace the daemon resolves `userId` in.
   * @param client The socket client. Default: one configured from the environment.
   * @param agentId Optional host-selected agent, validated against runtime assignments.
   */
  constructor(
    source: string,
    client?: KeiProxySocketAuthorizeClient,
    agentId?: string,
  ) {
    if (!source.trim()) throw new TypeError("source must be non-empty");
    if (agentId !== undefined && !agentId.trim())
      throw new TypeError("agentId must be non-empty");
    this.source = source;
    this.client = client ?? new KeiProxySocketAuthorizeClient();
    this.agentId = agentId;
  }

  async authorize(request: KeiProxyAuthorizeRequest): Promise<JsonObject> {
    if (!request.userId) {
      throw new KeiProxySocketError(
        "proxy_error",
        "no invoking subject to open a session for",
      );
    }
    const session = await this.client.openSession({
      source: this.source,
      externalId: request.userId,
      agentId: this.agentId,
    });
    return this.client.authorize(session, request);
  }

  async releaseCredential(
    userId: string,
    input: Omit<KeiProxySocketCredentialReleaseRequest, "">,
  ): Promise<JsonObject> {
    if (!userId) {
      throw new KeiProxySocketError(
        "proxy_error",
        "no invoking subject to open a session for",
      );
    }
    const session = await this.client.openSession({
      source: this.source,
      externalId: userId,
      agentId: this.agentId,
    });
    return this.client.releaseCredential(session, input);
  }
}

export interface SelectAuthorizationClientOptions {
  /** The daemon's socket; overrides `KEI_RUNTIME_SOCKET_PATH`. */
  socketPath?: string;
  /** Where the socket path and token are read. Default `process.env`. */
  env?: Env;
  /** Milliseconds for one authorize call, either client. Default 10s. */
  timeoutMs?: number;
  /** The `kei-proxy` binary for the subprocess client. */
  executable?: string;
  /** SHA-256 pin for the subprocess client's binary. */
  expectedSha256?: string;
}

/**
 * The `KeiProxyAuthorizationClient` for `KeiProxyEvaluator`: the socket client
 * when a socket is configured (`socketPath`, or `KEI_RUNTIME_SOCKET_PATH` in
 * `env`), otherwise the `kei-proxy authorize` subprocess client. The choice is
 * made once, here: a configured socket that is down is a refusal, never a
 * silent fall back to the subprocess.
 */
export function selectAuthorizationClient(
  source: string,
  options: SelectAuthorizationClientOptions = {},
): KeiProxyAuthorizationClient {
  const env = options.env ?? process.env;
  const socketPath = options.socketPath || env[RUNTIME_SOCKET_PATH_ENV];
  if (socketPath) {
    return new KeiProxySocketAuthorizationClient(
      source,
      new KeiProxySocketAuthorizeClient({
        socketPath,
        env,
        timeoutMs: options.timeoutMs,
      }),
    );
  }
  return new KeiProxyAuthorizeClient({
    executable: options.executable,
    expectedSha256: options.expectedSha256,
    timeoutMs: options.timeoutMs,
    env: options.env,
  });
}

class SocketTimeout extends Error {}

class BodyTooLarge extends Error {}

function sessionKey(identity: KeiProxySocketIdentity): string {
  return JSON.stringify([
    identity.source,
    identity.externalId,
    identity.agentId ?? "",
  ]);
}

function readBody(
  response: IncomingMessage,
  limit = MAX_BODY_BYTES,
): Promise<Buffer> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let size = 0;
    response.on("data", (chunk: Buffer) => {
      size += chunk.length;
      if (size > limit) {
        response.destroy(new BodyTooLarge());
        return;
      }
      chunks.push(chunk);
    });
    response.on("end", () => resolve(Buffer.concat(chunks)));
    response.on("error", reject);
    // A connection that drops mid-body, without an error event, still fails closed.
    response.on("close", () => {
      if (!response.complete)
        reject(Object.assign(new Error("aborted"), { code: "ECONNRESET" }));
    });
  });
}

function transportError(
  error: unknown,
  socketPath: string,
): KeiProxySocketError {
  if (error instanceof KeiProxySocketError) return error;
  if (error instanceof SocketTimeout) {
    return new KeiProxySocketError(
      "proxy_timeout",
      `the kei-proxy daemon did not answer in time at socket ${socketPath}`,
    );
  }
  if (error instanceof BodyTooLarge) {
    return new KeiProxySocketError(
      "malformed_response",
      "the daemon's answer exceeds the size limit",
    );
  }
  const code = (error as { code?: unknown })?.code;
  const kind =
    typeof code === "string"
      ? code
      : error instanceof Error
        ? error.name
        : "unknown";
  return new KeiProxySocketError(
    "proxy_unavailable",
    `the kei-proxy daemon is unreachable at socket ${socketPath} (${kind}); install with: ${PROXY_INSTALL_COMMAND}`,
  );
}

/** Where the harness's records should land, as the daemon reported it. */
export interface SessionTrace {
  /** The runtime installation that spawned the harness. */
  installationId: string;
  /** The trace session the harness records into. */
  traceSessionId: string;
}

/**
 * Validate a `GET /v1/session` answer and return its trace position, or null
 * when the daemon returned none. A position that is not an object, or that is
 * missing either field, is malformed: kei-proxy ignores a partial parent set,
 * so it must never be returned.
 */
function traceFromBody(body: JsonObject): SessionTrace | null {
  if (
    body.schema !== SESSION_SCHEMA ||
    typeof body.session_id !== "string" ||
    !body.session_id
  ) {
    throw new KeiProxySocketError(
      "malformed_response",
      "the daemon returned an invalid session",
    );
  }
  const raw = body.trace;
  if (raw === undefined || raw === null) return null;
  if (!isObject(raw)) {
    throw new KeiProxySocketError(
      "malformed_response",
      "the daemon returned an invalid session trace",
    );
  }
  const installationId = raw.installation_id;
  const traceSessionId = raw.trace_session_id;
  if (
    typeof installationId !== "string" ||
    !installationId ||
    typeof traceSessionId !== "string" ||
    !traceSessionId
  ) {
    throw new KeiProxySocketError(
      "malformed_response",
      "the daemon returned an invalid session trace",
    );
  }
  return { installationId, traceSessionId };
}

/**
 * Put the agent run in `request`, or remove it when `session` does not accept
 * trace, and return whether it is there. Runs before every attempt, because a
 * reopened session can differ.
 */
function setTrace(
  request: JsonObject,
  session: KeiProxySocketSession,
  run: { agentRunId?: string; parentAgentRunId?: string },
): boolean {
  delete request.trace;
  if (!run.agentRunId || !session.acceptsTrace) return false;
  request.trace = run.parentAgentRunId
    ? {
        agent_run_id: run.agentRunId,
        parent_agent_run_id: run.parentAgentRunId,
        linkage: "sdk",
      }
    : { agent_run_id: run.agentRunId, linkage: "none" };
  return true;
}

/**
 * Whether a new session can cure `error`: the daemon lost this one, or it
 * refused a request that carried trace, which is what a proxy rolled back to a
 * version without trace does.
 */
function needsReopen(error: KeiProxySocketError, sentTrace: boolean): boolean {
  return (
    error.code === SESSION_NOT_FOUND ||
    (sentTrace && error.code === INVALID_REQUEST)
  );
}

function statusError(status: number, code: string): KeiProxySocketError {
  const what =
    status === 401
      ? "runtime authentication failed"
      : `the daemon answered ${status}`;
  return new KeiProxySocketError(
    "proxy_error",
    code ? `${what} (${code})` : what,
    code,
    status,
  );
}

/** The daemon's `{"error": {"code": ...}}`, or `""`. */
function errorCode(raw: Buffer): string {
  let body: unknown;
  try {
    body = JSON.parse(raw.toString("utf8"));
  } catch {
    return "";
  }
  if (!isObject(body)) return "";
  const error = body.error;
  if (isObject(error)) return error.code ? String(error.code) : "";
  if (typeof error === "string") return error;
  return body.code ? String(body.code) : "";
}

function isError(response: Buffered): boolean {
  return response.status < 200 || response.status >= 300;
}

function checkStatus(response: Buffered): void {
  if (isError(response))
    throw statusError(response.status, errorCode(response.body));
}

/** A 2xx answer's JSON object body (`{}` when empty). */
function jsonObject(response: Buffered): JsonObject {
  checkStatus(response);
  const text = response.body.toString("utf8");
  if (response.status === 204 || !text.trim()) return {};
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new KeiProxySocketError(
      "malformed_response",
      "the daemon's answer is not JSON",
    );
  }
  if (!isObject(parsed)) {
    throw new KeiProxySocketError(
      "malformed_response",
      "the daemon's answer is not a JSON object",
    );
  }
  return parsed;
}

function withoutModelSecrets(value: JsonObject): JsonObject {
  const forbidden = new Set([
    "secret_ref",
    "credential",
    "credential_ref",
    "credential_backend",
    "api_key",
    "apiKey",
  ]);
  const clean = (item: unknown): unknown => {
    if (Array.isArray(item)) return item.map(clean);
    if (!isObject(item)) return item;
    return Object.fromEntries(
      Object.entries(item)
        .filter(([key]) => !forbidden.has(key))
        .map(([key, nested]) => [key, clean(nested)]),
    );
  };
  return clean(value) as JsonObject;
}

function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
