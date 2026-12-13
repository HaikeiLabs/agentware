/** A model tool plus the explicit metadata needed for runtime registration. */
export interface ToolSpec {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
  service?: string;
  source?: string;
  operation_class?: "read" | "write";
  route?: Route;
  required_capabilities?: string[];
  resource_types?: ResourceType[];
  enabled?: boolean;
  /** Bounded execution plan: required on a connector route in v4, refused on a harness route. */
  plan?: Record<string, unknown>;
}

export type Route =
  | { harness_executor: HarnessExecutor }
  | { connector_binding: ConnectorBinding };

export interface HarnessExecutor {
  executor: string;
  registration: string;
}
export interface ConnectorBinding {
  agent_id: string;
  connector_id: string;
}
export type ToolRoute = Route;

export interface ResourceType {
  type: string;
  parent_type?: string;
}
export type ToolResourceType = ResourceType;

/** @deprecated v3 is retained for parsing legacy manifests. */
export const MANIFEST_SCHEMA_V3 = "kei.tool-manifest/v3" as const;

export {
  ManifestV3Error,
  loadManifestV3,
  parseManifestV3,
} from "./manifest-v3.js";

/** @deprecated The legacy v3 document; use `ToolManifestV4`. */
export interface ToolManifestV3 {
  schema: "kei.tool-manifest/v3";
  tools: ToolManifestV3Entry[];
}

export interface ToolManifestV3Entry {
  name: string;
  service: string;
  source: string;
  operation_class: "read" | "write";
  route: ToolRoute;
  required_capabilities?: string[];
  resource_types?: ToolResourceType[];
  description: string;
  enabled: boolean;
}

/** @deprecated Serialize ToolSpecs as a legacy v3 manifest; use `serializeToolSpecs`. */
export function serializeManifestV3(
  specs: readonly ToolSpec[],
): ToolManifestV3 {
  return {
    schema: MANIFEST_SCHEMA_V3,
    tools: specs.map(serializeToolSpec),
  };
}

/** Validate and serialize one ToolSpec to a v3 wire entry. */
export function serializeToolSpec(spec: ToolSpec): ToolManifestV3Entry {
  if (!spec.name) throw new Error("name is required");
  if (!spec.description) throw new Error("description is required");
  if (!spec.service?.trim()) throw new Error("service is required");
  if (!spec.source?.trim()) throw new Error("source is required");
  if (!spec.operation_class) {
    throw new Error("operation_class is required");
  }
  if (spec.operation_class !== "read" && spec.operation_class !== "write") {
    throw new Error("operation_class must be read or write");
  }
  if (!spec.route) throw new Error("route is required");
  const routes = Object.keys(spec.route);
  if (
    routes.length !== 1 ||
    !["connector_binding", "harness_executor"].includes(routes[0])
  ) {
    throw new Error("route must contain exactly one route kind");
  }

  const base: ToolManifestV3Entry = {
    name: spec.name,
    service: spec.service,
    source: spec.source,
    operation_class: spec.operation_class,
    route: spec.route,
    description: spec.description,
    enabled: spec.enabled ?? true,
  };
  if ("connector_binding" in spec.route) {
    const binding = spec.route.connector_binding;
    if (!hasText(binding?.agent_id) || !hasText(binding?.connector_id)) {
      throw new Error(
        "connector_binding agent_id and connector_id are required",
      );
    }
    if (!spec.required_capabilities?.length) {
      throw new Error(
        "connector_binding required_capabilities must not be empty",
      );
    }
    base.required_capabilities = spec.required_capabilities;
    if (spec.resource_types?.length) base.resource_types = spec.resource_types;
  } else {
    const harness = spec.route.harness_executor;
    if (!hasText(harness?.executor) || !hasText(harness?.registration)) {
      throw new Error(
        "harness_executor executor and registration are required",
      );
    }
    if (spec.required_capabilities?.length || spec.resource_types?.length) {
      throw new Error(
        "harness_executor routes omit connector-only required_capabilities and resource_types",
      );
    }
  }
  return base;
}

/** Registration metadata can come from untyped callers, so check the type too. */
function hasText(value: unknown): boolean {
  return typeof value === "string" && value.trim() !== "";
}

/** Convert a ToolSpec to the existing LLM request ToolDefinition shape. */
export function toolSpecToToolDefinition(spec: ToolSpec): {
  name: string;
  description: string;
  input_schema: Record<string, unknown>;
} {
  return {
    name: spec.name,
    description: spec.description,
    input_schema: spec.parameters,
  };
}

export {
  registerToolSpecs,
  type RegisterToolSpecsOptions,
} from "./registrar.js";

export {
  MANIFEST_SCHEMA_V4,
  serializeToolSpecsV4,
  serializeToolSpecsV4 as serializeToolSpecs,
  serializeManifestV4,
  parseManifestV4,
  loadManifestV4,
} from "./manifest-v4.js";
export type {
  ToolManifestV4,
  ToolManifestV4Entry,
  SyncMode,
} from "./manifest-v4.js";
