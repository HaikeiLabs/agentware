"""Publish the Deep Agents tool surface to Kei as a ``kei.tool-manifest/v4`` document.

Kei discovers a harness's tools from the manifest it syncs and recommends
policies from it, so this module exports one v4 document with every tool the
agent can call:

- **Built-ins** come from :func:`builtin_tool_specs`: one :class:`ToolSpec`
  per :data:`~haikeilabs.agentware.integrations.deepagents._policy.BUILTIN_TOOLS`
  entry — ``service``/``source`` ``deepagents``, a ``harness_executor`` route
  whose ``executor`` is ``deepagents`` and whose ``registration`` is the
  policy name (the ``deepagents.<name>`` from DZ2), and the description from
  ``BUILTIN_TOOLS``. All ten are always listed, whether or not this agent has
  subagents or a sandbox backend, so a policy can be written for each before
  it is first used.
- **User tools** come from the caller as :class:`~haikeilabs.agentware.toolspec.ToolSpec`
  values and pass through unchanged: the integration never invents ``service``,
  ``operation_class`` or routes for them. A spec that ``ToolSpec.to_wire()``
  rejects stops the export.

Checks run before anything is sent (:func:`deepagents_tool_manifest` raises
``ValueError``): every name matches ``^[a-z0-9_]+(\\.[a-z0-9_]+)*$``, no user
name starts with ``deepagents.``, no duplicates, at most 256 tools.

:func:`sync_deepagents_tools` builds the document and calls
:func:`~haikeilabs.agentware.kei.tool_sync.sync_tool_manifest`; a
``ToolManifestSyncError`` means the harness must not serve.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from haikeilabs.agentware.kei.tool_sync import (
    ToolManifestSyncConfig,
    ToolManifestSyncResult,
    sync_tool_manifest,
)
from haikeilabs.agentware.toolspec import ToolSpec, serialize_tool_specs_v4

from ._policy import BUILTIN_PREFIX, BUILTIN_TOOLS

__all__ = [
    "MAX_MANIFEST_TOOLS",
    "builtin_tool_specs",
    "deepagents_tool_manifest",
    "sync_deepagents_tools",
]

#: The most tools one manifest may carry (built-ins plus user tools).
MAX_MANIFEST_TOOLS = 256

#: Tool names are lowercase snake_case segments joined by dots.
_NAME_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)*$")


def builtin_tool_specs() -> list[ToolSpec]:
    """Return one :class:`ToolSpec` per Deep Agents built-in tool.

    The spec's name and route ``registration`` are the policy name from
    :data:`~haikeilabs.agentware.integrations.deepagents._policy.BUILTIN_TOOLS`
    (``deepagents.<name>``), so policy, audit and manifest agree on one name.
    ``service`` and ``source`` are ``deepagents``, ``operation_class`` comes
    from the built-in row (only ``read``/``write``), and the description is
    the built-in's. The order follows ``BUILTIN_TOOLS``.
    """
    specs: list[ToolSpec] = []
    for builtin in BUILTIN_TOOLS.values():
        specs.append(
            ToolSpec(
                name=builtin.policy_name,
                description=builtin.description,
                service="deepagents",
                source="deepagents",
                operation_class=builtin.operation_class,
                route={
                    "harness_executor": {
                        "executor": "deepagents",
                        "registration": builtin.policy_name,
                    }
                },
            )
        )
    return specs


def deepagents_tool_manifest(
    user_specs: Sequence[ToolSpec], *, sync_mode: str = "replace"
) -> dict[str, Any]:
    """Build the ``kei.tool-manifest/v4`` document for this agent's tools.

    Built-ins come first (see :func:`builtin_tool_specs`), then the user
    specs unchanged, through
    :func:`~haikeilabs.agentware.toolspec.serialize_tool_specs_v4`. A user
    spec that ``ToolSpec.to_wire()`` rejects — a missing route, a bad
    operation class — raises its ``ValueError``.

    Raises:
        ValueError: A name does not match ``^[a-z0-9_]+(\\.[a-z0-9_]+)*$``,
            a user tool name starts with ``deepagents.``, two tools share a
            name, there are more than :data:`MAX_MANIFEST_TOOLS` tools, or
            ``sync_mode`` is not ``replace``/``merge``.
    """
    specs = [*builtin_tool_specs(), *user_specs]
    if len(specs) > MAX_MANIFEST_TOOLS:
        raise ValueError(
            f"a tool manifest carries at most {MAX_MANIFEST_TOOLS} tools; got {len(specs)}"
        )
    seen: set[str] = set()
    for index, spec in enumerate(specs):
        if not _NAME_RE.match(spec.name):
            raise ValueError(f"tool name '{spec.name}' must match ^[a-z0-9_]+(\\.[a-z0-9_]+)*$")
        if spec.name in seen:
            raise ValueError(f"duplicate tool name '{spec.name}'")
        seen.add(spec.name)
    for index, spec in enumerate(user_specs):
        if spec.name.startswith(BUILTIN_PREFIX):
            raise ValueError(
                f"user tool '{spec.name}' must not start with '{BUILTIN_PREFIX}'; "
                "that prefix belongs to the Deep Agents built-ins"
            )
    return serialize_tool_specs_v4(specs, sync_mode=sync_mode)


def sync_deepagents_tools(
    user_specs: Sequence[ToolSpec],
    config: ToolManifestSyncConfig,
    *,
    sync_mode: str = "replace",
    expect_tools: bool = True,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], Any] = time.sleep,
) -> ToolManifestSyncResult:
    """Build the v4 manifest and register it with Kei.

    Runs at harness startup, before the agent serves. The document is built
    by :func:`deepagents_tool_manifest` (so every check runs first) and sent
    through :func:`~haikeilabs.agentware.kei.tool_sync.sync_tool_manifest`,
    which keeps the retry, backoff and empty-manifest behaviour of v3 syncs
    and requires the control plane to acknowledge v4.

    Args:
        user_specs: The agent's own tools; built-ins are always added.
        config: Control plane, token and egress settings.
        sync_mode: ``replace`` (the default) or ``merge``.
        expect_tools: Whether this harness is configured with tools. An empty
            manifest is never sent; it raises when tools are expected and
            returns ``sent=False`` when they are not.
        transport, sleep: Replaced in tests only.

    Raises:
        ValueError: The document failed the manifest checks (nothing sent).
        ToolManifestSyncError: The sync failed — including a v4 PUT the
            control plane did not acknowledge. The harness must not serve.
    """
    document = deepagents_tool_manifest(user_specs, sync_mode=sync_mode)
    return sync_tool_manifest(
        document,
        config,
        expect_tools=expect_tools,
        transport=transport,
        sleep=sleep,
    )
