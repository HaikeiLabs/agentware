import { jest } from "@jest/globals";
import { resolve } from "node:path";

const fixtures = resolve(process.cwd(), "../fixtures");
const argv = process.argv;

async function runCli(path: string): Promise<{ output: unknown; exitCode: unknown }> {
  const log = jest.spyOn(console, "log").mockImplementation(() => undefined);
  process.argv = ["node", "agentware-lint-tools", path];
  try {
    jest.resetModules();
    await import("../src/tools/lint-cli.js");
    return { output: JSON.parse(String(log.mock.calls[0][0])), exitCode: process.exitCode };
  } finally {
    process.argv = argv;
    process.exitCode = undefined;
    log.mockRestore();
  }
}

describe("agentware-lint-tools", () => {
  it("accepts the shared v4 manifest", async () => {
    expect(await runCli(resolve(fixtures, "kei/tool-manifest.v4.json"))).toEqual({
      output: { valid: true, errors: [] },
      exitCode: undefined,
    });
  });

  it("fails on a connector tool whose plan is null", async () => {
    const path = resolve(fixtures, "toolspec/manifest-v4/invalid/connector-without-plan.json");
    const { output, exitCode } = await runCli(path);
    expect(output).toMatchObject({
      valid: false,
      errors: expect.arrayContaining([expect.stringMatching(/^tools\[0\] .* at \/plan$/)]),
    });
    expect(exitCode).toBe(1);
  });
});
