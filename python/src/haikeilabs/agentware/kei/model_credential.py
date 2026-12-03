"""Read a model profile's API key by its secret reference.

The Kei runtime does not hand out model API keys. For an ``api_key`` model
profile it returns where the key is stored, ``secret_ref``, and the harness
reads the key itself from the customer's credential store with its own cloud
identity. :func:`resolve_model_credential` does that read.

A reference is parsed with the runtime's grammar before any network call
(the shared fixture ``fixtures/kei/model-secret-refs.v1.json``):

=====================  =====================================================
AWS Secrets Manager    ``aws-secrets-manager://<region>/<secret-id>``; an
                       empty region uses the reader's default region
Azure Key Vault        ``https://<vault-host>/secrets/<name>[/<version>]``
GCP Secret Manager     ``projects/<project>/secrets/<name>[/versions/<n>]``
=====================  =====================================================

A reference that is empty, too long, looks like secret material (a key,
token, JWT or URL with credentials) or fits no backend fails with
``unsupported_secret_ref``. The read uses the cloud's standard SDK and default
credential chain; each SDK is an optional extra: ``haikeilabs-agentware[aws]``,
``[azure]`` or ``[gcp]``.

The value is returned and nothing else: it is never logged, cached or put in
an error. Errors carry a closed ``code`` and the ``backend``, never the
reference or the value, and never chain the SDK's exception (which can echo
the reference). The helper does not cache; the caller keeps the key in memory
and re-reads it (for example on a provider ``401`` and every 15 minutes).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "ModelCredentialError",
    "ModelSecretRef",
    "parse_model_secret_ref",
    "resolve_model_credential",
]

AWS = "aws-secrets-manager"
AZURE = "azure-key-vault"
GCP = "gcp-secret-manager"

UNSUPPORTED_SECRET_REF = "unsupported_secret_ref"
SECRET_ACCESS_DENIED = "secret_access_denied"
SECRET_NOT_FOUND = "secret_not_found"
SECRET_BACKEND_UNAVAILABLE = "secret_backend_unavailable"
SECRET_VALUE_EMPTY = "secret_value_empty"

MAX_REF_BYTES = 1024
_AWS_PREFIX = "aws-secrets-manager://"
_EXTRA = {AWS: "aws", AZURE: "azure", GCP: "gcp"}

# The runtime's secret-material checks: a reference that starts with a known
# token prefix, is a compact JWT, carries URL credentials, contains
# whitespace or is a long high-entropy blob is a value, not a location.
_SECRET_PREFIXES = (
    "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_",
    "xoxb-", "xoxp-", "xoxa-", "xapp-",
    "sk_live_", "sk_test_", "pk_live_", "pk_test_", "sk-",
    "AKIA", "ASIA", "AIza",
    "-----BEGIN",
)  # fmt: skip
_JWT = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_URL_CREDENTIALS = re.compile(r"^[a-z][a-z0-9+.-]*://[^/@\s]+:[^/@\s]+@")
_WHITESPACE = re.compile(r"[\r\n\t ]")
_GCP_PROJECT = re.compile(r"^[a-z][a-z0-9-]{4,29}$")
_GCP_SECRET = re.compile(r"^[a-z][a-z0-9-]{0,254}$")
_GCP_VERSION = re.compile(r"^[0-9]+$")


class ModelCredentialError(RuntimeError):
    """A model key could not be read. ``code`` is one of the closed codes above.

    The message names the backend and what to do; it never contains the
    reference or the value.
    """

    def __init__(self, code: str, backend: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.backend = backend

    def __repr__(self) -> str:
        return f"ModelCredentialError(code={self.code!r}, backend={self.backend!r})"


@dataclass(frozen=True)
class ModelSecretRef:
    """A parsed reference. Its repr shows the backend only."""

    backend: str
    region: str = field(default="", repr=False)
    """AWS: the region, or '' for the reader's default."""
    secret_id: str = field(default="", repr=False)
    """AWS: the secret id or name."""
    vault_url: str = field(default="", repr=False)
    """Azure: ``https://<vault-host>``."""
    secret_name: str = field(default="", repr=False)
    """Azure: the secret's name. GCP: ``projects/<p>/secrets/<s>``."""
    version: str = field(default="", repr=False)
    """Azure or GCP: the version, or '' for the current/latest one."""

    def as_dict(self) -> dict[str, str]:
        fields = {
            AWS: ("backend", "region", "secret_id"),
            AZURE: ("backend", "vault_url", "secret_name", "version"),
            GCP: ("backend", "secret_name", "version"),
        }[self.backend]
        return {name: getattr(self, name) for name in fields}


