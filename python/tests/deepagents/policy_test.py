"""Tests for ToolGate: decide, audit, deny text, redaction (DZ2).

No deepagents or langchain import: these run with the core package alone.
"""

import hashlib

import pytest

from haikeilabs.agentware.integrations.deepagents import (
    BUILTIN_PREFIX,
    BUILTIN_TOOLS,
    ToolGate,
    deny_text,
    policy_tool_name,
    redact_builtin_payloads,
)
from haikeilabs.agentware.middleware.audit import AuditFilter, InMemoryAuditor
from haikeilabs.agentware.middleware.types import Action, CallerContext, Decision


class _ScriptedEvaluator:
    """PolicyEvaluator returning queued decisions; records what it saw."""

    def __init__(self, *decisions: Decision) -> None:
        self._decisions = list(decisions)
        self.calls: list[tuple[str, dict, CallerContext]] = []

    def evaluate(self, tool_name, args, caller):  # type: ignore[no-untyped-def]
        self.calls.append((tool_name, args, caller))
        return self._decisions.pop(0) if len(self._decisions) > 1 else self._decisions[0]


class _RaisingEvaluator:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def evaluate(self, tool_name, args, caller):  # type: ignore[no-untyped-def]
        raise self._exc


def _human(**overrides: object) -> CallerContext:
    base = {
        "user_id": "pedro-agent",
        "invoking_subject": "U_HUMAN",
        "session_id": "C123",
        "span_id": "call-1",
        "framework": "deepagents",
    }
    return CallerContext(**{**base, **overrides})  # type: ignore[arg-type]


# --- BUILTIN_TOOLS / policy_tool_name -------------------------------------


def test_builtin_tools_has_ten_entries_all_prefixed():
    assert len(BUILTIN_TOOLS) == 10
    expected = {
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "delete",
        "glob",
        "grep",
        "execute",
        "write_todos",
        "task",
    }
    assert set(BUILTIN_TOOLS) == expected
    for name, builtin in BUILTIN_TOOLS.items():
        assert builtin.policy_name == f"{BUILTIN_PREFIX}{name}"
        assert builtin.operation_class in ("read", "write")


def test_delete_maps_to_deepagents_delete():
    assert policy_tool_name("delete") == "deepagents.delete"
    assert BUILTIN_TOOLS["delete"].operation_class == "write"


def test_user_tool_keeps_its_name():
    assert policy_tool_name("lookup") == "lookup"


# --- decide: allow / deny / filter ----------------------------------------


def test_allow_passes_through_and_audits_under_policy_name():
    evaluator = _ScriptedEvaluator(Decision(action=Action.ALLOW, rule="r1"))
    auditor = InMemoryAuditor()
    gate = ToolGate(evaluator, auditor)

    decision = gate.decide("read_file", {"file_path": "a.txt"}, _human())

    assert decision.action is Action.ALLOW
    assert evaluator.calls[0][0] == "deepagents.read_file"
    records = auditor.query(AuditFilter())
    assert len(records) == 1
    assert records[0].tool_name == "deepagents.read_file"
    assert records[0].framework == "deepagents"
    assert records[0].invoking_subject == "U_HUMAN"
    assert records[0].session_id == "C123"


def test_user_tool_evaluated_under_own_name():
    evaluator = _ScriptedEvaluator(Decision(action=Action.ALLOW))
    gate = ToolGate(evaluator, InMemoryAuditor())

    gate.decide("lookup", {"q": "x"}, _human())

    assert evaluator.calls[0][0] == "lookup"


def test_deny_calls_on_deny_with_decision_and_caller():
    seen: list[tuple[Decision, CallerContext]] = []
    decision = Decision(action=Action.DENY, reason_code="tool_denied", hint="ask an admin")
    gate = ToolGate(
        _ScriptedEvaluator(decision), InMemoryAuditor(), on_deny=lambda d, c: seen.append((d, c))
    )
    caller = _human()

    result = gate.decide("execute", {"command": "rm -rf /"}, caller)

    assert result is decision
    assert len(seen) == 1
    assert seen[0][0].reason_code == "tool_denied"
    assert seen[0][1] is caller


def test_filter_decision_is_returned_unchanged():
    decision = Decision(action=Action.FILTER, redacted_args={"api_key": "[REDACTED]"})
    gate = ToolGate(_ScriptedEvaluator(decision), InMemoryAuditor())

    result = gate.decide("lookup", {"api_key": "***"}, _human())

    assert result.action is Action.FILTER
    assert result.redacted_args == {"api_key": "[REDACTED]"}


