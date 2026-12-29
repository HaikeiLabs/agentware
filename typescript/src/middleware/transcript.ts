import type { Backend } from "../llm/backend.js";
import type { Message, ToolDefinition } from "../llm/request.js";
import type { Response } from "../llm/response.js";

export const DEFAULT_TRANSCRIPT_BUFFER_BYTES = 8 * 1024 * 1024;
export const MAX_TRANSCRIPT_REQUEST_BYTES = 1024 * 1024;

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
}

interface Entry {
  runId: string;
  record: Record<string, unknown>;
  size: number;
}
const secretPatterns = [
  /\bAKIA[0-9A-Z]{16}\b/gi,
  /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi,
  /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g,
  /(api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*[^\s,;]+/gi,
];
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
      if (key.toLowerCase().includes("metadata")) continue;
      out[key] = secretKeys.some((part) => key.toLowerCase().includes(part))
        ? "[REDACTED]"
        : safe(item);
    }
    return out;
  }
  return value;
}

function validUUID(value: string): boolean {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(
    value,
  );
}

/** A byte-bounded process recorder shared by session-specific backend wrappers. */
export class TranscriptRecorder {
  private readonly queue: Entry[] = [];
  private used = 0;
  private overflow = 0;
  private readonly overflowReasons: Record<string, number> = {};
  private readonly seq = new Map<string, number>();
  private warned = false;
  private closed = false;
  private closing = false;
  private flushing?: Promise<void>;

  constructor(
    private readonly pusher: TranscriptPusher,
    private readonly maxBytes = DEFAULT_TRANSCRIPT_BUFFER_BYTES,
    private readonly logger: Pick<Console, "warn"> = console,
  ) {
    if (!pusher)
      throw new TypeError(
        "transcript recorder requires an authenticated runtime socket pusher",
      );
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 0)
      throw new RangeError("maxBytes must be a non-negative safe integer");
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
    role: string,
    native: Record<string, unknown>,
  ): void {
    if (this.maxBytes === 0 || this.closed || this.closing) return;
    const seq = (this.seq.get(trace.agent_run_id) ?? 0) + 1;
    this.seq.set(trace.agent_run_id, seq);
    const record: Record<string, unknown> = {
      v: 1,
      trace,
      source_id: `sdk:${trace.agent_run_id}`,
      record_seq: seq,
      observed_at: null,
      harness_kind: "custom",
      role,
      kind: "message",
      native: safe(native),
    };
    let size: number;
    try {
      size = Buffer.byteLength(JSON.stringify(record), "utf8") + 1;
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
    this.queue.push({ runId: trace.agent_run_id, record, size });
    this.used += size;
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
        for (const entry of this.queue) {
          if (
            entry.runId !== runId ||
            bytes + entry.size > MAX_TRANSCRIPT_REQUEST_BYTES - 256
          )
            break;
          batch.push(entry.record);
          bytes += entry.size;
        }
        if (!batch.length) {
          this.used -= this.queue.shift()!.size;
          this.drop("request_too_large");
          continue;
        }
        try {
          await this.pusher.pushTranscriptRecords(runId, batch);
        } catch (error) {
          if (!this.warned) {
            this.warned = true;
            this.logger.warn(
              "transcript capture off: no Kei runtime reachable; call flush_transcript() to send later",
            );
          }
          throw error;
        }
        if (this.closed) return;
        for (let i = 0; i < batch.length; i++) {
          const sent = this.queue.shift();
          if (!sent) break;
          this.used -= sent.size;
        }
        this.warned = false;
      }
    };
    await send();
  }

  async close(timeoutMs = 5000): Promise<void> {
    this.closing = true;
    let failure: unknown;
    try {
      await this.flush_transcript(timeoutMs);
    } catch (error) {
      failure = error;
    }
    this.closed = true;
    if (this.queue.length) {
      this.drop(
        failure !== undefined ? "shutdown_deadline" : "shutdown_unflushed",
        this.queue.length,
      );
      this.queue.length = 0;
      this.used = 0;
    }
    if (failure !== undefined) throw failure;
  }
}

class RecordingBackend implements Backend {
  constructor(
    private readonly recorder: TranscriptRecorder,
    private readonly trace: TranscriptTrace,
    private readonly backend: Backend,
  ) {}
  complete(messages: Message[], tools?: ToolDefinition[]): Response {
    for (const message of messages)
      this.recorder.record(this.trace, message.role, {
        text: message.content,
        tool_call_id: message.tool_call_id,
        tool_calls: message.tool_calls,
      });
    const response = this.backend.complete(messages, tools);
    this.recorder.record(this.trace, "assistant", {
      text: response.content,
      tool_calls: response.tool_calls,
      reasoning: response.reasoning,
    });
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
