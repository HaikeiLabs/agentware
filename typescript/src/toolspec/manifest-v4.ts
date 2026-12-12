import { readFileSync } from "node:fs";
import {
  serializeToolSpec,
  type ToolSpec,
  type ToolManifestV3Entry,
} from "./index.js";

export const MANIFEST_SCHEMA_V4 = "kei.tool-manifest/v4" as const;
export type SyncMode = "replace" | "merge";
export interface ToolManifestV4Entry extends ToolManifestV3Entry {
  plan?: Record<string, unknown>;
}
export interface ToolManifestV4 {
  schema: typeof MANIFEST_SCHEMA_V4;
  sync_mode?: SyncMode;
  tools: ToolManifestV4Entry[];
}

/** Serialize registration metadata as a v4 document. */
export function serializeToolSpecsV4(
  specs: readonly ToolSpec[],
  syncMode: SyncMode = "replace",
): ToolManifestV4 {
  if (syncMode !== "replace" && syncMode !== "merge")
    throw new Error("invalid sync_mode");
  const document = {
    schema: MANIFEST_SCHEMA_V4,
    sync_mode: syncMode,
    tools: specs.map((spec) => ({
      ...serializeToolSpec(spec),
      ...(spec.plan === undefined ? {} : { plan: spec.plan }),
    })),
  };
  parseManifestV4(JSON.stringify(document));
  return document;
}
export const serializeManifestV4 = serializeToolSpecsV4;
export function loadManifestV4(path: string): ToolManifestV4Entry[] {
  return parseManifestV4(readFileSync(path));
}

