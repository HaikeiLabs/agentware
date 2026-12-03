/**
 * Read a model profile's API key by its secret reference.
 *
 * The Kei runtime does not hand out model API keys. For an `api_key` model
 * profile it returns where the key is stored (`secret_ref`), and the harness
 * reads the key itself from the customer's credential store with its own cloud
 * identity. {@link resolveModelCredential} does that read.
 *
 * A reference is parsed with the runtime's grammar before any network call
 * (the shared fixture `fixtures/kei/model-secret-refs.v1.json`):
 *
 * - AWS Secrets Manager: `aws-secrets-manager://<region>/<secret-id>` (an empty
 *   region uses the default region)
 * - Azure Key Vault: `https://<vault-host>/secrets/<name>[/<version>]`
 * - GCP Secret Manager: `projects/<project>/secrets/<name>[/versions/<n>]`
 *
 * A reference that is empty, too long, looks like secret material (a key,
 * token, JWT or URL with credentials) or fits no backend fails with
 * `unsupported_secret_ref`. The read uses each cloud's standard SDK and default
 * credential chain; each SDK is an optional peer dependency:
 * `@aws-sdk/client-secrets-manager`; `@azure/keyvault-secrets` and
 * `@azure/identity`; `@google-cloud/secret-manager`.
 *
 * The value is returned and nothing else: it is never logged, cached or put in
 * an error. Errors carry a closed `code` and the `backend`, never the reference
 * or the value, and never keep the SDK's error as `cause` (it can echo the
 * reference). There is no caching: the caller keeps the key in memory and
 * re-reads it (for example on a provider 401 and every 15 minutes).
 */

export const BACKEND_AWS = "aws-secrets-manager";
export const BACKEND_AZURE = "azure-key-vault";
export const BACKEND_GCP = "gcp-secret-manager";

export type ModelCredentialErrorCode =
  | "unsupported_secret_ref"
  | "secret_access_denied"
  | "secret_not_found"
  | "secret_backend_unavailable"
  | "secret_value_empty";

/** A failed read. Its message never contains the reference or the value. */
export class ModelCredentialError extends Error {
  readonly code: ModelCredentialErrorCode;
  readonly backend: string;

  constructor(code: ModelCredentialErrorCode, backend: string, message: string) {
    super(`${code}: ${message}`);
    this.name = "ModelCredentialError";
    this.code = code;
    this.backend = backend;
  }

  toJSON(): Record<string, string> {
    return { name: this.name, code: this.code, backend: this.backend, message: this.message };
  }
}

/** A parsed reference. */
export type ModelSecretRef =
  | { backend: typeof BACKEND_AWS; region: string; secret_id: string }
  | { backend: typeof BACKEND_AZURE; vault_url: string; secret_name: string; version: string }
  | { backend: typeof BACKEND_GCP; secret_name: string; version: string };

/** Backend readers; a missing one uses the cloud's SDK and default credential chain. */
export interface ModelSecretReaders {
  /** The secret's string value, or undefined when it has none. */
  aws?: (region: string, secretId: string, timeoutMs: number) => Promise<string | undefined>;
  /** An empty version reads the current one. */
  azure?: (vaultUrl: string, name: string, version: string, timeoutMs: number) => Promise<string | undefined>;
  gcp?: (name: string, timeoutMs: number) => Promise<Uint8Array | string | undefined>;
}

export interface ResolveModelCredentialOptions {
  /** Default 10 000 ms. */
  timeoutMs?: number;
  readers?: ModelSecretReaders;
}

const MAX_REF_BYTES = 1024;
const AWS_PREFIX = "aws-secrets-manager://";

// The runtime's secret-material checks.
const SECRET_PREFIXES = [
  "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_",
  "xoxb-", "xoxp-", "xoxa-", "xapp-",
  "sk_live_", "sk_test_", "pk_live_", "pk_test_", "sk-",
  "AKIA", "ASIA", "AIza",
  "-----BEGIN",
]; // prettier-ignore
const JWT = /^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/;
const URL_CREDENTIALS = /^[a-z][a-z0-9+.-]*:\/\/[^/@\s]+:[^/@\s]+@/;
const WHITESPACE = /[\r\n\t ]/;
const GCP_PROJECT = /^[a-z][a-z0-9-]{4,29}$/;
const GCP_SECRET = /^[a-z][a-z0-9-]{0,254}$/;
const GCP_VERSION = /^[0-9]+$/;

function unsupported(why: string): ModelCredentialError {
  return new ModelCredentialError("unsupported_secret_ref", "", why);
}