def _unsupported(why: str) -> ModelCredentialError:
    return ModelCredentialError(UNSUPPORTED_SECRET_REF, "", why)


def _looks_like_secret_material(ref: str) -> bool:
    if _WHITESPACE.search(ref) or ref.startswith(_SECRET_PREFIXES):
        return True
    if _JWT.match(ref) or _URL_CREDENTIALS.match(ref):
        return True
    data = ref.encode()
    if len(data) < 40 or any(c in ref for c in "/:."):
        return False
    counts: dict[int, int] = {}
    for byte in data:
        counts[byte] = counts.get(byte, 0) + 1
    entropy = -sum((n / len(data)) * math.log2(n / len(data)) for n in counts.values())
    return entropy >= 3.5


def parse_model_secret_ref(secret_ref: str) -> ModelSecretRef:
    """Parse ``secret_ref`` with the runtime's grammar; no network call.

    Raises :class:`ModelCredentialError` ``unsupported_secret_ref`` for a
    reference that is empty, too long, secret material, or fits no backend.
    """
    if not isinstance(secret_ref, str) or not secret_ref:
        raise _unsupported("the model profile has no secret reference")
    if len(secret_ref.encode()) > MAX_REF_BYTES:
        raise _unsupported("the secret reference is too long")
    if _looks_like_secret_material(secret_ref):
        raise _unsupported("the secret reference looks like secret material, not a location")
    if secret_ref.startswith(_AWS_PREFIX):
        return _parse_aws(secret_ref)
    if secret_ref.startswith("https://"):
        return _parse_azure(secret_ref)
    if secret_ref.startswith("projects/"):
        return _parse_gcp(secret_ref)
    raise _unsupported(
        "the secret reference fits no supported backend "
        "(aws-secrets-manager, azure-key-vault, gcp-secret-manager)"
    )


def _parse_aws(ref: str) -> ModelSecretRef:
    region, sep, secret_id = ref[len(_AWS_PREFIX) :].partition("/")
    if not sep or not secret_id:
        raise _unsupported("malformed aws-secrets-manager reference")
    return ModelSecretRef(AWS, region=region, secret_id=secret_id)


def _parse_azure(ref: str) -> ModelSecretRef:
    rest = ref[len("https://") :]
    host, _, path = rest.partition("/")
    # Stricter than a URL parser: no credentials, query or fragment.
    if not host or any(c in rest for c in "?#@"):
        raise _unsupported("malformed azure-key-vault reference")
    parts = path.strip("/").split("/")
    if len(parts) < 2 or len(parts) > 3 or parts[0] != "secrets" or not parts[1]:
        raise _unsupported("malformed azure-key-vault reference")
    version = parts[2] if len(parts) == 3 else ""
    return ModelSecretRef(AZURE, vault_url=f"https://{host}", secret_name=parts[1], version=version)


def _parse_gcp(ref: str) -> ModelSecretRef:
    segments = ref.split("/")
    if (
        len(segments) not in (4, 6)
        or segments[0] != "projects"
        or segments[2] != "secrets"
        or not _GCP_PROJECT.match(segments[1])
        or not _GCP_SECRET.match(segments[3])
    ):
        raise _unsupported("malformed gcp-secret-manager reference")
    version = ""
    if len(segments) == 6:
        if segments[4] != "versions" or not _GCP_VERSION.match(segments[5]):
            raise _unsupported("malformed gcp-secret-manager reference")
        version = segments[5]
    name = f"projects/{segments[1]}/secrets/{segments[3]}"
    return ModelSecretRef(GCP, secret_name=name, version=version)


def resolve_model_credential(secret_ref: str, *, timeout: float = 10.0) -> str:
    """Read the model key that ``secret_ref`` names, with the default credential chain.

    Returns the value as stored (a JSON value is not unwrapped). Raises
    :class:`ModelCredentialError` with ``unsupported_secret_ref``,
    ``secret_access_denied``, ``secret_not_found``,
    ``secret_backend_unavailable`` or ``secret_value_empty``.
    """
    ref = parse_model_secret_ref(secret_ref)
    readers = {AWS: _read_aws, AZURE: _read_azure, GCP: _read_gcp}
    try:
        value = readers[ref.backend](ref, timeout)
    except ModelCredentialError:
        raise
    except ImportError:
        raise ModelCredentialError(
            SECRET_BACKEND_UNAVAILABLE,
            ref.backend,
            f"the {ref.backend} SDK is not installed; "
            f"install haikeilabs-agentware[{_EXTRA[ref.backend]}]",
        ) from None
    except Exception as exc:  # the SDK's error can echo the reference: never chain it
        raise _classify(ref.backend, exc) from None
    if not isinstance(value, str) or not value:
        raise ModelCredentialError(
            SECRET_VALUE_EMPTY, ref.backend, f"the {ref.backend} secret is empty"
        )
    return value


