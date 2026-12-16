import { readFileSync } from "node:fs";
import {
  FetchLikeResponse,
  OpenAIBackend,
  Role,
  parseToolArguments,
  repairToolArguments,
} from "../src/llm/index.js";

type Case = {
  name: string;
  arguments: string;
  finish_reason: string;
  expected: { arguments?: Record<string, unknown>; repaired?: boolean; error?: boolean };
};

const cases = JSON.parse(
  readFileSync("../fixtures/llm/tool-arguments/cases.json", "utf8")
) as Case[];

describe("shared tool-argument cases", () => {
  it.each(cases)("parses $name", ({ arguments: raw, finish_reason, expected }) => {
    const repaired = repairToolArguments(raw, finish_reason);
    const parsed = parseToolArguments(raw, 1 << 20, finish_reason);
    if (expected.error) {
      // TypeScript keeps a malformed call's text under _raw, as before.
      expect(parsed).toEqual({ _raw: raw });
      expect(repaired).toBeUndefined();
      return;
    }
    expect(parsed).toEqual(expected.arguments);
    expect(repaired !== undefined).toBe(expected.repaired);
    if (repaired !== undefined) {
      expect(JSON.parse(repaired)).toEqual(expected.arguments);
    }
  });

  it.each(cases)("backend applies finish_reason for $name", async ({ arguments: raw, finish_reason, expected }) => {
    const body = JSON.stringify({
      choices: [
        {
          message: {
            role: "assistant",
            content: null,
            tool_calls: [{ id: "call-1", type: "function", function: { name: "t", arguments: raw } }],
          },
          finish_reason,
        },
      ],
    });
    const fetchFn = async (): Promise<FetchLikeResponse> => ({ ok: true, status: 200, text: async () => body });
    const backend = new OpenAIBackend({ model: "fixture", fetchFn });
    const resp = await backend.complete([{ role: Role.USER, content: "go" }]);
    expect(resp.tool_calls[0].arguments).toEqual(expected.error ? { _raw: raw } : expected.arguments);
  });

  it("is strict without a finish reason", () => {
    expect(parseToolArguments('{"issue_number": 412', 100)).toEqual({ _raw: '{"issue_number": 412' });
  });

  it("never repairs arguments it truncated itself", () => {
    const raw = '{"text": "' + "x".repeat(100) + '"';
    expect(parseToolArguments(raw, 20, "tool_calls")).toEqual({ _raw: raw.slice(0, 20) });
  });
});
