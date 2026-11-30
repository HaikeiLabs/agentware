# T186 prototype model-adapter decisions

**Status:** prototype-only; revisit before a pilot or production contract.

## Settled for this prototype

1. **No inference proxy.** `kei-proxy` supplies the assigned model configuration; the harness sends inference requests directly to that provider. Do not route Pi completions through a Unix-socket `/v1/chat/completions` endpoint. The checked runtime source exposes `/v1/model-config`; inference is outside the local proxy path.
2. **Use the runtime-assigned default profile.** The prototype has one logical model reference, `runtime-assigned-default`. Agent definitions cannot choose or override a provider, endpoint, model ID, or credential. Missing/revoked profile status is an error, not a fallback to environment or another model.
3. **Accept the identity limitation only for the prototype.** Current model-config returns `model`, `endpoint`, and `credential`, but not `agent_id` or `profile_id`. For offline/local prototype work, treat the runtime's current default assignment as authoritative and do not claim it is pinned to a profile identity. Before any pilot, expose and verify the approved agent/profile/model identity (or add an equivalent independent pin); fail closed on mismatch.
4. **Keep provider credentials ephemeral and tenant-side.** Read the assigned config through the local runtime, hold its provider credential only in host process memory, and pass it only to the direct provider client. The prototype creates Pi's `ModelRuntime` with an in-memory credential store, disables model-catalog network refresh, and does not load a model config file. Never put the credential in agent definitions, Kei control-plane records, Pi settings/session files, audit records, or logs. Pi conversation content and provider results remain tenant-side. Agentware's existing `modelConfig()` helper strips secret fields, so the trusted host adapter uses a narrowly scoped authenticated local-socket request; do not weaken or repurpose the general safe-metadata helper.
5. **Do not imply per-call Kei model authorization.** The current model-config path is not a `model.invoke` policy decision or inference audit path. Model access for this prototype relies on the runtime's assigned profile and provider credential; this is distinct from Agentware-governed tool calls.
6. **Keep automated checks offline and tool-free.** Tests use a fake Unix-socket config server and a local fake OpenAI-compatible provider. During prototype validation, a separate live no-tools prompt smoke test returned `READY` after the user restarted the runtime; it performed no tool authorization or filesystem operation. Identity pinning and the tool authorization contract remain prerequisites before any pilot.
7. **Use conservative Pi metadata until the runtime supplies model limits.** The config response does not include context or output limits; the prototype caps the model at 8,192 context tokens and 1,024 output tokens, with zero cost placeholders. These are implementation defaults, not claims about provider capability or billing, and must be revisited before pilot use.

## Revisit before promoting the prototype

- Add profile/agent identity to the model-config contract, or supply a trusted independent allowlist, and verify the exact approved profile, agent, and model.
- Confirm the direct provider protocol and Pi API mapping for the assigned endpoint.
- Decide whether model invocation needs its own policy/audit contract; do not infer one from tool governance.
- Revisit the existing Agentware model-route client methods and any `runtime:models` smoke check against the deployed runtime version. SDK methods alone do not establish that the daemon serves those routes.
- Define the trusted host-only path for receiving the runtime's provider credential; the generic Agentware model-config helper intentionally strips secrets.
- Resolve the separate boundary question about central storage of full declarative agent instructions/config.
