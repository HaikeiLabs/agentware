import { appendFileSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { parseManifestV4 } from "../src/toolspec/index.js";

const root = resolve(process.cwd(), "../fixtures/toolspec/manifest-v4");
const index = JSON.parse(readFileSync(resolve(root, "index.json"), "utf8")) as {
  valid: Array<{ name: string; input: string }>;
  invalid: Array<{ name: string; input: string }>;
};
function record(section: string, name: string): void {
  if (process.env.AGENTWARE_CONFORMANCE_LOG) {
    appendFileSync(
      process.env.AGENTWARE_CONFORMANCE_LOG,
      `${JSON.stringify({ language: "typescript", fixture: "toolspec/manifest-v4/index.json", section, case: name })}\n`,
    );
  }
}
describe("kei.tool-manifest/v4 shared fixtures", () => {
  test.each(index.valid)("$name preserves tools", ({ name, input }) => {
    const raw = readFileSync(resolve(root, input), "utf8");
    expect(parseManifestV4(raw)).toEqual(JSON.parse(raw).tools);
    record("valid", name);
  });
  test.each(index.invalid)("$name rejects", ({ name, input }) => {
    expect(() =>
      parseManifestV4(readFileSync(resolve(root, input), "utf8")),
    ).toThrow();
    record("invalid", name);
  });
});
