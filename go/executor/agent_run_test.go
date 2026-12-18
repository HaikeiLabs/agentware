package executor

import (
	"context"
	"testing"

	"github.com/haikeilabs/agentware/go/llm"
	"github.com/haikeilabs/agentware/go/middleware"
	"github.com/haikeilabs/agentware/go/tools"
)

// runIDTool records the agent run ID each call executed under.
type runIDTool struct {
	recordingTool
	runs []string
}

func (t *runIDTool) Execute(ctx context.Context, _ map[string]any) (*tools.Result, error) {
	caller, _ := middleware.CallerFromContext(ctx)
	t.runs = append(t.runs, caller.AgentRunID)
	return &tools.Result{Success: true}, nil
}

// executeThreeCalls runs one Execute with two tool calls in the first model
// turn and one in the second.
func executeThreeCalls(t *testing.T, tool *runIDTool, caller middleware.CallerContext) {
	t.Helper()
	call := func(id string) llm.ToolCall {
		return llm.ToolCall{ID: id, Name: tool.Name(), Args: map[string]any{}}
	}
	backend := &scriptedBackend{responses: []*llm.Response{
		{ToolCalls: []llm.ToolCall{call("call_1"), call("call_2")}},
		{ToolCalls: []llm.ToolCall{call("call_3")}},
		{Content: "done"},
	}}
	_, err := newNativeExecutor(backend, tool).Execute(context.Background(), ExecuteRequest{
		UserMessage: "go", CallerCtx: caller,
	})
	if err != nil {
		t.Fatal(err)
	}
}

func TestExecuteRunsEveryToolCallUnderOneAgentRun(t *testing.T) {
	tool := &runIDTool{}
	executeThreeCalls(t, tool, middleware.CallerContext{UserID: "ada"})
	if len(tool.runs) != 3 || tool.runs[0] == "" || tool.runs[1] != tool.runs[0] || tool.runs[2] != tool.runs[0] {
		t.Fatalf("run IDs = %q, want the same ID three times", tool.runs)
	}

	executeThreeCalls(t, tool, middleware.CallerContext{UserID: "ada"})
	if tool.runs[3] == tool.runs[0] {
		t.Fatalf("a second Execute reused run %q, want a new one", tool.runs[0])
	}
}

func TestExecuteKeepsTheCallersAgentRun(t *testing.T) {
	tool := &runIDTool{}
	caller := middleware.NewCallerContext()
	executeThreeCalls(t, tool, caller)
	for _, run := range tool.runs {
		if run != caller.AgentRunID {
			t.Fatalf("run IDs = %q, want the caller's %q", tool.runs, caller.AgentRunID)
		}
	}
}
