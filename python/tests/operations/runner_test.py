"""Unit tests for the Python OperationRunner.

Mirrors ``typescript/tests/operations/runner.test.ts`` (agentware#325): the
runner authorizes ``connector:<op.id>`` over the socket, releases the
credential, builds the connection only after both succeed, calls the
generated operation, and never lets the credential reach a log, an error or
an audit record.
"""

import json
import logging
import traceback
from collections.abc import Callable, Mapping
from typing import Any

import httpx
import pytest
from kei.connection import HttpConnection
from kei.connection.errors import OperationError
from kei.connectors.github.v1 import issues_pb2, ops
from kei.connectors.linear.v1 import issues_pb2 as linear_issues_pb2
from kei.connectors.linear.v1 import ops as linear_ops

from haikeilabs.agentware.kei import KeiProxySocketSession
from haikeilabs.agentware.middleware.types import CallerContext
from haikeilabs.agentware.operations import (
    ConnectorConfig,
    ConnectorEntry,
    ConnectRequiredError,
    EnrollmentRequiredError,
    OperationAudit,
    OperationBinding,
    OperationContractViolationError,
    OperationDeniedError,
    OperationProviderError,
    OperationRunner,
    UnsupportedConnectionError,
)

SECRET = "credential-DO-NOT-LEAK"
SESSION = KeiProxySocketSession("test", "user", "s")
CALLER = CallerContext(trusted=False, parent_span="p", delegation_depth=1)
BASE_URL = "http://github.test"
TOOL_ARGS = {"owner": "acme", "repository": "repo", "issue_number": 2}
TOOL_CONTEXT = {"channel": "c1"}


def make_request() -> issues_pb2.GetIssueRequest:
    return issues_pb2.GetIssueRequest(owner="acme", repository="repo", issue_number=2)


class FakeSocketClient:
    """Records the authorize and release requests the runner makes."""

    def __init__(
        self,
        *,
        authorize_result: dict[str, Any] | None = None,
        release_result: dict[str, Any] | None = None,
        authorize_error: Exception | None = None,
        release_error: Exception | None = None,
    ) -> None:
        self.authorize_calls: list[dict[str, Any]] = []
        self.release_calls: list[dict[str, Any]] = []
        self.authorize_result = (
            authorize_result if authorize_result is not None else {"decision": "allow"}
        )
        self.release_result = (
            release_result
            if release_result is not None
            else {"decision": "permit", "credential": {"access_token": SECRET}}
        )
        self.authorize_error = authorize_error
        self.release_error = release_error

    async def authorize(
        self,
        session: KeiProxySocketSession,
        *,
        tool: str = "",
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
    ) -> dict[str, Any]:
        self.authorize_calls.append(
            {
                "tool": tool,
                "action": action,
                "resource": resource,
                "parent_span": parent_span,
                "delegation_depth": delegation_depth,
                "agent_run_id": agent_run_id,
                "parent_agent_run_id": parent_agent_run_id,
                "connector_id": connector_id,
                "capability": capability,
                "binding_version": binding_version,
                "tool_args": tool_args,
                "tool_context": tool_context,
            }
        )
        if self.authorize_error is not None:
            raise self.authorize_error
        return self.authorize_result

    async def release_credential(
        self,
        session: KeiProxySocketSession,
        *,
        connector_id: str = "",
        capability: str = "",
        resource: str = "",
        tool: str = "",
        parent_span: str = "",
        delegation_depth: int = 0,
        agent_run_id: str = "",
        parent_agent_run_id: str = "",
        tool_args: Mapping[str, Any] | None = None,
        tool_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.release_calls.append(
            {
                "connector_id": connector_id,
                "capability": capability,
                "resource": resource,
                "tool": tool,
                "parent_span": parent_span,
                "delegation_depth": delegation_depth,
                "agent_run_id": agent_run_id,
                "parent_agent_run_id": parent_agent_run_id,
                "tool_args": tool_args,
                "tool_context": tool_context,
            }
        )
        if self.release_error is not None:
            raise self.release_error
        return self.release_result


class Provider:
    """A fake GitHub server: asserts the released credential is on the wire."""

    def __init__(self, status: int = 200, *, transport_error: bool = False) -> None:
        self.status = status
        self.transport_error = transport_error
        self.requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        if self.transport_error:
            raise httpx.ConnectError(f"connection refused {SECRET}", request=request)
        if self.status == 200:
            return httpx.Response(200, json={"number": 2, "title": "issue"})
        return httpx.Response(self.status, text=SECRET)


def make_connectors(queries: Callable[[HttpConnection], Any], **overrides: Any) -> ConnectorConfig:
    entry = ConnectorEntry(
        connector_id="installed-github",
        connection_name="pat",
        kind="http_bearer",
        base_url=BASE_URL,
        operations={ops.OP_GET_ISSUE.id: OperationBinding(issues_pb2.GetIssueRequest, queries)},
    )
    for key, value in overrides.items():
        setattr(entry, key, value)
    return {"github": entry}


def make_queries_spy() -> tuple[Callable[[HttpConnection], Any], list[HttpConnection]]:
    calls: list[HttpConnection] = []

    def build(conn: HttpConnection) -> Any:
        calls.append(conn)
        return ops.GithubQueries(conn)

    return build, calls


def make_issue_comment_request() -> issues_pb2.CreateIssueCommentRequest:
    return issues_pb2.CreateIssueCommentRequest(
        owner="acme", repository="repo", issue_number=2, body="hello"
    )


def make_runner(
    client: FakeSocketClient,
    connectors: ConnectorConfig,
    provider: Provider,
    audit_calls: list[OperationAudit] | None = None,
) -> OperationRunner:
    http = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler), base_url=BASE_URL)
    return OperationRunner(
        client,
        SESSION,
        connectors,
        audit=audit_calls.append if audit_calls is not None else None,
        http_client=http,
    )


