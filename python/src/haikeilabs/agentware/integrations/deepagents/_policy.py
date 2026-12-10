"""ToolGate: decide, audit and deny for one Deep Agents tool call.

No deepagents or langchain import here: this module runs with the core package
alone (the tests do too). The LangChain middleware (DZ5) calls into this; it is
also usable on its own.

Governance shape per tool call:

1. Resolve the policy name — ``deepagents.<name>`` for a Deep Agents built-in,
   the name unchanged for a user tool (:func:`policy_tool_name`).
2. Fail closed on missing identity: a caller with an empty ``invoking_subject``
   is denied with ``reason_code="missing_identity"`` and the evaluator is never
   called. There is no allow-without-evaluator escape hatch — constructing a
   :class:`ToolGate` with ``evaluator=None`` raises ``ValueError``.
3. Evaluate. Any exception from the evaluator becomes
   ``Decision(action=DENY, reason_code="evaluator_error")`` — an unreachable or
   broken policy endpoint denies, never allows.
4. Audit exactly one :class:`~haikeilabs.agentware.middleware.audit.AuditRecord`
   per decision, before execution, under the policy name with arguments run
   through the ``audit_args`` sanitizer (default: file payloads hashed).
5. Return the decision; on DENY call ``on_deny(decision, caller)`` when one is
   configured. The deny text (:func:`deny_text`) is fixed and short and never
   carries ``decision.reason``, ``enrollment`` or ``connect`` — those can hold
   one-time URLs that must only reach the human privately via ``on_deny``.

Every built-in is governed, ``write_todos`` included: there are no local
exemptions, so a policy has to permit each built-in by its prefixed name.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from haikeilabs.agentware.middleware.audit import Auditor, AuditRecord
from haikeilabs.agentware.middleware.policy import PolicyEvaluator
from haikeilabs.agentware.middleware.types import Action, CallerContext, Decision

#: Prefix every Deep Agents built-in carries in policy, audit and the manifest.
BUILTIN_PREFIX = "deepagents."

#: The framework name recorded on every audit record from this integration.
FRAMEWORK = "deepagents"


@dataclass(frozen=True)
class BuiltinTool:
    """One Deep Agents built-in tool as policy sees it.

    ``policy_name`` is the harness-prefixed name (like kei-lime-pi's
    ``pi.read``/``pi.write``). ``operation_class`` is what the manifest export
    accepts — only ``"read"`` and ``"write"`` — so anything that changes state,
    runs code or starts an agent is ``"write"``.
    """

    policy_name: str
    operation_class: Literal["read", "write"]
    description: str


def _builtin(name: str, operation_class: Literal["read", "write"], description: str) -> BuiltinTool:
    return BuiltinTool(
        policy_name=f"{BUILTIN_PREFIX}{name}",
        operation_class=operation_class,
        description=description,
    )


_BUILTIN_ROWS: tuple[tuple[str, Literal["read", "write"], str], ...] = (
    ("ls", "read", "List directory entries in the agent filesystem backend."),
    ("read_file", "read", "Read a file from the agent filesystem backend."),
    ("glob", "read", "Find files by glob pattern."),
    ("grep", "read", "Search file contents for a pattern."),
    (
        "write_file",
        "write",
        "Write a file in the agent filesystem backend; payload is hashed in audit records.",
    ),
    (
        "edit_file",
        "write",
        "Edit a file in the agent filesystem backend; payloads are hashed in audit records.",
    ),
    ("delete", "write", "Delete a file or directory from the agent filesystem backend."),
    ("execute", "write", "Run a shell command (only does anything with a sandbox backend)."),
    ("write_todos", "write", "Update the agent's planning todos; still governed."),
    (
        "task",
        "write",
        "Start a subagent; a policy can restrict which subagent_type may be started.",
    ),
)

#: Every Deep Agents 0.7.1 built-in tool, mapped to its policy-side view. The
#: async-subagent tools (``start_async_task``/``update_async_task``) are not
#: here: the integration refuses async subagents.
BUILTIN_TOOLS: Mapping[str, BuiltinTool] = {
    name: _builtin(name, op, desc) for name, op, desc in _BUILTIN_ROWS
}


def policy_tool_name(name: str) -> str:
    """Return the policy/audit name for a model-facing tool name.

    Built-ins map to ``deepagents.<name>`` (see :data:`BUILTIN_TOOLS`); any
    other name — a user tool — is returned unchanged. A user tool may not use
    the ``deepagents.`` prefix; the manifest export and agent factory refuse one.
    """
    builtin = BUILTIN_TOOLS.get(name)
    return builtin.policy_name if builtin is not None else name


#: Arguments that carry file payloads in built-in calls, hashed by default.
_PAYLOAD_ARGS: Mapping[str, tuple[str, ...]] = {
    "write_file": ("content",),
    "edit_file": ("old_string", "new_string"),
}


def _hash_payload(value: Any) -> dict[str, Any]:
    """Replace a payload value with ``{"sha256": ..., "len": ...}``."""
    if isinstance(value, str):
        raw = value.encode("utf-8")
    elif isinstance(value, bytes):
        raw = value
    else:
        raw = repr(value).encode("utf-8")
    return {"sha256": hashlib.sha256(raw).hexdigest(), "len": len(raw)}


def redact_builtin_payloads(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Return ``args`` with built-in file payloads replaced by their hashes.

    The audit record keeps a fingerprint of what was sent (``sha256`` and byte
    length) instead of the payload itself. Only Deep Agents built-ins are
    redacted — ``tool_name`` is the model-facing name — and only for the known
    payload arguments; everything else passes through untouched.
    """
    bare = tool_name[len(BUILTIN_PREFIX) :] if tool_name.startswith(BUILTIN_PREFIX) else tool_name
    payload_keys = _PAYLOAD_ARGS.get(bare)
    if payload_keys is None:
        return dict(args)
    redacted = dict(args)
    for key in payload_keys:
        if key in redacted:
            redacted[key] = _hash_payload(redacted[key])
    return redacted


