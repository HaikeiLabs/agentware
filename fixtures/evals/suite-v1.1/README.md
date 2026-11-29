# Eval-suite v1.1 conformance fixtures

`agentware.eval-suite.v1.1` conformance fixtures. The bundle format is exactly
the one documented in [`../suite-v1/README.md`](../suite-v1/README.md) (valid
bundles: `suite` + recorded `turns` + `expected`; invalid bundles: `suite` +
`error_contains`); this family pins only the v1.1 delta:

- schema `agentware.eval-suite.v1.1` is accepted alongside v1;
- `cases[].mocks` — per-case mock tool results, keyed by tool name — is valid
  **only** under v1.1;
- the runner serves a case's mock result to the model for an allowed call to
  a mocked tool (replacing the tool executor's result), so content checks that
  depend on tool output grade the same wherever the executor is a stub;
- the policy is untouched: a denied call never reaches a mock (deny wins), and
  tools without a mock entry fall back to the executor as before;
- v1 suites that carry `mocks` are rejected (`mocks requires schema
  'agentware.eval-suite.v1.1'`), so v1 files keep their exact behaviour.

## Why `cases[].mocks` and not `tools[].mock`

The same tool usually returns different data per case (an incident page for
one prompt, a runbook for another). Per-case mocks keyed by tool name express
that directly; per-tool mocks would force one result per suite or a parallel
override mechanism.

## Consumers

- Python: `python/tests/evals_conformance_test.py` (replays every fixture
  through the real loader and grader with a scripted client; must pass).
- A port of the grader in another language replays the same bundles; because
  mocks change grading outcomes, the port must implement them to stay
  conformance-locked on v1.1.

## The family is not in the conformance gate (yet)

Same situation as the v1 family: one language today, so this family is
deliberately not registered in `scripts/conformance/gate.py` `FAMILIES`. The
three registration steps are listed in the v1 README.

## Case inventory

- `mock-result.fixture.json` — a content check that depends on tool output
  passes with a mock, and the same-shaped reply fails without one (the
  Playground/home parity point).
- `mock-per-case.fixture.json` — the same tool with a different mock per case.
- `deny-still-wins.fixture.json` — a denied call to a mocked tool: the mock is
  never served (`expect.deny` passes), and a case that expected the tool to
  run fails with `was denied by policy`.
- `mocks-under-v1.invalid.json` — `mocks` under schema v1 is rejected.
- `mock-unknown-tool.invalid.json` — a mock for a tool outside `tools`.
- `mock-value-not-string.invalid.json` — mock values must be strings.