async def test_allow_then_call() -> None:
    queries, built = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient()
    audit: list[OperationAudit] = []
    runner = make_runner(socket, make_connectors(queries), provider, audit)
    result = await runner.run(
        CALLER,
        ops.OP_GET_ISSUE,
        make_request(),
        tool="issue",
        tool_args=TOOL_ARGS,
        tool_context=TOOL_CONTEXT,
    )

    assert result.title == "issue"
    # No action: the runtime derives the operation from the registered plan.
    assert socket.authorize_calls == [
        {
            "tool": "issue",
            "action": "",
            "resource": "repos/acme/repo",
            "parent_span": "p",
            "delegation_depth": 1,
            "agent_run_id": CALLER.agent_run_id,
            "parent_agent_run_id": CALLER.parent_agent_run_id,
            "connector_id": "",
            "capability": "",
            "binding_version": "",
            "tool_args": TOOL_ARGS,
            "tool_context": TOOL_CONTEXT,
        }
    ]
    # The release capability is the bare operation id (the runtime's
    # capability pattern rejects ':'), with the same tool arguments.
    assert socket.release_calls == [
        {
            "connector_id": "installed-github",
            "capability": "github.issues.get",
            "resource": "repos/acme/repo",
            "tool": "issue",
            "parent_span": "p",
            "delegation_depth": 1,
            "agent_run_id": CALLER.agent_run_id,
            "parent_agent_run_id": CALLER.parent_agent_run_id,
            "tool_args": TOOL_ARGS,
            "tool_context": TOOL_CONTEXT,
        }
    ]
    assert provider.requests == 1
    assert len(built) == 1
    assert audit == [OperationAudit("github.issues.get", "allow", "success")]


async def test_authorizes_the_resource_from_the_generated_op_constant() -> None:
    # The generated Op constant carries its own resource_template. It differs
    # from the descriptor's ("repos/{owner}/{repository}"), so a runner that
    # still read the descriptor would authorize "repos/acme/widgets" instead
    # of the Op constant's "github:repo/acme/widgets".
    queries, _ = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient()
    runner = make_runner(socket, make_connectors(queries), provider)
    op = ops.OP_GET_ISSUE._replace(resource_template="github:repo/{owner}/{repository}")

    await runner.run(
        CALLER, op, issues_pb2.GetIssueRequest(owner="acme", repository="widgets", issue_number=2)
    )

    assert socket.authorize_calls[0]["resource"] == "github:repo/acme/widgets"


