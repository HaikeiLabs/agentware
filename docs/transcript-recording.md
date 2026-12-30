# SDK transcript recording

The Go, Python, and TypeScript SDK recorders wrap an inference backend and keep a process-wide queue of serialized v1 transcript records. Each record includes the canonical trace reference, source ID, per-run sequence, SDK harness kind, normalized role and event kind, and native content. Tool calls put `tool_name` and `tool_use_id` at the record's top level.

The queue cap is measured from the UTF-8 JSON bytes retained for each record. `KEI_TRANSCRIPT_BUFFER_BYTES` sets the cap; `0` disables capture. Each SDK sends batches only when the complete JSON request fits C10's 1 MiB socket limit. A 400 or 413 response is treated as a permanent request rejection. A 409 is permanent only for C10's typed `transcript_capture_disabled`, `transcript_capture_epoch_stale`, and `transcript_session_closed` errors. Other HTTP and transport errors retain records for retry because C10 can return 503 while capture is unavailable, and runtime authentication or route availability can recover.

Recorders attempt a background flush every 30 seconds. Applications should also call the explicit close method during orderly shutdown: Go `Close(ctx)`, Python `await close(timeout=...)`, and TypeScript `await close(timeoutMs)`. Python registers a bounded `atexit` flush; Node registers a bounded `beforeExit` flush. The SDK does not replace an application's shutdown handling, and Go has no automatic process-exit hook.

When the backend returns reasoning, the SDK records it as a separate `role: reasoning`, `kind: message` record with its text in `native.text`, as required by transcript-export §2.2. Secret-like values are redacted before queueing. Serialization failures and capacity drops are counted rather than allowed to interrupt inference.

C10's shared `record-v1.json` fixture covers the legacy `kei.transcript-record/v1` export envelope. SDK socket records use the normalized event fields defined by C10's `transcripts/normalize.go`; they are not legacy export envelopes. The SDK reasoning record uses the v1 `reasoning` role and does not put reasoning into a special `reasoning` field.
