import { jest } from "@jest/globals";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import {
  TRANSCRIPT_FLUSH_INTERVAL_MS,
  TranscriptRecorder,
  type TranscriptTrace,
} from "../src/middleware/transcript.js";
import type { Backend } from "../src/llm/backend.js";
import type { Response } from "../src/llm/response.js";
import { KeiProxySocketAuthorizeClient } from "../src/kei/socketAuthorizeClient.js";

const trace: TranscriptTrace = {
  trace_session_id: "0193f6a2-7c1e-7b3a-9d2e-4f8a1c2b3d4e",
  agent_run_id: "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f70",
  linkage: "none",
};
const response: Response = {
  content: "done",
  reasoning: "hidden",
  tool_calls: [
    { id: "call-1", name: "lookup", arguments: { token: "secret-value" } },
  ],
  finish_reason: "stop",
  usage_tokens: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
};
const backend: Backend = {
  complete: jest.fn(() => response),
  supportsNativeToolCalling: () => true,
  modelName: () => "test",
  contextWindowSize: () => 4096,
};

test("refuses missing or inconsistent ADR-054 identity", () => {
  const recorder = new TranscriptRecorder({
    pushTranscriptRecords: jest.fn(async () => undefined),
    closeTranscriptSession: jest.fn(async () => undefined),
  });
  expect(() =>
    recorder.wrap({ ...trace, trace_session_id: "unknown" }, backend),
  ).toThrow("canonical ADR-054");
  expect(() =>
    recorder.wrap(
      { ...trace, parent_agent_run_id: "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f70" },
      backend,
    ),
  ).toThrow("linkage must match");
});

test("records redacted messages, warns once offline, and recovers on flush", async () => {
  let offline = true;
  const pusher = {
    pushTranscriptRecords: jest.fn(async () => {
      if (offline) throw new Error("offline");
    }),
    closeTranscriptSession: jest.fn(async () => undefined),
  };
  const warn = jest.fn();
  const recorder = new TranscriptRecorder(pusher, 4096, { warn });
  recorder
    .wrap(trace, backend)
    .complete([{ role: "user" as const, content: "Bearer abcdefghijklmnop" }]);
  await expect(recorder.flush_transcript()).rejects.toThrow("offline");
  await expect(recorder.flush_transcript()).rejects.toThrow("offline");
  expect(warn).toHaveBeenCalledTimes(1);
  offline = false;
  await recorder.flush_transcript();
  expect(recorder.bufferedBytes).toBe(0);
  expect(pusher.pushTranscriptRecords).toHaveBeenCalledWith(
    trace.agent_run_id,
    expect.arrayContaining([
      expect.objectContaining({
        trace,
        native: expect.objectContaining({ text: "[REDACTED]" }),
      }),
    ]),
  );
});

test("100 concurrent session wrappers share a bounded buffer and count overflow", () => {
  const pusher = {
    pushTranscriptRecords: jest.fn(async () => undefined),
    closeTranscriptSession: jest.fn(async () => undefined),
  };
  const recorder = new TranscriptRecorder(pusher, 64 * 1024, {
    warn: jest.fn(),
  });
  const work = Array.from({ length: 100 }, (_, i) => {
    const runId = `0193f6a2-7c1f-7d10-8a11-2b3c4d5e${i.toString(16).padStart(4, "0")}`;
    const sessionTrace = { ...trace, agent_run_id: runId };
    const wrapped = recorder.wrap(sessionTrace, backend);
    for (let n = 0; n < 10; n++)
      wrapped.complete([{ role: "user" as const, content: "x".repeat(300) }]);
  });
  expect(work).toHaveLength(100);
  expect(recorder.bufferedBytes).toBeLessThanOrEqual(64 * 1024);
  const queued = (
    recorder as unknown as { queue: { raw: Buffer; size: number }[] }
  ).queue;
  expect(
    queued.every(
      (entry) =>
        Buffer.isBuffer(entry.raw) && entry.raw.byteLength === entry.size,
    ),
  ).toBe(true);
  expect(queued.reduce((total, entry) => total + entry.size, 0)).toBe(
    recorder.bufferedBytes,
  );
  expect(recorder.overflowCount).toBeGreaterThan(0);
  expect(recorder.overflowCounts.buffer_overflow).toBeGreaterThan(0);
});

