import {
  Action,
  AuditedToolClient,
  executeTool,
  keiProxyToolArgsDigest,
  ToolRegistry,
} from "@haikeilabs/agentware";
import type {
  AnyTool,
  AuditFilter,
  AuditRecord,
  Auditor,
  CallerContext,
  Decision,
  LocalPolicyEvaluator,
} from "@haikeilabs/agentware";
import {
  createAgentSession,
  DefaultResourceLoader,
  SessionManager,
  SettingsManager,
} from "@earendil-works/pi-coding-agent";
import type {
  CreateAgentSessionOptions,
  CreateAgentSessionResult,
  ModelRuntime,
  ToolDefinition,
} from "@earendil-works/pi-coding-agent";
import { Type, type TSchema } from "typebox";
import { validateAgentDefinition } from "./agent-definition.js";
import type { AgentDefinition } from "./agent-definition.js";

/** Host tool implementations carry a JSON Schema used to expose them to Pi. */
export type HostTool = AnyTool & {
  inputSchema(): Record<string, unknown>;
};

export interface ResolvedModelProfile {
  model: NonNullable<CreateAgentSessionOptions["model"]>;
  modelRuntime: ModelRuntime;
  thinkingLevel?: CreateAgentSessionOptions["thinkingLevel"];
}

export interface ModelProfileResolver {
  resolve(profileId: string): Promise<ResolvedModelProfile>;
}

/** Stores only argument digests and decision metadata in this process. */
export class DigestInMemoryAuditor implements Auditor {
  private readonly entries: AuditRecord[] = [];

  constructor(private readonly maxEntries = 1_000) {
    if (!Number.isInteger(maxEntries) || maxEntries < 1) {
      throw new Error("maxEntries must be a positive integer");
    }
  }

  record(record: AuditRecord): void {
    this.entries.push({
      ...record,
      args: { sha256: keiProxyToolArgsDigest(record.args) },
      decision: safeDecision(record.decision),
    });
    if (this.entries.length > this.maxEntries) this.entries.shift();
  }

  query(filter: AuditFilter = {}): AuditRecord[] {
    return this.entries.filter((entry) => {
      if (filter.session_id && entry.session_id !== filter.session_id) return false;
      if (filter.tool_name && entry.tool_name !== filter.tool_name) return false;
      if (filter.action && entry.decision.action !== filter.action) return false;
      if (filter.since && entry.timestamp < filter.since) return false;
      return true;
    }).slice(0, filter.limit ?? this.entries.length);
  }
}

export interface CreatePiAgentSessionInput {
  definition: AgentDefinition;
  registry: ToolRegistry;
  policy: LocalPolicyEvaluator;
  caller: CallerContext;
  modelProfiles: ModelProfileResolver;
  cwd: string;
  agentDir: string;
}

export interface PiAgentSessionHandle {
  session: CreateAgentSessionResult["session"];
  auditor: DigestInMemoryAuditor;
}

export async function createPiAgentSession(
  input: CreatePiAgentSessionInput,
): Promise<PiAgentSessionHandle> {
  validateAgentDefinition(input.definition);
  const { tools: customTools, auditor } = createPiToolAdapters({
    toolIds: input.definition.toolIds,
    registry: input.registry,
    policy: input.policy,
    caller: input.caller,
  });
  const resolvedModel = await input.modelProfiles.resolve(input.definition.modelProfileId);
  const settingsManager = SettingsManager.inMemory();
  const resourceLoader = new DefaultResourceLoader({
    cwd: input.cwd,
    agentDir: input.agentDir,
    settingsManager,
    noExtensions: true,
    noSkills: true,
    noPromptTemplates: true,
    noThemes: true,
    noContextFiles: true,
    systemPrompt: input.definition.instructions,
  });
  await resourceLoader.reload();

  const { session } = await createAgentSession({
    cwd: input.cwd,
    agentDir: input.agentDir,
    model: resolvedModel.model,
    modelRuntime: resolvedModel.modelRuntime,
    thinkingLevel: resolvedModel.thinkingLevel,
    settingsManager,
    resourceLoader,
    sessionManager: SessionManager.inMemory(input.cwd),
    noTools: "builtin",
    tools: input.definition.toolIds,
    customTools,
  });

  return { session, auditor };
}

