"""The agentware socket client satisfies the runner's socket protocol.

A harness passes :class:`KeiProxySocketAuthorizeClient` straight to
:class:`OperationRunner`, with no adapter in between. This runs mypy (strict)
over a snippet that does exactly that; a signature drift between the protocol
and the client fails it with ``arg-type``.
"""

import textwrap
from pathlib import Path

import pytest

mypy_api = pytest.importorskip("mypy.api")

SRC = Path(__file__).resolve().parents[2] / "src"

SNIPPET = textwrap.dedent(
    """
    from haikeilabs.agentware.kei import (
        KeiProxySocketAuthorizeClient,
        KeiProxySocketSession,
    )
    from haikeilabs.agentware.operations import OperationRunner, OperationSocketClient

    def build(
        client: KeiProxySocketAuthorizeClient, session: KeiProxySocketSession
    ) -> OperationRunner:
        protocol: OperationSocketClient = client
        return OperationRunner(protocol, session, {})
    """
)


def test_socket_authorize_client_satisfies_operation_socket_client(tmp_path: Path) -> None:
    snippet = tmp_path / "harness.py"
    snippet.write_text(SNIPPET)

    stdout, stderr, status = mypy_api.run(
        [
            "--strict",
            "--no-incremental",
            "--cache-dir",
            str(tmp_path / ".mypy_cache"),
            "--ignore-missing-imports",
            "--python-version",
            "3.10",
            "--explicit-package-bases",
            str(snippet),
        ]
        + ["--config-file", "/dev/null"],
    )

    assert status == 0, stdout + stderr
