import type { AnyTool, KeiResourceType } from "./tool.js";
import {
  serializeToolSpecsV4,
  type ToolManifestV4,
} from "../toolspec/index.js";

export type KeiToolRoute =
  | { connector_binding: { agent_id: string; connector_id: string } }
  | { harness_executor: { executor: string; registration: string } };

/** Trusted metadata attached to the same registry entry used for dispatch. */
export interface KeiToolRegistration {
  service: string;
  source: string;
  operation_class: "read" | "write";
  route: KeiToolRoute;
  required_capabilities?: string[];
  resource_types?: KeiResourceType[];
  /** Bounded execution plan required for connector routes. */
  plan?: Record<string, unknown>;
}

export class ToolRegistry {
  private tools: Map<string, AnyTool> = new Map();
  private registrations: Map<string, KeiToolRegistration> = new Map();

  register(tool: AnyTool, registration?: KeiToolRegistration): void {
    this.tools.set(tool.name, tool);
    if (registration) this.registrations.set(tool.name, registration);
    else this.registrations.delete(tool.name);
  }

  /**
   * The registered `operation_class` for `name`, or `undefined` when the tool
   * has no Kei registration. Satisfies `KeiProxyToolRegistrations`, so a
   * registry can be passed to `KeiProxyEvaluator` as its trusted source.
   */
  registeredAction(name: string): string | undefined {
    return this.registrations.get(name)?.operation_class;
  }

  get(name: string): AnyTool | undefined {
    return this.tools.get(name);
  }

  all(): AnyTool[] {
    return Array.from(this.tools.values()).sort((a, b) =>
      a.name.localeCompare(b.name),
    );
  }

  names(): string[] {
    return Array.from(this.tools.keys()).sort();
  }

  schemas(): Record<string, Record<string, unknown>> {
    const schemas: Record<string, Record<string, unknown>> = {};
    for (const [name, tool] of this.tools) {
      if ("inputSchema" in tool) {
        schemas[name] = (
          tool as unknown as { inputSchema(): Record<string, unknown> }
        ).inputSchema();
      }
    }
    return schemas;
  }

  /**
   * Export registered tools as a v4 manifest with `sync_mode: "replace"`. A
   * registration that is not a valid v4 entry, such as a connector tool without
   * a `plan`, throws an error naming the tool.
   */
  exportKeiToolManifest(version: 4 = 4): ToolManifestV4 {
    if (version !== 4) throw new Error("only manifest v4 is supported");
    const specs = [...this.registrations.keys()].sort().map((name) => {
      const registration = this.registrations.get(name)!;
      validateRegistration(name, registration);
      const { required_capabilities, resource_types } = registration;
      return {
        ...registration,
        name,
        description: this.tools.get(name)!.description,
        parameters: {},
        required_capabilities:
          required_capabilities && [...required_capabilities].sort(),
        resource_types:
          resource_types && [...resource_types].sort(compareResourceTypes),
      };
    });
    return serializeToolSpecsV4(specs);
  }

  clear(): void {
    this.tools.clear();
    this.registrations.clear();
  }
}

/** Code-unit order, which is the order the manifest linter checks. */
function compareResourceTypes(a: KeiResourceType, b: KeiResourceType): number {
  const left = [a.type, a.parent_type ?? ""];
  const right = [b.type, b.parent_type ?? ""];
  const i = left[0] === right[0] ? 1 : 0;
  return left[i] < right[i] ? -1 : left[i] > right[i] ? 1 : 0;
}

function validateRegistration(name: string, value: KeiToolRegistration): void {
  const hasText = (text: unknown) =>
    typeof text === "string" && text.trim() !== "";
  const fail = (message: string): never => {
    throw new Error(`tool ${JSON.stringify(name)}: ${message}`);
  };
  if (!hasText(value.service) || !hasText(value.source))
    fail("registration requires non-empty service and source");
  if (!value.route) fail("route is required");
  if ("connector_binding" in value.route) {
    const binding = value.route.connector_binding;
    if (
      !hasText(binding?.agent_id) ||
      !hasText(binding?.connector_id) ||
      !value.required_capabilities?.length ||
      !value.required_capabilities.every(hasText)
    )
      fail("connector route requires binding and non-empty capabilities");
  } else if (
    !hasText(value.route.harness_executor?.executor) ||
    !hasText(value.route.harness_executor?.registration) ||
    value.required_capabilities !== undefined ||
    value.resource_types !== undefined
  ) {
    fail("harness route requires identity and omits connector-only fields");
  }
}
