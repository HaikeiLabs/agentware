"""Resolve an eval model from a Kei model profile through ``kei-proxy serve``.

The runner reads its model the way a deployed harness does: over the daemon's
owner-only Unix socket, authenticated with ``KEI_RUNTIME_TOKEN``.

1. A display name is looked up with the SDK socket client's
   ``list_model_profiles`` (``GET /v1/model-profiles``), which carries no
   secrets. A profile id (UUID) skips this step.
2. ``GET /v1/model-config?profile_id=`` returns the endpoint, the model and,
   for an ``api_key`` profile, the provider ``credential``. The SDK client's
   ``model_config`` strips that credential on purpose, so this module reads the
   route itself, the same route a deployed harness reads its model from, and keeps the
   credential in memory only: it is never logged, printed or put in a repr.
"""

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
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


class KeiModelError(RuntimeError):
    """The Kei model profile could not be resolved. Messages carry no secrets."""


@dataclass(frozen=True)
class KeiModelConfig:
    endpoint: str
    model: str
    profile_id: str
    credential: str = field(default="", repr=False)
    """The provider key of an ``api_key`` profile; empty for ``auth_type: none``."""


def is_profile_id(value: str) -> bool:
    try:
        return uuid.UUID(value) != uuid.UUID(int=0)
    except ValueError:
        return False


def resolve_kei_model(
    selector: str, *, agent_id: str = "", env: Mapping[str, str]
) -> KeiModelConfig:
    """Resolve ``selector`` (a profile id or display name) to its model config.

    ``agent_id`` scopes both requests to that agent; empty means the runtime's
    own agent, which kei-proxy discovers from the installation credential.
    """
    socket_path = env.get(SOCKET_PATH_ENV, "").strip()
    if not socket_path:
        # Explicit, as for the SDK selector: no default socket is guessed.
        raise KeiModelError(f"{SOCKET_PATH_ENV} is not set; start kei-proxy serve and set it")
    if not env.get(TOKEN_ENV, "").strip():
        raise KeiModelError(f"{TOKEN_ENV} is not set")
    profile_id = (
        selector
        if is_profile_id(selector)
        else _profile_id_by_name(selector, agent_id, socket_path, env)
    )
    body = _model_config(profile_id, agent_id, socket_path, env)
    status = body.get("status")
    if status in ("no_profile", "profile_revoked"):
        raise KeiModelError(
            f"kei-proxy answered status={status} for model profile {profile_id}: "
            "it is not an active profile assigned to this runtime's agent"
        )
    endpoint, model, credential = body.get("endpoint"), body.get("model"), body.get("credential")
    if not (isinstance(endpoint, str) and endpoint and isinstance(model, str) and model):
        raise KeiModelError("kei-proxy returned a malformed model-config (no endpoint or model)")
    return KeiModelConfig(
        endpoint=endpoint.rstrip("/"),
        model=model,
        profile_id=profile_id,
        credential=credential if isinstance(credential, str) else "",
    )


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


def _model_config(
    profile_id: str, agent_id: str, socket_path: str, env: Mapping[str, str]
) -> dict[str, Any]:
    query = {"profile_id": profile_id, **({"agent_id": agent_id} if agent_id else {})}
    try:
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=socket_path),
            base_url="http://kei-proxy",
            headers={"Authorization": f"Bearer {env[TOKEN_ENV].strip()}"},
            timeout=SOCKET_TIMEOUT,
            # Ambient HTTP(S)_PROXY must never reroute a socket request.
            trust_env=False,
            follow_redirects=False,
        ) as client:
            response = client.get(f"/v1/model-config?{urlencode(query)}")
    except (httpx.HTTPError, OSError) as exc:
        raise KeiModelError(
            f"the kei-proxy daemon is unreachable at socket {socket_path} ({type(exc).__name__})"
        ) from None
    try:
        body = response.json()
    except ValueError:
        body = None
    if not 200 <= response.status_code < 300:
        raise KeiModelError(
            f"kei-proxy model-config answered {response.status_code} ({_error_code(body)})"
        )
    if not isinstance(body, dict):
        raise KeiModelError("kei-proxy returned a malformed model-config (not a JSON object)")
    return body


def _error_code(body: Any) -> str:
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("code") or "no code")
    return "no code"
