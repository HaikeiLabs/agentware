import { listLocalKeiModels } from "./local-runtime.js";

try {
  const models = await listLocalKeiModels();
  process.stdout.write(`${JSON.stringify(models, null, 2)}\n`);
} catch {
  process.stderr.write("Local Kei runtime model discovery failed.\n");
  process.exitCode = 1;
}