function looksLikeSecretMaterial(ref: string): boolean {
  if (WHITESPACE.test(ref) || SECRET_PREFIXES.some((p) => ref.startsWith(p))) return true;
  if (JWT.test(ref) || URL_CREDENTIALS.test(ref)) return true;
  const bytes = Buffer.from(ref, "utf8");
  if (bytes.length < 40 || /[/:.]/.test(ref)) return false;
  const counts = new Map<number, number>();
  for (const b of bytes) counts.set(b, (counts.get(b) ?? 0) + 1);
  let entropy = 0;
  for (const n of counts.values()) {
    const p = n / bytes.length;
    entropy -= p * Math.log2(p);
  }
  return entropy >= 3.5;
}

/** Parse a reference with the runtime's grammar; no network call. */
export function parseModelSecretRef(secretRef: string): ModelSecretRef {
  if (typeof secretRef !== "string" || secretRef === "") {
    throw unsupported("the model profile has no secret reference");
  }
  if (Buffer.byteLength(secretRef, "utf8") > MAX_REF_BYTES) throw unsupported("the secret reference is too long");
  if (looksLikeSecretMaterial(secretRef)) {
    throw unsupported("the secret reference looks like secret material, not a location");
  }
  if (secretRef.startsWith(AWS_PREFIX)) {
    const rest = secretRef.slice(AWS_PREFIX.length);
    const slash = rest.indexOf("/");
    if (slash < 0 || slash === rest.length - 1) throw unsupported("malformed aws-secrets-manager reference");
    return { backend: BACKEND_AWS, region: rest.slice(0, slash), secret_id: rest.slice(slash + 1) };
  }
  if (secretRef.startsWith("https://")) {
    const rest = secretRef.slice("https://".length);
    const slash = rest.indexOf("/");
    const host = slash < 0 ? rest : rest.slice(0, slash);
    const path = slash < 0 ? "" : rest.slice(slash + 1);
    // Stricter than a URL parser: no credentials, query or fragment.
    if (!host || /[?#@]/.test(rest)) throw unsupported("malformed azure-key-vault reference");
    const parts = path.replace(/^\/+|\/+$/g, "").split("/");
    if (parts.length < 2 || parts.length > 3 || parts[0] !== "secrets" || !parts[1]) {
      throw unsupported("malformed azure-key-vault reference");
    }
    return {
      backend: BACKEND_AZURE,
      vault_url: `https://${host}`,
      secret_name: parts[1],
      version: parts.length === 3 ? parts[2] : "",
    };
  }
  if (secretRef.startsWith("projects/")) {
    const s = secretRef.split("/");
    if (
      (s.length !== 4 && s.length !== 6) ||
      s[0] !== "projects" ||
      s[2] !== "secrets" ||
      !GCP_PROJECT.test(s[1]) ||
      !GCP_SECRET.test(s[3])
    ) {
      throw unsupported("malformed gcp-secret-manager reference");
    }
    let version = "";
    if (s.length === 6) {
      if (s[4] !== "versions" || !GCP_VERSION.test(s[5])) throw unsupported("malformed gcp-secret-manager reference");
      version = s[5];
    }
    return { backend: BACKEND_GCP, secret_name: `projects/${s[1]}/secrets/${s[3]}`, version };
  }
  throw unsupported(
    "the secret reference fits no supported backend (aws-secrets-manager, azure-key-vault, gcp-secret-manager)",
  );
}

/**
 * Read the model key that `secretRef` names, with each cloud's default
 * credential chain. Returns the value as stored (a JSON value is not
 * unwrapped), or rejects with a {@link ModelCredentialError}.
 */
export async function resolveModelCredential(
  secretRef: string,
  opts: ResolveModelCredentialOptions = {},
): Promise<string> {
  const ref = parseModelSecretRef(secretRef);
  const timeoutMs = opts.timeoutMs ?? 10_000;
  const readers = opts.readers ?? {};
  let value: string | undefined;
  try {
    if (ref.backend === BACKEND_AWS) {
      value = await (readers.aws ?? sdkAws)(ref.region, ref.secret_id, timeoutMs);
      if (value === undefined || value === null) {
        // A binary-only secret is not a model key (the runtime treats it as missing).
        throw new ModelCredentialError("secret_not_found", ref.backend, "the aws-secrets-manager secret has no string value");
      }
    } else if (ref.backend === BACKEND_AZURE) {
      value = await (readers.azure ?? sdkAzure)(ref.vault_url, ref.secret_name, ref.version, timeoutMs);
    } else {
      const name = `${ref.secret_name}/versions/${ref.version || "latest"}`;
      value = decodeUtf8(await (readers.gcp ?? sdkGcp)(name, timeoutMs));
    }
  } catch (e) {
    // The SDK's error can echo the reference: it is classified, never kept.
    throw classify(ref.backend, e);
  }
  if (typeof value !== "string" || value === "") {
    throw new ModelCredentialError("secret_value_empty", ref.backend, `the ${ref.backend} secret is empty`);
  }
  return value;
}

function decodeUtf8(data: Uint8Array | string | undefined): string | undefined {
  if (data === undefined || typeof data === "string") return data;
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(data);
  } catch {
    return "";
  }
}

const PACKAGES: Record<string, string> = {
  [BACKEND_AWS]: "@aws-sdk/client-secrets-manager",
  [BACKEND_AZURE]: "@azure/keyvault-secrets and @azure/identity",
  [BACKEND_GCP]: "@google-cloud/secret-manager",
};
const DENIED_NAMES = new Set([
  "AccessDeniedException",
  "AccessDenied",
  "UnrecognizedClientException",
  "InvalidClientTokenId",
  "ExpiredTokenException",
  "ExpiredToken",
  "CredentialsProviderError",
  "CredentialUnavailableError",
  "AuthenticationRequiredError",
  "AuthenticationError",
]);
const NOT_FOUND_NAMES = new Set(["ResourceNotFoundException"]);
// gRPC status codes used by the GCP client.
const GRPC_NOT_FOUND = 5;
const GRPC_PERMISSION_DENIED = 7;
const GRPC_UNAUTHENTICATED = 16;

function classify(backend: string, e: unknown): ModelCredentialError {
  if (e instanceof ModelCredentialError) return e;
  const err = (e ?? {}) as { name?: unknown; code?: unknown; statusCode?: unknown; message?: unknown; $metadata?: { httpStatusCode?: unknown } };
  const name = typeof err.name === "string" ? err.name : "";
  const message = typeof err.message === "string" ? err.message : "";
  const status = typeof err.statusCode === "number" ? err.statusCode : err.$metadata?.httpStatusCode;
  if (err.code === "ERR_MODULE_NOT_FOUND" || err.code === "MODULE_NOT_FOUND") {
    return new ModelCredentialError(
      "secret_backend_unavailable",
      backend,
      `the ${backend} SDK is not installed; install ${PACKAGES[backend]}`,
    );
  }
  if (
    DENIED_NAMES.has(name) ||
    status === 401 ||
    status === 403 ||
    err.code === GRPC_PERMISSION_DENIED ||
    err.code === GRPC_UNAUTHENTICATED ||
    message.startsWith("Could not load the default credentials")
  ) {
    return new ModelCredentialError(
      "secret_access_denied",
      backend,
      `${backend} refused the read; grant read on the model-key secret to this harness's identity`,
    );
  }
  if (NOT_FOUND_NAMES.has(name) || status === 404 || err.code === GRPC_NOT_FOUND) {
    return new ModelCredentialError("secret_not_found", backend, `the ${backend} secret or version does not exist`);
  }
  return new ModelCredentialError(
    "secret_backend_unavailable",
    backend,
    `${backend} did not answer${name ? ` (${name})` : ""}; check network egress and retry`,
  );
}

// --- default readers: each SDK is an optional peer dependency, loaded on use ---

// A variable specifier keeps the SDKs out of the type graph and the bundle.
async function load(specifier: string): Promise<any> { // eslint-disable-line @typescript-eslint/no-explicit-any
  return import(specifier);
}

async function sdkAws(region: string, secretId: string, timeoutMs: number): Promise<string | undefined> {
  const sm = await load("@aws-sdk/client-secrets-manager");
  const client = new sm.SecretsManagerClient({
    ...(region ? { region } : {}),
    requestHandler: { requestTimeout: timeoutMs, connectionTimeout: timeoutMs },
  });
  try {
    const out = await client.send(new sm.GetSecretValueCommand({ SecretId: secretId }));
    return out.SecretString as string | undefined;
  } finally {
    client.destroy();
  }
}

async function sdkAzure(vaultUrl: string, name: string, version: string, timeoutMs: number): Promise<string | undefined> {
  const [kv, identity] = await Promise.all([load("@azure/keyvault-secrets"), load("@azure/identity")]);
  const client = new kv.SecretClient(vaultUrl, new identity.DefaultAzureCredential());
  const secret = await client.getSecret(name, {
    ...(version ? { version } : {}),
    abortSignal: AbortSignal.timeout(timeoutMs),
  });
  return secret.value as string | undefined;
}

async function sdkGcp(name: string, timeoutMs: number): Promise<Uint8Array | string | undefined> {
  const sm = await load("@google-cloud/secret-manager");
  const client = new sm.SecretManagerServiceClient();
  try {
    const [version] = await client.accessSecretVersion({ name }, { timeout: timeoutMs });
    return version?.payload?.data as Uint8Array | string | undefined;
  } finally {
    await client.close();
  }
}
