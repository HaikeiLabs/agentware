import type { KeiProxySocketAuthorizeClient } from "../kei/socketAuthorizeClient.js";
import { serializeToolSpecsV4, type SyncMode, type ToolSpec } from "./index.js";

export interface RegisterToolSpecsOptions {
  /**
   * `replace` (the default) removes registered tools that are not in `specs`;
   * `merge` keeps them.
   */
  syncMode?: SyncMode;
}

/** Serialize and register ToolSpecs with the local runtime socket. */
export async function registerToolSpecs(
  specs: readonly ToolSpec[],
  client: KeiProxySocketAuthorizeClient,
  options: RegisterToolSpecsOptions = {},
): Promise<Record<string, unknown>> {
  return client.registerToolManifest(
    serializeToolSpecsV4(specs, options.syncMode),
  );
}
