package middleware

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/haikeilabs/agentware/go/llm"
)

const (
	DefaultTranscriptBufferBytes = 8 << 20
	MaxTranscriptRequestBytes    = 1 << 20
	transcriptSourcePrefix       = "sdk:"
)

var transcriptFlushInterval = 30 * time.Second

// TranscriptTrace is the ADR-054 identity attached to every transcript record.
// IDs are required; recorder construction never guesses or mints trace identity.
type TranscriptTrace struct {
	TraceSessionID   string `json:"trace_session_id"`
	AgentRunID       string `json:"agent_run_id"`
	ParentAgentRunID string `json:"parent_agent_run_id,omitempty"`
	Linkage          string `json:"linkage"`
}

// TranscriptPusher sends a bounded batch through the authenticated runtime socket.
type TranscriptPusher interface {
	PushTranscriptRecords(context.Context, string, []json.RawMessage) error
	CloseTranscriptSession(context.Context, string) error
}

type TranscriptRecorderOptions struct {
	MaxBytes int
	Disabled bool
	Logger   *slog.Logger
}

type transcriptEntry struct {
	raw  json.RawMessage
	size int
}

// TranscriptRecorder wraps an LLM backend used by inference middleware. A
// single recorder may be shared by many session-specific wrappers; its byte
// budget is process-wide and records contain serialized data, not model refs.
type TranscriptRecorder struct {
	mu             sync.Mutex
	flushMu        chan struct{}
	periodicStop   chan struct{}
	periodicDone   chan struct{}
	stopOnce       sync.Once
	closing        bool
	pusher         TranscriptPusher
	logger         *slog.Logger
	maxBytes       int
	used           int
	queue          []transcriptEntry
	runs           []string
	runSet         map[string]struct{}
	closedRuns     map[string]struct{}
	overflow       uint64
	overflowCounts map[string]uint64
	warnedOffline  bool
	closed         bool
}

// NewTranscriptRecorder constructs a recorder for one trace. Share a recorder
// process-wide only when all wrappers use the same pusher; each wrapper supplies
// its own immutable trace via WithTrace.
func NewTranscriptRecorder(pusher TranscriptPusher, opts TranscriptRecorderOptions) (*TranscriptRecorder, error) {
	if pusher == nil {
		return nil, errors.New("transcript recorder requires a runtime socket pusher")
	}
	if opts.MaxBytes < 0 {
		return nil, errors.New("transcript buffer size must not be negative")
	}
	envConfigured := false
	if value, ok := os.LookupEnv("KEI_TRANSCRIPT_BUFFER_BYTES"); ok {
		if n, err := strconv.Atoi(value); err == nil && n >= 0 {
			opts.MaxBytes = n
			envConfigured = true
		}
	}
	if opts.Disabled {
		opts.MaxBytes = 0
	} else if opts.MaxBytes == 0 && !envConfigured {
		opts.MaxBytes = DefaultTranscriptBufferBytes
	}
	if opts.Logger == nil {
		opts.Logger = slog.Default()
	}
	r := &TranscriptRecorder{pusher: pusher, logger: opts.Logger, maxBytes: opts.MaxBytes, overflowCounts: make(map[string]uint64), runSet: make(map[string]struct{}), closedRuns: make(map[string]struct{}), flushMu: make(chan struct{}, 1), periodicStop: make(chan struct{}), periodicDone: make(chan struct{})}
	if opts.MaxBytes > 0 {
		go r.periodicFlush()
	} else {
		close(r.periodicDone)
	}
	return r, nil
}

func (r *TranscriptRecorder) periodicFlush() {
	defer close(r.periodicDone)
	ticker := time.NewTicker(transcriptFlushInterval)
	defer ticker.Stop()
	for {
		select {
		case <-r.periodicStop:
			return
		case <-ticker.C:
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			_ = r.FlushTranscript(ctx)
			cancel()
		}
	}
}