export interface CreatePiToolAdaptersInput {
  toolIds: string[];
  registry: ToolRegistry;
  policy: LocalPolicyEvaluator;
  caller: CallerContext;
}

export function createPiToolAdapters(input: CreatePiToolAdaptersInput): {
  tools: ToolDefinition[];
  auditor: DigestInMemoryAuditor;
} {
  const tools = input.toolIds.map((id) => requireHostTool(input.registry, id));
  const auditor = new DigestInMemoryAuditor();
  const auditedTools = new AuditedToolClient(
    "pi-sdk-runtime",
    async (toolName, args) => {
      const tool = input.registry.get(toolName);
      if (!tool) return [null, false, "tool is not registered by the host"];
      try {
        const result = await executeTool(tool, args);
        return [
          result.toJSON(),
          result.success,
          result.success ? "" : result.error || "host tool reported failure",
        ];
      } catch {
        return [null, false, "host tool execution failed"];
      }
    },
    auditor,
  ).withPolicy(requireAuthenticatedCaller(input.policy));

  return {
    tools: tools.map((tool) => toPiTool(tool, auditedTools, input.caller)),
    auditor,
  };
}

function toPiTool(
  tool: HostTool,
  auditedTools: AuditedToolClient,
  caller: CallerContext,
): ToolDefinition {
  return {
    name: tool.name,
    label: tool.name,
    description: tool.description,
    parameters: Type.Unsafe(tool.inputSchema() as TSchema),
    async execute(_toolCallId, params) {
      const [output, succeeded, error] = await auditedTools.execute(
        tool.name,
        params as Record<string, unknown>,
        caller,
      );
      const response = succeeded ? JSON.stringify(output ?? null) : error;
      return {
        content: [{ type: "text", text: response }],
        details: { succeeded, output: succeeded ? output : undefined },
        isError: !succeeded,
      };
    },
  };
}

function requireHostTool(registry: ToolRegistry, id: string): HostTool {
  const tool = registry.get(id);
  if (!tool || !("inputSchema" in tool) || typeof tool.inputSchema !== "function") {
    throw new Error(`agent references an unregistered or non-schema host tool: ${id}`);
  }
  return tool as HostTool;
}

function requireAuthenticatedCaller(policy: LocalPolicyEvaluator): LocalPolicyEvaluator {
  return {
    async evaluate(toolName, args, caller) {
      if (caller.trusted !== true) {
        return deny("trusted caller context is required");
      }
      if (!caller.invoking_subject?.trim() && !caller.user_id?.trim()) {
        return deny("authenticated invoking subject is required");
      }
      if (!caller.session_id?.trim()) {
        return deny("authenticated session id is required");
      }
      const decision = await policy.evaluate(toolName, args, caller);
      return {
        action: decision.action,
        rule: decision.rule,
        reason: decision.action === Action.DENY ? "denied by policy" : "policy decision",
        ...(decision.reason_code ? { reason_code: decision.reason_code } : {}),
        ...(decision.action === Action.FILTER && decision.redacted_args
          ? { redacted_args: decision.redacted_args }
          : {}),
        timestamp: decision.timestamp,
      };
    },
  };
}

function deny(reason: string): Decision {
  return {
    action: Action.DENY,
    rule: "default",
    reason,
    timestamp: new Date(),
  };
}

function safeDecision(decision: Decision): Decision {
  // Enrollment/connect URLs, hints, free-form reasons, and filtered args are
  // deliberately excluded from local audit storage.
  return {
    action: decision.action,
    rule: decision.rule,
    reason: "decision recorded",
    ...(decision.reason_code ? { reason_code: decision.reason_code } : {}),
    timestamp: decision.timestamp,
  };
}
