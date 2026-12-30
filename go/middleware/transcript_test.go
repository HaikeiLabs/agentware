package middleware

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/haikeilabs/agentware/go/llm"
)

type transcriptPushFunc func(context.Context, string, []json.RawMessage) error

func (f transcriptPushFunc) PushTranscriptRecords(ctx context.Context, run string, records []json.RawMessage) error {
	return f(ctx, run, records)
}

type transcriptTestBackend struct{}

func (transcriptTestBackend) Complete(_ context.Context, req *llm.Request) (*llm.Response, error) {
	return &llm.Response{Content: "response", Reasoning: "private reasoning", ToolCalls: []llm.ToolCall{{Name: "lookup", Args: map[string]any{"token": "secret-value"}}}}, nil
}
func (transcriptTestBackend) SupportsNativeToolCalling() bool { return true }
func (transcriptTestBackend) ModelName() string               { return "test" }
func (transcriptTestBackend) ContextWindowSize() int          { return 4096 }

const transcriptTestSession = "0193f6a2-7c1e-7b3a-9d2e-4f8a1c2b3d4e"
const transcriptTestRun = "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f70"

func TestTranscriptRecorderRejectsUnverifiedTraceIdentity(t *testing.T) {
	r, err := NewTranscriptRecorder(transcriptPushFunc(func(context.Context, string, []json.RawMessage) error { return nil }), TranscriptRecorderOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := r.WithTrace(TranscriptTrace{TraceSessionID: "caller-claimed-session", AgentRunID: transcriptTestRun}, transcriptTestBackend{}); err == nil {
		t.Fatal("noncanonical trace identity was accepted")
	}
	if _, err := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun, ParentAgentRunID: transcriptTestSession, Linkage: "none"}, transcriptTestBackend{}); err == nil {
		t.Fatal("inconsistent parent linkage was accepted")
	}
}

