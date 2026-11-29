import { Result, ToolRegistry } from "@haikeilabs/agentware";
import {
  createReadTool,
  createWriteTool,
} from "@earendil-works/pi-coding-agent";
import type { ReadToolInput, WriteToolInput } from "@earendil-works/pi-coding-agent";
import { homedir } from "node:os";
import { resolve } from "node:path";
import type { AgentDefinition } from "./agent-definition.js";
import type { HostTool } from "./runtime.js";

export const FILESYSTEM_READ_TOOL_ID = "filesystem.read";
export const FILESYSTEM_WRITE_TOOL_ID = "filesystem.write";

/**
 * Reuse Pi's file operations while exposing them only through the host registry
 * and Agentware's authorize/audit path. Paths are made absolute before policy
 * evaluation and the same value is passed to Pi's implementation.
 */
export function createFilesystemToolRegistry(cwd: string): ToolRegistry {
  const registry = new ToolRegistry();
  const piRead = createReadTool(cwd);
  const piWrite = createWriteTool(cwd);

  const readTool: HostTool = {
    name: FILESYSTEM_READ_TOOL_ID,
    description: piRead.description,
    inputSchema: () => ({
      type: "object",
      properties: {
        path: { type: "string", description: "Path to the file to read (relative or absolute)" },
        offset: { type: "number", description: "Line number to start reading from (1-indexed)" },
        limit: { type: "number", description: "Maximum number of lines to read" },
      },
      required: ["path"],
      additionalProperties: false,
    }),
    prepareArgs: (args) => resolveFileArgument(args, cwd),
    immutablePolicyFields: ["path"],
    async execute(args) {
      const result = await piRead.execute("agentware-filesystem-read", args as ReadToolInput);
      if (result.isError) return new Result(false, null, textFromPiResult(result) || "file read failed");
      return new Result(true, { content: result.content, details: result.details });
    },
  };

  const writeTool: HostTool = {
    name: FILESYSTEM_WRITE_TOOL_ID,
    description: piWrite.description,
    inputSchema: () => ({
      type: "object",
      properties: {
        path: { type: "string", description: "Path to the file to write (relative or absolute)" },
        content: { type: "string", description: "Content to write to the file" },
      },
      required: ["path", "content"],
      additionalProperties: false,
    }),
    prepareArgs: (args) => resolveFileArgument(args, cwd),
    immutablePolicyFields: ["path"],
    async execute(args) {
      const result = await piWrite.execute("agentware-filesystem-write", args as WriteToolInput);
      if (result.isError) return new Result(false, null, textFromPiResult(result) || "file write failed");
      return new Result(true, { content: result.content, details: result.details });
    },
  };

  registry.register(readTool, {
    service: "filesystem",
    source: "pi-sdk-runtime",
    operation_class: "read",
    route: { harness_executor: { executor: "pi-sdk-runtime", registration: FILESYSTEM_READ_TOOL_ID } },
  });
  registry.register(writeTool, {
    service: "filesystem",
    source: "pi-sdk-runtime",
    operation_class: "write",
    route: { harness_executor: { executor: "pi-sdk-runtime", registration: FILESYSTEM_WRITE_TOOL_ID } },
  });
  return registry;
}

export const filesystemAgent: AgentDefinition = {
  id: "filesystem-assistant",
  version: "1",
  instructions: "Answer clearly. Use filesystem.read to inspect files and filesystem.write to create or replace files when requested.",
  modelProfileId: "runtime-assigned-default",
  toolIds: [FILESYSTEM_READ_TOOL_ID, FILESYSTEM_WRITE_TOOL_ID],
};

function resolveFileArgument(args: Record<string, unknown>, cwd: string): Record<string, unknown> {
  if (typeof args.path !== "string" || !args.path.trim()) return args;
  const requested = args.path.trim();
  const homePath = requested === "~"
    ? homedir()
    : requested.startsWith("~/") || requested.startsWith("~\\")
      ? resolve(homedir(), requested.slice(2))
      : requested;
  return { ...args, path: resolve(cwd, homePath) };
}

function textFromPiResult(result: { content: Array<{ type: string; text?: string }> }): string {
  return result.content
    .filter((block) => block.type === "text" && typeof block.text === "string")
    .map((block) => block.text)
    .join("\n");
}
