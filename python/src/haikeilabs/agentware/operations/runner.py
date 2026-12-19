"""The Python OperationRunner: one generated operation behind kei-proxy.

Mirrors ``typescript/src/operations/runner.ts`` (agentware#325), same
behaviour with Python idioms. For one operation call the runner:

1. looks up the installed connector metadata for the operation (metadata
   only, no credentials),
2. reads the operation's resource template from the generated op descriptor
   and renders the request's fields into it,
3. asks the kei-proxy daemon for one decision on the tool call in the
   caller's session, sending the tool's arguments and context so the daemon
   can derive and authorize the registered operation plan itself,
4. on an explicit allow, releases the session credential for the bare
   operation id (``github.pulls.list``) on the rendered resource, with the
   same tool arguments so the daemon re-derives the plan before releasing,
5. builds the provider connection with the released token and calls the
   generated operation.

Fail-closed: anything that is not an explicit allow (``allow``/``permit``)
raises :class:`OperationDeniedError`; a failed authorize or release denies before
any provider request. A write whose 2xx response lacks a ``result_required``
proof field raises :class:`OperationContractViolationError`, never a result. The credential never appears in a log line, an error
message or an audit record: provider failures expose only validated operation
id, mapped kind, HTTP status and retryability; untrusted error metadata is
replaced with a generic failure. The audit record is metadata only (operation
id, decision, outcome).
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import quote

import httpx
from google.protobuf.message import Message
from kei.connection import Op, TransportError
from kei.connection.errors import CONTRACT_VIOLATION, OperationError
from kei.contracts.v1 import options_pb2

from haikeilabs.agentware.kei import KeiProxySocketSession
from haikeilabs.agentware.middleware.types import CallerContext

from .connections import (
    ConnectionKind,
    UnsupportedConnectionError,
    assert_supported_connection,
    build_connection,
)

__all__ = [
    "ConnectRequiredError",
    "ConnectorConfig",
    "ConnectorEntry",
    "EnrollmentRequiredError",
    "OperationAudit",
    "OperationAuditSink",
    "OperationBinding",
    "OperationContractViolationError",
    "OperationDeniedError",
    "OperationProviderError",
    "OperationRunner",
    "OperationSocketClient",
    "operation_meta",
]

_PLACEHOLDER = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")
_ALL_DOTS = re.compile(r"^\.+$")
_SAFE_REASON = re.compile(r"[a-z][a-z0-9_]{0,99}")
_SAFE_OPERATION_ID = re.compile(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*")
_PROVIDER_ERROR_KINDS = frozenset(
    {
        "unspecified",
        "invalid",
        "unauthorized",
        "forbidden",
        "not_found",
        "conflict",
        "rate_limited",
        "unavailable",
    }
)
# A request that never got an HTTP status: connect, TLS, timeout, or a
# response over the size limit. Not a contract kind; it carries no status.
TRANSPORT = "transport"
_GENERIC_FAILURE = "Operation execution failed"


class OperationSocketClient(Protocol):
    """The socket methods the runner needs.

    :class:`~haikeilabs.agentware.kei.KeiProxySocketAuthorizeClient` satisfies
    this protocol, so a harness passes it to :class:`OperationRunner` directly;
    tests substitute a fake. The runner always sends ``tool`` on authorize and
    ``resource`` on release, so the protocol requires them as the client does.
    Only ``permit``/``allow`` is an allow; a deny is returned as a dict, never
    raised.
    """

    async def authorize(
        self,
        session: KeiProxySocketSession,
        *,
        tool: str,
        action: str = "",
        resource: str = "",
        parent_span: str = "",
        delegation_depth: int = 0,
        agent_run_id: str = "",
        parent_agent_run_id: str = "",
        connector_id: str = "",
        capability: str = "",
        binding_version: str = "",
        tool_args: Mapping[str, Any] | None = None,
        tool_context: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]: ...

    async def release_credential(
        self,
        session: KeiProxySocketSession,
        *,
        connector_id: str = "",
        capability: str = "",
        resource: str,
        tool: str = "",
        parent_span: str = "",
        delegation_depth: int = 0,
        agent_run_id: str = "",
        parent_agent_run_id: str = "",
        tool_args: Mapping[str, Any] | None = None,
        tool_context: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class OperationBinding:
    """Binds a generated request message type to its generated queries class.

    ``binding_version`` is the optional version of the installed tool binding
    (from the tool manifest's binding version); when set, the runner sends it
    on authorize and kei-proxy denies ``binding_stale`` on a mismatch.
    """

    request_type: type[Message]
    queries: Callable[[Any], Any]
    binding_version: str = ""


@dataclass
class ConnectorEntry:
    """Installed connector routing metadata.

    A :data:`ConnectorConfig` indexes entries by registered tool name (what
    :func:`~haikeilabs.agentware.operations.connector_config` builds from the
    platform) or by the contract connector prefix (``github``); the tool's
    entry wins. ``connector_id`` may be empty for a ``connector_binding``
    tool: the runner then releases the credential without a connector, and
    kei-proxy 0.12.0 or later derives it from the tool's binding. An explicit
    ``connector_id`` is still sent, and kei-proxy checks it against the
    binding.

    Metadata only: no credential lives here; the token is released per call.
    """

    connector_id: str
    connection_name: str
    kind: ConnectionKind
    base_url: str
    header_name: str = ""
    operations: dict[str, OperationBinding] = field(default_factory=dict)
    engine: str = ""
    fixed_headers: Mapping[str, str] = field(default_factory=dict)


ConnectorConfig = Mapping[str, ConnectorEntry]


@dataclass(frozen=True)
class OperationAudit:
    """An audit record contains metadata only."""

    operation_id: str
    decision: Literal["allow", "deny"]
    outcome: Literal["success", "denied", "error"]


OperationAuditSink = Callable[[OperationAudit], None]


class OperationDeniedError(Exception):
    """A policy or credential release was not explicitly allowed."""

    def __init__(self, reason_code: str, decision: str = "deny") -> None:
        super().__init__(f"Operation denied ({reason_code})")
        self.reason_code = reason_code
        self.decision = decision


class OperationProviderError(RuntimeError):
    """A sanitized provider failure, also a :class:`RuntimeError` for compatibility.

    ``kind`` is the connector contract's error kind for the provider's HTTP
    status (``not_found``, ``unauthorized``, ``forbidden``, ``invalid``,
    ``conflict``, ``rate_limited``, ``unavailable`` for 5xx, ``unspecified``),
    or ``transport`` when the request got no HTTP status at all; ``status`` is
    then ``None``. ``operation_id``, ``kind``, ``status`` and ``retryable``
    are copied only from validated fields on the exact generated error types.
    The message starts with ``Operation execution failed``, like the generic
    error it refines, and holds only those fields: never a provider body,
    exception text or credential.
    """

    def __init__(self, operation_id: str, kind: str, status: int | None, retryable: bool) -> None:
        if (
            type(operation_id) is not str
            or _SAFE_OPERATION_ID.fullmatch(operation_id) is None
            or type(kind) is not str
            or type(retryable) is not bool
            or not _valid_kind_status(kind, status)
        ):
            raise ValueError("Invalid provider operation error metadata")
        detail = kind if status is None else f"{kind}, status {status}"
        super().__init__(f"{_GENERIC_FAILURE} ({operation_id}): {detail}")
        self.operation_id = operation_id
        self.kind = kind
        self.status = status
        self.retryable = retryable


def _valid_kind_status(kind: str, status: object) -> bool:
    """A contract kind needs an HTTP error status; ``transport`` has none."""
    if kind == TRANSPORT:
        return status is None
    return kind in _PROVIDER_ERROR_KINDS and type(status) is int and 100 <= status <= 599


class OperationContractViolationError(Exception):
    """A write returned 2xx without the fields that prove it happened.

    The operation declares ``result_required`` (``linear.issues.create``
    requires ``success``, ``issue.id`` and ``issue.identifier``) and the
    provider's response is missing one, so the write is unconfirmed: never
    treat it as a success. Carries the operation id and HTTP status only,
    never the response body or a credential.
    """

    kind = CONTRACT_VIOLATION

    def __init__(self, operation_id: str, status: int) -> None:
        super().__init__(f"Operation contract violation ({operation_id})")
        self.operation_id = operation_id
        self.status = status


class EnrollmentRequiredError(Exception):
    """The caller must enroll an account; details pass back without logging."""

    def __init__(self, enrollment: Any) -> None:
        super().__init__("Enrollment required")
        self.enrollment = enrollment


class ConnectRequiredError(Exception):
    """The caller must connect an account; details pass back without logging."""

    def __init__(self, connect: Any) -> None:
        super().__init__("Connection required")
        self.connect = connect


class OperationMeta(NamedTuple):
    """The operation metadata a run needs: the generated ``Op`` constant's
    fields, with the request descriptor's operation option as the fallback for
    any field the constant left empty (contracts generated before the fields
    existed)."""

    id: str
    connector: str
    resource_template: str
    method_name: str
    connections: tuple[str, ...]


def operation_meta(op: Op, request_type: type[Message]) -> OperationMeta:
    """The metadata for ``op``: the generated ``Op`` constant's fields first,
    the descriptor option only as a fallback for fields it leaves empty.

    Raises :class:`OperationDeniedError` (``invalid_operation``) when the two
    sources disagree or a field is still empty.
    """
    meta: Any = None
    try:
        meta = request_type.DESCRIPTOR.GetOptions().Extensions[options_pb2.operation]
    except (AttributeError, KeyError):
        pass
    if meta is not None and meta.id != op.id:
        raise OperationDeniedError("invalid_operation")
    template = op.resource_template if isinstance(op.resource_template, str) else ""
    method_name = op.method_name if isinstance(op.method_name, str) else ""
    connections = tuple(op.connections) if op.connections else ()
    template = template or getattr(meta, "resource_template", "")
    method_name = method_name or getattr(meta, "method_name", "")
    connections = connections or tuple(getattr(meta, "connections", ()) or ())
    if not template or not method_name or not connections:
        raise OperationDeniedError("invalid_operation")
    return OperationMeta(
        id=op.id,
        connector=op.id.split(".")[0],
        resource_template=template,
        method_name=method_name,
        connections=connections,
    )


def render_resource(template: str, request_type: type[Message], request: Message) -> str:
    """Render the authorize/release resource from ``template`` and ``request``.

    Every placeholder is one escaped path segment: ``/`` becomes ``%2F``, a
    value made only of dots becomes ``%2E`` repeated. Any other brace in the
    template, an unknown field, a non-string/int value or an empty value
    raises :class:`OperationDeniedError` (``invalid_resource``).
    """
    if not isinstance(request, Message) or not template:
        raise OperationDeniedError("invalid_resource")
    if re.search(r"[{}]", _PLACEHOLDER.sub("", template)):
        raise OperationDeniedError("invalid_resource")
    fields = request_type.DESCRIPTOR.fields_by_name

    def replace(match: re.Match[str]) -> str:
        name = match.group(0)[1:-1]
        if name not in fields:
            raise OperationDeniedError("invalid_resource")
        value = getattr(request, name)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise OperationDeniedError("invalid_resource")
        text = str(value)
        if not text:
            raise OperationDeniedError("invalid_resource")
        if _ALL_DOTS.fullmatch(text):
            return "%2E" * len(text)
        return quote(text, safe="!*'()")

    return _PLACEHOLDER.sub(replace, template)


def _snake(name: str) -> str:
    """The generated Python method name for an operation's ``method_name``."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _safe_reason(value: Any, fallback: str) -> str:
    """A reason code safe to expose; anything malformed becomes ``fallback``."""
    if isinstance(value, str) and _SAFE_REASON.fullmatch(value):
        return value
    return fallback


def _safe_operation_error(operation_id: str, error: OperationError) -> Exception:
    """Copy safe metadata from an exact generated error, or return generic failure."""
    if (
        type(operation_id) is not str
        or _SAFE_OPERATION_ID.fullmatch(operation_id) is None
        or type(error) is not OperationError
    ):
        return RuntimeError(_GENERIC_FAILURE)
    fields = vars(error)
    kind = fields.get("kind")
    status = fields.get("status")
    error_op_id = fields.get("op_id")
    retryable = fields.get("retryable")
    if type(kind) is not str or type(error_op_id) is not str:
        return RuntimeError(_GENERIC_FAILURE)
    if kind == CONTRACT_VIOLATION:
        if error_op_id == operation_id and type(status) is int and 200 <= status < 300:
            return OperationContractViolationError(operation_id, status)
        return RuntimeError(_GENERIC_FAILURE)
    if (
        error_op_id == operation_id
        and type(kind) is str
        and kind in _PROVIDER_ERROR_KINDS
        and type(status) is int
        and 100 <= status <= 599
        and type(retryable) is bool
    ):
        return OperationProviderError(operation_id, kind, status, retryable)
    return RuntimeError(_GENERIC_FAILURE)


def _safe_transport_error(operation_id: str, error: Exception) -> Exception:
    """A typed ``transport`` error when the exact generated ``TransportError``
    (raised directly, or as the cause of the generated ``ValueError`` wrapper)
    ended the request; anything else is the generic failure."""
    transport = error if type(error) is TransportError else error.__cause__
    if (
        type(error) not in (TransportError, ValueError)
        or type(transport) is not TransportError
        or type(operation_id) is not str
        or _SAFE_OPERATION_ID.fullmatch(operation_id) is None
    ):
        return RuntimeError(_GENERIC_FAILURE)
    return OperationProviderError(operation_id, TRANSPORT, None, False)


def _check_decision(response: Mapping[str, Any]) -> None:
    """Only an explicit ``allow``/``permit`` passes; everything else raises."""
    decision = response.get("decision")
    if decision in ("allow", "permit"):
        return
    if (
        decision == "enrollment_required"
        or response.get("reason_code") == "enrollment_required"
        or "enrollment" in response
    ):
        raise EnrollmentRequiredError(response.get("enrollment"))
    if (
        decision == "connect_required"
        or response.get("reason_code") == "connect_required"
        or "connect" in response
    ):
        raise ConnectRequiredError(response.get("connect"))
    raise OperationDeniedError(_safe_reason(response.get("reason_code"), "denied"))


class OperationRunner:
    """Runs one generated operation behind kei-proxy authorization and release.

    Args:
        client: The socket client (the daemon's session, authorize and
            credential-release routes).
        session: The daemon session the calls run in.
        connectors: Installed connector routing metadata, indexed by the
            contract connector prefix (``github`` for ``github.issues.get``).
        audit: An optional metadata-only audit sink; it sees the operation
            id, the decision and the outcome, never a credential.
        http_client: The ``httpx.AsyncClient`` the provider connection sends
            through. Defaults to a private client per call, closed after it.
    """

    def __init__(
        self,
        client: OperationSocketClient,
        session: KeiProxySocketSession,
        connectors: ConnectorConfig,
        audit: OperationAuditSink | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client
        self._session = session
        self._connectors = connectors
        self._audit = audit
        self._http_client = http_client

    async def run(
        self,
        caller: CallerContext,
        op: Op,
        request: Message,
        *,
        tool: str = "",
        resource_template_override: str | None = None,
        tool_args: Mapping[str, Any] | None = None,
        tool_context: Mapping[str, Any] | None = None,
    ) -> Any:
        """Authorize, release and execute ``op`` for ``caller``.

        Args:
            tool: The registered tool name the call is authorized as.
            tool_args: The tool call's arguments, exactly as the model sent
                them. For a ``connector_binding`` tool they must satisfy the
                bundle plan's ``args_schema``: kei-proxy derives the operation
                from them and denies ``preflight_required`` without them. The
                runner cannot derive them from ``request``.
            tool_context: The tool call's context (``context_schema``).
                Defaults to ``{}`` on the daemon when ``tool_args`` is set.

        Both stay on the tenant-local socket; neither reaches an audit record.
        """
        decision: Literal["allow", "deny"] = "deny"
        outcome: Literal["success", "denied", "error"] = "denied"
        execution_failure: RuntimeError | None = None
        response: Any = None
        try:
            if caller is None or op is None or not isinstance(getattr(op, "id", None), str):
                raise OperationDeniedError("invalid_context")
            prefix = op.id.split(".")[0]
            config = (self._connectors.get(tool) if tool else None) or self._connectors.get(prefix)
            binding = config.operations.get(op.id) if config is not None else None
            # Without a connector ID the daemon derives the connector from the
            # bound tool, which needs the tool and its arguments.
            derived = config is not None and not config.connector_id
            if (
                config is None
                or binding is None
                or not config.connection_name
                or (derived and (not tool or tool_args is None))
            ):
                raise OperationDeniedError("connector_not_named")
            meta = operation_meta(op, binding.request_type)
            if not isinstance(request, binding.request_type):
                raise OperationDeniedError("invalid_request")
            if meta.connector != prefix or config.connection_name not in meta.connections:
                raise OperationDeniedError("invalid_connection")
            assert_supported_connection(config.kind, config.engine, op.transport.value)
            template = (
                meta.resource_template
                if resource_template_override is None
                else resource_template_override
            )
            resource = render_resource(template, binding.request_type, request)
            # The release capability is the bare operation id: the runtime's
            # capability pattern (^[a-z0-9_]+(\.[a-z0-9_]+)*$) rejects ':'.
            capability = op.id
            parent_span = caller.parent_span
            delegation_depth = caller.delegation_depth
            # Sent only when given, so an OperationSocketClient written before
            # these parameters existed keeps working for non-plan tools.
            plan_inputs: dict[str, Any] = {}
            if tool_args is not None:
                plan_inputs["tool_args"] = tool_args
            if tool_context is not None:
                plan_inputs["tool_context"] = tool_context
            # Authorize names the connector the release asks for, so a permit
            # for that connector can match. Not with tool arguments: kei-proxy
            # then derives the connector from the registered plan and refuses
            # one in the request.
            target: dict[str, Any] = {}
            if tool_args is None:
                target = {"connector_id": config.connector_id, "capability": capability}
            try:
                result = await self._client.authorize(
                    self._session,
                    tool=tool,
                    resource=resource,
                    parent_span=parent_span,
                    delegation_depth=delegation_depth,
                    agent_run_id=caller.agent_run_id,
                    parent_agent_run_id=caller.parent_agent_run_id,
                    binding_version=binding.binding_version,
                    **target,
                    **plan_inputs,
                )
            except Exception:
                raise OperationDeniedError("proxy_unavailable") from None
            _check_decision(result)
            try:
                result = await self._client.release_credential(
                    self._session,
                    connector_id=config.connector_id,
                    capability=capability if config.connector_id else "",
                    resource=resource,
                    tool=tool,
                    parent_span=parent_span,
                    delegation_depth=delegation_depth,
                    agent_run_id=caller.agent_run_id,
                    parent_agent_run_id=caller.parent_agent_run_id,
                    **plan_inputs,
                )
            except Exception:
                raise OperationDeniedError("credential_release_failed") from None
            _check_decision(result)
            credential = result.get("credential")
            token = credential.get("access_token") if isinstance(credential, Mapping) else None
            if not isinstance(token, str) or not token:
                raise OperationDeniedError("credential_release_failed")
            own_client = httpx.AsyncClient() if self._http_client is None else None
            client = self._http_client if own_client is None else own_client
            try:
                conn = build_connection(
                    config.kind,
                    config.base_url,
                    token,
                    client,
                    config.header_name,
                    config.engine,
                    config.fixed_headers,
                )
                decision = "allow"
                outcome = "error"
                queries = binding.queries(conn)
                method = getattr(queries, _snake(meta.method_name), None)
                if not callable(method):
                    raise RuntimeError("Generated operation method is unavailable")
                operation_error: Exception | None = None
                try:
                    response = await method(request)
                except OperationError as error:
                    operation_error = _safe_operation_error(op.id, error)
                except (TransportError, ValueError) as error:
                    # The generated call_http re-raises a TransportError as
                    # ValueError(...) from it; any other ValueError stays generic.
                    operation_error = _safe_transport_error(op.id, error)
                if operation_error is not None:
                    # Raise only after leaving the handler: ``from None`` hides
                    # display of __context__, but Python still retains it there.
                    raise operation_error from None
            finally:
                if own_client is not None:
                    await own_client.aclose()
            outcome = "success"
        except (
            OperationDeniedError,
            OperationContractViolationError,
            OperationProviderError,
            EnrollmentRequiredError,
            ConnectRequiredError,
            UnsupportedConnectionError,
        ):
            raise
        except Exception:
            execution_failure = RuntimeError(_GENERIC_FAILURE)
        finally:
            try:
                if self._audit is not None:
                    self._audit(OperationAudit(_operation_id(op), decision, outcome))
            except Exception:
                pass  # Audit sinks cannot expose execution data or alter results.
        if execution_failure is not None:
            # Leave the handler before raising; ``from None`` alone retains
            # the active exception in __context__.
            raise execution_failure from None
        return response


def _operation_id(op: Op | None) -> str:
    """The operation id for the audit record, or an empty string."""
    if op is None:
        return ""
    op_id = getattr(op, "id", None)
    return op_id if isinstance(op_id, str) else ""
