import { appendFileSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import {
  ManifestV3Error,
  parseManifestV4,
  serializeManifestV3,
  serializeToolSpecs,
  serializeToolSpecsV4,
  type ToolSpec,
} from "../src/toolspec/index.js";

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

describe("v4 errors name the tool and the field", () => {
  const manifest = (file = "valid/connector-plan.json") =>
    JSON.parse(readFileSync(resolve(root, file), "utf8"));
  type Edit = (tool: any) => void;
  test.each<[string, Edit]>([
    ["/tools/0/name", (t) => { t.name = "Bad Name"; }],
    ["/tools/0/name", (t) => { delete t.name; }],
    ["/tools/0/source", (t) => { t.source = "Bad"; }],
    ["/tools/0/service", (t) => { t.service = "two words"; }],
    ["/tools/0/description", (t) => { delete t.description; }],
    ["/tools/0/operation_class", (t) => { t.operation_class = "admin"; }],
    ["/tools/0/enabled", (t) => { t.enabled = "yes"; }],
    ["/tools/0/surprise", (t) => { t.surprise = 1; }],
    ["/tools/0/route", (t) => { delete t.route; }],
    ["/tools/0/route", (t) => { t.route = {}; }],
    ["/tools/0/route/connector_binding/agent_id", (t) => { delete t.route.connector_binding.agent_id; }],
    ["/tools/0/required_capabilities", (t) => { delete t.required_capabilities; }],
    ["/tools/0/resource_types", (t) => { t.resource_types = null; }],
    ["/tools/0/resource_types/0/type", (t) => { delete t.resource_types[0].type; }],
    ["/tools/0/plan", (t) => { delete t.plan; }],
    ["/tools/0/plan/args_schema", (t) => { delete t.plan.args_schema; }],
    ["/tools/0/plan/args_schema/additionalProperties", (t) => { delete t.plan.args_schema.additionalProperties; }],
    ["/tools/0/plan/operations", (t) => { t.plan.operations = []; }],
    ["/tools/0/plan/operations/0/capability", (t) => { t.plan.operations[0].capability = "other"; }],
    ["/tools/0/plan/operations/0/provider_input", (t) => { delete t.plan.operations[0].provider_input; }],
    ["/tools/0/plan/operations/0/resource", (t) => { t.plan.operations[0].resource = null; }],
    ["/tools/0/plan/operations/0/resource/parent/id", (t) => { delete t.plan.operations[0].resource.parent.id; }],
    ["/tools/0/plan/operations/0/provider_resource_template", (t) => { t.plan.operations[0].provider_resource_template = "x"; }],
  ])("%s", (path, edit) => {
    const document = manifest();
    edit(document.tools[0]);
    let error: any;
    try {
      parseManifestV4(JSON.stringify(document));
    } catch (caught) {
      error = caught;
    }
    expect(error).toBeInstanceOf(ManifestV3Error);
    expect(error.path).toBe(path);
    expect(error.message).toMatch(new RegExp(` at ${path}$`));
  });

  test.each([
    ["not json", "{", "invalid_json", undefined],
    ["a wrong schema", '{"schema":"x","tools":[]}', "unsupported_schema", "/schema"],
    ["a bad sync_mode", '{"schema":"kei.tool-manifest/v4","sync_mode":null,"tools":[]}', "invalid_type", "/sync_mode"],
    ["missing tools", '{"schema":"kei.tool-manifest/v4"}', "missing_field", "/tools"],
    ["a non-object tool", '{"schema":"kei.tool-manifest/v4","tools":[1]}', "invalid_type", "/tools/0"],
  ])("document with %s", (_name, raw, code, path) => {
    expect(() => parseManifestV4(raw)).toThrow(expect.objectContaining({ code, path }));
  });

  test("the second tool is the one named for a duplicate", () => {
    const document = manifest("valid/minimal.json");
    document.tools.push(document.tools[0]);
    expect(() => parseManifestV4(JSON.stringify(document))).toThrow(
      expect.objectContaining({ code: "duplicate_tool_name", path: "/tools/1/name" }),
    );
  });
});

describe("v4 rules shared with the Python parser", () => {
  const withArg = (schema: unknown) => {
    const document = JSON.parse(readFileSync(resolve(root, "valid/connector-plan.json"), "utf8"));
    document.tools[0].plan.args_schema.properties.extra = schema;
    return () => parseManifestV4(JSON.stringify(document));
  };
  test.each([
    ["a list as type", { type: ["string"] }],
    ["null properties", { type: "object", additionalProperties: false, properties: null }],
    ["a fractional maxItems", { type: "array", maxItems: 1.5, items: { type: "string" } }],
    ["a boolean maxItems", { type: "array", maxItems: true, items: { type: "string" } }],
  ])("rejects %s", (_name, schema) => {
    expect(withArg(schema)).toThrow(/\/plan\/args_schema\/properties\/extra/);
  });
  test("a reference to an inherited property name is not found", () => {
    const document = JSON.parse(readFileSync(resolve(root, "valid/connector-plan.json"), "utf8"));
    const id = document.tools[0].plan.operations[0].resource.id;
    id.pointer = "/__proto__";
    delete id.type;
    expect(() => parseManifestV4(JSON.stringify(document))).toThrow(/resource\/id/);
  });
  test("description length counts characters, not UTF-16 units", () => {
    const document = JSON.parse(readFileSync(resolve(root, "valid/minimal.json"), "utf8"));
    document.tools[0].description = "\u{1F600}".repeat(1024);
    expect(() => parseManifestV4(JSON.stringify(document))).not.toThrow();
    document.tools[0].description += "x";
    expect(() => parseManifestV4(JSON.stringify(document))).toThrow(/description/);
  });
});

describe("serializeToolSpecs", () => {
  const harness: ToolSpec = {
    name: "local.echo",
    description: "Echo input",
    parameters: {},
    service: "local",
    source: "local",
    operation_class: "read",
    route: { harness_executor: { executor: "host", registration: "echo" } },
  };
  const connector = { ...harness, route: { connector_binding: { connector_id: "c" } }, required_capabilities: ["issue.read"] };
  test.each<[string, object, string]>([
    ["a missing service", { ...harness, service: undefined }, 'tool "local.echo": service is required'],
    ["a missing agent_id", connector, 'tool "local.echo": connector_binding agent_id and connector_id are required'],
    ["a missing executor", { ...harness, route: { harness_executor: { registration: "x" } } }, 'tool "local.echo": harness_executor executor and registration are required'],
    ["a missing name", { ...harness, name: undefined }, "tools[0]: name is required"],
    ["an invalid name", { ...harness, name: "Bad Name" }, 'tool "Bad Name": '],
    ["operations", { ...harness, operations: ["a.b.c"] }, 'tool "local.echo": operations is not a v4 field'],
  ])("names the tool for %s", (_name, spec, message) => {
    expect(() => serializeToolSpecs([spec as ToolSpec])).toThrow(message);
  });
  test("a duplicate name is refused", () => {
    expect(() => serializeToolSpecs([harness, harness])).toThrow(/tool "local.echo": .*duplicated/);
  });
  test("the v3 serializer reports a missing agent_id too", () => {
    expect(() => serializeManifestV3([connector as unknown as ToolSpec])).toThrow(
      "connector_binding agent_id and connector_id are required",
    );
  });
  test("sync_mode defaults to replace, takes merge and refuses anything else", () => {
    expect(serializeToolSpecs([harness]).sync_mode).toBe("replace");
    expect(serializeToolSpecs([harness], "merge").sync_mode).toBe("merge");
    expect(() => serializeToolSpecs([harness], "upsert" as "merge")).toThrow(
      "sync_mode must be replace or merge",
    );
  });
  test.each(index.valid)("$name loads again after serializing", ({ input }) => {
    const raw = readFileSync(resolve(root, input), "utf8");
    const specs = parseManifestV4(raw).map((tool) => ({ ...tool, parameters: {} }));
    const document = serializeToolSpecs(specs);
    expect(parseManifestV4(JSON.stringify(document))).toEqual(document.tools);
  });
});
