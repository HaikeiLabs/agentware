import { connectLocalKeiRuntime } from "./local-runtime.js";

try {
  const runtime = await connectLocalKeiRuntime({ identitySource: "pi-sdk-runtime-smoke" });
  const { model } = await runtime.getAssignedModelConfig();
  process.stdout.write(`${model}\n`);
} catch (error) {
  const safeMessage = safeConfigFailure(error);
  process.stderr.write(`Unable to resolve the assigned local model: ${safeMessage}. No provider request was made.\n`);
  process.exitCode = 1;
}

function safeConfigFailure(error: unknown): string {
  const message = error instanceof Error ? error.message : "";
  if (/^local runtime model config returned HTTP [0-9]{3}$/.test(message)) return message;
  const safeMessages = new Set([
    "unable to load a valid owner-only Kei runtime config",
    "unable to read assigned model config from local runtime",
    "local model config request timed out",
    "local model config response exceeded its size limit",
    "local runtime returned invalid model config JSON",
    "invalid local model config response",
    "local runtime model profile unavailable: no_profile",
    "local runtime model profile unavailable: profile_revoked",
    "local runtime returned an incomplete model config",
    "assigned provider credential is unavailable",
    "assigned provider endpoint is invalid",
    "assigned provider endpoint must use HTTPS (or loopback HTTP) without embedded credentials or query data",
    "set KEI_RUNTIME_SOCKET_PATH for this platform",
  ]);
  return safeMessages.has(message) ? message : "unexpected local config failure";
}
