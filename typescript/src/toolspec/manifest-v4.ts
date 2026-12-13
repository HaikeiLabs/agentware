import { readFileSync } from "node:fs";
import { ManifestV3Error, type ManifestV3ErrorCode } from "./manifest-v3.js";
import {
  serializeToolSpec,
  type ToolSpec,
  type ToolManifestV3Entry,
} from "./index.js";

export const MANIFEST_SCHEMA_V4 = "kei.tool-manifest/v4" as const;
/**
 * What a registration does to tools that are already registered but absent from
 * the manifest: `replace` removes them, `merge` keeps them.
 */
export type SyncMode = "replace" | "merge";
export interface ToolManifestV4Entry extends ToolManifestV3Entry {
  plan?: Record<string, unknown>;
}
export interface ToolManifestV4 {
  schema: typeof MANIFEST_SCHEMA_V4;
  sync_mode?: SyncMode;
  tools: ToolManifestV4Entry[];
}

/** Serialize registration metadata as a v4 document. Errors name the tool. */
export function serializeToolSpecsV4(
  specs: readonly ToolSpec[],
  syncMode: SyncMode = "replace",
): ToolManifestV4 {
  if (!isSyncMode(syncMode))
    throw new Error("sync_mode must be replace or merge");
  const names = new Set<string>();
  const tools = specs.map((spec, index) => {
    try {
      if ((spec as { operations?: unknown }).operations !== undefined)
        throw new Error(
          "operations is not a v4 field: declare them in the connector plan",
        );
      const entry: ToolManifestV4Entry = {
        ...serializeToolSpec(spec),
        ...(spec.plan === undefined ? {} : { plan: spec.plan }),
      };
      validateToolV4(entry, "", names);
      return entry;
    } catch (error) {
      const tool = spec.name
        ? `tool ${JSON.stringify(spec.name)}`
        : `tools[${index}]`;
      throw new Error(`${tool}: ${(error as Error).message}`, { cause: error });
    }
  });
  const document: ToolManifestV4 = {
    schema: MANIFEST_SCHEMA_V4,
    sync_mode: syncMode,
    tools,
  };
  validateDocumentV4(document);
  return document;
}
export const serializeManifestV4 = serializeToolSpecsV4;

/** Load and validate a v4 tool manifest from a file. */
export function loadManifestV4(path: string): ToolManifestV4Entry[] {
  return parseManifestV4(readFileSync(path));
}

/**
 * Parse a v4 manifest. Invalid metadata throws a `ManifestV3Error` whose `path`
 * is the JSON pointer of the offending field, e.g. `/tools/0/plan`.
 */
export function parseManifestV4(
  data: string | Uint8Array,
): ToolManifestV4Entry[] {
  let document: unknown;
  try {
    document = JSON.parse(
      typeof data === "string" ? data : new TextDecoder().decode(data),
    );
  } catch {
    throw new ManifestV3Error("invalid_json", "manifest is not valid JSON");
  }
  const tools = validateDocumentV4(document);
  const names = new Set<string>();
  tools.forEach((tool, i) => validateToolV4(tool, `/tools/${i}`, names));
  return tools as ToolManifestV4Entry[];
}

/** @internal Check everything but the tool entries, which are returned. */
export function validateDocumentV4(document: unknown): unknown[] {
  const root = object(document, "");
  fields(root, ["schema", "sync_mode", "tools"], "");
  if (root.schema !== MANIFEST_SCHEMA_V4)
    fail(
      "unsupported_schema",
      `schema must be ${MANIFEST_SCHEMA_V4}`,
      "/schema",
    );
  if (root.sync_mode !== undefined && !isSyncMode(root.sync_mode))
    fail("invalid_type", "sync_mode must be replace or merge", "/sync_mode");
  if (root.tools === undefined)
    fail("missing_field", "tools is required", "/tools");
  if (!Array.isArray(root.tools))
    fail("invalid_type", "tools must be an array", "/tools");
  if (root.tools.length > 256)
    fail("invalid_type", "a manifest holds at most 256 tools", "/tools");
  return root.tools;
}

