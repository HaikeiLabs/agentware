package agent_test

import (
	"context"
	"regexp"
	"testing"

	"github.com/haikeilabs/agentware/examples/go/delegate/agent"
	"github.com/haikeilabs/agentware/go/kei/evaluator"
)

var uuidV7 = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

// recordingClient answers every authorize call with decision and keeps the requests.
type recordingClient struct {
	decision string
	requests []evaluator.AuthorizeRequest
}

func (c *recordingClient) Authorize(_ context.Context, req evaluator.AuthorizeRequest) (map[string]any, error) {
	c.requests = append(c.requests, req)
	return map[string]any{"decision": c.decision}, nil
}

func TestRunDelegatesOnce(t *testing.T) {
	client := &recordingClient{decision: "permit"}
	calls, err := agent.Run(client, "delegate", "user-1")
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if len(calls) != 2 || len(client.requests) != 2 {
		t.Fatalf("got %d calls and %d authorize requests, want 2 and 2", len(calls), len(client.requests))
	}
	root, child := calls[0].Caller, calls[1].Caller
	if !uuidV7.MatchString(root.AgentRunID) || !uuidV7.MatchString(child.AgentRunID) {
		t.Errorf("run IDs are not UUIDv7: root %q, child %q", root.AgentRunID, child.AgentRunID)
	}
	if root.AgentRunID == child.AgentRunID {
		t.Errorf("root and child share run ID %q", root.AgentRunID)
	}
	if root.ParentAgentRunID != "" {
		t.Errorf("root has parent %q, want none", root.ParentAgentRunID)
	}
	if child.ParentAgentRunID != root.AgentRunID {
		t.Errorf("child parent = %q, want root %q", child.ParentAgentRunID, root.AgentRunID)
	}
	for i, req := range client.requests {
		caller := calls[i].Caller
		if req.AgentRunID != caller.AgentRunID || req.ParentAgentRunID != caller.ParentAgentRunID {
			t.Errorf("authorize %d sent run %q parent %q, want %q and %q", i,
				req.AgentRunID, req.ParentAgentRunID, caller.AgentRunID, caller.ParentAgentRunID)
		}
		if req.InvokingSubject != "user-1" || req.DelegationDepth != i {
			t.Errorf("authorize %d sent subject %q depth %d, want user-1 and %d", i, req.InvokingSubject, req.DelegationDepth, i)
		}
		if calls[i].Output == "" {
			t.Errorf("call %d: the permitted tool did not run", i)
		}
	}
}

func TestRunStopsWhenDenied(t *testing.T) {
	client := &recordingClient{decision: "deny"}
	calls, err := agent.Run(client, "delegate", "user-1")
	if err == nil {
		t.Fatal("Run succeeded, want a denial")
	}
	if len(calls) != 1 || len(client.requests) != 1 {
		t.Fatalf("got %d calls and %d authorize requests, want 1 and 1", len(calls), len(client.requests))
	}
	if calls[0].Output != "" {
		t.Errorf("denied tool ran: %q", calls[0].Output)
	}
}
