import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { ToolRegistry, BaseTool, Result } from "../src/tools/index.js";
import type { KeiToolRegistration } from "../src/tools/index.js";
import { lintKeiToolManifest } from "../src/tools/lint.js";

const fixtures = resolve(process.cwd(), "../fixtures");
const read = (path: string) => readFileSync(resolve(fixtures, path), "utf8");
const V4 = () => JSON.parse(read("kei/tool-manifest.v4.json"));
const issuePlan = () =>
  JSON.parse(read("toolspec/manifest-v4/valid/connector-plan.json")).tools[0].plan;

class ExampleTool extends BaseTool {
  constructor(name: string, description = "Example tool") {
    super(name, description);
  }
  execute(): Result {
    return new Result(true);
  }
}

function connector(overrides: Record<string, unknown> = {}): KeiToolRegistration {
  return {
    service: "github",
    source: "github",
    operation_class: "read",
    route: { connector_binding: { agent_id: "agent-1", connector_id: "binding-1" } },
    required_capabilities: ["issue.read"],
    resource_types: [{ type: "issue", parent_type: "repository" }],
    plan: issuePlan(),
    ...overrides,
  } as KeiToolRegistration;
}
function harness(overrides: Record<string, unknown> = {}): KeiToolRegistration {
  return {
    service: "codex",
    source: "codex",
    operation_class: "write",
    route: { harness_executor: { executor: "codex", registration: "codex.shell" } },
    ...overrides,
  } as KeiToolRegistration;
}
function exportOne(name: string, registration: KeiToolRegistration) {
  const registry = new ToolRegistry();
  registry.register(new ExampleTool(name), registration);
  return registry.exportKeiToolManifest();
}

describe("registry v4 export", () => {
  it("matches the shared v4 fixture", () => {
    const registry = new ToolRegistry();
    registry.register(
      new ExampleTool("github.get_issue", "Fetch an issue from a GitHub repository"),
      connector({
        route: {
          connector_binding: {
            agent_id: "11111111-1111-4111-8111-111111111111",
            connector_id: "22222222-2222-4222-8222-222222222222",
          },
        },
      }),
    );
    registry.register(new ExampleTool("codex.shell", "Run a local harness action"), harness());
    expect(registry.exportKeiToolManifest()).toEqual(V4());
  });

  it("exports an empty registry", () => {
    expect(new ToolRegistry().exportKeiToolManifest()).toEqual({
      schema: "kei.tool-manifest/v4",
      sync_mode: "replace",
      tools: [],
    });
  });

  it("excludes tools without a registration", () => {
    const registry = new ToolRegistry();
    registry.register(new ExampleTool("local_echo"));
    expect(registry.exportKeiToolManifest().tools).toEqual([]);
  });

  it("exports the connector route of a tool that also has a local execute", () => {
    const registry = new ToolRegistry();
    registry.register(new ExampleTool("local_echo"), harness());
    registry.register(new ExampleTool("github.get_issue"), connector());
    expect(typeof registry.get("github.get_issue")?.execute).toBe("function");
    const [issue, echo] = registry.exportKeiToolManifest().tools;
    expect(issue.route).toEqual({
      connector_binding: { agent_id: "agent-1", connector_id: "binding-1" },
    });
    expect(issue.plan).toEqual(issuePlan());
    expect(echo).not.toHaveProperty("required_capabilities");
    expect(echo).not.toHaveProperty("resource_types");
    expect(echo).not.toHaveProperty("plan");
  });

  it("sorts capabilities and resource types so the export passes the linter", () => {
    const plan = issuePlan();
    plan.operations.push({
      id: "list",
      capability: "issue.create",
      provider_resource_template: "issues",
      provider_input: {},
    });
    const manifest = exportOne(
      "github.issue",
      connector({
        required_capabilities: ["issue.read", "issue.create"],
        resource_types: [
          { type: "issue", parent_type: "repository" },
          { type: "Repository" },
          { type: "issue" },
        ],
        plan,
      }),
    );
    expect(manifest.tools[0].required_capabilities).toEqual(["issue.create", "issue.read"]);
    expect(manifest.tools[0].resource_types).toEqual([
      { type: "Repository" },
      { type: "issue" },
      { type: "issue", parent_type: "repository" },
    ]);
    expect(lintKeiToolManifest(JSON.stringify(manifest))).toEqual([]);
  });

  it("rejects the removed v3 export version instead of silently returning v4", () => {
    const registry = new ToolRegistry();
    expect(() => registry.exportKeiToolManifest(3 as 4)).toThrow("only manifest v4 is supported");
  });

  it.each([
    ["connector_id only", { connector_id: "binding-1" }],
    ["agent_id only", { agent_id: "agent-1" }],
    ["non-string agent_id", { agent_id: 7, connector_id: "binding-1" }],
  ])("rejects a connector binding with %s", (_name, binding) => {
    expect(() =>
      exportOne("github.get_issue", connector({ route: { connector_binding: binding } })),
    ).toThrow(
      'tool "github.get_issue": connector route requires binding and non-empty capabilities',
    );
  });

  it.each([
    ["service", "service"],
    ["source", "source"],
  ])("rejects an empty %s", (_name, field) => {
    expect(() => exportOne("local_echo", harness({ [field]: "" }))).toThrow(
      'tool "local_echo": registration requires non-empty service and source',
    );
  });

  it.each([
    ["no executor", { route: { harness_executor: { registration: "codex.shell" } } }],
    ["required_capabilities", { required_capabilities: [] }],
    ["resource_types", { resource_types: [] }],
  ])("rejects a harness registration with %s", (_name, overrides) => {
    expect(() => exportOne("codex.shell", harness(overrides))).toThrow(
      'tool "codex.shell": harness route requires identity and omits connector-only fields',
    );
  });

  it("rejects a connector tool without a plan", () => {
    expect(() => exportOne("github.get_issue", connector({ plan: undefined }))).toThrow(
      /tool "github.get_issue": plan is required.*\/plan/,
    );
  });

  it("rejects a plan on a harness tool", () => {
    expect(() => exportOne("codex.shell", harness({ plan: issuePlan() }))).toThrow(
      /tool "codex.shell": .*harness_executor.*\/plan/,
    );
  });

  it.each([
    ["connector", connector({ operations: ["github.issues.get"] })],
    ["harness", harness({ operations: [] })],
  ])("refuses the pre-v4 operations list on a %s tool", (_name, registration) => {
    expect(() => exportOne("github.get_issue", registration)).toThrow(
      'tool "github.get_issue": operations is not a v4 field: declare them in the connector plan',
    );
  });
});

