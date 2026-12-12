import { appendFileSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { parseManifestV4, serializeToolSpecsV4 } from "../src/toolspec/index.js";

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

test("a connector operation accepts null provider input", () => {
  const manifest = JSON.parse(readFileSync(resolve(root, "valid/connector-plan.json"), "utf8"));
  manifest.tools[0].plan.operations[0].provider_input = null;
  expect(parseManifestV4(JSON.stringify(manifest))).toEqual(manifest.tools);
});

test("model parameters are omitted when serializing a v4 tool", () => {
  const manifest = serializeToolSpecsV4([{
    name: "local.echo",
    description: "Echo input",
    parameters: { type: "object", properties: { text: { type: "string" } } },
    service: "local",
    source: "local",
    operation_class: "read",
    route: { harness_executor: { executor: "host", registration: "echo" } },
  }]);
  expect(manifest.tools[0]).not.toHaveProperty("parameters");
});