// WithTrace returns a backend decorator. Trace IDs must be canonical UUIDs.
func (r *TranscriptRecorder) WithTrace(trace TranscriptTrace, backend llm.Backend) (llm.Backend, error) {
	if backend == nil {
		return nil, errors.New("transcript recorder requires an inference backend")
	}
	if !canonicalUUID(trace.TraceSessionID) || !canonicalUUID(trace.AgentRunID) || (trace.ParentAgentRunID != "" && !canonicalUUID(trace.ParentAgentRunID)) {
		return nil, errors.New("transcript recorder requires canonical ADR-054 trace IDs")
	}
	if trace.Linkage == "" {
		if trace.ParentAgentRunID == "" {
			trace.Linkage = "none"
		} else {
			trace.Linkage = "sdk"
		}
	}
	if trace.Linkage != "none" && trace.Linkage != "sdk" {
		return nil, errors.New("unsupported SDK transcript linkage")
	}
	if (trace.Linkage == "sdk") != (trace.ParentAgentRunID != "") {
		return nil, errors.New("SDK linkage must match parent_agent_run_id")
	}
	return &recordingBackend{Backend: backend, recorder: r, trace: trace}, nil
}

func canonicalUUID(v string) bool {
	id, err := uuid.Parse(v)
	return err == nil && id.String() == v && id.Version() == uuid.Version(7)
}

type recordingBackend struct {
	llm.Backend
	recorder       *TranscriptRecorder
	trace          TranscriptTrace
	mu             sync.Mutex
	seq            uint64
	seen           int
	fingerprint    [32]byte
	hasFingerprint bool
}

func (b *recordingBackend) Complete(ctx context.Context, req *llm.Request) (*llm.Response, error) {
	b.mu.Lock()
	start := b.seen
	if len(req.Messages) < b.seen || (b.hasFingerprint && transcriptMessagesFingerprint(req.Messages[:b.seen]) != b.fingerprint) {
		start = 0 // Compaction or rewrite replaced prior context; capture the new snapshot.
	}
	for _, m := range req.Messages[start:] {
		if len(m.ToolCalls) > 0 {
			for _, call := range m.ToolCalls {
				b.seq++
				b.recorder.record(b.trace, b.seq, "agent", "tool_call", map[string]any{"text": m.Content, "arguments": call.Args}, call.Name, call.ID)
			}
			continue
		}
		b.seq++
		role, kind := transcriptRoleKind(m.Role, false)
		b.recorder.record(b.trace, b.seq, role, kind, map[string]any{"text": m.Content, "tool_call_id": m.ToolCallID}, "", m.ToolCallID)
	}
	b.seen = len(req.Messages)
	b.fingerprint = transcriptMessagesFingerprint(req.Messages)
	b.hasFingerprint = true
	b.mu.Unlock()
	resp, err := b.Backend.Complete(ctx, req)
	if err != nil {
		return nil, err
	}
	b.mu.Lock()
	if resp.Reasoning != "" {
		b.seq++
		b.recorder.record(b.trace, b.seq, "reasoning", "message", map[string]any{"text": resp.Reasoning}, "", "")
	}
	if len(resp.ToolCalls) > 0 {
		for _, call := range resp.ToolCalls {
			b.seq++
			b.recorder.record(b.trace, b.seq, "agent", "tool_call", map[string]any{"text": resp.Content, "arguments": call.Args}, call.Name, call.ID)
		}
	} else {
		b.seq++
		b.recorder.record(b.trace, b.seq, "agent", "message", map[string]any{"text": resp.Content}, "", "")
	}
	b.mu.Unlock()
	return resp, nil
}

var transcriptSecrets = []*regexp.Regexp{
	regexp.MustCompile(`(?i)\bAKIA[0-9A-Z]{16}\b`),
	regexp.MustCompile(`(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}`),
	regexp.MustCompile(`\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b`),
	regexp.MustCompile(`(?i)(api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*[^\s,;]+`),
}

func redactTranscriptValue(v any) any {
	switch x := v.(type) {
	case string:
		for _, re := range transcriptSecrets {
			x = re.ReplaceAllString(x, "[REDACTED]")
		}
		return x
	case map[string]any:
		out := make(map[string]any, len(x))
		for k, val := range x {
			lower := strings.ToLower(k)
			if strings.Contains(lower, "metadata") || lower == "reasoning" || lower == "reasoning_content" || lower == "thinking" || lower == "thinking_content" || lower == "extended_thinking" {
				continue
			}
			if sensitiveTranscriptKey(k) {
				out[k] = "[REDACTED]"
			} else {
				out[k] = redactTranscriptValue(val)
			}
		}
		return out
	case []any:
		out := make([]any, len(x))
		for i, val := range x {
			out[i] = redactTranscriptValue(val)
		}
		return out
	default:
		return v
	}
}

