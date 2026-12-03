# Reading a model key by reference

A Kei model profile of `auth_type` `api_key` stores its provider key in the
customer's credential store. The runtime does not hand that key to the
harness. Its listings (`GET /v1/model-config`, `GET /v1/agent-config`,
`kei-proxy model profile`) return **where** the key is stored, `secret_ref`,
and the harness reads the key itself with its own cloud identity.

Agentware has one helper for that read, in each language:

| Language | Call | SDK (default credential chain) |
|---|---|---|
| Python | `resolve_model_credential(secret_ref, *, timeout=10.0) -> str` (`haikeilabs.agentware.kei`) | `boto3`; `azure-identity` + `azure-keyvault-secrets`; `google-cloud-secret-manager`. Install the extra you need: `haikeilabs-agentware[aws]`, `[azure]` or `[gcp]`. |
| Go | `modelcredential.ResolveModelCredential(ctx, secretRef) (string, error)`. It is its own module, `go get github.com/haikeilabs/agentware/go/kei/modelcredential`, so the core module carries no cloud SDK. | `aws-sdk-go-v2`; `azsecrets` + `azidentity`; `cloud.google.com/go/secretmanager` |
| TypeScript | `resolveModelCredential(secretRef, { timeoutMs? }): Promise<string>` | `@aws-sdk/client-secrets-manager`; `@azure/keyvault-secrets` + `@azure/identity`; `@google-cloud/secret-manager`. Each is an optional peer dependency: install the one you need. |

```python
from haikeilabs.agentware.kei import resolve_model_credential

config = ...  # GET /v1/model-config over the runtime socket
if config.get("auth_type") == "api_key":
    api_key = resolve_model_credential(config["secret_ref"])
```

## References

The helper parses a reference with the runtime's grammar before any network
call. The shared fixture
[`fixtures/kei/model-secret-refs.v1.json`](../fixtures/kei/model-secret-refs.v1.json)
holds the valid and invalid cases, and Go, Python and TypeScript each run
every case.

| Backend | Reference | Notes |
|---|---|---|
| AWS Secrets Manager | `aws-secrets-manager://<region>/<secret-id>` | An empty region (`aws-secrets-manager:///<secret-id>`) uses the reader's default region. The secret must hold the bare key: a JSON value is returned as is. |
| Azure Key Vault | `https://<vault-host>/secrets/<name>[/<version>]` | No version reads the current one. A query or fragment is rejected. |
| GCP Secret Manager | `projects/<project>/secrets/<name>[/versions/<n>]` | No version reads `versions/latest`. |

A reference fails with `unsupported_secret_ref`, before any network call, if
it:
- is empty or longer than 1024 bytes;
- looks like secret material: a known key or token prefix, a JWT, a URL with
  credentials, whitespace, or a long high-entropy string;
- fits no backend.

## Errors

Every failure is a `ModelCredentialError` (Python, TypeScript) or `*Error` (Go)
with a closed `code` and the `backend`:

| Code | When |
|---|---|
| `unsupported_secret_ref` | The reference does not parse (above) |
| `secret_access_denied` | The cloud refused the read, or no identity was found. Grant read on the secret to the harness's identity. |
| `secret_not_found` | The secret or version does not exist, or an AWS secret has no string value |
| `secret_backend_unavailable` | A network failure, timeout or throttling after the SDK's own retries, or the SDK is not installed |
| `secret_value_empty` | The secret exists but is empty (or, on GCP, is not UTF-8) |

## Handling the value

- The helper returns the value and nothing else. It never logs it, caches it
  or writes it to disk.
- An error never contains the value or the reference. It never keeps the
  SDK's error as its cause, because that error can echo the reference.
- The helper does not cache. Keep the key in memory, and read it again when
  the provider answers `401` and every 15 minutes, so that a rotated or
  revoked key is not used for long.
- A profile with `auth_type` `none` has an empty `secret_ref`. Do not call the
  helper, and send no `Authorization` header. A profile with `auth_type`
  `api_key` and an empty `secret_ref` is a configuration error. Do not send an
  empty bearer.