async def test_descriptor_option_is_the_fallback_for_empty_op_fields() -> None:
    # Contracts generated before the Op constants carried metadata leave the
    # fields empty; the request descriptor's operation option remains the
    # fallback in that case only.
    queries, _ = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient()
    runner = make_runner(socket, make_connectors(queries), provider)
    op = ops.OP_GET_ISSUE._replace(resource_template="", method_name="")

    await runner.run(CALLER, op, make_request())

    assert socket.authorize_calls[0]["resource"] == "repos/acme/repo"


@pytest.mark.parametrize("version", ["", "v0.20.0"])
async def test_sends_the_configured_binding_version(version: str) -> None:
    queries, _ = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient()
    entry = ConnectorEntry(
        connector_id="installed-github",
        connection_name="pat",
        kind="http_bearer",
        base_url=BASE_URL,
        operations={
            ops.OP_GET_ISSUE.id: OperationBinding(
                issues_pb2.GetIssueRequest, queries, binding_version=version
            )
        },
    )
    runner = make_runner(socket, {"github": entry}, provider)

    await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert socket.authorize_calls[0]["binding_version"] == version


async def test_binding_stale_denied_before_release_and_provider() -> None:
    # kei-proxy denies with reason_code=binding_stale when the authorize
    # request names a binding version it does not serve. The runner passes
    # the reason through untouched and never releases or executes.
    queries, built = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient(authorize_result={"decision": "deny", "reason_code": "binding_stale"})
    runner = make_runner(socket, make_connectors(queries), provider)

    with pytest.raises(OperationDeniedError) as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert excinfo.value.reason_code == "binding_stale"
    assert socket.release_calls == []
    assert built == []
    assert provider.requests == 0


async def test_wildcard_granted_read_works_and_write_deny_reason_untouched() -> None:
    # A read-only .* wildcard grant allows the read end to end; the same
    # policy set denies the write and the runner surfaces kei-proxy's deny
    # reason code unchanged.
    queries, _ = make_queries_spy()
    provider = Provider()
    entry = ConnectorEntry(
        connector_id="installed-github",
        connection_name="pat",
        kind="http_bearer",
        base_url=BASE_URL,
        operations={
            ops.OP_GET_ISSUE.id: OperationBinding(issues_pb2.GetIssueRequest, queries),
            ops.OP_CREATE_ISSUE_COMMENT.id: OperationBinding(
                issues_pb2.CreateIssueCommentRequest, queries
            ),
        },
    )
    read_socket = FakeSocketClient(authorize_result={"decision": "allow"})
    read_runner = make_runner(read_socket, {"github": entry}, provider)

    issue = await read_runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert issue.title == "issue"
    assert provider.requests == 1

    write_socket = FakeSocketClient(
        authorize_result={"decision": "deny", "reason_code": "write_not_granted"}
    )
    write_runner = make_runner(write_socket, {"github": entry}, provider)

    with pytest.raises(OperationDeniedError) as excinfo:
        await write_runner.run(CALLER, ops.OP_CREATE_ISSUE_COMMENT, make_issue_comment_request())

    assert excinfo.value.reason_code == "write_not_granted"
    assert write_socket.release_calls == []
    assert provider.requests == 1


async def test_deny_builds_no_connection() -> None:
    queries, built = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient(
        authorize_result={"decision": "deny", "reason_code": "connector_not_named"}
    )
    audit: list[OperationAudit] = []
    runner = make_runner(socket, make_connectors(queries), provider, audit)

    with pytest.raises(OperationDeniedError) as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert excinfo.value.reason_code == "connector_not_named"
    assert socket.release_calls == []
    assert built == []
    assert provider.requests == 0
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "deny", "denied")]


@pytest.mark.parametrize(
    ("decision", "extra", "error_type"),
    [
        ("enrollment_required", {"enrollment": {"url": "claim"}}, EnrollmentRequiredError),
        ("connect_required", {"connect": {"url": "connect"}}, ConnectRequiredError),
    ],
)
async def test_enrollment_and_connect_returned(
    decision: str, extra: dict[str, Any], error_type: type[Exception]
) -> None:
    queries, built = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient(authorize_result={"decision": decision, **extra})
    runner = make_runner(socket, make_connectors(queries), provider)

    with pytest.raises(error_type) as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    if error_type is EnrollmentRequiredError:
        assert excinfo.value.enrollment == {"url": "claim"}
    else:
        assert excinfo.value.connect == {"url": "connect"}
    assert socket.release_calls == []
    assert built == []
    assert provider.requests == 0