func TestTranscriptRecorderCapturesAndFlushesWithTraceRedaction(t *testing.T) {
	var batches [][]json.RawMessage
	pusher := transcriptPushFunc(func(_ context.Context, run string, records []json.RawMessage) error {
		if run != transcriptTestRun {
			t.Fatalf("run=%s", run)
		}
		batches = append(batches, records)
		return nil
	})
	r, err := NewTranscriptRecorder(pusher, TranscriptRecorderOptions{MaxBytes: 2048})
	if err != nil {
		t.Fatal(err)
	}
	backend, err := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
	if err != nil {
		t.Fatal(err)
	}
	_, err = backend.Complete(context.Background(), &llm.Request{Messages: []llm.Message{{Role: llm.RoleUser, Content: "hello"}}})
	if err != nil {
		t.Fatal(err)
	}
	if r.BufferedBytes() == 0 {
		t.Fatal("no transcript buffered")
	}
	if err := r.FlushTranscript(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(batches) != 1 || len(batches[0]) != 2 {
		t.Fatalf("batches=%d records=%d", len(batches), len(batches[0]))
	}
	joined := string(batches[0][1])
	if !containsAll(joined, "\"trace_session_id\"", "\"agent_run_id\"", "\"harness_kind\":\"sdk\"", "\"role\":\"agent\"", "[REDACTED]") || strings.Contains(joined, "reasoning") {
		t.Fatalf("record missing identity/redaction or retained reasoning: %s", joined)
	}
}
func containsAll(s string, parts ...string) bool {
	for _, p := range parts {
		if !strings.Contains(s, p) {
			return false
		}
	}
	return true
}

func TestTranscriptRecorderOverflowAcrossConcurrentSessions(t *testing.T) {
	p := transcriptPushFunc(func(context.Context, string, []json.RawMessage) error { return nil })
	r, err := NewTranscriptRecorder(p, TranscriptRecorderOptions{MaxBytes: 64 << 10})
	if err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 100; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			sessionID, _ := uuid.NewV7()
			runID, _ := uuid.NewV7()
			tr := TranscriptTrace{TraceSessionID: sessionID.String(), AgentRunID: runID.String()}
			b, e := r.WithTrace(tr, transcriptTestBackend{})
			if e != nil {
				t.Error(e)
				return
			}
			for j := 0; j < 20; j++ {
				_, e = b.Complete(context.Background(), &llm.Request{Messages: []llm.Message{{Role: llm.RoleUser, Content: strings.Repeat("x", 200)}}})
				if e != nil {
					t.Error(e)
					return
				}
			}
		}(i)
	}
	wg.Wait()
	if got := r.BufferedBytes(); got > 64<<10 {
		t.Fatalf("buffer=%d", got)
	}
	if r.OverflowCount() == 0 {
		t.Fatal("expected overflow")
	}
	if r.OverflowCounts()["buffer_overflow"] == 0 {
		t.Fatalf("overflow reasons=%v", r.OverflowCounts())
	}
}
func TestTranscriptRecorderOfflineWarningOnceAndRecovery(t *testing.T) {
	calls := 0
	offline := true
	p := transcriptPushFunc(func(context.Context, string, []json.RawMessage) error {
		calls++
		if offline {
			return errors.New("offline")
		}
		return nil
	})
	r, _ := NewTranscriptRecorder(p, TranscriptRecorderOptions{MaxBytes: 2048})
	b, _ := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
	_, _ = b.Complete(context.Background(), &llm.Request{})
	if r.FlushTranscript(context.Background()) == nil {
		t.Fatal("expected offline error")
	}
	offline = false
	if err := r.FlushTranscript(context.Background()); err != nil {
		t.Fatal(err)
	}
	if r.BufferedBytes() != 0 || calls != 2 {
		t.Fatalf("buffer=%d calls=%d", r.BufferedBytes(), calls)
	}
}
func TestTranscriptRecorderDoesNotDuplicateCumulativeHistory(t *testing.T) {
	r, err := NewTranscriptRecorder(transcriptPushFunc(func(context.Context, string, []json.RawMessage) error { return nil }), TranscriptRecorderOptions{MaxBytes: 4096})
	if err != nil {
		t.Fatal(err)
	}
	backend, err := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
	if err != nil {
		t.Fatal(err)
	}
	_, _ = backend.Complete(context.Background(), &llm.Request{Messages: []llm.Message{{Role: llm.RoleUser, Content: "first"}}})
	_, _ = backend.Complete(context.Background(), &llm.Request{Messages: []llm.Message{{Role: llm.RoleUser, Content: "first"}, {Role: llm.RoleAssistant, Content: "done"}, {Role: llm.RoleUser, Content: "second"}}})
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.queue) != 5 {
		t.Fatalf("records=%d, want 5", len(r.queue))
	}
	for i, entry := range r.queue {
		var record struct {
			Seq uint64 `json:"record_seq"`
		}
		if err := json.Unmarshal(entry.raw, &record); err != nil {
			t.Fatal(err)
		}
		if record.Seq != uint64(i+1) {
			t.Fatalf("record %d seq=%d", i, record.Seq)
		}
	}
}

type permanentTranscriptError struct{}

func (permanentTranscriptError) Error() string  { return "bad transcript request" }
func (permanentTranscriptError) GetStatus() int { return 400 }

func TestTranscriptRecorderDropsC10PermanentRejection(t *testing.T) {
	r, _ := NewTranscriptRecorder(transcriptPushFunc(func(context.Context, string, []json.RawMessage) error { return permanentTranscriptError{} }), TranscriptRecorderOptions{MaxBytes: 4096})
	backend, _ := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
	_, _ = backend.Complete(context.Background(), &llm.Request{})
	if err := r.FlushTranscript(context.Background()); err != nil {
		t.Fatal(err)
	}
	if r.BufferedBytes() != 0 || r.OverflowCounts()["permanent_rejection"] != 1 {
		t.Fatalf("buffer=%d counts=%v", r.BufferedBytes(), r.OverflowCounts())
	}
}

func TestTranscriptRecorderCloseHonorsDeadlineAndCountsLoss(t *testing.T) {
	p := transcriptPushFunc(func(ctx context.Context, _ string, _ []json.RawMessage) error { <-ctx.Done(); return ctx.Err() })
	r, _ := NewTranscriptRecorder(p, TranscriptRecorderOptions{MaxBytes: 2048})
	b, _ := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
	_, _ = b.Complete(context.Background(), &llm.Request{})
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	started := time.Now()
	_ = r.Close(ctx)
	if time.Since(started) > time.Second {
		t.Fatal("close exceeded deadline")
	}
	if r.BufferedBytes() != 0 || r.OverflowCount() == 0 {
		t.Fatal("close did not account for dropped buffered records")
	}
}
