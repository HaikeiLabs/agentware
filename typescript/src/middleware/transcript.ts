import { createHash } from "node:crypto";
import type { Backend } from "../llm/backend.js";
import type { Message, ToolDefinition } from "../llm/request.js";
import type { Response } from "../llm/response.js";

export const DEFAULT_TRANSCRIPT_BUFFER_BYTES = 8 * 1024 * 1024;
export const MAX_TRANSCRIPT_REQUEST_BYTES = 1024 * 1024;
export const TRANSCRIPT_FLUSH_INTERVAL_MS = 30_000;

export interface TranscriptTrace {
  trace_session_id: string;
  agent_run_id: string;
  parent_agent_run_id?: string;
  linkage: "none" | "sdk";
}

export interface TranscriptPusher {
  pushTranscriptRecords(
    agentRunId: string,
    records: Record<string, unknown>[],
  ): Promise<void>;
  closeTranscriptSession(agentRunId: string): Promise<void>;
}

interface Entry {
  runId: string;
  raw: Buffer;
  size: number;
}
const secretPatterns = [
  /\bAKIA[0-9A-Z]{16}\b/gi,
  /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi,
  /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g,
  /(api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*[^\s,;]+/gi,
];
function isPermanentTranscriptError(error: unknown): boolean {
  if (typeof error !== "object" || error === null) return false;
  const status = "status" in error ? Number(error.status) : 0;
  const code = "code" in error ? String(error.code) : "";
  return (
    status === 400 ||
    status === 413 ||
    (status === 409 &&
      [
        "transcript_capture_disabled",
        "transcript_capture_epoch_stale",
        "transcript_session_closed",
      ].includes(code))
  );
}

const secretKeys = [
  "token",
  "secret",
  "password",
  "api_key",
  "apikey",
  "authorization",
  "credential",
];

function safe(value: unknown): unknown {
  if (typeof value === "string")
    return secretPatterns.reduce(
      (text, pattern) => text.replace(pattern, "[REDACTED]"),
      value,
    );
  if (Array.isArray(value)) return value.map(safe);
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value)) {
      const lower = key.toLowerCase();
      if (
        lower.includes("metadata") ||
        [
          "reasoning",
          "reasoning_content",
          "thinking",
          "thinking_content",
          "extended_thinking",
        ].includes(lower)
      )
        continue;
      out[key] = secretKeys.some((part) => key.toLowerCase().includes(part))
        ? "[REDACTED]"
        : safe(item);
    }
    return out;
  }
  return value;
}

function roleKind(role: string, hasToolCalls = false): [string, string] {
  if (role === "system") return ["system", "message"];
  if (role === "user") return ["human", "message"];
  if (role === "tool") return ["tool", "tool_result"];
  if (role === "assistant")
    return ["agent", hasToolCalls ? "tool_call" : "message"];
  return ["other", "event"];
}

function validUUID(value: string): boolean {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(
    value,
  );
}

/** A byte-bounded process recorder shared by session-specific backend wrappers. */
export class TranscriptRecorder {
  private readonly queue: Entry[] = [];
  private readonly runIds: string[] = [];
  private readonly runIdSet = new Set<string>();
  private readonly closedRunIds = new Set<string>();
  private readonly maxBytes: number;
  private used = 0;
  private inFlight = 0;
  private overflow = 0;
  private readonly overflowReasons: Record<string, number> = {};
  private warned = false;
  private closed = false;
  private closing = false;
  private flushing?: Promise<void>;
  private readonly periodicTimer?: ReturnType<typeof setInterval>;