/** @internal Check one tool entry; `path` is its JSON pointer. */
export function validateToolV4(
  entry: unknown,
  path: string,
  names: Set<string>,
): void {
  const tool = object(entry, path);
  fields(
    tool,
    [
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
    ],
    path,
  );
  const name = str(tool, "name", path);
  if (name.length > 128 || !/^[a-z0-9_]+(\.[a-z0-9_]+)*$/.test(name))
    fail(
      "invalid_type",
      "name must be dot-separated lowercase segments of at most 128 characters",
      `${path}/name`,
    );
  if (names.has(name))
    fail("duplicate_tool_name", "tool name is duplicated", `${path}/name`);
  names.add(name);
  if (!/^[a-z][a-z0-9_]{0,63}$/.test(str(tool, "source", path)))
    fail(
      "invalid_type",
      "source must be a lowercase identifier of at most 64 characters",
      `${path}/source`,
    );
  const service = str(tool, "service", path);
  if ([...service].length > 64 || /\s/.test(service))
    fail(
      "invalid_type",
      "service must be at most 64 characters without whitespace",
      `${path}/service`,
    );
  if (
    typeof tool.description !== "string" ||
    [...tool.description].length > 1024
  )
    fail(
      "invalid_type",
      "description must be a string of at most 1024 characters",
      `${path}/description`,
    );
  if (tool.operation_class !== "read" && tool.operation_class !== "write")
    fail(
      "invalid_operation_class",
      "operation_class must be read or write",
      `${path}/operation_class`,
    );
  if (tool.enabled !== undefined && typeof tool.enabled !== "boolean")
    fail("invalid_type", "enabled must be a boolean", `${path}/enabled`);
  validateRoute(tool, path);
}

type Obj = Record<string, unknown>;

function isSyncMode(value: unknown): value is SyncMode {
  return value === "replace" || value === "merge";
}
function fail(code: ManifestV3ErrorCode, message: string, path: string): never {
  throw new ManifestV3Error(code, message, path);
}
function fieldName(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}
function object(value: unknown, path: string): Obj {
  if (value === undefined)
    fail("missing_field", `${fieldName(path)} is required`, path);
  if (typeof value !== "object" || value === null || Array.isArray(value))
    fail("invalid_type", "value must be an object", path);
  return value as Obj;
}
function fields(value: Obj, allowed: string[], path: string): void {
  for (const key of Object.keys(value))
    if (!allowed.includes(key))
      fail("unknown_field", "unknown field", `${path}/${key}`);
}
function str(parent: Obj, key: string, path: string): string {
  const value = parent[key];
  if (value === undefined)
    fail("missing_field", `${key} is required`, `${path}/${key}`);
  if (typeof value !== "string" || !value.trim())
    fail("invalid_type", `${key} must be a non-empty string`, `${path}/${key}`);
  return value;
}

function validateRoute(tool: Obj, path: string): void {
  const route = object(tool.route, `${path}/route`);
  fields(route, ["harness_executor", "connector_binding"], `${path}/route`);
  if (Object.keys(route).length !== 1)
    fail(
      "invalid_route",
      "route must contain exactly one kind",
      `${path}/route`,
    );
  if (Object.hasOwn(route, "harness_executor")) {
    const at = `${path}/route/harness_executor`;
    const harness = object(route.harness_executor, at);
    fields(harness, ["executor", "registration"], at);
    str(harness, "executor", at);
    str(harness, "registration", at);
    for (const key of ["plan", "required_capabilities", "resource_types"])
      if (Object.hasOwn(tool, key))
        fail(
          "invalid_route",
          `a harness_executor route must not carry ${key}`,
          `${path}/${key}`,
        );
    return;
  }
  const at = `${path}/route/connector_binding`;
  const binding = object(route.connector_binding, at);
  fields(binding, ["agent_id", "connector_id"], at);
  str(binding, "agent_id", at);
  str(binding, "connector_id", at);
  if (tool.plan === undefined)
    fail(
      "missing_field",
      "plan is required on a connector_binding route",
      `${path}/plan`,
    );
  validatePlan(tool, path);
}