# --- classification ------------------------------------------------------------

_DENIED_AWS = {
    "AccessDeniedException",
    "AccessDenied",
    "UnrecognizedClientException",
    "InvalidClientTokenId",
    "ExpiredTokenException",
    "ExpiredToken",
}
_NOT_FOUND_AWS = {"ResourceNotFoundException"}
_DENIED_NAMES = {
    "ClientAuthenticationError",
    "CredentialUnavailableError",
    "PermissionDenied",
    "Unauthenticated",
    "Forbidden",
    "Unauthorized",
    "DefaultCredentialsError",
    "NoCredentialsError",
    "PartialCredentialsError",
    "RefreshError",
}
_NOT_FOUND_NAMES = {"ResourceNotFoundError", "NotFound"}


def _classify(backend: str, exc: BaseException) -> ModelCredentialError:
    """Map an SDK error to the closed codes, by its shape (no SDK import needed)."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    aws_code = ""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        aws_code = str((response.get("Error") or {}).get("Code") or "")
    status = getattr(exc, "status_code", None)
    if aws_code in _DENIED_AWS or names & _DENIED_NAMES or status in (401, 403):
        return ModelCredentialError(
            SECRET_ACCESS_DENIED,
            backend,
            f"{backend} refused the read; grant read on the model-key secret "
            "to this harness's identity",
        )
    if aws_code in _NOT_FOUND_AWS or names & _NOT_FOUND_NAMES or status == 404:
        return ModelCredentialError(
            SECRET_NOT_FOUND, backend, f"the {backend} secret or version does not exist"
        )
    return ModelCredentialError(
        SECRET_BACKEND_UNAVAILABLE,
        backend,
        f"{backend} did not answer ({type(exc).__name__}); check network egress and retry",
    )


# --- readers (each SDK is imported lazily; tests replace the client factories) --


def _aws_client(region: str | None, timeout: float) -> Any:
    import boto3  # type: ignore[import-not-found,unused-ignore]
    from botocore.config import Config  # type: ignore[import-not-found,unused-ignore]

    config = Config(connect_timeout=timeout, read_timeout=timeout, retries={"mode": "standard"})
    return boto3.client("secretsmanager", region_name=region, config=config)


def _read_aws(ref: ModelSecretRef, timeout: float) -> Any:
    client = _aws_client(ref.region or None, timeout)
    result = client.get_secret_value(SecretId=ref.secret_id)
    if not isinstance(result, dict) or "SecretString" not in result:
        # A binary-only secret is not a model key (the runtime treats it as missing).
        raise ModelCredentialError(
            SECRET_NOT_FOUND, AWS, "the aws-secrets-manager secret has no string value"
        )
    return result["SecretString"]


def _azure_client(vault_url: str, timeout: float) -> Any:
    from azure.identity import DefaultAzureCredential  # type: ignore[import-not-found,unused-ignore]
    from azure.keyvault.secrets import SecretClient  # type: ignore[import-not-found,unused-ignore]

    return SecretClient(
        vault_url=vault_url,
        credential=DefaultAzureCredential(),
        connection_timeout=timeout,
        read_timeout=timeout,
    )


def _read_azure(ref: ModelSecretRef, timeout: float) -> Any:
    client = _azure_client(ref.vault_url, timeout)
    return client.get_secret(ref.secret_name, ref.version or None).value


def _gcp_client(timeout: float) -> Any:
    from google.cloud import secretmanager  # type: ignore[import-not-found,unused-ignore]

    return secretmanager.SecretManagerServiceClient()


def _read_gcp(ref: ModelSecretRef, timeout: float) -> Any:
    client = _gcp_client(timeout)
    name = f"{ref.secret_name}/versions/{ref.version or 'latest'}"
    data = client.access_secret_version(name=name, timeout=timeout).payload.data
    try:
        return data.decode("utf-8")
    except (UnicodeDecodeError, AttributeError):
        return ""