# --- fail closed -----------------------------------------------------------


def test_evaluator_none_raises_value_error():
    with pytest.raises(ValueError, match="fails closed"):
        ToolGate(None, InMemoryAuditor())  # type: ignore[arg-type]


def test_missing_identity_denies_without_calling_evaluator():
    evaluator = _ScriptedEvaluator(Decision(action=Action.ALLOW))
    auditor = InMemoryAuditor()
    gate = ToolGate(evaluator, auditor)

    decision = gate.decide("read_file", {}, CallerContext(user_id="x"))  # no invoking_subject

    assert decision.action is Action.DENY
    assert decision.reason_code == "missing_identity"
    assert evaluator.calls == []
    records = auditor.query(AuditFilter())
    assert len(records) == 1
    assert records[0].invoking_subject == ""


def test_raising_evaluator_denies_with_evaluator_error():
    auditor = InMemoryAuditor()
    gate = ToolGate(_RaisingEvaluator(RuntimeError("socket closed")), auditor)

    decision = gate.decide("read_file", {}, _human())

    assert decision.action is Action.DENY
    assert decision.reason_code == "evaluator_error"
    records = auditor.query(AuditFilter())
    assert len(records) == 1


# --- deny_text -------------------------------------------------------------


def test_deny_text_uses_reason_code_and_hint_only():
    decision = Decision(
        action=Action.DENY,
        reason="internal detail",
        reason_code="credential_unavailable",
        hint="run kei connectors connect",
    )

    text = deny_text("read_file", decision)

    assert "deepagents.read_file" not in text
    assert "read_file" in text
    assert "credential_unavailable" in text
    assert "kei connectors connect" in text
    assert "internal detail" not in text


def test_deny_text_has_no_url_even_with_enrollment_or_connect():
    decision = Decision(
        action=Action.DENY,
        reason_code="enrollment_required",
        enrollment={"url": "https://kei.example/enroll/one-time-secret"},
        connect={"url": "https://kei.example/connect/abc"},
    )

    text = deny_text("write_file", decision)

    assert "http" not in text
    assert "enroll" not in text.lower() or "one-time" not in text


def test_deny_text_falls_back_to_deny():
    text = deny_text("task", Decision(action=Action.DENY))
    assert "(deny)" in text


# --- redaction -------------------------------------------------------------


def test_redact_builtin_payloads_hashes_file_contents():
    content = "secret payload"
    args = {"file_path": "a.txt", "content": content}

    redacted = redact_builtin_payloads("write_file", args)

    assert redacted["file_path"] == "a.txt"
    expected = hashlib.sha256(content.encode()).hexdigest()
    assert redacted["content"] == {"sha256": expected, "len": len(content)}


def test_redact_edit_file_hashes_both_strings():
    redacted = redact_builtin_payloads("edit_file", {"old_string": "a", "new_string": "bb"})

    assert set(redacted) == {"old_string", "new_string"}
    for key, value in (("old_string", "a"), ("new_string", "bb")):
        entry = redacted[key]
        assert entry["sha256"] == hashlib.sha256(value.encode()).hexdigest()
        assert entry["len"] == len(value)


def test_redact_leaves_user_tools_and_other_args_alone():
    args = {"q": "hello"}
    assert redact_builtin_payloads("lookup", args) == args
    assert redact_builtin_payloads("read_file", {"file_path": "a.txt"}) == {"file_path": "a.txt"}


def test_audit_record_args_are_hashed_by_default():
    auditor = InMemoryAuditor()
    gate = ToolGate(_ScriptedEvaluator(Decision(action=Action.ALLOW)), auditor)

    gate.decide("write_file", {"file_path": "a.txt", "content": "top secret"}, _human())

    record = auditor.query(AuditFilter())[0]
    assert record.args["file_path"] == "a.txt"
    assert record.args["content"]["sha256"] == hashlib.sha256(b"top secret").hexdigest()


def test_delegation_fields_reach_the_audit_record():
    auditor = InMemoryAuditor()
    gate = ToolGate(_ScriptedEvaluator(Decision(action=Action.ALLOW)), auditor)
    caller = _human(parent_span="span-parent", delegation_depth=2)

    gate.decide("grep", {"pattern": "x"}, caller)

    record = auditor.query(AuditFilter())[0]
    assert record.parent_span == "span-parent"
    assert record.delegation_depth == 2