// transcriptMessagesFingerprint detects same-length context rewrites without retaining history.
func transcriptMessagesFingerprint(messages []llm.Message) [32]byte {
	type callFingerprint struct {
		ID   string
		Name string
		Args map[string]any
	}
	type messageFingerprint struct {
		Role       llm.Role
		Content    string
		ToolCallID string
		ToolCalls  []callFingerprint
	}
	values := make([]messageFingerprint, 0, len(messages))
	for _, message := range messages {
		value := messageFingerprint{Role: message.Role, Content: message.Content, ToolCallID: message.ToolCallID}
		for _, call := range message.ToolCalls {
			value.ToolCalls = append(value.ToolCalls, callFingerprint{ID: call.ID, Name: call.Name, Args: call.Args})
		}
		values = append(values, value)
	}
	encoded, err := json.Marshal(values)
	if err != nil {
		encoded = []byte(fmt.Sprintf("%#v", values))
	}
	return sha256.Sum256(encoded)
}

func transcriptRoleKind(role llm.Role, hasToolCalls bool) (string, string) {
	switch role {
	case llm.RoleSystem:
		return "system", "message"
	case llm.RoleUser:
		return "human", "message"
	case llm.RoleTool:
		return "tool", "tool_result"
	case llm.RoleAssistant:
		if hasToolCalls {
			return "agent", "tool_call"
		}
		return "agent", "message"
	default:
		return "other", "event"
	}
}

func sensitiveTranscriptKey(k string) bool {
	k = strings.ToLower(k)
	for _, part := range []string{"token", "secret", "password", "api_key", "apikey", "authorization", "credential"} {
		if strings.Contains(k, part) {
			return true
		}
	}
	return false
}

func (r *TranscriptRecorder) record(trace TranscriptTrace, seq uint64, role, kind string, native map[string]any, toolName, toolUseID string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed || r.closing || r.maxBytes == 0 {
		return
	}
	encodedNative, err := json.Marshal(native)
	if err != nil {
		r.drop("encoding_error")
		return
	}
	var nativeValue any
	if err := json.Unmarshal(encodedNative, &nativeValue); err != nil {
		r.drop("encoding_error")
		return
	}
	record := map[string]any{"v": 1, "trace": trace, "source_id": transcriptSourcePrefix + trace.AgentRunID, "record_seq": seq, "observed_at": nil, "harness_kind": "sdk", "role": role, "kind": kind, "native": redactTranscriptValue(nativeValue)}
	if toolName != "" {
		record["tool_name"] = toolName
	}
	if toolUseID != "" {
		record["tool_use_id"] = toolUseID
	}
	data, err := json.Marshal(record)
	if err != nil {
		r.drop("encoding_error")
		return
	}
	size := len(data) + 1
	if size > r.maxBytes {
		r.drop("record_too_large")
		return
	}
	for r.used+size > r.maxBytes && len(r.queue) > 0 {
		r.used -= r.queue[0].size
		r.queue = r.queue[1:]
		r.drop("buffer_overflow")
	}
	if r.used+size > r.maxBytes {
		r.drop("buffer_overflow")
		return
	}
	r.queue = append(r.queue, transcriptEntry{raw: data, size: size})
	r.used += size
	if _, exists := r.runSet[trace.AgentRunID]; !exists {
		r.runSet[trace.AgentRunID] = struct{}{}
		r.runs = append(r.runs, trace.AgentRunID)
	}
}

// OverflowCount reports records dropped because they were too large or evicted
// to maintain the process-wide serialized-byte cap.
func (r *TranscriptRecorder) drop(reason string, count ...uint64) {
	n := uint64(1)
	if len(count) > 0 {
		n = count[0]
	}
	r.overflow += n
	r.overflowCounts[reason] += n
}

// OverflowCounts returns a copy of drop totals keyed by reason.
func (r *TranscriptRecorder) OverflowCounts() map[string]uint64 {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make(map[string]uint64, len(r.overflowCounts))
	for reason, count := range r.overflowCounts {
		out[reason] = count
	}
	return out
}

func (r *TranscriptRecorder) OverflowCount() uint64 {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.overflow
}
func (r *TranscriptRecorder) BufferedBytes() int { r.mu.Lock(); defer r.mu.Unlock(); return r.used }

