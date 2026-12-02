"""resolve_model_credential: read a model key by its secret reference.

The Kei runtime returns where a model profile's key is stored (``secret_ref``)
instead of the key. The harness reads the key itself, with its own cloud
identity. These tests cover the reference grammar (the shared fixture
``fixtures/kei/model-secret-refs.v1.json``, run by Go, Python and TypeScript)
and each backend against a fake SDK client: success, a versionless read of
the latest version, access denied, not found, an empty value, an unavailable
backend, and a missing SDK. No error ever carries the reference or the value.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from haikeilabs.agentware.kei import model_credential as mc
from haikeilabs.agentware.kei.model_credential import (
    ModelCredentialError,
    parse_model_secret_ref,
    resolve_model_credential,
)

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "kei" / "model-secret-refs.v1.json"
CASES = json.loads(FIXTURE.read_text())
KEY = "model-key-do-not-print"

AWS_REF = "aws-secrets-manager://us-east-1/kei/model-profiles/0b7e1c2a"
AZURE_REF = "https://demo.vault.azure.net/secrets/openai"
GCP_REF = "projects/my-project/secrets/openai"


@pytest.mark.parametrize("case", CASES["valid"], ids=lambda c: c["name"])
def test_fixture_valid(case: dict[str, Any]) -> None:
    parsed = parse_model_secret_ref(case["ref"])
    got = {k: v for k, v in parsed.as_dict().items() if k in case["expect"]}
    assert got == case["expect"]
    assert set(parsed.as_dict()) >= set(case["expect"])


@pytest.mark.parametrize("case", CASES["invalid"], ids=lambda c: c["name"])
def test_fixture_invalid(case: dict[str, Any]) -> None:
    with pytest.raises(ModelCredentialError) as exc:
        parse_model_secret_ref(case["ref"])
    assert exc.value.code == "unsupported_secret_ref"
    if case["ref"]:
        assert case["ref"] not in str(exc.value)
        assert case["ref"] not in repr(exc.value)


def test_bad_reference_fails_before_any_backend_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: Any) -> Any:
        raise AssertionError("no backend call for a bad reference")

    monkeypatch.setattr(mc, "_aws_client", boom)
    with pytest.raises(ModelCredentialError, match="unsupported_secret_ref"):
        resolve_model_credential("sk-" + "a" * 40)


# --- fakes -------------------------------------------------------------------


class ClientError(Exception):
    """Shaped like botocore's ClientError."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.response = {"Error": {"Code": code, "Message": message}}


class EndpointConnectionError(Exception):
    pass


