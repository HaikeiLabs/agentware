"""A client for the ``kei-proxy serve`` daemon over its Unix socket.

``kei-proxy serve`` listens on a Unix socket (``KEI_RUNTIME_SOCKET_PATH``,
default ``/run/kei-proxy/runtime.sock``). This module is the Python
counterpart of the TypeScript SDK's ``KeiProxySocketAuthorizeClient``
(``typescript/src/kei/socketAuthorizeClient.ts``) and covers the routes a
harness needs:

- ``PUT`` / ``DELETE /v1/session``: open and close a named runtime session
  (``kei.session/v2``) for an explicit identity: a user, named by
  ``source`` / ``external_id`` (:class:`KeiProxySocketIdentity`), or a Kei
  service principal, named by ``service_principal_name`` or
  ``service_principal_id`` (:class:`KeiProxyServicePrincipalIdentity`), for
  a headless bot that acts as itself rather than for a user. The daemon
  resolves the subject from that identity; requests in the session carry
  ``X-Kei-Session`` and never name the subject themselves.
- ``POST /v1/authorize``: one ``kei.authorize-request/v1`` decision.
- ``POST /v1/credentials:release``: a credential release in a named session.
- ``GET /v1/models`` and ``POST /v1/chat/completions``: the model routes,
  each call made inside a session so the daemon authorizes and audits
  ``model.invoke`` for the session's user.
- ``GET /v1/policy-bundle/status``: which bundle the daemon holds.

Fail-closed contract: an unreachable daemon, a timeout, a non-2xx answer, a
body that is not a JSON object, or a response with the wrong schema raises
:class:`KeiProxySocketError`. It subclasses
:class:`~haikeilabs.agentware.kei.evaluator.KeiProxyAuthorizeError`, so
:class:`~haikeilabs.agentware.kei.KeiProxyEvaluator` turns every one of them into a
DENY with the matching reason class. A session the daemon no longer knows
(``session_not_found``) is reopened once; a second miss fails closed.

Security contract: requests carry the runtime token (``KEI_RUNTIME_TOKEN``) in
the ``Authorization`` header and nowhere else. It is read per request, never
stored on the client, and never appears in a log line, an error message or a
repr. Errors carry only the daemon's error *code*: daemon messages and
response bodies are never copied into them.
"""

import asyncio
import concurrent.futures
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple, TypeVar
from urllib.parse import urlencode

import httpx

from ..middleware.types import CallerContext
from .auth import BOOTSTRAP_TOKEN_ENV
from .evaluator import AuthorizationClient, KeiProxyAuthorizeError

__all__ = [
    "AGENT_CONFIG_SCHEMA",
    "AUTHORIZE_REQUEST_SCHEMA",
    "AUTHORIZE_RESPONSE_SCHEMA",
    "CREDENTIAL_RELEASE_REQUEST_SCHEMA",
    "CREDENTIAL_RELEASE_RESPONSE_SCHEMA",
    "DEFAULT_MODEL_TIMEOUT",
    "DEFAULT_RUNTIME_SOCKET_PATH",
    "DEFAULT_SOCKET_TIMEOUT",
    "PARENT_AGENT_RUN_ID_ENV",
    "PARENT_ENV_PREFIX",
    "PARENT_INSTALLATION_ID_ENV",
    "PARENT_TRACE_SESSION_ID_ENV",
    "POLICY_BUNDLE_STATUS_SCHEMA",
    "RUNTIME_SOCKET_PATH_ENV",
    "SESSION_HEADER",
    "SESSION_ID_ENV",
    "SESSION_NOT_FOUND",
    "SESSION_SCHEMA",
    "SERVICE_PRINCIPAL_ID_ENV",
    "SERVICE_PRINCIPAL_NAME_ENV",
    "SessionTrace",
    "KeiProxySocketAuthorizationClient",
    "KeiProxySocketAuthorizeClient",
    "KeiProxySocketError",
    "KeiProxySocketIdentity",
    "KeiProxySocketSession",
    "KeiProxyServicePrincipalIdentity",
    "SessionIdentity",
    "select_authorization_client",
]

DEFAULT_RUNTIME_SOCKET_PATH = "/run/kei-proxy/runtime.sock"
RUNTIME_SOCKET_PATH_ENV = "KEI_RUNTIME_SOCKET_PATH"
SERVICE_PRINCIPAL_NAME_ENV = "KEI_SERVICE_PRINCIPAL_NAME"
SERVICE_PRINCIPAL_ID_ENV = "KEI_SERVICE_PRINCIPAL_ID"
SESSION_HEADER = "X-Kei-Session"
SESSION_SCHEMA = "kei.session/v2"
AUTHORIZE_REQUEST_SCHEMA = "kei.authorize-request/v1"
AUTHORIZE_RESPONSE_SCHEMA = "kei.authorize-response/v1"
CREDENTIAL_RELEASE_REQUEST_SCHEMA = "kei.credential-release-request/v1"
CREDENTIAL_RELEASE_RESPONSE_SCHEMA = "kei.credential-release-response/v1"
POLICY_BUNDLE_STATUS_SCHEMA = "kei.policy-bundle-status/v1"
AGENT_CONFIG_SCHEMA = "kei.agent-config/v1"
SESSION_NOT_FOUND = "session_not_found"
INVALID_REQUEST = "invalid_request"
"""The daemon's code for a request it refuses to decode."""
TRACE_FEATURE = "trace_v1"
"""Session feature of a daemon that accepts trace on authorize and credential release."""

