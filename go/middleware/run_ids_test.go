package middleware

import (
	"context"
	"regexp"
	"testing"
)

func TestAgentRunIDDelegation(t *testing.T) {
	root := NewCallerContext()
	child := root.Delegate("one")
	grandchild := child.Delegate("two")
	valid := regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
	ids := map[string]bool{}
	for _, c := range []CallerContext{root, child, grandchild} {
		if !valid.MatchString(c.AgentRunID) || ids[c.AgentRunID] {
			t.Fatalf("invalid or duplicate run ID %q", c.AgentRunID)
		}
		ids[c.AgentRunID] = true
	}
	if root.ParentAgentRunID != "" || child.ParentAgentRunID != root.AgentRunID || grandchild.ParentAgentRunID != child.AgentRunID || grandchild.DelegationDepth != 2 {
		t.Fatal("invalid delegation chain")
	}
}

func TestWithCallerContextCreatesRootRun(t *testing.T) {
	ctx := WithCallerContext(context.Background(), CallerContext{UserID: "user"})
	caller, ok := CallerFromContext(ctx)
	if !ok || caller.AgentRunID == "" || caller.Trusted { t.Fatal("missing untrusted root run") }
}
