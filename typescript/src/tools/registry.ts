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

  /** Export registered tools as a v4 manifest. */
  exportKeiToolManifest(): ToolManifestV4 {
    const specs = [...this.registrations.keys()].sort().map((name) => {
      const registration = this.registrations.get(name)!;
      const tool = this.tools.get(name)!;
      return {
        name,
        description: tool.description,
        parameters: {},
        ...registration,
      };
    });
    return serializeToolSpecsV4(specs);
  }

  clear(): void {
    this.tools.clear();
    this.registrations.clear();
  }
}