def deny_text(tool_name: str, decision: Decision) -> str:
    """Return the fixed, short deny text shown to the model.

    Uses ``decision.reason_code`` (falling back to ``"deny"``) and
    ``decision.hint`` only. It never includes ``decision.reason``,
    ``decision.enrollment`` or ``decision.connect`` — those can carry one-time
    URLs that the harness delivers privately through ``on_deny`` and must never
    reach the model, logs or the audit trail.
    """
    code = decision.reason_code or "deny"
    text = f"Tool call '{tool_name}' was denied by policy ({code})."
    if decision.hint:
        text = f"{text} {decision.hint}"
    return text


#: Called with ``(decision, caller)`` after a DENY is decided and audited.
OnDeny = Callable[[Decision, CallerContext], None]

#: Sanitizer applied to arguments before they are written to the audit record.
AuditArgsSanitizer = Callable[[str, dict[str, Any]], dict[str, Any]]


class ToolGate:
    """Decide and audit one Deep Agents tool call, fail closed.

    ``decide(tool_name, args, caller)`` evaluates under the policy name from
    :func:`policy_tool_name` (built-ins get the ``deepagents.`` prefix; user
    tools keep their own), writes exactly one audit record per decision with
    ``framework="deepagents"``, and calls ``on_deny(decision, caller)`` on a
    deny. Fail-closed paths:

    - ``evaluator=None`` raises ``ValueError`` at construction — there is no
      allow-all escape hatch.
    - A caller with an empty ``invoking_subject`` denies with
      ``reason_code="missing_identity"`` without calling the evaluator.
    - An exception from the evaluator denies with
      ``reason_code="evaluator_error"``.

    The audit record is written on every path, including the fail-closed ones.
    """

    def __init__(
        self,
        evaluator: PolicyEvaluator | None,
        auditor: Auditor,
        *,
        audit_args: AuditArgsSanitizer = redact_builtin_payloads,
        on_deny: OnDeny | None = None,
    ) -> None:
        if evaluator is None:
            raise ValueError(
                "ToolGate requires a policy evaluator; governance fails closed with no allow-all mode"
            )
        self._evaluator = evaluator
        self._auditor = auditor
        self._audit_args = audit_args
        self._on_deny = on_deny

    def decide(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
        """Decide one tool call and audit it. Never raises for policy reasons."""
        policy_name = policy_tool_name(tool_name)

        if not caller.invoking_subject:
            decision = self._deny(
                reason_code="missing_identity",
                reason="caller has no invoking_subject; governance fails closed",
            )
            self._audit(policy_name, args, caller, decision)
            return decision

        try:
            decision = self._evaluator.evaluate(policy_name, args, caller)
        except Exception as exc:  # noqa: BLE001 - fail closed on any evaluator error
            decision = self._deny(
                reason_code="evaluator_error",
                reason=f"policy evaluator raised {type(exc).__name__}: {exc}",
            )

        if decision.action is Action.DENY and not decision.reason_code:
            decision.reason_code = "deny"

        self._audit(policy_name, args, caller, decision)

        if decision.action is Action.DENY and self._on_deny is not None:
            self._on_deny(decision, caller)

        return decision

    @staticmethod
    def _deny(*, reason_code: str, reason: str) -> Decision:
        return Decision(action=Action.DENY, reason=reason, reason_code=reason_code)

    def _audit(
        self,
        policy_name: str,
        args: dict[str, Any],
        caller: CallerContext,
        decision: Decision,
    ) -> None:
        self._auditor.record(
            AuditRecord(
                session_id=caller.session_id,
                tool_name=policy_name,
                args=self._audit_args(policy_name, args),
                decision=decision,
                invoking_subject=caller.invoking_subject,
                parent_span=caller.parent_span,
                delegation_depth=caller.delegation_depth,
                framework=FRAMEWORK,
            )
        )