@pytest.mark.parametrize(
    "failure",
    ["deny", "timeout", "unavailable"],
)
async def test_release_failure_timeout_unavailable_deny(failure: str) -> None:
    queries, built = make_queries_spy()
    provider = Provider()
    if failure == "deny":
        socket = FakeSocketClient(
            release_result={"decision": "deny", "reason_code": "no_credential"}
        )
    else:
        socket = FakeSocketClient(release_error=Exception(f"{failure} {SECRET}"))
    runner = make_runner(socket, make_connectors(queries), provider)

    with pytest.raises(OperationDeniedError):
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert built == []
    assert provider.requests == 0


@pytest.mark.parametrize(("status", "kind"), [(404, "not_found"), (403, "forbidden")])
async def test_provider_errors_preserve_only_typed_safe_metadata(status: int, kind: str) -> None:
    queries, _ = make_queries_spy()
    provider = Provider(status=status)
    audit: list[OperationAudit] = []
    runner = make_runner(FakeSocketClient(), make_connectors(queries), provider, audit)

    with pytest.raises(OperationProviderError) as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    error = excinfo.value
    assert (error.operation_id, error.kind, error.status, error.retryable) == (
        ops.OP_GET_ISSUE.id,
        kind,
        status,
        False,
    )
    assert isinstance(error, RuntimeError)
    assert error.__context__ is None
    assert SECRET not in (
        str(error)
        + repr(error)
        + repr(error.__dict__)
        + repr(audit)
        + "".join(traceback.format_exception(error))
    )
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "allow", "error")]
    assert provider.requests == 1


def assert_no_secret(error: BaseException, audit: list[OperationAudit]) -> None:
    assert SECRET not in (
        str(error)
        + repr(error)
        + repr(vars(error))
        + repr(audit)
        + "".join(traceback.format_exception(error))
    )


@pytest.mark.parametrize(
    ("status", "kind", "retryable"),
    [
        (404, "not_found", False),
        (401, "unauthorized", False),
        (409, "conflict", False),
        (429, "rate_limited", True),
        (500, "unavailable", False),
        (503, "unavailable", True),
    ],
)
async def test_provider_error_is_typed_and_keeps_the_generic_message_prefix(
    status: int, kind: str, retryable: bool
) -> None:
    queries, _ = make_queries_spy()
    provider = Provider(status=status)
    audit: list[OperationAudit] = []
    runner = make_runner(FakeSocketClient(), make_connectors(queries), provider, audit)

    # Callers that caught the old generic RuntimeError keep working.
    with pytest.raises(RuntimeError) as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    error = excinfo.value
    assert isinstance(error, OperationProviderError)
    assert (error.operation_id, error.kind, error.status, error.retryable) == (
        ops.OP_GET_ISSUE.id,
        kind,
        status,
        retryable,
    )
    assert str(error).startswith("Operation execution failed")
    assert ops.OP_GET_ISSUE.id in str(error)
    assert kind in str(error)
    assert str(status) in str(error)
    assert_no_secret(error, audit)
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "allow", "error")]


async def test_transport_failure_is_a_typed_provider_error_without_status() -> None:
    queries, _ = make_queries_spy()
    provider = Provider(transport_error=True)
    audit: list[OperationAudit] = []
    runner = make_runner(FakeSocketClient(), make_connectors(queries), provider, audit)

    with pytest.raises(OperationProviderError) as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    error = excinfo.value
    assert isinstance(error, RuntimeError)
    assert (error.operation_id, error.kind, error.status, error.retryable) == (
        ops.OP_GET_ISSUE.id,
        "transport",
        None,
        False,
    )
    assert str(error).startswith("Operation execution failed")
    assert error.__context__ is None
    assert error.__cause__ is None
    assert_no_secret(error, audit)
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "allow", "error")]
    assert provider.requests == 1


async def test_value_error_without_a_transport_cause_stays_generic() -> None:
    class Queries:
        async def get_issue(self, request: issues_pb2.GetIssueRequest) -> Any:
            raise ValueError(SECRET) from KeyError(SECRET)

    audit: list[OperationAudit] = []
    runner = make_runner(
        FakeSocketClient(), make_connectors(lambda _: Queries()), Provider(), audit
    )

    with pytest.raises(RuntimeError, match="^Operation execution failed$") as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert not isinstance(excinfo.value, OperationProviderError)
    assert_no_secret(excinfo.value, audit)
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "allow", "error")]