test("cumulative histories record only new messages and retain monotonic per-run sequence", async () => {
  const pusher = {
    pushTranscriptRecords: jest.fn(async () => undefined),
    closeTranscriptSession: jest.fn(async () => undefined),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  const wrapped = recorder.wrap(trace, backend);
  wrapped.complete([{ role: "user", content: "first" }]);
  wrapped.complete([
    { role: "user", content: "first" },
    { role: "assistant", content: "done" },
    { role: "user", content: "second" },
  ]);
  await recorder.flush_transcript();
  const records = pusher.pushTranscriptRecords.mock.calls.flatMap(
    (call) => call[1],
  );
  expect(records.map((record) => record.record_seq)).toEqual([
    1, 2, 3, 4, 5, 6, 7,
  ]);
  expect(records.filter((record) => record.role === "human")).toHaveLength(2);
  expect(records.every((record) => record.harness_kind === "sdk")).toBe(true);
  expect(records.some((record) => record.role === "reasoning")).toBe(true);
  expect(JSON.stringify(records)).toContain("hidden");
  const toolRecord = records.at(-1)!;
  const golden = JSON.parse(
    readFileSync(
      resolve(
        process.cwd(),
        "../fixtures/kei/transcript-sdk-tool-call-v1.json",
      ),
      "utf8",
    ),
  ) as Record<string, unknown>;
  expect(
    Object.fromEntries(
      Object.keys(golden).map((key) => [key, toolRecord[key]]),
    ),
  ).toEqual(golden);
});

test("periodic flush runs without an explicit flush", async () => {
  jest.useFakeTimers();
  try {
    const pusher = {
      pushTranscriptRecords: jest.fn(async () => undefined),
      closeTranscriptSession: jest.fn(async () => undefined),
    };
    const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
    recorder.wrap(trace, backend).complete([]);
    await jest.advanceTimersByTimeAsync(TRANSCRIPT_FLUSH_INTERVAL_MS);
    expect(pusher.pushTranscriptRecords).toHaveBeenCalledTimes(1);
    await recorder.close(100);
  } finally {
    jest.useRealTimers();
  }
});

test("same-length compaction records the replacement snapshot", async () => {
  const pusher = {
    pushTranscriptRecords: jest.fn(async () => undefined),
    closeTranscriptSession: jest.fn(async () => undefined),
  };
  const recorder = new TranscriptRecorder(pusher, 8192, { warn: jest.fn() });
  const wrapped = recorder.wrap(trace, backend);
  wrapped.complete([
    { role: "user", content: "before" },
    { role: "assistant", content: "stable" },
  ]);
  wrapped.complete([
    { role: "user", content: "compacted summary" },
    { role: "assistant", content: "stable" },
  ]);
  await recorder.flush_transcript();
  const records = pusher.pushTranscriptRecords.mock.calls.flatMap(
    (call) => call[1],
  );
  expect(records).toHaveLength(8);
  expect(JSON.stringify(records[4])).toContain("compacted summary");
});

test.each([
  [400, "invalid_transcript_request"],
  [413, "transcript_request_too_large"],
  [409, "transcript_capture_disabled"],
  [409, "transcript_capture_epoch_stale"],
  [409, "transcript_session_closed"],
])(
  "C10 permanent HTTP %i (%s) rejects and drops the batch",
  async (status, code) => {
    const pusher = {
      pushTranscriptRecords: jest.fn(async () => {
        throw Object.assign(new Error("permanent C10 response"), {
          status,
          code,
        });
      }),
      closeTranscriptSession: jest.fn(async () => undefined),
    };
    const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
    recorder.wrap(trace, backend).complete([]);
    await recorder.flush_transcript();
    expect(recorder.bufferedBytes).toBe(0);
    expect(recorder.overflowCounts.permanent_rejection).toBe(2);
  },
);

test.each([
  [401, "invalid_runtime_token"],
  [503, "capture_unavailable"],
  [409, "other_conflict"],
])("C10 HTTP %i (%s) remains retryable", async (status, code) => {
  const pusher = {
    pushTranscriptRecords: jest.fn(async () => {
      throw Object.assign(new Error("runtime not ready"), { status, code });
    }),
    closeTranscriptSession: jest.fn(async () => undefined),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  recorder.wrap(trace, backend).complete([]);
  await expect(recorder.flush_transcript()).rejects.toThrow(
    "runtime not ready",
  );
  expect(recorder.bufferedBytes).toBeGreaterThan(0);
  await expect(recorder.close(10)).rejects.toThrow();
});

test("valid records after a typed C10 conflict still flush", async () => {
  const badRun = trace.agent_run_id;
  const goodRun = "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f71";
  const pushedRuns: string[] = [];
  const pusher = {
    pushTranscriptRecords: jest.fn(async (runId: string) => {
      pushedRuns.push(runId);
      if (runId === badRun)
        throw Object.assign(new Error("session closed"), {
          status: 409,
          code: "transcript_session_closed",
        });
    }),
    closeTranscriptSession: jest.fn(async () => undefined),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  recorder.record({ ...trace, agent_run_id: badRun }, 1, "agent", "message", {
    text: "closed",
  });
  recorder.record({ ...trace, agent_run_id: goodRun }, 1, "agent", "message", {
    text: "valid",
  });
  await recorder.flush_transcript();
  expect(pushedRuns).toEqual([badRun, goodRun]);
  expect(recorder.overflowCounts.permanent_rejection).toBe(1);
  expect(recorder.bufferedBytes).toBe(0);
});

test("socket client sends C10's exact close-only payload", async () => {
  const client = new KeiProxySocketAuthorizeClient({
    env: { KEI_RUNTIME_TOKEN: "runtime-secret" },
  });
  const send = jest
    .spyOn(
      client as unknown as { send: (...args: unknown[]) => Promise<unknown> },
      "send",
    )
    .mockResolvedValue({ status: 202, body: Buffer.alloc(0) });
  await client.closeTranscriptSession(trace.agent_run_id);
  expect(send).toHaveBeenCalledWith("POST", "/v1/transcript-records", {
    body: {
      agent_run_id: trace.agent_run_id,
      records: [],
      session_closed: true,
    },
  });
});

test("close flushes first, then sends close for every tracked run with an empty buffer", async () => {
  const secondRun = "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f71";
  const events: string[] = [];
  const pusher = {
    pushTranscriptRecords: jest.fn(async (runId: string) => {
      events.push(`push:${runId}`);
    }),
    closeTranscriptSession: jest.fn(async (runId: string) => {
      events.push(`close:${runId}`);
    }),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  recorder.record(trace, 1, "agent", "message", { text: "one" });
  recorder.record(
    { ...trace, agent_run_id: secondRun },
    1,
    "agent",
    "message",
    { text: "two" },
  );
  await recorder.flush_transcript();
  expect(recorder.bufferedBytes).toBe(0);
  expect(pusher.closeTranscriptSession).not.toHaveBeenCalled();
  await recorder.close(1000);
  expect(events).toEqual([
    `push:${trace.agent_run_id}`,
    `push:${secondRun}`,
    `close:${trace.agent_run_id}`,
    `close:${secondRun}`,
  ]);
  await recorder.close(1000);
  expect(pusher.closeTranscriptSession).toHaveBeenCalledTimes(2);
});

test("close flushes a nonempty buffer before sending the close signal", async () => {
  const events: string[] = [];
  const pusher = {
    pushTranscriptRecords: jest.fn(async (runId: string) => {
      events.push(`push:${runId}`);
    }),
    closeTranscriptSession: jest.fn(async (runId: string) => {
      events.push(`close:${runId}`);
    }),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  recorder.record(trace, 1, "agent", "message", { text: "pending" });
  await recorder.close(1000);
  expect(events).toEqual([
    `push:${trace.agent_run_id}`,
    `close:${trace.agent_run_id}`,
  ]);
});

test("close retries a transient final close request with an empty buffer", async () => {
  let attempts = 0;
  const pusher = {
    pushTranscriptRecords: jest.fn(async () => undefined),
    closeTranscriptSession: jest.fn(async () => {
      attempts++;
      if (attempts === 1)
        throw Object.assign(new Error("unavailable"), {
          status: 503,
          code: "transcript_capture_unavailable",
        });
    }),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  recorder.record(trace, 1, "agent", "message", { text: "already flushed" });
  await recorder.flush_transcript();
  expect(recorder.bufferedBytes).toBe(0);
  await expect(recorder.close(1000)).rejects.toThrow("unavailable");
  await recorder.close(1000);
  expect(attempts).toBe(2);
});

test("close respects deadline and preserves transiently buffered records", async () => {
  const pusher = {
    pushTranscriptRecords: jest.fn(() => new Promise<void>(() => undefined)),
    closeTranscriptSession: jest.fn(async () => undefined),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  recorder.wrap(trace, backend).complete([]);
  await expect(recorder.close(10)).rejects.toThrow("deadline");
  expect(recorder.bufferedBytes).toBeGreaterThan(0);
  expect(recorder.overflowCounts.shutdown_deadline ?? 0).toBe(0);
});