SESSION_ID_ENV = "KEI_SESSION_ID"
"""Environment variable that names the harness session; :meth:`spawn_env` removes it."""
PARENT_INSTALLATION_ID_ENV = "KEI_PARENT_INSTALLATION_ID"
"""Environment variable naming the installation that spawned the harness."""
PARENT_TRACE_SESSION_ID_ENV = "KEI_PARENT_TRACE_SESSION_ID"
"""Environment variable naming the trace session the harness records into."""
PARENT_AGENT_RUN_ID_ENV = "KEI_PARENT_AGENT_RUN_ID"
"""Environment variable naming the SDK run that spawned the harness."""
PARENT_ENV_PREFIX = "KEI_PARENT_"
"""Prefix covering every inherited parent variable; :meth:`spawn_env` removes them all."""

DEFAULT_SOCKET_TIMEOUT = 10.0
DEFAULT_MODEL_TIMEOUT = 120.0
_PROXY_INSTALL_COMMAND = (
    'curl -fsSL https://haikeilabs.com/install.sh | sh -s -- --proxy-only -d "$HOME/.local/bin"'
)

# The Unix-socket transport ignores the host; it only has to be a valid URL.
_BASE_URL = "http://kei-proxy"

_T = TypeVar("_T")


class KeiProxySocketError(KeiProxyAuthorizeError):
    """A daemon call that produced no usable answer. Callers fail closed.

    ``reason_class`` is one of
    :data:`~haikeilabs.agentware.kei.evaluator.REASON_CLASSES`. ``code`` is the
    daemon's error code (``{"error": {"code": ...}}``) when it sent one, e.g.
    ``invalid_runtime_token`` or ``session_not_found``.
    """

    def __init__(
        self, reason_class: str, detail: str, code: str = "", status_code: int = 0
    ) -> None:
        super().__init__(reason_class, detail)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class KeiProxySocketIdentity:
    """Who a runtime session is for: a harness ``source`` and its user id there."""

    source: str
    external_id: str


@dataclass(frozen=True)
class KeiProxyServicePrincipalIdentity:
    """A Kei service principal a runtime session is for, by name or by id.

    Exactly one of ``name`` and ``id`` is set; anything else raises
    ``ValueError``. The session opened for it sends only
    ``service_principal_name`` or ``service_principal_id``: no user, source
    or external id. The daemon refuses (``invalid_session``) a principal that
    is missing, disabled, expired or not bound to this runtime's agent.
    """

    name: str = ""
    id: str = ""

    def __post_init__(self) -> None:
        name_set = isinstance(self.name, str) and bool(self.name.strip())
        id_set = isinstance(self.id, str) and bool(self.id.strip())
        if name_set == id_set:
            raise ValueError("a service principal needs exactly one non-empty name or id")

    def session_fields(self) -> dict[str, str]:
        """The selector sent in the ``kei.session/v2`` body."""
        if self.name:
            return {"service_principal_name": self.name}
        return {"service_principal_id": self.id}


SessionIdentity = KeiProxySocketIdentity | KeiProxyServicePrincipalIdentity
"""Who a runtime session is for: a user (source/external id) or a service principal."""


class SessionTrace(NamedTuple):
    """Where a spawned harness's records should land, as the daemon reported it."""

    installation_id: str
    trace_session_id: str


@dataclass(frozen=True)
class KeiProxySocketSession:
    """A named daemon session, as ``PUT /v1/session`` returned it.

    A user session carries ``source`` and ``external_id``; a service-principal
    session leaves them empty and carries ``service_principal``.
    ``accepts_trace`` is whether the daemon listed ``trace_v1`` in the session's
    ``features``: only then are agent run IDs sent, because an older kei-proxy
    refuses a request that carries them.
    """

    source: str
    external_id: str
    session_id: str
    service_principal: KeiProxyServicePrincipalIdentity | None = None
    accepts_trace: bool = False

    @property
    def identity(self) -> SessionIdentity:
        if self.service_principal is not None:
            return self.service_principal
        return KeiProxySocketIdentity(self.source, self.external_id)

    @property
    def is_named(self) -> bool:
        """Whether this session names its subject and has a daemon session id."""
        if not self.session_id:
            return False
        if self.service_principal is not None:
            return True
        return bool(self.source) and bool(self.external_id)


def _session_key(identity: SessionIdentity) -> tuple[str, str, str]:
    """The session-cache key: user and service-principal identities never collide."""
    if isinstance(identity, KeiProxyServicePrincipalIdentity):
        if identity.name:
            return ("service_principal", "name", identity.name)
        return ("service_principal", "id", identity.id)
    return ("user", identity.source, identity.external_id)


def _trace_from_body(body: dict[str, Any]) -> SessionTrace | None:
    """Validate a ``GET /v1/session`` answer and return its trace position.

    ``None`` when the daemon returned none. A position that is not an object,
    or that is missing either field, is malformed: kei-proxy ignores a partial
    parent set, so it must never be returned.
    """
    session_id = body.get("session_id")
    if body.get("schema") != SESSION_SCHEMA or not isinstance(session_id, str) or not session_id:
        raise KeiProxySocketError("malformed_response", "the daemon returned an invalid session")
    raw = body.get("trace")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise KeiProxySocketError(
            "malformed_response", "the daemon returned an invalid session trace"
        )
    installation_id = raw.get("installation_id")
    trace_session_id = raw.get("trace_session_id")
    if (
        not isinstance(installation_id, str)
        or not installation_id
        or not isinstance(trace_session_id, str)
        or not trace_session_id
    ):
        raise KeiProxySocketError(
            "malformed_response", "the daemon returned an invalid session trace"
        )
    return SessionTrace(installation_id, trace_session_id)


