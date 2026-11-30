import { ModelRuntime } from "@earendil-works/pi-coding-agent";
import type { AssignedModelConfig, LocalKeiRuntimeConnection } from "./local-runtime.js";
import type { ModelProfileResolver, ResolvedModelProfile } from "./runtime.js";

export const RUNTIME_ASSIGNED_DEFAULT = "runtime-assigned-default";
const PROVIDER_ID = "kei-runtime-assigned";
const PROTOTYPE_CONTEXT_WINDOW = 8_192;
const PROTOTYPE_MAX_TOKENS = 1_024;

/**
 * Resolve Pi's one allowed logical profile from the local runtime and call the
 * assigned provider directly. The credential stays in this ModelRuntime's
 * in-memory provider configuration; no auth file or model catalog is used.
 */
export function createLocalModelProfileResolver(
  runtime: Pick<LocalKeiRuntimeConnection, "getAssignedModelConfig">,
): ModelProfileResolver {
  return {
    async resolve(profileId: string): Promise<ResolvedModelProfile> {
      if (profileId !== RUNTIME_ASSIGNED_DEFAULT) {
        throw new Error("agent definition must use the runtime-assigned default model");
      }

      const assigned = await runtime.getAssignedModelConfig();
      return createResolvedProfile(assigned);
    },
  };
}

async function createResolvedProfile(
  assigned: AssignedModelConfig,
): Promise<ResolvedModelProfile> {
  const modelRuntime = await ModelRuntime.create({
    credentials: ephemeralCredentialStore(),
    modelsPath: null,
    allowModelNetwork: false,
    refreshOnCreate: false,
  });

  modelRuntime.registerProvider(PROVIDER_ID, {
    name: "Kei runtime-assigned provider",
    api: "openai-completions",
    baseUrl: assigned.endpoint,
    apiKey: assigned.credential,
    models: [{
      id: assigned.model,
      name: assigned.model,
      api: "openai-completions",
      input: ["text"],
      reasoning: false,
      contextWindow: PROTOTYPE_CONTEXT_WINDOW,
      maxTokens: PROTOTYPE_MAX_TOKENS,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    }],
  });

  const model = modelRuntime.getModel(PROVIDER_ID, assigned.model);
  if (!model) throw new Error("Pi did not register the assigned model");
  return { model, modelRuntime };
}

function ephemeralCredentialStore(): NonNullable<
  NonNullable<Parameters<typeof ModelRuntime.create>[0]>["credentials"]
> {
  return {
    async read() {
      return undefined;
    },
    async list() {
      return [];
    },
    async modify() {
      throw new Error("Pi credential persistence is disabled for this runtime");
    },
    async delete() {},
  };
}