@pytest.mark.parametrize(
    ("kind", "status"),
    [("transport", 404), ("not_found", None), ("server_error", 500), ("not_found", True)],
)
def test_provider_error_rejects_inconsistent_metadata(kind: str, status: Any) -> None:
    with pytest.raises(ValueError):
        OperationProviderError("github.issues.get", kind, status, False)


async def test_malicious_operation_error_subclass_is_not_trusted() -> None:
    class MaliciousOperationError(OperationError):
        def __str__(self) -> str:
            return SECRET

    class Queries:
        async def get_issue(self, request: issues_pb2.GetIssueRequest) -> Any:
            error = MaliciousOperationError(ops.OP_GET_ISSUE.id, "not_found", 404)
            error.kind = "not_found"
            error.status = 404
            error.op_id = ops.OP_GET_ISSUE.id
            error.retryable = False
            raise error

    provider = Provider()
    audit: list[OperationAudit] = []
    runner = make_runner(FakeSocketClient(), make_connectors(lambda _: Queries()), provider, audit)

    with pytest.raises(RuntimeError, match="^Operation execution failed$") as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    error = excinfo.value
    assert error.__context__ is None
    assert SECRET not in (
        str(error) + repr(error) + repr(audit) + "".join(traceback.format_exception(error))
    )
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "allow", "error")]
    assert provider.requests == 0


async def test_unexpected_provider_exception_is_sanitized_and_audited() -> None:
    class Queries:
        async def get_issue(self, request: issues_pb2.GetIssueRequest) -> Any:
            raise RuntimeError(SECRET)

    audit: list[OperationAudit] = []
    runner = make_runner(
        FakeSocketClient(), make_connectors(lambda _: Queries()), Provider(), audit
    )

    with pytest.raises(RuntimeError, match="^Operation execution failed$") as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    error = excinfo.value
    assert error.__context__ is None
    assert SECRET not in (
        str(error) + repr(error) + repr(audit) + "".join(traceback.format_exception(error))
    )
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "allow", "error")]


async def test_string_subclass_provider_kind_is_not_trusted_or_formatted() -> None:
    class MaliciousKind(str):
        def __format__(self, format_spec: str) -> str:
            return SECRET

    class Queries:
        async def get_issue(self, request: issues_pb2.GetIssueRequest) -> Any:
            raise OperationError(ops.OP_GET_ISSUE.id, MaliciousKind("not_found"), 404)

    audit: list[OperationAudit] = []
    runner = make_runner(
        FakeSocketClient(), make_connectors(lambda _: Queries()), Provider(), audit
    )

    with pytest.raises(RuntimeError, match="^Operation execution failed$") as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    error = excinfo.value
    assert error.__context__ is None
    assert SECRET not in (
        str(error) + repr(error) + repr(audit) + "".join(traceback.format_exception(error))
    )
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "allow", "error")]


async def test_malformed_generated_error_fields_are_not_trusted() -> None:
    class Queries:
        async def get_issue(self, request: issues_pb2.GetIssueRequest) -> Any:
            error = OperationError(ops.OP_GET_ISSUE.id, "not_found", 404)
            error.kind = SECRET
            error.status = True  # bool is an int subclass; do not accept it as a status.
            raise error

    audit: list[OperationAudit] = []
    runner = make_runner(
        FakeSocketClient(), make_connectors(lambda _: Queries()), Provider(), audit
    )

    with pytest.raises(RuntimeError, match="^Operation execution failed$") as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert SECRET not in str(excinfo.value) + repr(excinfo.value) + repr(audit)
    assert audit == [OperationAudit(ops.OP_GET_ISSUE.id, "allow", "error")]


@pytest.mark.parametrize("status", [401, 500])
async def test_runner_never_logs_credential(status: int, caplog: pytest.LogCaptureFixture) -> None:
    queries, _ = make_queries_spy()
    provider = Provider(status=status)
    socket = FakeSocketClient()
    audit: list[OperationAudit] = []
    runner = make_runner(socket, make_connectors(queries), provider, audit)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(Exception) as excinfo:
            await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    leaked = json.dumps([str(excinfo.value), repr(excinfo.value), repr(audit), caplog.text])
    assert SECRET not in leaked
    assert provider.requests == 1


