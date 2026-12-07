/**
 * resolveModelCredential: read a model key by its secret reference.
 *
 * The shared fixture fixtures/kei/model-secret-refs.v1.json (also run by Go
 * and Python) covers the reference grammar; fake readers cover each backend:
 * success, a versionless read of the latest version, access denied, not
 * found, an empty value and an unavailable backend. No error carries the
 * reference or the value.
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import {
  ModelCredentialError,
  parseModelSecretRef,
  resolveModelCredential,
  type ModelSecretReaders,
} from "../src/kei/modelCredential.js";

// Jest runs from typescript/, so the shared fixtures are one level up.
const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "..", "fixtures", "kei", "model-secret-refs.v1.json"), "utf8"),
) as {
  valid: Array<{ name: string; ref: string; expect: Record<string, string> }>;
  invalid: Array<{ name: string; ref: string }>;
};

const KEY = "model-key-do-not-print";
const AWS_REF = "aws-secrets-manager://us-east-1/kei/model-profiles/0b7e1c2a";
const AZURE_REF = "https://demo.vault.azure.net/secrets/openai";
const GCP_REF = "projects/my-project/secrets/openai";

describe("model secret reference grammar (shared fixture)", () => {
  it.each(fixture.valid.map((c) => [c.name, c] as const))("valid: %s", (_name, c) => {
    const parsed = parseModelSecretRef(c.ref) as unknown as Record<string, string>;
    const got: Record<string, string> = {};
    for (const k of Object.keys(c.expect)) got[k] = parsed[k];
    expect(got).toEqual(c.expect);
  });

  it.each(fixture.invalid.map((c) => [c.name, c] as const))("invalid: %s", (_name, c) => {
    let err: unknown;
    try {
      parseModelSecretRef(c.ref);
    } catch (e) {
      err = e;
    }
    expect(err).toBeInstanceOf(ModelCredentialError);
    expect((err as ModelCredentialError).code).toBe("unsupported_secret_ref");
    if (c.ref) expect(String(err)).not.toContain(c.ref);
  });
});

async function failure(ref: string, readers: ModelSecretReaders): Promise<ModelCredentialError> {
  try {
    await resolveModelCredential(ref, { readers });
  } catch (e) {
    expect(e).toBeInstanceOf(ModelCredentialError);
    const err = e as ModelCredentialError;
    for (const text of [String(err), err.message, JSON.stringify(err)]) {
      expect(text).not.toContain(ref);
      expect(text).not.toContain(KEY);
    }
    expect((err as Error & { cause?: unknown }).cause).toBeUndefined();
    return err;
  }
  throw new Error("expected a failure");
}

function named(name: string, extra: Record<string, unknown> = {}, message = ""): Error {
  return Object.assign(new Error(message), { name }, extra);
}

describe("AWS Secrets Manager", () => {
  it("reads the string value, with the reference's region", async () => {
    const calls: unknown[] = [];
    const value = await resolveModelCredential(AWS_REF, {
      readers: { aws: async (region, id) => (calls.push([region, id]), KEY) },
    });
    expect(value).toBe(KEY);
    expect(calls).toEqual([["us-east-1", "kei/model-profiles/0b7e1c2a"]]);
  });

  it("an empty region uses the default", async () => {
    const calls: unknown[] = [];
    await resolveModelCredential("aws-secrets-manager:///openai-key", {
      readers: { aws: async (region, id) => (calls.push([region, id]), KEY) },
    });
    expect(calls).toEqual([["", "openai-key"]]);
  });

  it.each([
    ["denied", named("AccessDeniedException", {}, `denied ${AWS_REF}`), "secret_access_denied"],
    ["no credentials", named("CredentialsProviderError"), "secret_access_denied"],
    ["not found", named("ResourceNotFoundException", {}, `no ${AWS_REF}`), "secret_not_found"],
    ["throttled", named("ThrottlingException"), "secret_backend_unavailable"],
    ["network", new Error(`connect ECONNREFUSED ${AWS_REF}`), "secret_backend_unavailable"],
  ])("%s", async (_n, error, code) => {
    const err = await failure(AWS_REF, {
      aws: async () => {
        throw error;
      },
    });
    expect([err.code, err.backend]).toEqual([code, "aws-secrets-manager"]);
  });

  it.each([
    ["binary only", undefined, "secret_not_found"],
    ["empty", "", "secret_value_empty"],
  ])("%s", async (_n, value, code) => {
    const err = await failure(AWS_REF, { aws: async () => value });
    expect(err.code).toBe(code);
  });
});

describe("Azure Key Vault", () => {
  it("a versionless reference reads the current version", async () => {
    const calls: unknown[] = [];
    await resolveModelCredential(AZURE_REF, {
      readers: { azure: async (vault, name, version) => (calls.push([vault, name, version]), KEY) },
    });
    expect(calls).toEqual([["https://demo.vault.azure.net", "openai", ""]]);
  });

  it.each([
    ["forbidden", named("RestError", { statusCode: 403 }, `forbidden ${AZURE_REF}`), "secret_access_denied"],
    ["no identity", named("CredentialUnavailableError"), "secret_access_denied"],
    ["not found", named("RestError", { statusCode: 404, code: "SecretNotFound" }), "secret_not_found"],
    ["busy", named("RestError", { statusCode: 503 }), "secret_backend_unavailable"],
  ])("%s", async (_n, error, code) => {
    const err = await failure(AZURE_REF, {
      azure: async () => {
        throw error;
      },
    });
    expect([err.code, err.backend]).toEqual([code, "azure-key-vault"]);
  });

  it("an empty value", async () => {
    expect((await failure(AZURE_REF, { azure: async () => "" })).code).toBe("secret_value_empty");
  });
});

describe("GCP Secret Manager", () => {
  it("a versionless reference reads versions/latest", async () => {
    const names: string[] = [];
    const value = await resolveModelCredential(GCP_REF, {
      readers: { gcp: async (name) => (names.push(name), Buffer.from(KEY)) },
    });
    expect(value).toBe(KEY);
    expect(names).toEqual([`${GCP_REF}/versions/latest`]);
  });

  it("a named version", async () => {
    const names: string[] = [];
    await resolveModelCredential(`${GCP_REF}/versions/3`, {
      readers: { gcp: async (name) => (names.push(name), Buffer.from(KEY)) },
    });
    expect(names).toEqual([`${GCP_REF}/versions/3`]);
  });

  it.each([
    ["permission denied", Object.assign(new Error(`denied ${GCP_REF}`), { code: 7 }), "secret_access_denied"],
    ["unauthenticated", Object.assign(new Error("no creds"), { code: 16 }), "secret_access_denied"],
    ["no default credentials", new Error("Could not load the default credentials."), "secret_access_denied"],
    ["not found", Object.assign(new Error(GCP_REF), { code: 5 }), "secret_not_found"],
    ["unavailable", Object.assign(new Error("busy"), { code: 14 }), "secret_backend_unavailable"],
  ])("%s", async (_n, error, code) => {
    const err = await failure(GCP_REF, {
      gcp: async () => {
        throw error;
      },
    });
    expect([err.code, err.backend]).toEqual([code, "gcp-secret-manager"]);
  });

  it.each([
    ["empty", Buffer.alloc(0)],
    ["not utf-8", Buffer.from([0xff, 0xfe])],
  ])("%s value", async (_n, data) => {
    expect((await failure(GCP_REF, { gcp: async () => data })).code).toBe("secret_value_empty");
  });
});

it("a bad reference makes no backend call", async () => {
  let called = false;
  const err = await failure(`sk-${"a".repeat(40)}`, {
    aws: async () => {
      called = true;
      return KEY;
    },
  });
  expect(err.code).toBe("unsupported_secret_ref");
  expect(called).toBe(false);
});

it("a missing SDK names the package to install", async () => {
  const err = await failure(AWS_REF, {
    aws: async () => {
      throw Object.assign(new Error("Cannot find package '@aws-sdk/client-secrets-manager'"), {
        code: "ERR_MODULE_NOT_FOUND",
      });
    },
  });
  expect(err.code).toBe("secret_backend_unavailable");
  expect(err.message).toContain("@aws-sdk/client-secrets-manager");
});