// FlushTranscript sends queued records in <=1 MiB POSTs. A failed request
// leaves that batch and all later records buffered for recovery.
func (r *TranscriptRecorder) FlushTranscript(ctx context.Context) error {
	select {
	case r.flushMu <- struct{}{}:
		defer func() { <-r.flushMu }()
	case <-ctx.Done():
		return ctx.Err()
	}
	for {
		r.mu.Lock()
		if len(r.queue) == 0 {
			r.mu.Unlock()
			return nil
		}
		batch := make([]json.RawMessage, 0)
		bytes := 0
		requestBytes := 0
		var runID string
		for _, e := range r.queue {
			var item struct {
				Trace TranscriptTrace `json:"trace"`
			}
			if err := json.Unmarshal(e.raw, &item); err != nil {
				r.mu.Unlock()
				return errors.New("invalid buffered transcript identity")
			}
			if runID != "" && item.Trace.AgentRunID != runID {
				break
			}
			if runID == "" {
				runID = item.Trace.AgentRunID
				requestBytes = len(`{"agent_run_id":"`) + len(runID) + len(`","records":[`) + len(`]}`)
			}
			separator := 0
			if len(batch) > 0 {
				separator = 1
			}
			if requestBytes+separator+e.size > MaxTranscriptRequestBytes {
				break
			}
			batch = append(batch, append(json.RawMessage(nil), e.raw...))
			bytes += e.size
			requestBytes += separator + e.size
		}
		if len(batch) == 0 {
			r.drop("request_too_large")
			r.used -= r.queue[0].size
			r.queue = r.queue[1:]
			r.mu.Unlock()
			continue
		}
		reserved := append([]transcriptEntry(nil), r.queue[:len(batch)]...)
		r.queue = r.queue[len(batch):]
		r.mu.Unlock()
		if err := r.pusher.PushTranscriptRecords(ctx, runID, batch); err != nil {
			if permanentTranscriptPushError(err) {
				r.mu.Lock()
				r.used -= bytes
				r.drop("permanent_rejection", uint64(len(batch)))
				r.mu.Unlock()
				continue
			}
			r.mu.Lock()
			r.queue = append(reserved, r.queue...)
			r.mu.Unlock()
			r.mu.Lock()
			first := !r.warnedOffline
			r.warnedOffline = true
			r.mu.Unlock()
			if first {
				r.logger.Warn("transcript capture off: no Kei runtime reachable; call flush_transcript() to send later")
			}
			return err
		}
		r.mu.Lock()
		r.used -= bytes
		r.warnedOffline = false
		r.mu.Unlock()
	}
}

func permanentTranscriptConflict(code string) bool {
	switch code {
	case "transcript_capture_disabled", "transcript_capture_epoch_stale", "transcript_session_closed":
		return true
	default:
		return false
	}
}

func permanentTranscriptPushError(err error) bool {
	var status interface{ GetStatus() int }
	if !errors.As(err, &status) {
		return false
	}
	if status.GetStatus() == 400 || status.GetStatus() == 413 {
		return true
	}
	var coded interface{ GetCode() string }
	return status.GetStatus() == 409 && errors.As(err, &coded) && permanentTranscriptConflict(coded.GetCode())
}

// Close flushes all captured records, then closes every run that contributed a
// queued record. Failed transient work remains buffered and Close may be retried.
func (r *TranscriptRecorder) Close(ctx context.Context) error {
	r.mu.Lock()
	if r.closed {
		r.mu.Unlock()
		return nil
	}
	r.closing = true
	runs := append([]string(nil), r.runs...)
	r.mu.Unlock()

	r.stopOnce.Do(func() {
		if r.maxBytes > 0 {
			close(r.periodicStop)
		}
	})
	select {
	case <-r.periodicDone:
	case <-ctx.Done():
		return ctx.Err()
	}
	if err := r.FlushTranscript(ctx); err != nil {
		return err
	}
	for _, runID := range runs {
		r.mu.Lock()
		_, alreadyClosed := r.closedRuns[runID]
		r.mu.Unlock()
		if alreadyClosed {
			continue
		}
		if err := r.pusher.CloseTranscriptSession(ctx, runID); err != nil && !permanentTranscriptPushError(err) {
			return err
		}
		r.mu.Lock()
		r.closedRuns[runID] = struct{}{}
		r.mu.Unlock()
	}
	r.mu.Lock()
	r.closed = true
	r.mu.Unlock()
	return nil
}
