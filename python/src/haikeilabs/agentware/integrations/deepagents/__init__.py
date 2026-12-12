"""LangChain Deep Agents integration: govern every tool call with Agentware.

The package is split so the dependency-free half imports eagerly and the
framework half stays optional (the ``deepagents`` extra, Python >= 3.11):

- ``_caller`` — caller resolution and the delegation context variable; no
  framework import, always available.
- ``_policy`` — ``ToolGate`` (decide + audit, fail-closed), deny text, audit
  argument redaction, ``BUILTIN_TOOLS``; no framework import.
- ``_manifest`` — the ``kei.tool-manifest/v4`` export and sync
  (``builtin_tool_specs``, ``deepagents_tool_manifest``,
  ``sync_deepagents_tools``); no framework import.
- ``governance``, ``guardrails``, ``agent`` — the LangChain middleware and
  ``create_governed_deep_agent``; they need the extra and are imported lazily.

Importing a name from the lazy half without the extra installed raises
``ImportError`` with the install command.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ._caller import (
    CallerSource,
    MissingCallerError,
    call_caller,
    current_delegated,
    delegated,
    resolve_caller,
)
from ._manifest import (
    MAX_MANIFEST_TOOLS,
    builtin_tool_specs,
    deepagents_tool_manifest,
    sync_deepagents_tools,
)
from ._policy import (
    BUILTIN_PREFIX,
    BUILTIN_TOOLS,
    BuiltinTool,
    ToolGate,
    deny_text,
    policy_tool_name,
    redact_builtin_payloads,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .agent import UngovernedSubagentError, create_governed_deep_agent, govern_subagents
    from .governance import AgentwareToolMiddleware, GovernanceConfig
    from .guardrails import AgentwareGuardrailsMiddleware, GuardrailConfig

__all__ = [
    "BUILTIN_PREFIX",
    "BUILTIN_TOOLS",
    "AgentwareGuardrailsMiddleware",
    "AgentwareToolMiddleware",
    "BuiltinTool",
    "CallerSource",
    "GovernanceConfig",
    "GuardrailConfig",
    "MAX_MANIFEST_TOOLS",
    "MissingCallerError",
    "builtin_tool_specs",
    "ToolGate",
    "UngovernedSubagentError",
    "call_caller",
    "deny_text",
    "policy_tool_name",
    "redact_builtin_payloads",
    "create_governed_deep_agent",
    "current_delegated",
    "delegated",
    "govern_subagents",
    "resolve_caller",
    "sync_deepagents_tools",
    "deepagents_tool_manifest",
]

# Names that live in modules which need the deepagents extra.
_LAZY_NAMES = {
    "AgentwareToolMiddleware",
    "GovernanceConfig",
    "AgentwareGuardrailsMiddleware",
    "GuardrailConfig",
    "UngovernedSubagentError",
    "govern_subagents",
    "create_governed_deep_agent",
}

_INSTALL_HINT = (
    "the deepagents integration needs the 'deepagents' extra: "
    'pip install "haikeilabs-agentware[deepagents]" (Python >= 3.11)'
)


def __getattr__(name: str) -> Any:
    """Resolve the framework-dependent exports lazily so the extra stays optional."""
    if name not in _LAZY_NAMES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    try:
        if name in ("AgentwareToolMiddleware", "GovernanceConfig"):
            from .governance import AgentwareToolMiddleware, GovernanceConfig

            return {
                "AgentwareToolMiddleware": AgentwareToolMiddleware,
                "GovernanceConfig": GovernanceConfig,
            }[name]
        if name in ("AgentwareGuardrailsMiddleware", "GuardrailConfig"):
            from .guardrails import AgentwareGuardrailsMiddleware, GuardrailConfig

            return {
                "AgentwareGuardrailsMiddleware": AgentwareGuardrailsMiddleware,
                "GuardrailConfig": GuardrailConfig,
            }[name]
        if name in ("UngovernedSubagentError", "govern_subagents", "create_governed_deep_agent"):
            from .agent import UngovernedSubagentError, create_governed_deep_agent, govern_subagents

            return {
                "UngovernedSubagentError": UngovernedSubagentError,
                "govern_subagents": govern_subagents,
                "create_governed_deep_agent": create_governed_deep_agent,
            }[name]
    except ImportError as exc:  # pragma: no cover - exercised when the extra is absent
        raise ImportError(f"{name}: {_INSTALL_HINT}") from exc
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Include the lazy names in dir() so tab completion sees them."""
    return sorted(__all__)