  constructor(
    private readonly pusher: TranscriptPusher,
    maxBytes = DEFAULT_TRANSCRIPT_BUFFER_BYTES,
    private readonly logger: Pick<Console, "warn"> = console,
  ) {
    const configured = process.env.KEI_TRANSCRIPT_BUFFER_BYTES;
    if (configured !== undefined && /^\d+$/.test(configured))
      maxBytes = Number(configured);
    this.maxBytes = maxBytes;
    if (!pusher)
      throw new TypeError(
        "transcript recorder requires an authenticated runtime socket pusher",
      );
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 0)
      throw new RangeError("maxBytes must be a non-negative safe integer");
    if (maxBytes > 0) {
      registerForBeforeExit(this);
      this.periodicTimer = setInterval(() => {
        void this.flush_transcript().catch(() => undefined);
      }, TRANSCRIPT_FLUSH_INTERVAL_MS);
      if ("unref" in this.periodicTimer) this.periodicTimer.unref();
    }
  }

  wrap(trace: TranscriptTrace, backend: Backend): Backend {
    if (!backend)
      throw new TypeError("transcript recorder requires an inference backend");
    if (
      !validUUID(trace.trace_session_id) ||
      !validUUID(trace.agent_run_id) ||
      (trace.parent_agent_run_id && !validUUID(trace.parent_agent_run_id))
    )
      throw new TypeError(
        "transcript recorder requires canonical ADR-054 UUID trace IDs",
      );
    if ((trace.linkage === "sdk") !== Boolean(trace.parent_agent_run_id))
      throw new TypeError("SDK linkage must match parent_agent_run_id");
    return new RecordingBackend(this, trace, backend);
  }

  private drop(reason: string, count = 1): void {
    this.overflow += count;
    this.overflowReasons[reason] = (this.overflowReasons[reason] ?? 0) + count;
  }

  record(
    trace: TranscriptTrace,
    seq: number,
    role: string,
    kind: string,
    native: Record<string, unknown>,
    toolName = "",
    toolUseId = "",
  ): void {
    if (this.maxBytes === 0 || this.closed || this.closing) return;
    let size: number;
    let raw: Buffer;
    try {
      const record: Record<string, unknown> = {
        v: 1,
        trace,
        source_id: `sdk:${trace.agent_run_id}`,
        record_seq: seq,
        observed_at: null,
        harness_kind: "sdk",
        role,
        kind,
        ...(toolName ? { tool_name: toolName } : {}),
        ...(toolUseId ? { tool_use_id: toolUseId } : {}),
        native: safe(native),
      };
      const encoded = JSON.stringify(record);
      raw = Buffer.from(encoded, "utf8");
      size = raw.byteLength;
    } catch {
      this.drop("encoding_error");
      return;
    }
    if (size > this.maxBytes) {
      this.drop("record_too_large");
      return;
    }
    while (this.used + size > this.maxBytes && this.queue.length) {
      this.used -= this.queue.shift()!.size;
      this.drop("buffer_overflow");
    }
    if (this.used + size > this.maxBytes) {
      this.drop("buffer_overflow");
      return;
    }
    this.queue.push({ runId: trace.agent_run_id, raw, size });
    this.used += size;
    if (!this.runIdSet.has(trace.agent_run_id)) {
      this.runIdSet.add(trace.agent_run_id);
      this.runIds.push(trace.agent_run_id);
    }
  }

  get overflowCount(): number {
    return this.overflow;
  }
  get overflowCounts(): Readonly<Record<string, number>> {
    return { ...this.overflowReasons };
  }
  get bufferedBytes(): number {
    return this.used;
  }

  flush_transcript(timeoutMs?: number): Promise<void> {
    if (!this.flushing)
      this.flushing = this.flushOnce().finally(() => {
        this.flushing = undefined;
      });
    if (timeoutMs === undefined) return this.flushing;
    const task = this.flushing;
    return new Promise<void>((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new Error("transcript flush deadline exceeded")),
        Math.max(0, timeoutMs),
      );
      task.then(
        () => {
          clearTimeout(timer);
          resolve();
        },
        (error: unknown) => {
          clearTimeout(timer);
          reject(error);
        },
      );
    });
  }

  private async flushOnce(): Promise<void> {
    const send = async (): Promise<void> => {
      while (this.queue.length) {
        const runId = this.queue[0].runId;
        const batch: Record<string, unknown>[] = [];
        let bytes = 0;
        let requestBytes =
          Buffer.byteLength(
            JSON.stringify({ agent_run_id: runId, records: [] }),
            "utf8",
          ) - 2;
        for (const entry of this.queue) {
          const separator = batch.length > 0 ? 1 : 0;
          if (
            entry.runId !== runId ||
            requestBytes + separator + entry.size > MAX_TRANSCRIPT_REQUEST_BYTES
          )
            break;
          batch.push(
            JSON.parse(entry.raw.toString("utf8")) as Record<string, unknown>,
          );
          bytes += entry.size;
          requestBytes += separator + entry.size;
        }
        if (!batch.length) {
          this.used -= this.queue.shift()!.size;
          this.drop("request_too_large");
          continue;
        }
        const reserved = this.queue.splice(0, batch.length);
        this.inFlight += reserved.length;
        try {
          await this.pusher.pushTranscriptRecords(runId, batch);
        } catch (error) {
          const status =
            typeof error === "object" && error !== null && "status" in error
              ? Number((error as { status: unknown }).status)
              : 0;
          const code =
            typeof error === "object" && error !== null && "code" in error
              ? String((error as { code: unknown }).code)
              : "";
          const permanentConflictCodes = new Set([
            "transcript_capture_disabled",
            "transcript_capture_epoch_stale",
            "transcript_session_closed",
          ]);
          const permanent =
            status === 400 ||
            status === 413 ||
            (status === 409 && permanentConflictCodes.has(code));
          if (this.closed) return;
          if (permanent) {
            this.inFlight -= reserved.length;
            this.used -= bytes;
            this.drop("permanent_rejection", reserved.length);
            continue;
          }
          this.inFlight -= reserved.length;
          this.queue.unshift(...reserved);
          if (!this.warned) {
            this.warned = true;
            this.logger.warn(
              "transcript capture off: no Kei runtime reachable; call flush_transcript() to send later",
            );
          }
          throw error;
        }
        if (this.closed) return;
        this.inFlight -= reserved.length;
        this.used -= bytes;
        this.warned = false;
      }
    };
    await send();
  }

  /** Flush records and send one final close-only request per captured run. */
  async close(timeoutMs = 5000): Promise<void> {
    if (this.closed) return;
    this.closing = true;
    const deadline = Date.now() + Math.max(0, timeoutMs);
    if (this.periodicTimer) clearInterval(this.periodicTimer);
    await this.flush_transcript(Math.max(0, deadline - Date.now()));
    for (const runId of this.runIds) {
      if (this.closedRunIds.has(runId)) continue;
      const remaining = Math.max(0, deadline - Date.now());
      await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(
          () => reject(new Error("transcript close deadline exceeded")),
          remaining,
        );
        this.pusher.closeTranscriptSession(runId).then(
          () => {
            clearTimeout(timer);
            resolve();
          },
          (error: unknown) => {
            clearTimeout(timer);
            if (isPermanentTranscriptError(error)) resolve();
            else reject(error);
          },
        );
      });
      this.closedRunIds.add(runId);
    }
    this.closed = true;
    activeRecorders.delete(this);
  }
}

