import { Result, ToolRegistry } from "@haikeilabs/agentware";
import type { HostTool } from "./runtime.js";

export function createDemoRegistry(onExecute: () => void = () => {}): ToolRegistry {
  const registry = new ToolRegistry();
  const echoTool: HostTool = {
    name: "demo.echo",
    description: "Return a message supplied by the caller.",
    inputSchema: () => ({
      type: "object",
      properties: { message: { type: "string", maxLength: 500 } },
      required: ["message"],
      additionalProperties: false,
    }),
    execute(args) {
      onExecute();
      return new Result(true, { message: args.message });
    },
  };

  registry.register(echoTool, {
    service: "demo",
    source: "pi-sdk-runtime",
    operation_class: "read",
    route: {
      harness_executor: {
        executor: "pi-sdk-runtime",
        registration: "demo.echo",
      },
    },
  });
  return registry;
}

export const demoAgent = {
  id: "demo-assistant",
  version: "1",
  instructions: "Answer clearly. Use demo.echo only when it helps return a caller-provided message.",
  modelProfileId: "runtime-assigned-default",
  toolIds: ["demo.echo"],
} as const;