async def test_connector_not_named_surfaces_reason() -> None:
    queries, built = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient()
    config = make_connectors(queries)
    del config["github"].operations[ops.OP_GET_ISSUE.id]
    runner = make_runner(socket, config, provider)

    with pytest.raises(OperationDeniedError) as excinfo:
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert excinfo.value.reason_code == "connector_not_named"
    assert socket.authorize_calls == []
    assert socket.release_calls == []
    assert built == []
    assert provider.requests == 0


async def test_resource_template_override() -> None:
    queries, _ = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient()
    runner = make_runner(socket, make_connectors(queries), provider)

    await runner.run(
        CALLER, ops.OP_GET_ISSUE, make_request(), resource_template_override="orgs/{owner}"
    )

    assert socket.authorize_calls[0]["resource"] == "orgs/acme"


@pytest.mark.parametrize("kind", ["timeout", "unavailable"])
async def test_authorization_fails_closed(kind: str) -> None:
    queries, built = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient(authorize_error=Exception(kind))
    runner = make_runner(socket, make_connectors(queries), provider)

    with pytest.raises(OperationDeniedError):
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert socket.release_calls == []
    assert built == []
    assert provider.requests == 0


async def test_unsupported_sql_connection_rejected_before_release() -> None:
    queries, built = make_queries_spy()
    provider = Provider()
    socket = FakeSocketClient()
    config = make_connectors(queries, kind="sql_dsn")
    runner = make_runner(socket, config, provider)

    with pytest.raises(UnsupportedConnectionError):
        await runner.run(CALLER, ops.OP_GET_ISSUE, make_request())

    assert socket.authorize_calls == []
    assert socket.release_calls == []
    assert built == []
    assert provider.requests == 0


class WireDaemon:
    """A daemon behind the real socket client: records every JSON body sent."""

    def __init__(self) -> None:
        self.bodies: dict[str, dict[str, Any]] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies[request.url.path] = body
        if request.url.path == "/v1/authorize":
            return httpx.Response(
                200, json={"schema": "kei.authorize-response/v1", "decision": "permit"}
            )
        return httpx.Response(
            200,
            json={
                "schema": "kei.credential-release-response/v1",
                "decision": "permit",
                "credential": {"access_token": SECRET},
            },
        )


async def test_wire_bodies_carry_bare_op_id_and_tool_arguments() -> None:
    # The real socket client, so the assertion is on what reaches kei-proxy:
    # kei-connector-runtime proxy-v0.11.0 decides a connector_binding tool only
    # from tool_args (decideV2ConnectorPlan) and releases only for a capability
    # matching ^[a-z0-9_]+(\.[a-z0-9_]+)*$ that the tool's plan requires.
    from haikeilabs.agentware.kei import KeiProxySocketAuthorizeClient

    daemon = WireDaemon()
    client = KeiProxySocketAuthorizeClient(
        env={"KEI_RUNTIME_TOKEN": "kh_test"}, transport=httpx.MockTransport(daemon.handle)
    )
    queries, _ = make_queries_spy()
    runner = make_runner(client, make_connectors(queries), Provider())  # type: ignore[arg-type]
    await runner.run(
        CALLER,
        ops.OP_GET_ISSUE,
        make_request(),
        tool="github.get_issue",
        tool_args=TOOL_ARGS,
        tool_context=TOOL_CONTEXT,
    )

    authorize = daemon.bodies["/v1/authorize"]
    release = daemon.bodies["/v1/credentials:release"]
    assert authorize["tool"] == "github.get_issue"
    assert "action" not in authorize
    assert "connector" not in authorize
    assert authorize["tool_args"] == TOOL_ARGS
    assert authorize["tool_context"] == TOOL_CONTEXT
    assert release["connector"] == {
        "connector_id": "installed-github",
        "capability": "github.issues.get",
    }
    assert release["resource"] == "repos/acme/repo"
    assert release["tool"] == "github.get_issue"
    assert release["tool_args"] == TOOL_ARGS
    assert release["tool_context"] == TOOL_CONTEXT
    assert "connector:" not in json.dumps(daemon.bodies)