describe("tool manifest linter", () => {
  const lint = (document: unknown) => lintKeiToolManifest(JSON.stringify(document));

  it.each(["kei/tool-manifest.v4.json", "kei/tool-manifest.v3.json"])("accepts %s", (path) => {
    expect(lintKeiToolManifest(read(path))).toEqual([]);
  });

  it("accepts what the registry exports", () => {
    expect(lint(exportOne("github.get_issue", connector()))).toEqual([]);
  });

  it("reports a connector tool without a plan", () => {
    const manifest = V4();
    delete manifest.tools[1].plan;
    expect(lint(manifest)).toEqual([expect.stringMatching(/^tools\[1\] plan is required/)]);
  });

  it.each([
    ["plan", {}],
    ["required_capabilities", ["issue.read"]],
    ["resource_types", [{ type: "issue" }]],
  ])("reports %s on a harness tool", (field, value) => {
    const manifest = V4();
    manifest.tools[0][field] = value;
    const errors = lint(manifest);
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatch(/^tools\[0\] /);
    expect(errors[0]).toContain(`/${field}`);
  });

  it("reports undeclared capabilities, resource types and approval fields", () => {
    const manifest = V4();
    Object.assign(manifest.tools[1], {
      required_capabilities: ["admin.raw_sql"],
      resource_types: [{ type: "repo:org/*" }],
      allow: true,
    });
    const errors = lint(manifest).join("\n");
    expect(errors).toContain('capability "admin.raw_sql" is not declared');
    expect(errors).toContain("invalid resource type");
    expect(errors).toContain("contains allow");
  });

  it("reports a duplicate name once and a bad sync_mode", () => {
    const manifest = V4();
    manifest.tools = [manifest.tools[0], manifest.tools[0]];
    expect(lint(manifest)).toEqual(["duplicate tool name: codex.shell"]);
    expect(lint({ ...V4(), sync_mode: "bogus" })).toEqual([
      "sync_mode must be replace or merge at /sync_mode",
    ]);
  });

  it("rejects every invalid shared v4 fixture", () => {
    const { invalid } = JSON.parse(read("toolspec/manifest-v4/index.json"));
    for (const { input } of invalid)
      expect([input, lintKeiToolManifest(read(`toolspec/manifest-v4/${input}`)).length]).not.toEqual(
        [input, 0],
      );
  });

  it.each(['{"schema":"unsupported","tools":[]}', "null", "[]"])(
    "rejects the unsupported document %s",
    (raw) => {
      expect(lintKeiToolManifest(raw)).toEqual([
        "schema must be kei.tool-manifest/v4 or the deprecated kei.tool-manifest/v3",
      ]);
    },
  );
});
