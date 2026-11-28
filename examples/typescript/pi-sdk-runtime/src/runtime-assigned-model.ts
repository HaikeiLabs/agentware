import { connectLocalKeiRuntime } from "./local-runtime.js";

try {
  const runtime = await connectLocalKeiRuntime({ identitySource: "pi-sdk-runtime-smoke" });
  const { model } = await runtime.getAssignedModelConfig();
  process.stdout.write(`${model}\n`);
} catch {
  process.stderr.write("Unable to resolve the assigned local model. No provider request was made.\n");
  process.exitCode = 1;
}