async def test_without_tool_arguments_none_are_sent() -> None:
    # Additive: a caller that passes no tool arguments sends none (the daemon
    # rejects tool_args on a tool that is not a registered connector_binding).
    queries, _ = make_queries_spy()
    socket = FakeSocketClient()
    runner = make_runner(socket, make_connectors(queries), Provider())
    await runner.run(CALLER, ops.OP_GET_ISSUE, make_request(), tool="issue")
    assert socket.authorize_calls[0]["tool_args"] is None
    assert socket.authorize_calls[0]["action"] == ""
    assert socket.release_calls[0]["tool_args"] is None
    assert socket.release_calls[0]["capability"] == "github.issues.get"


@pytest.mark.parametrize("tool", ["", "issue"])
async def test_authorize_names_the_released_connector_without_tool_arguments(tool: str) -> None:
    # Without tool arguments the daemon decides a harness-executed tool from
    # the connector target, so authorize names exactly what the release names.
    from haikeilabs.agentware.kei import KeiProxySocketAuthorizeClient

    daemon = WireDaemon()
    client = KeiProxySocketAuthorizeClient(
        env={"KEI_RUNTIME_TOKEN": "kh_test"}, transport=httpx.MockTransport(daemon.handle)
    )
    queries, _ = make_queries_spy()
    runner = make_runner(client, make_connectors(queries), Provider())  # type: ignore[arg-type]
    await runner.run(CALLER, ops.OP_GET_ISSUE, make_request(), tool=tool)

    authorize = daemon.bodies["/v1/authorize"]
    release = daemon.bodies["/v1/credentials:release"]
    assert authorize["connector"] == {
        "connector_id": "installed-github",
        "capability": "github.issues.get",
    }
    assert authorize["connector"] == release["connector"]
    assert authorize["resource"] == release["resource"] == "repos/acme/repo"


async def test_authorize_names_no_connector_with_empty_tool_arguments() -> None:
    # Any tool_args, even empty, select the plan path, which refuses a connector.
    queries, _ = make_queries_spy()
    socket = FakeSocketClient()
    runner = make_runner(socket, make_connectors(queries), Provider())
    await runner.run(CALLER, ops.OP_GET_ISSUE, make_request(), tool="issue", tool_args={})
    assert socket.authorize_calls[0]["connector_id"] == ""
    assert socket.authorize_calls[0]["capability"] == ""


# A write operation that declares result_required (linear.issues.create
# requires success, issue.id and issue.identifier) and gets a 2xx response
# missing one of them did not happen as far as the contract can tell: the
# runner raises OperationContractViolationError, never a result.

LINEAR_URL = "http://linear.test"
CREATED_ISSUE = {"id": "issue-1", "identifier": "ENG-1", "title": "bug"}


def make_linear_runner(
    payload: dict[str, Any], audit: list[OperationAudit] | None = None
) -> tuple[OperationRunner, list[int]]:
    requests: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(1)
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        return httpx.Response(200, json={"data": {"issueCreate": payload}})

    connectors: ConnectorConfig = {
        "linear": ConnectorEntry(
            connector_id="installed-linear",
            connection_name="user_oauth",
            kind="http_bearer",
            base_url=LINEAR_URL,
            operations={
                linear_ops.OP_CREATE_ISSUE.id: OperationBinding(
                    linear_issues_pb2.CreateIssueRequest, linear_ops.LinearQueries
                )
            },
        )
    }
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=LINEAR_URL)
    runner = OperationRunner(
        FakeSocketClient(),
        SESSION,
        connectors,
        audit=audit.append if audit is not None else None,
        http_client=http,
    )
    return runner, requests


def make_create_issue_request() -> linear_issues_pb2.CreateIssueRequest:
    return linear_issues_pb2.CreateIssueRequest(team_id="team-1", title="bug")


