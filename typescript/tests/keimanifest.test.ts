import { ToolRegistry, BaseTool, Result } from "../src/tools/index.js";
import { lintKeiToolManifest } from "../src/tools/lint.js";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

class ExampleTool extends BaseTool {
  constructor(name: string) { super(name, "Example tool"); }
  execute(): Result { return new Result(true); }
}
const plan = {
  args_schema: { type: "object", properties: {}, additionalProperties: false },
  context_schema: { type: "object", properties: {}, additionalProperties: false },
  operations: [{ id: "read", capability: "issue.read", provider_resource_template: "issues", provider_input: {} }],
};
describe("Kei tool manifest", () => {
  it("exports registered tools in v4 with connector plans and excludes unregistered tools", () => {
    const registry = new ToolRegistry();
    registry.register(new ExampleTool("local.echo"), { service: "local", source: "local", operation_class: "read", route: { harness_executor: { executor: "host", registration: "echo" } } });
    registry.register(new ExampleTool("github.issue"), { service: "github", source: "github", operation_class: "read", route: { connector_binding: { agent_id: "agent", connector_id: "connector" } }, required_capabilities: ["issue.read"], plan });
    registry.register(new ExampleTool("unregistered"));
    const manifest = registry.exportKeiToolManifest();
    expect(manifest.schema).toBe("kei.tool-manifest/v4");
    expect(manifest.sync_mode).toBe("replace");
    expect(manifest.tools.map((tool) => tool.name)).toEqual(["github.issue", "local.echo"]);
    expect(manifest.tools[0].plan).toEqual(plan);
  });
  it("requires a plan on connector routes", () => {
    const registry = new ToolRegistry();
    registry.register(new ExampleTool("github.issue"), { service: "github", source: "github", operation_class: "read", route: { connector_binding: { agent_id: "agent", connector_id: "connector" } }, required_capabilities: ["issue.read"] });
    expect(() => registry.exportKeiToolManifest()).toThrow();
  });
  it("exports empty registries", () => {
    expect(new ToolRegistry().exportKeiToolManifest()).toEqual({ schema: "kei.tool-manifest/v4", sync_mode: "replace", tools: [] });
  });
  it("continues to lint the shared legacy v3 fixture", () => {
    expect(lintKeiToolManifest(readFileSync(resolve(process.cwd(), "../fixtures/kei/tool-manifest.v3.json"), "utf8"))).toEqual([]);
  });
});
