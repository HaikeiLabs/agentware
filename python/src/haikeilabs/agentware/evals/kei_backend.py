"""Resolve an eval model from a Kei model profile through ``kei-proxy serve``.

The runner reads its model the way a deployed harness does: over the daemon's
owner-only Unix socket, authenticated with ``KEI_RUNTIME_TOKEN``.

1. A display name is looked up with the SDK socket client's
   ``list_model_profiles`` (``GET /v1/model-profiles``), which carries no
   secrets. A profile id (UUID) skips this step.
2. ``GET /v1/model-config?profile_id=`` returns the endpoint and the model.
3. The provider key comes from the audited, agent-scoped
   ``POST /v1/credentials:release`` with a ``model`` target (Kei ADR-051): the
   agent's model-profile assignment is the grant. It is released again once
   its advisory ``expires_at`` passes.

Only a daemon without the release route (404) falls back to the deprecated
``credential`` of ``GET /v1/model-config`` (ADR-051's compatibility window). A
deny, and every other refusal, fails closed. The key stays in memory only: it
is never logged, printed or put in a repr.

ADR-051 is still under review, so the release request and response are built
and read in one place (``_release_request`` / ``_read_release``).
"""

import asyncio
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from haikeilabs.agentware.kei.runtime_socket import (
    KeiProxySocketAuthorizeClient,
    KeiProxySocketError,
)

SOCKET_PATH_ENV = "KEI_RUNTIME_SOCKET_PATH"
TOKEN_ENV = "KEI_RUNTIME_TOKEN"
SOCKET_TIMEOUT = 10.0
"""Seconds; the daemon resolves the profile from the control plane in up to 10s."""

RELEASE_ROUTE = "/v1/credentials:release"
RELEASE_REQUEST_SCHEMA = "kei.credential-release-request/v1"
RELEASE_RESPONSE_SCHEMA = "kei.credential-release-response/v1"
RELEASE_CALLER = {"harness": "agentware-evals", "origin": "automation", "session_ref": "eval-run"}
MODEL_KEY_KIND = "model_api_key"

SOURCE_RELEASE = "release"
SOURCE_MODEL_CONFIG = "model-config"
"""The route-missing fallback: the deprecated key in ``GET /v1/model-config``."""


class KeiModelError(RuntimeError):
    """The Kei model profile could not be resolved. Messages carry no secrets."""


@dataclass
class KeiModelCredential:
    """The model key of one Kei profile, released again when it expires."""

    profile_id: str
    source: str
    """``release``, or ``model-config`` for the route-missing fallback."""
    expires_at: datetime | None
    _key: str = field(repr=False)
    _env: Mapping[str, str] = field(repr=False)
    seen: set[str] = field(default_factory=set, repr=False)
    """Every key this run has held, for scrubbing outputs."""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if self._key:
            self.seen.add(self._key)

    def current(self, now: datetime | None = None) -> str:
        """The key to use now; a released key past ``expires_at`` is released again.

        Raises ``KeiModelError`` when the re-release is refused: the run must
        stop calling the model, never reuse the old key.
        """
        with self._lock:
            moment = now or datetime.now(timezone.utc)
            if self.source == SOURCE_RELEASE and self.expires_at and moment >= self.expires_at:
                released = _release(self.profile_id, _connection(self._env))
                if released is None:
                    raise KeiModelError("kei-proxy no longer serves the model credential release")
                self._key, self.expires_at = released
                if self._key:
                    self.seen.add(self._key)
            return self._key


@dataclass(frozen=True)
class KeiModelConfig:
    endpoint: str
    model: str
    profile_id: str
    credential: KeiModelCredential = field(repr=False)


def is_profile_id(value: str) -> bool:
    try:
        return uuid.UUID(value) != uuid.UUID(int=0)
    except ValueError:
        return False


def resolve_kei_model(
    selector: str, *, agent_id: str = "", env: Mapping[str, str]
) -> KeiModelConfig:
    """Resolve ``selector`` (a profile id or display name) to its model config.

    ``agent_id`` scopes the profile lookup; empty means the runtime's own
    agent. The release is always for the runtime's own agent (ADR-051).
    """
    socket_path, token = _connection(env)
    profile_id = (
        selector
        if is_profile_id(selector)
        else _profile_id_by_name(selector, agent_id, socket_path, env)
    )
    query = {"profile_id": profile_id, **({"agent_id": agent_id} if agent_id else {})}
    status_code, body = _request(
        (socket_path, token), "GET", f"/v1/model-config?{urlencode(query)}"
    )
    if not 200 <= status_code < 300:
        raise KeiModelError(f"kei-proxy model-config answered {status_code} ({_error_code(body)})")
    if not isinstance(body, dict):
        raise KeiModelError("kei-proxy returned a malformed model-config (not a JSON object)")
    status = body.get("status")
    if status in ("no_profile", "profile_revoked"):
        raise KeiModelError(
            f"kei-proxy answered status={status} for model profile {profile_id}: "
            "it is not an active profile assigned to this runtime's agent"
        )
    endpoint, model = body.get("endpoint"), body.get("model")
    if not (isinstance(endpoint, str) and endpoint and isinstance(model, str) and model):
        raise KeiModelError("kei-proxy returned a malformed model-config (no endpoint or model)")

    released = _release(profile_id, (socket_path, token))
    if released is not None:
        key, expires_at = released
        credential = KeiModelCredential(profile_id, SOURCE_RELEASE, expires_at, key, env)
    else:
        # Compatibility window only: a daemon with no release route.
        listed = body.get("credential")
        credential = KeiModelCredential(
            profile_id, SOURCE_MODEL_CONFIG, None, listed if isinstance(listed, str) else "", env
        )
    return KeiModelConfig(
        endpoint=endpoint.rstrip("/"), model=model, profile_id=profile_id, credential=credential
    )