type Obj = Record<string, unknown>;
function object(value: unknown): Obj {
  if (typeof value !== "object" || value === null || Array.isArray(value))
    throw new Error("expected object");
  return value as Obj;
}
function fields(value: Obj, allowed: string[]): void {
  if (Object.keys(value).some((key) => !allowed.includes(key)))
    throw new Error("unknown field");
}
function str(value: unknown): string {
  if (typeof value !== "string" || !value.trim())
    throw new Error("expected nonempty string");
  return value;
}
function strings(value: unknown): string[] {
  if (!Array.isArray(value) || !value.length)
    throw new Error("expected nonempty array");
  const result = value.map(str);
  if (new Set(result).size !== result.length)
    throw new Error("duplicate entry");
  return result;
}
function schema(value: unknown, depth = 0): void {
  if (depth > 16) throw new Error("schema too deep");
  const s = object(value);
  if (s.type === "object") {
    if (s.additionalProperties !== false)
      throw new Error("schema must be closed");
    const properties = object(s.properties ?? {});
    if (Object.keys(properties).length > 64)
      throw new Error("too many properties");
    for (const child of Object.values(properties)) schema(child, depth + 1);
  } else if (s.type === "array") {
    if (typeof s.maxItems !== "number" || s.maxItems > 256 || s.maxItems < 0)
      throw new Error("invalid maxItems");
    schema(s.items, depth + 1);
  } else if (
    !["string", "number", "integer", "boolean", "null"].includes(String(s.type))
  )
    throw new Error("invalid schema type");
}
function bounded(value: unknown, depth = 0, count = { n: 0 }): void {
  if (++count.n > 256 || depth > 16)
    throw new Error("provider input exceeds bounds");
  if (typeof value === "object" && value !== null)
    for (const child of Object.values(value)) bounded(child, depth + 1, count);
}
function reference(value: unknown, args: Obj, context: Obj): void {
  const ref = object(value);
  fields(ref, ["from", "pointer", "field", "type"]);
  const source =
    ref.from === "args" ? args : ref.from === "context" ? context : undefined;
  if (!source) throw new Error("invalid reference");
  const key =
    ref.from === "args"
      ? str(ref.pointer).match(/^\/([^/]+)$/)?.[1]
      : str(ref.field);
  if (
    !key ||
    (ref.from === "context" &&
      (!Array.isArray(source.required) || !source.required.includes(key)))
  )
    throw new Error("invalid reference path");
  if (object(object(source.properties)[key]).type !== ref.type)
    throw new Error("reference type mismatch");
}
function validatePlan(tool: Obj): void {
  const caps = strings(tool.required_capabilities);
  const plan = object(tool.plan);
  fields(plan, ["args_schema", "context_schema", "operations"]);
  schema(plan.args_schema);
  schema(plan.context_schema);
  const args = object(plan.args_schema),
    context = object(plan.context_schema);
  if (args.type !== "object" || context.type !== "object")
    throw new Error("plan schemas must be objects");
  if (
    !Array.isArray(plan.operations) ||
    plan.operations.length < 1 ||
    plan.operations.length > 32
  )
    throw new Error("invalid operations");
  const ids = new Set<string>(),
    used = new Set<string>();
  const resources =
    tool.resource_types === undefined
      ? []
      : Array.isArray(tool.resource_types)
        ? tool.resource_types
        : (() => {
            throw new Error("invalid resource types");
          })();
  const resourceEntries = resources.map((entry) => {
    const r = object(entry);
    fields(r, ["type", "parent_type"]);
    str(r.type);
    if (r.parent_type !== undefined) str(r.parent_type);
    return r;
  });
  let hasResource = false;
  for (const value of plan.operations) {
    const op = object(value);
    fields(op, [
      "id",
      "capability",
      "resource",
      "provider_resource_template",
      "provider_input",
    ]);
    const id = str(op.id),
      capability = str(op.capability),
      template = str(op.provider_resource_template);
    if (ids.has(id) || !caps.includes(capability))
      throw new Error("invalid operation");
    ids.add(id);
    used.add(capability);
    if (!Object.hasOwn(op, "provider_input"))
      throw new Error("provider_input is required");
    bounded(op.provider_input);
    if (op.resource === undefined) {
      if (/[{}]/.test(template)) throw new Error("invalid literal template");
      continue;
    }
    hasResource = true;
    const resource = object(op.resource);
    fields(resource, ["type", "id", "parent"]);
    const type = str(resource.type);
    if (resource.id !== undefined) reference(resource.id, args, context);
    let parentType: string | undefined;
    if (resource.parent !== undefined) {
      const parent = object(resource.parent);
      fields(parent, ["type", "id"]);
      parentType = str(parent.type);
      reference(parent.id, args, context);
    }
    if (
      !resourceEntries.some(
        (entry) => entry.type === type && entry.parent_type === parentType,
      )
    )
      throw new Error("undeclared resource");
    const placeholders: string[] = template.match(/\{[^}]*\}/g) ?? [];
    if (
      /[{}]/.test(template.replace(/\{resource\.id\}|\{parent\.id\}/g, "")) ||
      placeholders.some((x) => x !== "{resource.id}" && x !== "{parent.id}") ||
      placeholders.includes("{resource.id}") !== (resource.id !== undefined) ||
      placeholders.includes("{parent.id}") !== (parentType !== undefined)
    )
      throw new Error("invalid resource template");
  }
  if (used.size !== caps.length || (!hasResource && resources.length))
    throw new Error("inconsistent plan");
}
/** Parse a v4 manifest, rejecting invalid registration metadata. */
export function parseManifestV4(
  data: string | Uint8Array,
): ToolManifestV4Entry[] {
  const root = object(
    JSON.parse(
      typeof data === "string" ? data : new TextDecoder().decode(data),
    ),
  );
  fields(root, ["schema", "sync_mode", "tools"]);
  if (
    root.schema !== MANIFEST_SCHEMA_V4 ||
    (root.sync_mode !== undefined &&
      root.sync_mode !== "replace" &&
      root.sync_mode !== "merge") ||
    !Array.isArray(root.tools) ||
    root.tools.length > 256
  )
    throw new Error("invalid v4 manifest");
  const names = new Set<string>();
  for (const entry of root.tools) {
    const tool = object(entry);
    fields(tool, [
      "name",
      "source",
      "operation_class",
      "service",
      "description",
      "enabled",
      "route",
      "required_capabilities",
      "resource_types",
      "plan",
    ]);
    const name = str(tool.name),
      source = str(tool.source),
      service = str(tool.service);
    if (
      name.length > 128 ||
      !/^[a-z0-9_]+(\.[a-z0-9_]+)*$/.test(name) ||
      names.has(name) ||
      !/^[a-z][a-z0-9_]{0,63}$/.test(source) ||
      service.length > 64 ||
      /\s/.test(service) ||
      typeof tool.description !== "string" ||
      tool.description.length > 1024 ||
      (tool.operation_class !== "read" && tool.operation_class !== "write") ||
      (tool.enabled !== undefined && typeof tool.enabled !== "boolean")
    )
      throw new Error("invalid tool");
    names.add(name);
    const route = object(tool.route);
    fields(route, ["harness_executor", "connector_binding"]);
    if (Object.keys(route).length !== 1) throw new Error("invalid route");
    if (route.harness_executor !== undefined) {
      const harness = object(route.harness_executor);
      fields(harness, ["executor", "registration"]);
      str(harness.executor);
      str(harness.registration);
      if (
        "plan" in tool ||
        "required_capabilities" in tool ||
        "resource_types" in tool
      )
        throw new Error("invalid harness fields");
    } else {
      const binding = object(route.connector_binding);
      fields(binding, ["agent_id", "connector_id"]);
      str(binding.agent_id);
      str(binding.connector_id);
      validatePlan(tool);
    }
  }
  return root.tools as ToolManifestV4Entry[];
}