class KeiProxySocketAuthorizeClient:
    """Async client for the kei-proxy daemon's Unix socket.

    One session is cached per ``(source, external_id)``, as in the TypeScript
    SDK, and one per service principal. Every method raises :class:`KeiProxySocketError` instead of returning
    a partial answer.
    """

    def __init__(
        self,
        socket_path: str | None = None,
        timeout: float = DEFAULT_SOCKET_TIMEOUT,
        model_timeout: float = DEFAULT_MODEL_TIMEOUT,
        env: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Build a client.

        Args:
            socket_path: The daemon's socket. Defaults to
                ``$KEI_RUNTIME_SOCKET_PATH``, then
                :data:`DEFAULT_RUNTIME_SOCKET_PATH`.
            timeout: Seconds for session, authorize and status calls.
            model_timeout: Seconds for model calls.
            env: Where ``KEI_RUNTIME_TOKEN`` and the socket path are read.
                Defaults to ``os.environ``; the token is read on every request.
            transport: Replaces the Unix-socket transport (tests).
        """
        source = os.environ if env is None else env
        self._socket_path = (
            socket_path or source.get(RUNTIME_SOCKET_PATH_ENV) or (DEFAULT_RUNTIME_SOCKET_PATH)
        )
        self._timeout = timeout
        self._model_timeout = model_timeout
        self._env = env
        self._transport = transport
        self._sessions: dict[tuple[str, str, str], KeiProxySocketSession] = {}

    def __repr__(self) -> str:
        return f"{type(self).__name__}(socket_path={self._socket_path!r})"

    @property
    def socket_path(self) -> str:
        return self._socket_path

    # Sessions -------------------------------------------------------------

    async def open_session(self, identity: SessionIdentity) -> KeiProxySocketSession:
        """Create, or reuse, the daemon session for ``identity``.

        A :class:`KeiProxySocketIdentity` opens a user session
        (``source``/``external_id``); a :class:`KeiProxyServicePrincipalIdentity`
        opens a service-principal session that sends only its name or id.
        """
        principal: KeiProxyServicePrincipalIdentity | None = None
        if isinstance(identity, KeiProxyServicePrincipalIdentity):
            principal = identity
            source = external_id = ""
            request: dict[str, Any] = {"schema": SESSION_SCHEMA, **identity.session_fields()}
        else:
            source, external_id = identity.source, identity.external_id
            if not isinstance(source, str) or not source.strip():
                raise ValueError("a socket session needs a non-empty source")
            if not isinstance(external_id, str) or not external_id.strip():
                raise ValueError("a socket session needs a non-empty external_id")
            request = {"schema": SESSION_SCHEMA, "source": source, "external_id": external_id}
        key = _session_key(identity)
        cached = self._sessions.get(key)
        if cached is not None:
            return cached
        body = _json_object(await self._send("PUT", "/v1/session", json_body=request))
        session_id = body.get("session_id")
        if (
            body.get("schema") != SESSION_SCHEMA
            or not isinstance(session_id, str)
            or not session_id
        ):
            raise KeiProxySocketError(
                "malformed_response", "the daemon returned an invalid session"
            )
        features = body.get("features")
        session = KeiProxySocketSession(
            source,
            external_id,
            session_id,
            principal,
            accepts_trace=isinstance(features, list) and TRACE_FEATURE in features,
        )
        self._sessions[key] = session
        return session

    async def close_session(self, session: KeiProxySocketSession) -> None:
        """End ``session`` on the daemon. A session the daemon already ended is not an error."""
        self._forget(session)
        response = await self._send("DELETE", "/v1/session", session_id=session.session_id)
        if response.status_code == 404 and _error_code(response) == SESSION_NOT_FOUND:
            return
        _check_status(response)

    def forget_session(self, identity: SessionIdentity) -> None:
        """Drop the cached session for ``identity``; the next call opens a new one."""
        self._sessions.pop(_session_key(identity), None)

    # SpawnEnv -------------------------------------------------------------

    async def spawn_env(
        self,
        session: KeiProxySocketSession,
        caller: CallerContext,
        base: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Return the environment to start a spawned harness with.

        The harness's records land in the caller's trace session: the helper
        asks the daemon where ``session``'s trace position is
        (``GET /v1/session``), removes :data:`SESSION_ID_ENV` and every
        inherited :data:`PARENT_ENV_PREFIX` variable from ``base``, and adds
        the three parent variables when — and only when — the daemon returned
        a trace position. ``base=None`` means the process environment, as
        ``subprocess.Popen`` does. The result is a fresh dict; ``base`` is
        never modified.

        The helper starts no process and mints no run: the caller's own
        ``agent_run_id`` is handed on unchanged and ``delegate()`` is not
        called — the child's run is minted by kei-proxy when the child
        harness authorizes its first call. A caller without an
        ``agent_run_id`` while the daemon returned a trace position is
        refused: kei-proxy ignores a partial parent set, so an environment
        that looks parented but is not is never returned.

        An expired session is reopened once, as authorize does. A second
        miss, a malformed session answer, or a trace position missing either
        field fails closed with :class:`KeiProxySocketError`.
        """
        if not session.is_named:
            raise ValueError("spawn env needs an explicit named session")
        child: dict[str, str] = dict(os.environ) if base is None else dict(base)
        for key in [k for k in child if k == SESSION_ID_ENV or k.startswith(PARENT_ENV_PREFIX)]:
            del child[key]
        trace = await self.resolve_session_trace(session)
        if trace is None:
            return child
        if not caller.agent_run_id:
            raise ValueError(
                "spawn env needs a caller with an agent run id when the daemon returned a trace position"
            )
        child[PARENT_INSTALLATION_ID_ENV] = trace.installation_id
        child[PARENT_TRACE_SESSION_ID_ENV] = trace.trace_session_id
        child[PARENT_AGENT_RUN_ID_ENV] = caller.agent_run_id
        return child

    async def resolve_session_trace(self, session: KeiProxySocketSession) -> SessionTrace | None:
        """Return the canonical session trace position, if the daemon has one.

        ``None`` means the daemon returned no trace position and the harness
        runs unparented.
        """

        def call(session_id: str) -> Awaitable[httpx.Response]:
            return self._send("GET", "/v1/session", session_id=session_id)

        response = await self._with_session(session, call)
        return _trace_from_body(_json_object(response))

    # Authorize ------------------------------------------------------------

    async def authorize(
        self,
        session: KeiProxySocketSession,
        *,
        tool: str,
        action: str = "",
        resource: str = "",
        span_id: str = "",
        parent_span: str = "",
        delegation_depth: int = 0,
        agent_run_id: str = "",
        parent_agent_run_id: str = "",
        framework: str = "",
        tool_args_digest: str = "",
        connector_id: str = "",
        capability: str = "",
        binding_version: str = "",
        tool_args: Mapping[str, Any] | None = None,
        tool_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ask the daemon for one decision in ``session``.

        Returns the ``kei.authorize-response/v1`` object (``decision`` plus
        ``reason_code``, ``reason``, ``policy_id``, ``enrollment`` ...). Only
        ``permit``/``allow`` is an allow; a ``deny`` is returned, not raised.
        The request names no user or agent: the daemon decides identity from
        the authenticated session. Optionally, ``connector_id`` and
        ``capability`` together with a non-empty ``resource`` request an
        exact connector target using the daemon's strict ``connector`` object.
        ``tool_args`` and ``tool_context`` are local-only inputs for a registered
        connector plan; they are not sent to the control plane or audit stream.
        ``binding_version`` is the optional version of the connector-to-tool
        binding the caller was built against; when set, the daemon denies with
        ``binding_stale`` if it serves a different binding.
        """
        if not session.is_named:
            raise ValueError("socket authorize needs an explicit named session")
        if not isinstance(connector_id, str) or not isinstance(capability, str):
            raise ValueError("connector_id and capability must be strings")
        if bool(connector_id) != bool(capability):
            raise ValueError("connector_id and capability must be provided together")
        if connector_id and (not connector_id.strip() or not capability.strip()):
            raise ValueError("connector_id and capability must be non-empty")
        if connector_id and (not isinstance(resource, str) or not resource.strip()):
            raise ValueError("an exact connector target requires a non-empty resource")

        request: dict[str, Any] = {"schema": AUTHORIZE_REQUEST_SCHEMA, "tool": tool}
        if connector_id:
            request["connector"] = {"connector_id": connector_id, "capability": capability}
        optional: dict[str, Any] = {
            "action": action,
            "resource": resource,
            "span_id": span_id,
            "parent_span": parent_span,
            "delegation_depth": delegation_depth,
            "framework": framework,
            "tool_args_digest": tool_args_digest,
            "binding_version": binding_version,
        }
        request.update({k: v for k, v in optional.items() if v})
        if tool_args is not None:
            request["tool_args"] = dict(tool_args)
        if tool_context is not None:
            request["tool_context"] = dict(tool_context)

        for attempt in range(2):
            sent_trace = _set_trace(request, session, agent_run_id, parent_agent_run_id)
            try:
                response = _json_object(
                    await self._send(
                        "POST", "/v1/authorize", session_id=session.session_id, json_body=request
                    )
                )
            except KeiProxySocketError as exc:
                if attempt == 0 and _needs_reopen(exc, sent_trace):
                    session = await self._reopen(session)
                    continue
                raise
            if response.get("schema") != AUTHORIZE_RESPONSE_SCHEMA or not isinstance(
                response.get("decision"), str
            ):
                raise KeiProxySocketError(
                    "malformed_response", "the daemon returned an invalid authorize response"
                )
            if attempt == 0 and response.get("reason_code") == SESSION_NOT_FOUND:
                session = await self._reopen(session)
                continue
            return response
        raise KeiProxySocketError("proxy_error", "socket authorize failed closed")

    # Credential release ---------------------------------------------------

    async def release_credential(
        self,
        session: KeiProxySocketSession,
        *,
        connector_id: str = "",
        capability: str = "",
        resource: str,
        tool: str = "",
        span_id: str = "",
        parent_span: str = "",
        delegation_depth: int = 0,
        agent_run_id: str = "",
        parent_agent_run_id: str = "",
        framework: str = "",
        tool_args_digest: str = "",
        tool_args: Mapping[str, Any] | None = None,
        tool_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Pull a session credential from the daemon after an allow decision.

        A deny is returned as a dict with ``reason_code``, not raised.
        Transport failures raise :class:`KeiProxySocketError`. The credential
        value must never be logged or printed. For a registered connector tool,
        ``tool_args`` and ``tool_context`` let the local runtime independently
        re-derive and authorize the complete plan before releasing the token.
        They remain on the tenant-local socket and are not included in audit.

        For a registered ``connector_binding`` tool, ``connector_id`` and
        ``capability`` may both be left empty: kei-proxy 0.12.0 or later then
        derives the connector from the tool's binding and the capability from
        its plan, so the request carries no ``connector`` object. That form
        needs ``tool`` and ``tool_args``. Either both of ``connector_id`` and
        ``capability`` are set or neither is; anything else raises
        ``ValueError`` before any request.
        """
        if not session.is_named:
            raise ValueError("socket release_credential needs an explicit named session")
        if bool(connector_id) != bool(capability):
            raise ValueError("connector_id and capability must be provided together")
        if not connector_id and (not tool or tool_args is None):
            raise ValueError("a release without a connector needs the bound tool and its tool_args")
        request: dict[str, Any] = {
            "schema": CREDENTIAL_RELEASE_REQUEST_SCHEMA,
            "resource": resource,
        }
        if connector_id:
            request["connector"] = {"connector_id": connector_id, "capability": capability}
        if tool:
            request["tool"] = tool
        optional: dict[str, Any] = {
            "span_id": span_id,
            "parent_span": parent_span,
            "delegation_depth": delegation_depth,
            "framework": framework,
            "tool_args_digest": tool_args_digest,
        }
        request.update({k: v for k, v in optional.items() if v})
        if tool_args is not None:
            request["tool_args"] = dict(tool_args)
        if tool_context is not None:
            request["tool_context"] = dict(tool_context)

        for attempt in range(2):
            sent_trace = _set_trace(request, session, agent_run_id, parent_agent_run_id)
            try:
                response = _json_object(
                    await self._send(
                        "POST",
                        "/v1/credentials:release",
                        session_id=session.session_id,
                        json_body=request,
                    )
                )
            except KeiProxySocketError as exc:
                if attempt == 0 and _needs_reopen(exc, sent_trace):
                    session = await self._reopen(session)
                    continue
                raise
            if response.get("schema") != CREDENTIAL_RELEASE_RESPONSE_SCHEMA or not isinstance(
                response.get("decision"), str
            ):
                raise KeiProxySocketError(
                    "malformed_response",
                    "the daemon returned an invalid credential release response",
                )
            if attempt == 0 and response.get("reason_code") == SESSION_NOT_FOUND:
                session = await self._reopen(session)
                continue
            return response
        raise KeiProxySocketError("proxy_error", "socket credential release failed closed")

    # Agent config ---------------------------------------------------------

    async def agent_config(self) -> dict[str, Any]:
        """The platform configuration of this runtime's agent (``GET /v1/agent-config``).

        A ``kei.agent-config/v1`` object: the assigned ``model_profile`` (when
        there is one) and the ``connectors`` bound to the agent, each with
        the ``connector_binding`` tools routed through it. Metadata only:
        credential and secret-reference fields are removed before returning.
        Needs kei-proxy 0.12.0 or later; an older daemon answers 404
        (``proxy_error``), and a daemon without a fresh v2 bundle answers 503
        (``proxy_error`` with code ``agent_config_unavailable``).
        """
        body = _json_object(await self._send("GET", "/v1/agent-config"))
        if body.get("schema") != AGENT_CONFIG_SCHEMA or not isinstance(
            body.get("connectors"), list
        ):
            raise KeiProxySocketError(
                "malformed_response", "the daemon returned an invalid agent config"
            )
        return _without_model_secrets(body)

    # Model routes ---------------------------------------------------------

    async def model_config(
        self, agent_id: str | None = None, profile_id: str | None = None
    ) -> dict[str, Any]:
        """Fetch selected model config using agent_id/profile_id query parameters.

        Credential and API-key fields are removed before returning the config.
        """
        query = {k: v for k, v in {"agent_id": agent_id, "profile_id": profile_id}.items() if v}
        path = "/v1/model-config" + (f"?{urlencode(query)}" if query else "")
        body = _json_object(await self._send("GET", path, timeout=self._timeout))
        return _without_model_secrets(body)

    async def list_model_profiles(self, agent_id: str | None = None) -> list[dict[str, Any]]:
        """List assigned profiles (``GET /v1/model-profiles?agent_id=``), without secrets."""
        query = {"agent_id": agent_id} if agent_id else {}
        path = "/v1/model-profiles" + (f"?{urlencode(query)}" if query else "")
        body = _json_object(await self._send("GET", path, timeout=self._timeout))
        profiles = body.get("model_profiles")
        if not isinstance(profiles, list):
            raise KeiProxySocketError(
                "malformed_response", "the daemon returned no model profile list"
            )
        safe = []
        for profile in profiles:
            if isinstance(profile, dict):
                safe.append(_without_model_secrets(profile))
        return safe

    async def list_models(
        self, agent_id: str | None = None, profile_id: str | None = None
    ) -> list[dict[str, Any]]:
        """List advertised models, selecting via agent_id/profile_id query parameters."""
        query = {k: v for k, v in {"agent_id": agent_id, "profile_id": profile_id}.items() if v}
        path = "/v1/models" + (f"?{urlencode(query)}" if query else "")
        body = _json_object(await self._send("GET", path, timeout=self._timeout))
        data = body.get("data")
        if not isinstance(data, list):
            raise KeiProxySocketError("malformed_response", "the daemon returned no model list")
        return [m for m in data if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]]

    async def chat_completion(
        self, session: KeiProxySocketSession, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """One non-streaming chat completion in ``session``."""
        body = {**payload, "stream": False}

        async def call(session_id: str) -> httpx.Response:
            return await self._send(
                "POST",
                "/v1/chat/completions",
                session_id=session_id,
                json_body=body,
                timeout=self._model_timeout,
            )

        return _json_object(await self._with_session(session, call))

    async def stream_chat_completion(
        self, session: KeiProxySocketSession, payload: Mapping[str, Any]
    ) -> AsyncIterator[str]:
        """A streaming chat completion in ``session``, as its server-sent ``data:`` lines.

        Lines are passed through unchanged, ``data: [DONE]`` included; blank
        lines and comments are dropped.
        """
        body = {**payload, "stream": True}
        for attempt in range(2):
            client = self._client(self._model_timeout)
            try:
                request = client.build_request(
                    "POST",
                    "/v1/chat/completions",
                    json=body,
                    headers={SESSION_HEADER: session.session_id},
                )
                response = await client.send(request, stream=True)
            except (httpx.HTTPError, OSError) as exc:
                await client.aclose()
                raise _transport_error(exc, self._socket_path) from None
            except BaseException:
                await client.aclose()
                raise
            try:
                if response.is_error:
                    await response.aread()
                    code = _error_code(response)
                    if attempt == 0 and code == SESSION_NOT_FOUND:
                        session = await self._reopen(session)
                        continue
                    raise _status_error(response.status_code, code)
                try:
                    async for line in response.aiter_lines():
                        if line.startswith("data:"):
                            yield line
                except httpx.HTTPError as exc:
                    raise _transport_error(exc, self._socket_path) from None
                return
            finally:
                await response.aclose()
                await client.aclose()

    # Status ---------------------------------------------------------------

    async def policy_bundle_status(self) -> dict[str, Any]:
        """The daemon's ``kei.policy-bundle-status/v1`` (e.g. its ``bundle_schema``)."""
        body = _json_object(await self._send("GET", "/v1/policy-bundle/status"))
        if body.get("schema") != POLICY_BUNDLE_STATUS_SCHEMA:
            raise KeiProxySocketError(
                "malformed_response", "the daemon returned an invalid bundle status"
            )
        return body

    async def register_tools(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        """Register a serialized tool manifest through the runtime socket."""
        response = await self._send("POST", "/v1/tools:register", json_body=manifest)
        _check_status(response)
        if not response.content:
            return {}
        return _json_object(response)

    async def push_transcript_records(
        self, agent_run_id: str, records: list[Mapping[str, Any]]
    ) -> None:
        """Append records through C10's authenticated local socket route."""
        await self._push_transcript_request(agent_run_id, records, session_closed=False)

    async def close_transcript_session(self, agent_run_id: str) -> None:
        """Send C10's close-only request after records for this run are flushed."""
        await self._push_transcript_request(agent_run_id, [], session_closed=True)

    async def _push_transcript_request(
        self,
        agent_run_id: str,
        records: list[Mapping[str, Any]],
        *,
        session_closed: bool,
    ) -> None:
        import uuid

        if not isinstance(agent_run_id, str) or str(uuid.UUID(agent_run_id)) != agent_run_id:
            raise ValueError("agent_run_id must be a canonical UUID")
        if not records and not session_closed:
            raise ValueError("transcript records are required")
        body: dict[str, Any] = {"agent_run_id": agent_run_id, "records": records}
        if session_closed:
            body["session_closed"] = True
        response = await self._send("POST", "/v1/transcript-records", json_body=body)
        _check_status(response)

    # Transport ------------------------------------------------------------

    def _client(self, timeout: float) -> httpx.AsyncClient:
        env = os.environ if self._env is None else self._env
        token = env.get(BOOTSTRAP_TOKEN_ENV, "")
        if not token:
            raise KeiProxySocketError("missing_token", f"{BOOTSTRAP_TOKEN_ENV} is not set")
        return httpx.AsyncClient(
            transport=self._transport or httpx.AsyncHTTPTransport(uds=self._socket_path),
            base_url=_BASE_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            # Ambient HTTP(S)_PROXY must never reroute a socket request.
            trust_env=False,
            follow_redirects=False,
        )

    async def _send(
        self,
        method: str,
        path: str,
        *,
        session_id: str = "",
        json_body: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """One request; transport failures become :class:`KeiProxySocketError`."""
        headers = {SESSION_HEADER: session_id} if session_id else {}
        client = self._client(self._timeout if timeout is None else timeout)
        try:
            async with client:
                return await client.request(method, path, json=json_body, headers=headers)
        except (httpx.HTTPError, OSError) as exc:
            raise _transport_error(exc, self._socket_path) from None

    async def _with_session(
        self,
        session: KeiProxySocketSession,
        call: Callable[[str], Awaitable[httpx.Response]],
    ) -> httpx.Response:
        """Run ``call`` in ``session``, reopening it once on ``session_not_found``."""
        response = await call(session.session_id)
        if response.is_error and _error_code(response) == SESSION_NOT_FOUND:
            session = await self._reopen(session)
            response = await call(session.session_id)
        return response

    async def _reopen(self, stale: KeiProxySocketSession) -> KeiProxySocketSession:
        self._forget(stale)
        return await self.open_session(stale.identity)

    def _forget(self, session: KeiProxySocketSession) -> None:
        """Drop ``session`` from the cache, unless it was already replaced."""
        key = _session_key(session.identity)
        cached = self._sessions.get(key)
        if cached is not None and cached.session_id == session.session_id:
            del self._sessions[key]


class KeiProxySocketAuthorizationClient:
    """The socket client as a synchronous :class:`AuthorizationClient`.

    :class:`~haikeilabs.agentware.kei.KeiProxyEvaluator` is synchronous and names
    the acting user (``user_id``, the invoking subject) on every call. This
    adapter opens, or reuses, the daemon session for ``(source, user_id)`` and
    authorizes in it. Each call runs on a private event loop in a worker
    thread, so it is safe to call from inside a running loop.

    Built with ``service_principal`` instead of ``source``, every call runs in
    that service principal's session instead: ``user_id`` is then not used to
    pick the session (the daemon's subject is the principal), and a call with
    no user still runs, as the principal.

    ``invoking_subject``, ``resources`` and ``workspace_id`` are accepted and
    not sent: the daemon takes the subject from the session, derives workspace
    scope from the runtime token, and rejects unknown request fields. Optional
    ``connector_id`` and ``capability`` parameters are forwarded with the
    non-empty ``resource`` as an exact target; they never supply user or agent
    authority.
    """

    def __init__(
        self,
        source: str = "",
        client: KeiProxySocketAuthorizeClient | None = None,
        *,
        service_principal: KeiProxyServicePrincipalIdentity | None = None,
    ) -> None:
        """Build an adapter.

        Args:
            source: The session source for every subject, e.g. ``openwebui``
                or ``discord``: the identity namespace the daemon resolves
                ``user_id`` in.
            client: The async client. Defaults to one configured from the
                environment.
            service_principal: Run every call as this Kei service principal
                instead of a user. Exactly one of ``source`` and
                ``service_principal`` is given.
        """
        if service_principal is not None:
            if source.strip():
                raise ValueError("give a source or a service_principal, not both")
        elif not source.strip():
            raise ValueError("source must be non-empty")
        self._source = source
        self._service_principal = service_principal
        self._client = client or KeiProxySocketAuthorizeClient()

    def __repr__(self) -> str:
        who = (
            f"service_principal={self._service_principal!r}"
            if self._service_principal is not None
            else f"source={self._source!r}"
        )
        return f"{type(self).__name__}({who}, client={self._client!r})"

    def _identity(self, user_id: str) -> SessionIdentity:
        if self._service_principal is not None:
            return self._service_principal
        if not user_id:
            raise KeiProxySocketError("proxy_error", "no invoking subject to open a session for")
        return KeiProxySocketIdentity(self._source, user_id)

    @property
    def client(self) -> KeiProxySocketAuthorizeClient:
        return self._client

    def authorize(
        self,
        user_id: str,
        tool: str,
        action: str,
        resource: str,
        *,
        span_id: str = "",
        invoking_subject: str = "",
        parent_span: str = "",
        delegation_depth: int = 0,
        agent_run_id: str = "",
        parent_agent_run_id: str = "",
        agent_version: str = "",
        framework: str = "",
        tool_args_digest: str = "",
        resources: list[str] | None = None,
        workspace_id: str = "",
        connector_id: str = "",
        capability: str = "",
    ) -> dict[str, Any]:
        """Authorize one call for ``user_id`` over the socket."""
        identity = self._identity(user_id)

        async def run() -> dict[str, Any]:
            session = await self._client.open_session(identity)
            return await self._client.authorize(
                session,
                tool=tool,
                action=action,
                resource=resource,
                span_id=span_id,
                parent_span=parent_span,
                delegation_depth=delegation_depth,
                agent_run_id=agent_run_id,
                parent_agent_run_id=parent_agent_run_id,
                framework=framework,
                tool_args_digest=tool_args_digest,
                connector_id=connector_id,
                capability=capability,
            )

        return _run_blocking(run)

    def release_credential(
        self,
        user_id: str,
        *,
        connector_id: str = "",
        capability: str = "",
        resource: str,
        tool: str = "",
        span_id: str = "",
        parent_span: str = "",
        delegation_depth: int = 0,
        agent_run_id: str = "",
        parent_agent_run_id: str = "",
        framework: str = "",
        tool_args_digest: str = "",
        tool_args: Mapping[str, Any] | None = None,
        tool_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Pull a session credential for ``user_id`` over the socket.

        For a registered ``connector_binding`` tool, leave ``connector_id``
        and ``capability`` empty and pass ``tool`` and ``tool_args``: the
        daemon derives the connector from the tool's binding.
        """
        identity = self._identity(user_id)

        async def run() -> dict[str, Any]:
            session = await self._client.open_session(identity)
            return await self._client.release_credential(
                session,
                connector_id=connector_id,
                capability=capability,
                resource=resource,
                tool=tool,
                span_id=span_id,
                parent_span=parent_span,
                delegation_depth=delegation_depth,
                agent_run_id=agent_run_id,
                parent_agent_run_id=parent_agent_run_id,
                framework=framework,
                tool_args_digest=tool_args_digest,
                tool_args=tool_args,
                tool_context=tool_context,
            )

        return _run_blocking(run)


def select_authorization_client(
    source: str,
    *,
    socket_path: str | None = None,
    env: Mapping[str, str] | None = None,
    executable: str = "kei-proxy",
    timeout: float = DEFAULT_SOCKET_TIMEOUT,
    expected_sha256: str | None = None,
    service_principal: KeiProxyServicePrincipalIdentity | None = None,
) -> AuthorizationClient:
    """The :class:`AuthorizationClient` for :class:`~haikeilabs.agentware.kei.KeiProxyEvaluator`.

    The socket client when a socket is configured (``socket_path``, or
    ``KEI_RUNTIME_SOCKET_PATH`` in ``env``), otherwise the ``kei-proxy
    authorize`` subprocess client. The choice is made once, here: a
    configured socket that is down is a refusal, never a silent fall back
    to the subprocess.

    Service principal: ``service_principal``, or else
    ``KEI_SERVICE_PRINCIPAL_NAME`` / ``KEI_SERVICE_PRINCIPAL_ID`` in ``env``
    (exactly one), makes the socket client run every call as that principal;
    ``source`` is then unused. Service-principal sessions exist only on the
    socket, so a principal with no socket configured raises ``ValueError``
    rather than authorizing as anyone else.
    """
    source_env = os.environ if env is None else env
    principal = service_principal or _service_principal_from_env(source_env)
    path = socket_path or source_env.get(RUNTIME_SOCKET_PATH_ENV, "")
    if principal is not None:
        if not path:
            raise ValueError(
                "a service principal needs the kei-proxy serve socket "
                f"(set {RUNTIME_SOCKET_PATH_ENV})"
            )
        return KeiProxySocketAuthorizationClient(
            client=KeiProxySocketAuthorizeClient(socket_path=path, timeout=timeout, env=env),
            service_principal=principal,
        )
    if path:
        return KeiProxySocketAuthorizationClient(
            source, KeiProxySocketAuthorizeClient(socket_path=path, timeout=timeout, env=env)
        )
    # Imported here: authorize_client imports this package's evaluator, and
    # the socket path never needs the subprocess machinery.
    from .authorize_client import KeiProxyAuthorizeClient

    return KeiProxyAuthorizeClient(
        executable=executable, timeout=timeout, env=env, expected_sha256=expected_sha256
    )


def _service_principal_from_env(
    env: Mapping[str, str],
) -> KeiProxyServicePrincipalIdentity | None:
    """The principal named by ``KEI_SERVICE_PRINCIPAL_NAME`` / ``_ID``, if either is set."""
    name = env.get(SERVICE_PRINCIPAL_NAME_ENV, "").strip()
    principal_id = env.get(SERVICE_PRINCIPAL_ID_ENV, "").strip()
    if not name and not principal_id:
        return None
    if name and principal_id:
        raise ValueError(
            f"set {SERVICE_PRINCIPAL_NAME_ENV} or {SERVICE_PRINCIPAL_ID_ENV}, not both"
        )
    return KeiProxyServicePrincipalIdentity(name=name, id=principal_id)


def _run_blocking(factory: Callable[[], Awaitable[_T]]) -> _T:
    """Run a coroutine to completion from synchronous code, inside a loop or not."""

    async def main() -> _T:
        return await factory()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, main()).result()


def _without_model_secrets(value: Any) -> Any:
    """Recursively remove credential-bearing fields from model metadata."""
    forbidden = {
        "secret_ref",
        "credential",
        "credential_ref",
        "credential_backend",
        "api_key",
        "apiKey",
    }
    if isinstance(value, dict):
        return {k: _without_model_secrets(v) for k, v in value.items() if k not in forbidden}
    if isinstance(value, list):
        return [_without_model_secrets(item) for item in value]
    return value


def _transport_error(exc: BaseException, socket_path: str) -> KeiProxySocketError:
    if isinstance(exc, KeiProxySocketError):
        return exc
    if isinstance(exc, httpx.TimeoutException):
        return KeiProxySocketError(
            "proxy_timeout",
            f"the kei-proxy daemon did not answer in time at socket {socket_path}",
        )
    return KeiProxySocketError(
        "proxy_unavailable",
        f"the kei-proxy daemon is unreachable at socket {socket_path} ({type(exc).__name__}); install with: {_PROXY_INSTALL_COMMAND}",
    )


def _set_trace(
    request: dict[str, Any],
    session: KeiProxySocketSession,
    agent_run_id: str,
    parent_agent_run_id: str,
) -> bool:
    """Put the agent run in ``request``, or remove it when ``session`` does not accept trace.

    Returns whether it is there. Runs before every attempt, because a reopened
    session can differ.
    """
    request.pop("trace", None)
    if not agent_run_id or not session.accepts_trace:
        return False
    trace = {"agent_run_id": agent_run_id, "linkage": "none"}
    if parent_agent_run_id:
        trace.update(parent_agent_run_id=parent_agent_run_id, linkage="sdk")
    request["trace"] = trace
    return True


def _needs_reopen(exc: KeiProxySocketError, sent_trace: bool) -> bool:
    """Whether a new session can cure ``exc``.

    Either the daemon lost this session, or it refused a request that carried
    trace, which is what a proxy rolled back to a version without trace does.
    """
    return exc.code == SESSION_NOT_FOUND or (sent_trace and exc.code == INVALID_REQUEST)


def _status_error(status: int, code: str) -> KeiProxySocketError:
    what = "runtime authentication failed" if status == 401 else f"the daemon answered {status}"
    return KeiProxySocketError("proxy_error", f"{what} ({code})" if code else what, code, status)


def _error_code(response: httpx.Response) -> str:
    """The daemon's ``{"error": {"code": ...}}``, or an empty string."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or "")
    if isinstance(error, str):
        return error
    return str(body.get("code") or "")


def _check_status(response: httpx.Response) -> None:
    if not 200 <= response.status_code < 300:
        raise _status_error(response.status_code, _error_code(response))


def _json_object(response: httpx.Response) -> dict[str, Any]:
    """A 2xx response's JSON object body (``{}`` when empty)."""
    _check_status(response)
    if response.status_code == 204 or not response.content.strip():
        return {}
    try:
        body = response.json()
    except ValueError:
        raise KeiProxySocketError("malformed_response", "the daemon's answer is not JSON") from None
    if not isinstance(body, dict):
        raise KeiProxySocketError("malformed_response", "the daemon's answer is not a JSON object")
    return body