def _connection(env: Mapping[str, str]) -> tuple[str, str]:
    socket_path = env.get(SOCKET_PATH_ENV, "").strip()
    if not socket_path:
        # Explicit, as for the SDK selector: no default socket is guessed.
        raise KeiModelError(f"{SOCKET_PATH_ENV} is not set; start kei-proxy serve and set it")
    token = env.get(TOKEN_ENV, "").strip()
    if not token:
        raise KeiModelError(f"{TOKEN_ENV} is not set")
    return socket_path, token


def _release_request(profile_id: str) -> dict[str, Any]:
    return {
        "schema": RELEASE_REQUEST_SCHEMA,
        "model": {"profile_id": profile_id},
        "resource": f"model:{profile_id}",
        "caller": dict(RELEASE_CALLER),
    }


def _read_release(profile_id: str, body: Any) -> tuple[str, datetime | None]:
    """``(key, expires_at)`` from an allow; raises on a deny or a bad body."""
    if not isinstance(body, dict) or body.get("schema") != RELEASE_RESPONSE_SCHEMA:
        raise KeiModelError("kei-proxy returned a malformed credential release response")
    if body.get("decision") != "allow":
        reason = body.get("reason_code") or "no reason_code"
        raise KeiModelError(
            f"kei-proxy denied the model credential release for {profile_id} ({reason})"
        )
    cred = body.get("credential")
    if (
        not isinstance(cred, dict)
        or cred.get("kind") != MODEL_KEY_KIND
        or cred.get("profile_id") != profile_id
    ):
        raise KeiModelError("kei-proxy released a credential that is not this model profile's key")
    token = cred.get("access_token")
    key = token if isinstance(token, str) else ""
    if cred.get("auth_type") == "api_key" and not key:
        raise KeiModelError("kei-proxy allowed the release of an api_key profile without a key")
    return key, _timestamp(cred.get("expires_at"))


def _release(profile_id: str, conn: tuple[str, str]) -> tuple[str, datetime | None] | None:
    """The released key, or ``None`` when the daemon has no release route (404)."""
    status_code, body = _request(conn, "POST", RELEASE_ROUTE, _release_request(profile_id))
    if status_code == 404:
        return None
    if not 200 <= status_code < 300:
        raise KeiModelError(
            f"kei-proxy credential release answered {status_code} ({_error_code(body)}); "
            "model credential release needs a kei-proxy with the model target (ADR-051)"
        )
    return _read_release(profile_id, body)


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _profile_id_by_name(name: str, agent_id: str, socket_path: str, env: Mapping[str, str]) -> str:
    client = KeiProxySocketAuthorizeClient(socket_path, timeout=SOCKET_TIMEOUT, env=env)
    try:
        profiles = asyncio.run(client.list_model_profiles(agent_id or None))
    except KeiProxySocketError as exc:
        raise KeiModelError(f"listing model profiles failed: {exc}") from None
    matches = [p for p in profiles if p.get("display_name") == name]
    if not matches:
        known = sorted({str(p.get("display_name")) for p in profiles})
        raise KeiModelError(
            f"model profile {name!r} is not assigned to this runtime's agent; assigned: {known}"
        )
    if len(matches) > 1:
        ids = sorted(str(p.get("profile_id")) for p in matches)
        raise KeiModelError(
            f"{len(matches)} assigned profiles are named {name!r} ({', '.join(ids)}); "
            "set kei_model_profile to the profile id"
        )
    profile_id = str(matches[0].get("profile_id", ""))
    if not is_profile_id(profile_id):
        raise KeiModelError(f"kei-proxy listed model profile {name!r} without a valid id")
    return profile_id


def _request(
    conn: tuple[str, str], method: str, path: str, json_body: dict[str, Any] | None = None
) -> tuple[int, Any]:
    socket_path, token = conn
    try:
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=socket_path),
            base_url="http://kei-proxy",
            headers={"Authorization": f"Bearer {token}"},
            timeout=SOCKET_TIMEOUT,
            # Ambient HTTP(S)_PROXY must never reroute a socket request.
            trust_env=False,
            follow_redirects=False,
        ) as client:
            response = client.request(method, path, json=json_body)
    except (httpx.HTTPError, OSError) as exc:
        raise KeiModelError(
            f"the kei-proxy daemon is unreachable at socket {socket_path} ({type(exc).__name__})"
        ) from None
    try:
        body = response.json()
    except ValueError:
        body = None
    return response.status_code, body


def _error_code(body: Any) -> str:
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("code") or "no code")
    return "no code"