async def test_write_with_its_proof_fields_succeeds() -> None:
    runner, requests = make_linear_runner({"success": True, "issue": CREATED_ISSUE})

    result = await runner.run(CALLER, linear_ops.OP_CREATE_ISSUE, make_create_issue_request())

    assert result.issue.identifier == "ENG-1"
    assert requests == [1]


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"success": False, "issue": CREATED_ISSUE}, id="success_false"),
        pytest.param({"success": True}, id="missing_issue"),
        pytest.param(
            {"success": True, "issue": {**CREATED_ISSUE, "identifier": ""}}, id="empty_identifier"
        ),
        pytest.param(
            {"success": True, "issue": {"title": "bug", "identifier": "ENG-1"}}, id="missing_id"
        ),
    ],
)
async def test_write_missing_its_proof_field_is_a_contract_violation(
    payload: dict[str, Any],
) -> None:
    audit: list[OperationAudit] = []
    runner, requests = make_linear_runner(payload, audit)

    with pytest.raises(OperationContractViolationError) as excinfo:
        await runner.run(CALLER, linear_ops.OP_CREATE_ISSUE, make_create_issue_request())

    error = excinfo.value
    assert error.kind == "contract_violation"
    assert error.__context__ is None
    assert error.operation_id == "linear.issues.create"
    assert error.status == 200
    assert str(error) == "Operation contract violation (linear.issues.create)"
    assert SECRET not in repr(error)
    assert requests == [1]
    # The provider was called after an allow, but the write is unconfirmed.
    assert audit == [OperationAudit("linear.issues.create", "allow", "error")]


async def test_snowflake_query_releases_key_pair_and_executes() -> None:
    from pathlib import Path

    from kei.connectors.database.v1 import ops as database_ops
    from kei.connectors.database.v1 import query_pb2

    key = (
        Path(__file__).resolve().parents[3] / "fixtures/snowflake/test-rsa-2048.p8.pem"
    ).read_text()
    credential = json.dumps(
        {
            "account": "myorg-myaccount",
            "user": "svc_reader",
            "role": "READER",
            "warehouse": "WH",
            "database": "DB",
            "private_key": key,
        }
    )
    client = FakeSocketClient(
        release_result={"decision": "permit", "credential": {"access_token": credential}}
    )
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "statementHandle": "h",
                "resultSetMetaData": {"rowType": [{"name": "N", "type": "FIXED"}]},
                "data": [["123"]],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        entry = ConnectorEntry(
            connector_id="database",
            connection_name="snowflake_key_pair",
            kind="key_pair_jwt",
            engine="snowflake",
            base_url="https://snowflake.test",
            operations={
                database_ops.OP_RUN_QUERY.id: OperationBinding(
                    query_pb2.RunQueryRequest, database_ops.DatabaseQueries
                )
            },
        )
        runner = OperationRunner(client, SESSION, {"database": entry}, http_client=http)
        response = await runner.run(
            CALLER, database_ops.OP_RUN_QUERY, query_pb2.RunQueryRequest(sql="select 123")
        )
    assert response.rows[0].values[0].number_value == 123
    assert len(calls) == 1
    assert calls[0].headers["x-snowflake-authorization-token-type"] == "KEYPAIR_JWT"


async def test_snowflake_bad_key_pair_denies_without_leaking() -> None:
    from kei.connectors.database.v1 import ops as db_ops
    from kei.connectors.database.v1 import query_pb2

    secret = "bad-private-secret"
    client = FakeSocketClient(
        release_result={"decision": "permit", "credential": {"access_token": secret}}
    )
    audit = []
    entry = ConnectorEntry(
        connector_id="database",
        connection_name="snowflake_key_pair",
        kind="key_pair_jwt",
        engine="snowflake",
        base_url="https://snowflake.test",
        operations={
            db_ops.OP_RUN_QUERY.id: OperationBinding(
                query_pb2.RunQueryRequest, db_ops.DatabaseQueries
            )
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("provider called"))
    ) as http:
        runner = OperationRunner(
            client, SESSION, {"database": entry}, http_client=http, audit=audit.append
        )
        with pytest.raises(RuntimeError) as exc:
            await runner.run(CALLER, db_ops.OP_RUN_QUERY, query_pb2.RunQueryRequest(sql="select 1"))
    assert secret not in str(exc.value)
    assert audit[0].decision == "deny"
    assert audit[0].outcome == "denied"


def test_connector_entry_preserves_positional_operations_argument() -> None:
    operations = {"example": OperationBinding(issues_pb2.GetIssueRequest, lambda conn: conn)}
    entry = ConnectorEntry("id", "pat", "http_bearer", BASE_URL, "", operations)
    assert entry.operations == operations
