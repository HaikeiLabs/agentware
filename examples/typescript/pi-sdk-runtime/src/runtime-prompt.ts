import { ToolRegistry } from "@haikeilabs/agentware";
import type { AgentDefinition } from "./agent-definition.js";
import { connectLocalKeiRuntime } from "./local-runtime.js";
import { createLocalModelProfileResolver, RUNTIME_ASSIGNED_DEFAULT } from "./model-profile.js";
import { createPiAgentSession } from "./runtime.js";

async function readPrompt(): Promise<string> {
  process.stdin.setEncoding("utf8");
  let prompt = "";
  for await (const chunk of process.stdin) {
    prompt += chunk;
    if (Buffer.byteLength(prompt, "utf8") > 64 * 1024) {
      throw new Error("prompt exceeds the 64 KiB smoke-test limit");
    }
  }
  if (!prompt.trim()) throw new Error("provide a prompt on stdin");
  return prompt;
}

async function main(): Promise<void> {
  let stage = "reading prompt";
  let disposeSession: (() => void) | undefined;
  try {
    const prompt = await readPrompt();
    stage = "connecting to local runtime";
    const runtime = await connectLocalKeiRuntime({ identitySource: "pi-sdk-runtime-smoke" });

    stage = "resolving assigned model config";
    const assigned = await runtime.getAssignedModelConfig();
    process.stderr.write(`Assigned model: ${assigned.model} (agent ${assigned.agentId}, profile ${assigned.profileId})\n`);
    const modelProfiles = createLocalModelProfileResolver({
      async getAssignedModelConfig() {
        return assigned;
      },
    });

    const registry = new ToolRegistry();
    const definition: AgentDefinition = {
      id: "pi-runtime-smoke",
      version: "1",
      instructions: "Answer the caller directly. This smoke test has no tools.",
      modelProfileId: RUNTIME_ASSIGNED_DEFAULT,
      toolIds: [],
    };
    stage = "creating Pi session";
    const handle = await createPiAgentSession({
      definition,
      registry,
      policy: runtime.createPolicyEvaluator(registry),
      caller: {
        trusted: false,
        user_id: "local-model-smoke",
        invoking_subject: "local-model-smoke",
        session_id: "local-model-smoke",
      },
      modelProfiles,
      cwd: process.cwd(),
      agentDir: process.cwd(),
    });
    disposeSession = () => handle.session.dispose();

    stage = "calling assigned provider";
    await handle.session.prompt(prompt, { expandPromptTemplates: false });
    const answer = handle.session.getLastAssistantText();
    if (!answer) throw new Error("model returned no assistant text");
    process.stdout.write(`${answer}\n`);
  } catch {
    process.stderr.write(`Pi local model smoke test failed during ${stage}. Check runtime readiness and provider configuration.\n`);
    process.exitCode = 1;
  } finally {
    disposeSession?.();
  }
}

await main();