function validatePlan(tool: Obj, path: string): void {
  const caps = capabilities(
    tool.required_capabilities,
    `${path}/required_capabilities`,
  );
  const at = `${path}/plan`;
  const plan = object(tool.plan, at);
  fields(plan, ["args_schema", "context_schema", "operations"], at);
  const args = objectSchema(plan.args_schema, `${at}/args_schema`);
  const context = objectSchema(plan.context_schema, `${at}/context_schema`);
  if (
    !Array.isArray(plan.operations) ||
    plan.operations.length < 1 ||
    plan.operations.length > 32
  )
    fail(
      "invalid_type",
      "plan requires between 1 and 32 operations",
      `${at}/operations`,
    );
  const resources = resourceTypes(tool, path);
  const ids = new Set<string>();
  const used = new Set<string>();
  let hasResource = false;
  plan.operations.forEach((value: unknown, i: number) => {
    const opPath = `${at}/operations/${i}`;
    const op = object(value, opPath);
    fields(
      op,
      [
        "id",
        "capability",
        "resource",
        "provider_resource_template",
        "provider_input",
      ],
      opPath,
    );
    const id = str(op, "id", opPath);
    if (ids.has(id))
      fail("duplicate_tool_name", "operation id is duplicated", `${opPath}/id`);
    ids.add(id);
    const capability = str(op, "capability", opPath);
    if (!caps.includes(capability))
      fail(
        "invalid_type",
        "operation capability is not in required_capabilities",
        `${opPath}/capability`,
      );
    used.add(capability);
    const template = str(op, "provider_resource_template", opPath);
    if (!Object.hasOwn(op, "provider_input"))
      fail(
        "missing_field",
        "provider_input is required",
        `${opPath}/provider_input`,
      );
    bounded(op.provider_input, `${opPath}/provider_input`);
    const templatePath = `${opPath}/provider_resource_template`;
    if (op.resource === undefined) {
      if (/[{}]/.test(template))
        fail(
          "invalid_type",
          "a template without a resource must not contain braces",
          templatePath,
        );
      return;
    }
    hasResource = true;
    validateResource(op.resource, `${opPath}/resource`, args, context, {
      declared: resources,
      template,
      templatePath,
    });
  });
  if (used.size !== caps.length)
    fail(
      "invalid_type",
      "every required capability must be used by a plan operation",
      `${path}/required_capabilities`,
    );
  if (!hasResource && resources.length)
    fail(
      "invalid_type",
      "resource_types is declared but no operation has a resource",
      `${path}/resource_types`,
    );
}

function validateResource(
  value: unknown,
  path: string,
  args: Obj,
  context: Obj,
  expected: { declared: Obj[]; template: string; templatePath: string },
): void {
  const resource = object(value, path);
  fields(resource, ["type", "id", "parent"], path);
  const type = str(resource, "type", path);
  if (resource.id !== undefined)
    reference(resource.id, `${path}/id`, args, context);
  let parentType: string | undefined;
  if (resource.parent !== undefined) {
    const parent = object(resource.parent, `${path}/parent`);
    fields(parent, ["type", "id"], `${path}/parent`);
    parentType = str(parent, "type", `${path}/parent`);
    reference(parent.id, `${path}/parent/id`, args, context);
  }
  if (
    !expected.declared.some(
      (entry) => entry.type === type && entry.parent_type === parentType,
    )
  )
    fail("invalid_type", "resource is not declared in resource_types", path);
  const { template, templatePath } = expected;
  if (
    template.includes("{resource.id}") !== (resource.id !== undefined) ||
    template.includes("{parent.id}") !== (parentType !== undefined)
  )
    fail(
      "invalid_type",
      "template placeholders do not match the resource",
      templatePath,
    );
  if (/[{}]/.test(template.replace(/\{resource\.id\}|\{parent\.id\}/g, "")))
    fail("invalid_type", "template has stray braces", templatePath);
}

