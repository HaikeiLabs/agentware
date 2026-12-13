import { readFileSync } from "node:fs";
import {
  MANIFEST_SCHEMA_V4,
  validateDocumentV4,
  validateToolV4,
} from "../toolspec/manifest-v4.js";

type JsonObject = Record<string, unknown>;
const retired = new Set([
  "allow",
  "approval",
  "approval_id",
  "approval_required",
  "requires_approval",
]);
const identifier = /^[A-Za-z][A-Za-z0-9_.-]*$/;

/**
 * Lint a v4 tool manifest: the v4 parser's rules, plus sort order, declared
 * capabilities and retired fields. Deprecated v3 manifests are still linted,
 * without the v4 rules.
 */
export function lintKeiToolManifest(
  raw: string,
  capabilityFile = "fixtures/kei/connector-capabilities.v0.5.0.json",
): string[] {
  let manifest: JsonObject;
  try {
    manifest = JSON.parse(raw) as JsonObject;
  } catch {
    return ["invalid JSON"];
  }
  const isV4 = manifest?.schema === MANIFEST_SCHEMA_V4;
  if (!isV4 && manifest?.schema !== "kei.tool-manifest/v3")
    return [
      "schema must be kei.tool-manifest/v4 or the deprecated kei.tool-manifest/v3",
    ];
  if (!Array.isArray(manifest.tools)) return ["tools must be an array"];
  let capabilityData: string;
  try {
    capabilityData = readFileSync(capabilityFile, "utf8");
  } catch {
    capabilityData = readFileSync(`../${capabilityFile}`, "utf8");
  }
  const capabilities = JSON.parse(capabilityData) as Record<string, string[]>;
  const errors: string[] = [];
  const seen = new Set<string>();
  const names: string[] = [];
  if (isV4) {
    const error = violation(() => validateDocumentV4(manifest));
    if (error) errors.push(error);
  }
  manifest.tools.forEach((value, index) => {
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      errors.push(`tools[${index}] must be an object`);
      return;
    }
    const tool = value as JsonObject;
    const prefix = `tools[${index}]`;
    if (isV4) {
      // A fresh name set: duplicates across tools are reported below.
      const error = violation(() => validateToolV4(tool, "", new Set()));
      if (error) errors.push(`${prefix} ${error}`);
    }
    const name = typeof tool.name === "string" ? tool.name : "";
    names.push(name);
    if (seen.has(name)) errors.push(`duplicate tool name: ${name}`);
    seen.add(name);
    const source = typeof tool.source === "string" ? tool.source : "";
    if (!source) errors.push(`${prefix} is missing source`);
    const route = tool.route && typeof tool.route === "object" ? tool.route as JsonObject : {};
    const connector = route.connector_binding && typeof route.connector_binding === "object" ? route.connector_binding as JsonObject : undefined;
    const harness = route.harness_executor && typeof route.harness_executor === "object" ? route.harness_executor as JsonObject : undefined;
    if (!!connector === !!harness) errors.push(`${prefix} route must contain exactly one route kind`);
    if (connector && (!connector.agent_id || !connector.connector_id)) errors.push(`${prefix} connector_binding requires agent_id and connector_id`);
    if (harness && (!harness.executor || !harness.registration)) errors.push(`${prefix} harness_executor requires executor and registration`);
    if (connector && (
      !Array.isArray(tool.required_capabilities) ||
      tool.required_capabilities.length === 0
    ))
      errors.push(`${prefix} is missing required_capabilities`);
    else if (connector) {
      const caps = tool.required_capabilities as unknown[];
      if (caps.some((cap, i) => i > 0 && String(caps[i - 1]) > String(cap)))
        errors.push(`${prefix} required_capabilities are not sorted`);
      for (const cap of caps)
        if (
          typeof cap !== "string" ||
          !(capabilities[source] ?? []).includes(cap)
        )
          errors.push(
            `${prefix} capability ${JSON.stringify(cap)} is not declared for source ${JSON.stringify(source)}`,
          );
    }
    if (tool.resource_types === undefined || Array.isArray(tool.resource_types)) {
      const resources = (tool.resource_types ?? []) as unknown[];
      const keys = resources.map((value) =>
        value && typeof value === "object"
          ? `${(value as JsonObject).type ?? ""}\0${(value as JsonObject).parent_type ?? ""}`
          : "",
      );
      if (keys.some((key, i) => i > 0 && keys[i - 1] > key))
        errors.push(`${prefix} resource_types are not sorted`);
      for (const value of resources) {
        if (!value || typeof value !== "object" || Array.isArray(value)) {
          errors.push(`${prefix} resource type must be an object`);
          continue;
        }
        const resource = value as JsonObject;
        for (const key of ["type", "parent_type"] as const)
          if (
            resource[key] !== undefined &&
            (typeof resource[key] !== "string" ||
              !identifier.test(resource[key] as string))
          )
            errors.push(
              `${prefix} invalid resource type ${key}: ${JSON.stringify(resource[key])}`,
            );
        if (resource.type === undefined)
          errors.push(`${prefix} invalid resource type type: undefined`);
      }
    } else errors.push(`${prefix}.resource_types must be an array`);
    if (tool.operation_class !== "read" && tool.operation_class !== "write")
      errors.push(`${prefix} operation_class must be read or write`);
    if (containsRetired(tool))
      errors.push(`${prefix} contains allow or a retired approval field`);
  });
  if (names.some((name, index) => index > 0 && names[index - 1] > name))
    errors.push("tools are not sorted by name");
  return errors.sort();
}

/** The message of the first parser rule `check` breaks, if any. */
function violation(check: () => unknown): string | undefined {
  try {
    check();
    return undefined;
  } catch (error) {
    return (error as Error).message;
  }
}

function containsRetired(value: unknown): boolean {
  if (Array.isArray(value)) return value.some(containsRetired);
  if (value && typeof value === "object")
    return Object.entries(value).some(
      ([key, child]) =>
        retired.has(key.toLowerCase()) ||
        key.toLowerCase().includes("approval") ||
        containsRetired(child),
    );
  if (typeof value === "string") return value.toLowerCase() === "allow";
  return false;
}