/** Detect same-length context rewrites without retaining the message graph. */
function messagesFingerprint(messages: Message[]): string {
  const projection = messages.map((message) => ({
    role: message.role,
    content: message.content,
    tool_call_id: message.tool_call_id,
    tool_calls: message.tool_calls?.map((call) => ({
      id: call.id,
      name: call.name,
      arguments: call.arguments,
    })),
  }));
  let encoded: string;
  try {
    encoded = JSON.stringify(projection);
  } catch {
    encoded = JSON.stringify(
      messages.map((message) => [
        message.role,
        message.content,
        message.tool_call_id,
      ]),
    );
  }
  return createHash("sha256").update(encoded).digest("hex");
}

const activeRecorders = new Set<TranscriptRecorder>();
let beforeExitRegistered = false;

function registerForBeforeExit(recorder: TranscriptRecorder): void {
  activeRecorders.add(recorder);
  if (beforeExitRegistered) return;
  beforeExitRegistered = true;
  process.once("beforeExit", () => {
    for (const active of [...activeRecorders])
      void active.close(5000).catch(() => undefined);
  });
}

class RecordingBackend implements Backend {
  constructor(
    private readonly recorder: TranscriptRecorder,
    private readonly trace: TranscriptTrace,
    private readonly backend: Backend,
  ) {}
  private seq = 0;
  private seen = 0;
  private fingerprint = "";
  private hasFingerprint = false;
  complete(messages: Message[], tools?: ToolDefinition[]): Response {
    const previousSeen = this.seen;
    const changed =
      this.hasFingerprint &&
      this.fingerprint !== messagesFingerprint(messages.slice(0, previousSeen));
    const start = messages.length < previousSeen || changed ? 0 : previousSeen;
    this.seen = messages.length;
    this.fingerprint = messagesFingerprint(messages);
    this.hasFingerprint = true;
    for (const message of messages.slice(start)) {
      if (message.tool_calls?.length) {
        for (const call of message.tool_calls)
          this.recorder.record(
            this.trace,
            ++this.seq,
            "agent",
            "tool_call",
            {
              text: message.content,
              arguments: call.arguments,
            },
            call.name,
            call.id,
          );
        continue;
      }
      const [role, kind] = roleKind(message.role);
      this.recorder.record(
        this.trace,
        ++this.seq,
        role,
        kind,
        {
          text: message.content,
          tool_call_id: message.tool_call_id,
        },
        "",
        message.tool_call_id,
      );
    }
    const response = this.backend.complete(messages, tools);
    if (response.reasoning) {
      this.recorder.record(this.trace, ++this.seq, "reasoning", "message", {
        text: response.reasoning,
      });
    }
    if (response.tool_calls?.length) {
      for (const call of response.tool_calls)
        this.recorder.record(
          this.trace,
          ++this.seq,
          "agent",
          "tool_call",
          {
            text: response.content,
            arguments: call.arguments,
          },
          call.name,
          call.id,
        );
    } else {
      this.recorder.record(this.trace, ++this.seq, "agent", "message", {
        text: response.content,
      });
    }
    return response;
  }
  supportsNativeToolCalling(): boolean {
    return this.backend.supportsNativeToolCalling();
  }
  modelName(): string {
    return this.backend.modelName();
  }
  contextWindowSize(): number {
    return this.backend.contextWindowSize();
  }
}
