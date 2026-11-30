/** Declarative input only: no executable code, credentials, or permission grants. */
export interface AgentDefinition {
  id: string;
  version: string;
  instructions: string;
  modelProfileId: string;
  toolIds: string[];
}

export function validateAgentDefinition(definition: AgentDefinition): void {
  if (!definition.id.trim() || !definition.version.trim()) {
    throw new Error("agent id and version are required");
  }
  if (!definition.instructions.trim()) {
    throw new Error("agent instructions are required");
  }
  if (!definition.modelProfileId.trim()) {
    throw new Error("model profile id is required");
  }
  if (new Set(definition.toolIds).size !== definition.toolIds.length) {
    throw new Error("agent tool ids must be unique");
  }
}