class FakeAWS:
    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result, self.error = result, error
        self.calls: list[dict[str, Any]] = []

    def get_secret_value(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.result


def aws(monkeypatch: pytest.MonkeyPatch, client: FakeAWS) -> list[tuple[str | None, float]]:
    seen: list[tuple[str | None, float]] = []

    def factory(region: str | None, timeout: float) -> FakeAWS:
        seen.append((region, timeout))
        return client

    monkeypatch.setattr(mc, "_aws_client", factory)
    return seen


class ResourceNotFoundError(Exception):
    pass


class ClientAuthenticationError(Exception):
    pass


class HttpResponseError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class Secret:
    def __init__(self, value: Any) -> None:
        self.value = value


class FakeAzure:
    def __init__(self, value: Any = KEY, error: Exception | None = None) -> None:
        self.value, self.error = value, error
        self.calls: list[tuple[str, str | None]] = []

    def get_secret(self, name: str, version: str | None = None) -> Secret:
        self.calls.append((name, version))
        if self.error:
            raise self.error
        return Secret(self.value)


def azure(monkeypatch: pytest.MonkeyPatch, client: FakeAzure) -> list[str]:
    vaults: list[str] = []

    def factory(vault_url: str, timeout: float) -> FakeAzure:
        vaults.append(vault_url)
        return client

    monkeypatch.setattr(mc, "_azure_client", factory)
    return vaults


class NotFound(Exception):  # noqa: N818 - mirrors google.api_core
    pass


class PermissionDenied(Exception):  # noqa: N818 - mirrors google.api_core
    pass


class DefaultCredentialsError(Exception):
    pass


class Payload:
    def __init__(self, data: bytes) -> None:
        self.data = data


class Response:
    def __init__(self, data: bytes) -> None:
        self.payload = Payload(data)


class FakeGCP:
    def __init__(self, data: bytes = KEY.encode(), error: Exception | None = None) -> None:
        self.data, self.error = data, error
        self.calls: list[dict[str, Any]] = []

    def access_secret_version(self, **kwargs: Any) -> Response:
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return Response(self.data)


def gcp(monkeypatch: pytest.MonkeyPatch, client: FakeGCP) -> None:
    monkeypatch.setattr(mc, "_gcp_client", lambda timeout: client)


def assert_clean(exc: ModelCredentialError, ref: str) -> None:
    for text in (str(exc), repr(exc)):
        assert ref not in text
        assert KEY not in text


# --- AWS -----------------------------------------------------------------------


class TestAWS:
    def test_reads_the_secret_string(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeAWS({"SecretString": KEY})
        seen = aws(monkeypatch, client)
        assert resolve_model_credential(AWS_REF, timeout=3.0) == KEY
        assert seen == [("us-east-1", 3.0)]
        assert client.calls == [{"SecretId": "kei/model-profiles/0b7e1c2a"}]

    def test_empty_region_uses_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = aws(monkeypatch, FakeAWS({"SecretString": KEY}))
        resolve_model_credential("aws-secrets-manager:///openai-key")
        assert seen == [(None, 10.0)]

    def test_json_is_not_unwrapped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        aws(monkeypatch, FakeAWS({"SecretString": '{"api_key": "x"}'}))
        assert resolve_model_credential(AWS_REF) == '{"api_key": "x"}'

    @pytest.mark.parametrize(
        "result, error, code",
        [
            (
                None,
                ClientError("AccessDeniedException", f"denied {AWS_REF}"),
                "secret_access_denied",
            ),
            (None, ClientError("UnrecognizedClientException", "bad token"), "secret_access_denied"),
            (None, ClientError("ResourceNotFoundException", f"no {AWS_REF}"), "secret_not_found"),
            (None, ClientError("ThrottlingException", "slow down"), "secret_backend_unavailable"),
            (
                None,
                EndpointConnectionError(f"cannot reach {AWS_REF}"),
                "secret_backend_unavailable",
            ),
            ({"SecretString": ""}, None, "secret_value_empty"),
            ({"SecretBinary": b"x"}, None, "secret_not_found"),
        ],
    )
    def test_failures(
        self,
        monkeypatch: pytest.MonkeyPatch,
        result: Any,
        error: Exception | None,
        code: str,
    ) -> None:
        aws(monkeypatch, FakeAWS(result, error))
        with pytest.raises(ModelCredentialError) as exc:
            resolve_model_credential(AWS_REF)
        assert exc.value.code == code
        assert exc.value.backend == "aws-secrets-manager"
        assert_clean(exc.value, AWS_REF)
        # The SDK's exception (which can echo the reference) is never chained.
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None or exc.value.__suppress_context__

    def test_missing_sdk_names_the_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def missing(region: str | None, timeout: float) -> Any:
            raise ImportError("No module named 'boto3'")

        monkeypatch.setattr(mc, "_aws_client", missing)
        with pytest.raises(ModelCredentialError) as exc:
            resolve_model_credential(AWS_REF)
        assert exc.value.code == "secret_backend_unavailable"
        assert "haikeilabs-agentware[aws]" in str(exc.value)


# --- Azure ---------------------------------------------------------------------


class TestAzure:
    def test_versionless_reads_the_current_version(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeAzure()
        vaults = azure(monkeypatch, client)
        assert resolve_model_credential(AZURE_REF) == KEY
        assert vaults == ["https://demo.vault.azure.net"]
        assert client.calls == [("openai", None)]

    def test_named_version(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeAzure()
        azure(monkeypatch, client)
        resolve_model_credential(AZURE_REF + "/abc123")
        assert client.calls == [("openai", "abc123")]

    @pytest.mark.parametrize(
        "value, error, code",
        [
            (
                KEY,
                ClientAuthenticationError(f"no identity for {AZURE_REF}"),
                "secret_access_denied",
            ),
            (KEY, HttpResponseError(403, f"forbidden {AZURE_REF}"), "secret_access_denied"),
            (KEY, ResourceNotFoundError(f"missing {AZURE_REF}"), "secret_not_found"),
            (KEY, HttpResponseError(503, "busy"), "secret_backend_unavailable"),
            ("", None, "secret_value_empty"),
            (None, None, "secret_value_empty"),
        ],
    )
    def test_failures(
        self, monkeypatch: pytest.MonkeyPatch, value: Any, error: Exception | None, code: str
    ) -> None:
        azure(monkeypatch, FakeAzure(value, error))
        with pytest.raises(ModelCredentialError) as exc:
            resolve_model_credential(AZURE_REF)
        assert exc.value.code == code
        assert exc.value.backend == "azure-key-vault"
        assert_clean(exc.value, AZURE_REF)


# --- GCP -----------------------------------------------------------------------


class TestGCP:
    def test_versionless_reads_latest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeGCP()
        gcp(monkeypatch, client)
        assert resolve_model_credential(GCP_REF, timeout=4.0) == KEY
        assert client.calls == [{"name": GCP_REF + "/versions/latest", "timeout": 4.0}]

    def test_named_version(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeGCP()
        gcp(monkeypatch, client)
        resolve_model_credential(GCP_REF + "/versions/3")
        assert client.calls[0]["name"] == GCP_REF + "/versions/3"

    @pytest.mark.parametrize(
        "data, error, code",
        [
            (b"", PermissionDenied(f"denied {GCP_REF}"), "secret_access_denied"),
            (b"", DefaultCredentialsError("no credentials"), "secret_access_denied"),
            (b"", NotFound(f"no {GCP_REF}"), "secret_not_found"),
            (b"", TimeoutError("slow"), "secret_backend_unavailable"),
            (b"", None, "secret_value_empty"),
            (b"\xff\xfe", None, "secret_value_empty"),
        ],
    )
    def test_failures(
        self, monkeypatch: pytest.MonkeyPatch, data: bytes, error: Exception | None, code: str
    ) -> None:
        gcp(monkeypatch, FakeGCP(data, error))
        with pytest.raises(ModelCredentialError) as exc:
            resolve_model_credential(GCP_REF)
        assert exc.value.code == code
        assert exc.value.backend == "gcp-secret-manager"
        assert_clean(exc.value, GCP_REF)


def test_reference_does_not_appear_in_the_parsed_repr() -> None:
    parsed = parse_model_secret_ref(AWS_REF)
    assert "0b7e1c2a" not in repr(parsed)