function capabilities(value: unknown, path: string): string[] {
  if (!Array.isArray(value) || !value.length)
    fail(
      "invalid_route",
      "a connector_binding route requires non-empty required_capabilities",
      path,
    );
  value.forEach((item: unknown, i: number) => {
    if (typeof item !== "string" || !item.trim())
      fail(
        "invalid_type",
        "capability must be a non-empty string",
        `${path}/${i}`,
      );
    if (value.indexOf(item) !== i)
      fail("invalid_type", "capability is duplicated", `${path}/${i}`);
  });
  return value as string[];
}

function resourceTypes(tool: Obj, path: string): Obj[] {
  const value = tool.resource_types;
  if (value === undefined) return [];
  if (!Array.isArray(value))
    fail(
      "invalid_type",
      "resource_types must be an array",
      `${path}/resource_types`,
    );
  return value.map((item: unknown, i: number) => {
    const at = `${path}/resource_types/${i}`;
    const entry = object(item, at);
    fields(entry, ["type", "parent_type"], at);
    str(entry, "type", at);
    if (entry.parent_type !== undefined) str(entry, "parent_type", at);
    return entry;
  });
}

function objectSchema(value: unknown, path: string): Obj {
  const root = object(value, path);
  if (root.type !== "object")
    fail("invalid_type", "a plan schema must be an object", `${path}/type`);
  schema(root, path, 0);
  return root;
}

/** The bounded JSON-Schema subset a plan may use: closed objects, sized arrays. */
function schema(value: unknown, path: string, depth: number): void {
  if (depth > 16) fail("invalid_type", "schema is nested too deeply", path);
  const s = object(value, path);
  if (s.type === "object") {
    if (s.additionalProperties !== false)
      fail(
        "invalid_type",
        "schema must be closed with additionalProperties: false",
        `${path}/additionalProperties`,
      );
    const properties =
      s.properties === undefined
        ? {}
        : object(s.properties, `${path}/properties`);
    if (Object.keys(properties).length > 64)
      fail(
        "invalid_type",
        "schema has more than 64 properties",
        `${path}/properties`,
      );
    for (const [key, child] of Object.entries(properties))
      schema(child, `${path}/properties/${key}`, depth + 1);
  } else if (s.type === "array") {
    const max = s.maxItems;
    if (
      typeof max !== "number" ||
      !Number.isInteger(max) ||
      max < 0 ||
      max > 256
    )
      fail(
        "invalid_type",
        "maxItems must be an integer from 0 to 256",
        `${path}/maxItems`,
      );
    schema(s.items, `${path}/items`, depth + 1);
  } else if (
    typeof s.type !== "string" ||
    !["string", "number", "integer", "boolean", "null"].includes(s.type)
  )
    fail("invalid_type", "schema type is not supported", `${path}/type`);
}

function bounded(
  value: unknown,
  path: string,
  depth = 0,
  count = { n: 0 },
): void {
  if (++count.n > 256 || depth > 16)
    fail("invalid_type", "provider_input exceeds its bounds", path);
  if (typeof value === "object" && value !== null)
    for (const child of Object.values(value))
      bounded(child, path, depth + 1, count);
}

/** A resource id must resolve to a property of the plan's own schemas. */
function reference(
  value: unknown,
  path: string,
  args: Obj,
  context: Obj,
): void {
  const ref = object(value, path);
  fields(ref, ["from", "pointer", "field", "type"], path);
  let source: Obj;
  let key: string | undefined;
  if (ref.from === "args") {
    source = args;
    key = str(ref, "pointer", path).match(/^\/([^/]+)$/)?.[1];
  } else if (ref.from === "context") {
    source = context;
    key = str(ref, "field", path);
    if (!Array.isArray(source.required) || !source.required.includes(key))
      fail(
        "invalid_type",
        "a context reference must name a required property",
        `${path}/field`,
      );
  } else {
    fail("invalid_type", "from must be args or context", `${path}/from`);
  }
  const properties = (source.properties ?? {}) as Obj;
  if (key === undefined || !Object.hasOwn(properties, key))
    fail("invalid_type", "reference does not name a schema property", path);
  if ((properties[key] as Obj).type !== ref.type)
    fail(
      "invalid_type",
      "reference type does not match the schema property",
      `${path}/type`,
    );
}
