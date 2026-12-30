import { jest } from "@jest/globals";
import {
  TranscriptRecorder,
  type TranscriptTrace,
} from "../src/middleware/transcript.js";
import type { Backend } from "../src/llm/backend.js";
import type { Response } from "../src/llm/response.js";

const trace: TranscriptTrace = {
  trace_session_id: "0193f6a2-7c1e-7b3a-9d2e-4f8a1c2b3d4e",
  agent_run_id: "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f70",
  linkage: "none",
};
const response: Response = {
  content: "done",
  reasoning: "hidden",
  tool_calls: [
    { id: "c", name: "lookup", arguments: { token: "secret-value" } },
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
  const pusher = { pushTranscriptRecords: jest.fn(async () => undefined) };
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
  expect(recorder.overflowCount).toBeGreaterThan(0);
  expect(recorder.overflowCounts.buffer_overflow).toBeGreaterThan(0);
});

test("cumulative histories record only new messages and retain monotonic per-run sequence", async () => {
  const pusher = { pushTranscriptRecords: jest.fn(async () => undefined) };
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
  expect(records.map((record) => record.record_seq)).toEqual([1, 2, 3, 4, 5]);
  expect(records.filter((record) => record.role === "human")).toHaveLength(2);
  expect(records.every((record) => record.harness_kind === "sdk")).toBe(true);
  expect(JSON.stringify(records)).not.toContain("reasoning");
});

test("permanent C10 request rejection drops only the rejected batch", async () => {
  let rejected = true;
  const pusher = {
    pushTranscriptRecords: jest.fn(async () => {
      if (rejected)
        throw Object.assign(new Error("bad request"), { status: 400 });
    }),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  recorder.wrap(trace, backend).complete([]);
  await recorder.flush_transcript();
  expect(recorder.bufferedBytes).toBe(0);
  expect(recorder.overflowCounts.permanent_rejection).toBe(1);
  rejected = false;
});

test("close respects deadline and accounts for buffered records", async () => {
  const pusher = {
    pushTranscriptRecords: jest.fn(() => new Promise<void>(() => undefined)),
  };
  const recorder = new TranscriptRecorder(pusher, 4096, { warn: jest.fn() });
  recorder.wrap(trace, backend).complete([]);
  await expect(recorder.close(10)).rejects.toThrow("deadline");
  expect(recorder.bufferedBytes).toBe(0);
  expect(recorder.overflowCount).toBeGreaterThan(0);
});
