"""Connection building for the Python OperationRunner.

Mirrors ``typescript/src/operations/connections.ts``: connection
configuration is metadata; the credential is released per call and handed to
the connection here. Only the HTTP connection kinds are supported today; SQL
and the remaining kinds need a future runtime integration.
"""

import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from kei.connection import http_connection, snowflake_connection

from haikeilabs.agentware.connectors.snowflake import snowflake_jwt

__all__ = [
    "ConnectionKind",
    "UnsupportedConnectionError",
    "assert_supported_connection",
    "build_connection",
]

# The connection kinds a connector installation can name. Only the HTTP kinds
# are supported by the runner; the rest raise UnsupportedConnectionError.
ConnectionKind = Literal[
    "http_bearer",
    "graphql_bearer",
    "http_header",
    "http_basic",
    "sql_dsn",
    "key_pair_jwt",
    "token_exchange",
]

_SUPPORTED_HTTP_KINDS = ("http_bearer", "graphql_bearer", "http_header", "http_basic")


class UnsupportedConnectionError(Exception):
    """The requested connection kind is not supported by the Python OperationRunner."""


def assert_supported_connection(kind: str, engine: str = "", transport: str = "http") -> None:
    """Raise :class:`UnsupportedConnectionError` unless ``kind`` is an HTTP kind."""
    snowflake = kind == "key_pair_jwt" and engine == "snowflake"
    if not (
        (transport == "sql" and snowflake)
        or (transport in ("http", "graphql") and kind in _SUPPORTED_HTTP_KINDS)
    ):
        raise UnsupportedConnectionError()


def build_connection(
    kind: str,
    base_url: str,
    credential: str,
    client: Any,
    header_name: str = "",
    engine: str = "",
    fixed_headers: Mapping[str, str] | None = None,
) -> Any:
    """Build an HTTP connection only after authorization and credential release.

    ``client`` is the ``httpx.AsyncClient`` the connection sends through: the
    connection makes no request except through it.
    """
    if kind == "key_pair_jwt" and engine == "snowflake":
        try:
            data = json.loads(credential)
            if not isinstance(data, dict):
                raise ValueError()
            account, user, key = (data.get(name) for name in ("account", "user", "private_key"))
            if (
                not isinstance(account, str)
                or not isinstance(user, str)
                or not isinstance(key, str)
                or not account.strip()
                or not user.strip()
                or not key.strip()
            ):
                raise ValueError()
            account = account.strip()
            if not re.fullmatch(r"[a-zA-Z0-9_.-]+", account):
                raise ValueError()
            options = {name: data.get(name, "") for name in ("role", "warehouse", "database")}
            if not all(isinstance(value, str) for value in options.values()):
                raise ValueError()
            minted = snowflake_jwt(
                account, user, key, datetime.now(timezone.utc), timedelta(minutes=10)
            )
        except Exception:
            raise ValueError("invalid Snowflake key pair") from None

        expires = datetime.now(timezone.utc) + timedelta(minutes=5)

        async def token() -> str:
            nonlocal minted, expires
            now = datetime.now(timezone.utc)
            if now >= expires:
                minted = snowflake_jwt(account, user, key, now, timedelta(minutes=10))
                expires = now + timedelta(minutes=5)
            return minted

        return snowflake_connection(
            base_url or f"https://{account.lower()}.snowflakecomputing.com",
            token,
            client,
            **options,
        )
    if kind in ("http_bearer", "graphql_bearer"):
        return http_connection(base_url, "bearer", credential, client, fixed_headers=fixed_headers)
    if kind == "http_header":
        return http_connection(
            base_url, "header", credential, client, header_name, fixed_headers=fixed_headers
        )
    if kind == "http_basic":
        return http_connection(base_url, "basic", credential, client, fixed_headers=fixed_headers)
    raise UnsupportedConnectionError()
