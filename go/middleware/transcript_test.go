package middleware

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"reflect"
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
func (transcriptPushFunc) CloseTranscriptSession(context.Context, string) error { return nil }

type transcriptSessionPushFuncs struct {
	push  func(context.Context, string, []json.RawMessage) error
	close func(context.Context, string) error
}

func (p transcriptSessionPushFuncs) PushTranscriptRecords(ctx context.Context, run string, records []json.RawMessage) error {
	return p.push(ctx, run, records)
}
func (p transcriptSessionPushFuncs) CloseTranscriptSession(ctx context.Context, run string) error {
	return p.close(ctx, run)
}

type transcriptTestBackend struct{}

func (transcriptTestBackend) Complete(_ context.Context, req *llm.Request) (*llm.Response, error) {
	return &llm.Response{Content: "response", Reasoning: "private reasoning", ToolCalls: []llm.ToolCall{{ID: "call-1", Name: "lookup", Args: map[string]any{"token": "secret-value"}}}}, nil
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
	if len(batches) != 1 || len(batches[0]) != 3 {
		t.Fatalf("batches=%d records=%d", len(batches), len(batches[0]))
	}
	joined := string(batches[0][1]) + string(batches[0][2])
	var actual map[string]any
	if err := json.Unmarshal(batches[0][2], &actual); err != nil {
		t.Fatal(err)
	}
	goldenBytes, err := os.ReadFile("../../fixtures/kei/transcript-sdk-tool-call-v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var golden map[string]any
	if err := json.Unmarshal(goldenBytes, &golden); err != nil {
		t.Fatal(err)
	}
	for key, expected := range golden {
		if !reflect.DeepEqual(actual[key], expected) {
			t.Errorf("golden field %s = %#v, want %#v", key, actual[key], expected)
		}
	}
	if !containsAll(joined, "\"trace_session_id\"", "\"agent_run_id\"", "\"harness_kind\":\"sdk\"", "\"role\":\"agent\"", "\"role\":\"reasoning\"", "private reasoning", "\"kind\":\"tool_call\"", "\"tool_name\":\"lookup\"", "\"tool_use_id\":\"call-1\"", "[REDACTED]") {
		t.Fatalf("record missing identity, reasoning, or redaction: %s", joined)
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
	if len(r.queue) != 7 {
		t.Fatalf("records=%d, want 7", len(r.queue))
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

func TestTranscriptRecorderDetectsSameLengthCompaction(t *testing.T) {
	var records []json.RawMessage
	r, _ := NewTranscriptRecorder(transcriptPushFunc(func(_ context.Context, _ string, batch []json.RawMessage) error {
		records = append(records, batch...)
		return nil
	}), TranscriptRecorderOptions{MaxBytes: 8192})
	backend, _ := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
	_, _ = backend.Complete(context.Background(), &llm.Request{Messages: []llm.Message{{Role: llm.RoleUser, Content: "before"}, {Role: llm.RoleAssistant, Content: "stable"}}})
	_, _ = backend.Complete(context.Background(), &llm.Request{Messages: []llm.Message{{Role: llm.RoleUser, Content: "compacted summary"}, {Role: llm.RoleAssistant, Content: "stable"}}})
	if err := r.FlushTranscript(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(records) != 8 {
		t.Fatalf("records=%d, want 8", len(records))
	}
	if !strings.Contains(string(records[4]), "compacted summary") {
		t.Fatalf("same-length compaction was not captured: %s", records[4])
	}
}

type statusTranscriptError struct {
	status int
	code   string
}

func (statusTranscriptError) Error() string     { return "C10 transcript HTTP response" }
func (e statusTranscriptError) GetStatus() int  { return e.status }
func (e statusTranscriptError) GetCode() string { return e.code }

func TestTranscriptRecorderClassifiesC10Statuses(t *testing.T) {
	permanent := []struct {
		status int
		code   string
	}{
		{status: 400},
		{status: 413},
		{status: 409, code: "transcript_capture_disabled"},
		{status: 409, code: "transcript_capture_epoch_stale"},
		{status: 409, code: "transcript_session_closed"},
	}
	for _, tc := range permanent {
		t.Run(fmt.Sprintf("%d/%s", tc.status, tc.code), func(t *testing.T) {
			calls := 0
			r, _ := NewTranscriptRecorder(transcriptPushFunc(func(context.Context, string, []json.RawMessage) error {
				calls++
				return statusTranscriptError{status: tc.status, code: tc.code}
			}), TranscriptRecorderOptions{MaxBytes: 4096})
			backend, _ := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
			_, _ = backend.Complete(context.Background(), &llm.Request{})
			if err := r.FlushTranscript(context.Background()); err != nil {
				t.Fatal(err)
			}
			if r.BufferedBytes() != 0 || r.OverflowCounts()["permanent_rejection"] == 0 || calls == 0 {
				t.Fatalf("buffer=%d counts=%v calls=%d", r.BufferedBytes(), r.OverflowCounts(), calls)
			}
		})
	}
	for _, tc := range []statusTranscriptError{{status: 401}, {status: 503}, {status: 409, code: "other_conflict"}} {
		t.Run(fmt.Sprintf("retryable/%d/%s", tc.status, tc.code), func(t *testing.T) {
			r, _ := NewTranscriptRecorder(transcriptPushFunc(func(context.Context, string, []json.RawMessage) error { return tc }), TranscriptRecorderOptions{MaxBytes: 4096})
			backend, _ := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
			_, _ = backend.Complete(context.Background(), &llm.Request{})
			if err := r.FlushTranscript(context.Background()); err == nil {
				t.Fatal("retryable C10 response was swallowed")
			}
			if r.BufferedBytes() == 0 {
				t.Fatalf("status %d discarded buffered records", tc.status)
			}
		})
	}
}

func TestTranscriptRecorderFlushesValidRecordsAfterTypedConflict(t *testing.T) {
	badRun := transcriptTestRun
	goodRun := "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f71"
	var pushed []string
	r, _ := NewTranscriptRecorder(transcriptPushFunc(func(_ context.Context, run string, _ []json.RawMessage) error {
		pushed = append(pushed, run)
		if run == badRun {
			return statusTranscriptError{status: 409, code: "transcript_session_closed"}
		}
		return nil
	}), TranscriptRecorderOptions{MaxBytes: 4096})
	r.record(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: badRun}, 1, "agent", "message", map[string]any{"text": "closed"}, "", "")
	r.record(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: goodRun}, 1, "agent", "message", map[string]any{"text": "valid"}, "", "")
	if err := r.FlushTranscript(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(pushed) != 2 || pushed[0] != badRun || pushed[1] != goodRun {
		t.Fatalf("push order=%v", pushed)
	}
	if got := r.OverflowCounts()["permanent_rejection"]; got != 1 {
		t.Fatalf("permanent rejected records=%d, want 1", got)
	}
	if r.BufferedBytes() != 0 {
		t.Fatalf("valid trailing records were not drained: %d bytes remain", r.BufferedBytes())
	}
}

func TestTranscriptRecorderPeriodicallyFlushes(t *testing.T) {
	previous := transcriptFlushInterval
	transcriptFlushInterval = 10 * time.Millisecond
	defer func() { transcriptFlushInterval = previous }()
	called := make(chan struct{}, 1)
	r, err := NewTranscriptRecorder(transcriptPushFunc(func(context.Context, string, []json.RawMessage) error { called <- struct{}{}; return nil }), TranscriptRecorderOptions{MaxBytes: 4096})
	if err != nil {
		t.Fatal(err)
	}
	backend, _ := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
	_, _ = backend.Complete(context.Background(), &llm.Request{})
	select {
	case <-called:
	case <-time.After(time.Second):
		t.Fatal("periodic flush did not run")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := r.Close(ctx); err != nil {
		t.Fatal(err)
	}
}

func TestTranscriptRecorderCloseHonorsDeadlineAndPreservesTransientRecords(t *testing.T) {
	p := transcriptPushFunc(func(ctx context.Context, _ string, _ []json.RawMessage) error { <-ctx.Done(); return ctx.Err() })
	r, _ := NewTranscriptRecorder(p, TranscriptRecorderOptions{MaxBytes: 2048})
	b, _ := r.WithTrace(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, transcriptTestBackend{})
	_, _ = b.Complete(context.Background(), &llm.Request{})
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	started := time.Now()
	if err := r.Close(ctx); err == nil {
		t.Fatal("close unexpectedly succeeded with a transient push failure")
	}
	if time.Since(started) > time.Second {
		t.Fatal("close exceeded deadline")
	}
	if r.BufferedBytes() == 0 || r.OverflowCounts()["shutdown_deadline"] != 0 {
		t.Fatal("transiently failed records were not preserved")
	}
}

func TestTranscriptRecorderCloseFlushesThenClosesEachTrackedRun(t *testing.T) {
	goodRun := "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f71"
	var calls []string
	p := transcriptSessionPushFuncs{
		push: func(_ context.Context, run string, _ []json.RawMessage) error {
			calls = append(calls, "push:"+run)
			return nil
		},
		close: func(_ context.Context, run string) error {
			calls = append(calls, "close:"+run)
			return nil
		},
	}
	r, _ := NewTranscriptRecorder(p, TranscriptRecorderOptions{MaxBytes: 4096})
	r.record(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, 1, "agent", "message", map[string]any{"text": "one"}, "", "")
	r.record(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: goodRun}, 1, "agent", "message", map[string]any{"text": "two"}, "", "")
	if err := r.FlushTranscript(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(calls) != 2 {
		t.Fatalf("ordinary flush sent close requests: %v", calls)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := r.Close(ctx); err != nil {
		t.Fatal(err)
	}
	want := []string{"push:" + transcriptTestRun, "push:" + goodRun, "close:" + transcriptTestRun, "close:" + goodRun}
	if !reflect.DeepEqual(calls, want) {
		t.Fatalf("calls=%v want=%v", calls, want)
	}
	if err := r.Close(ctx); err != nil {
		t.Fatalf("second close is not idempotent: %v", err)
	}
	if !reflect.DeepEqual(calls, want) {
		t.Fatalf("repeated close resent requests: %v", calls)
	}
}

func TestTranscriptRecorderCloseFlushesNonemptyBufferBeforeCloseSignal(t *testing.T) {
	var calls []string
	p := transcriptSessionPushFuncs{
		push: func(_ context.Context, run string, _ []json.RawMessage) error {
			calls = append(calls, "push:"+run)
			return nil
		},
		close: func(_ context.Context, run string) error {
			calls = append(calls, "close:"+run)
			return nil
		},
	}
	r, _ := NewTranscriptRecorder(p, TranscriptRecorderOptions{MaxBytes: 4096})
	r.record(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, 1, "agent", "message", map[string]any{"text": "pending"}, "", "")
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := r.Close(ctx); err != nil {
		t.Fatal(err)
	}
	want := []string{"push:" + transcriptTestRun, "close:" + transcriptTestRun}
	if !reflect.DeepEqual(calls, want) {
		t.Fatalf("calls=%v want=%v", calls, want)
	}
}

func TestTranscriptRecorderRetriesCloseSignalWithEmptyBuffer(t *testing.T) {
	closeCalls := 0
	p := transcriptSessionPushFuncs{
		push: func(context.Context, string, []json.RawMessage) error { return nil },
		close: func(context.Context, string) error {
			closeCalls++
			if closeCalls == 1 {
				return statusTranscriptError{status: 503, code: "transcript_capture_unavailable"}
			}
			return nil
		},
	}
	r, _ := NewTranscriptRecorder(p, TranscriptRecorderOptions{MaxBytes: 4096})
	r.record(TranscriptTrace{TraceSessionID: transcriptTestSession, AgentRunID: transcriptTestRun}, 1, "agent", "message", map[string]any{"text": "already flushed"}, "", "")
	if err := r.FlushTranscript(context.Background()); err != nil {
		t.Fatal(err)
	}
	if r.BufferedBytes() != 0 {
		t.Fatalf("buffer is not empty after flush: %d", r.BufferedBytes())
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := r.Close(ctx); err == nil {
		t.Fatal("transient close failure was swallowed")
	}
	if err := r.Close(ctx); err != nil {
		t.Fatal(err)
	}
	if closeCalls != 2 {
		t.Fatalf("close requests=%d, want retry", closeCalls)
	}
}
