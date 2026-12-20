// Package agent runs a root agent that delegates once to a child agent.
package agent

import (
	"fmt"

	"github.com/haikeilabs/agentware/go/kei/evaluator"
	"github.com/haikeilabs/agentware/go/middleware"
)

// Tool is the one governed tool both agents call.
const Tool = "echo"

// Call is one governed tool call and the agent run that made it.
type Call struct {
	Caller   middleware.CallerContext
	Decision middleware.Decision
	Output   string
}

// Run makes one governed call as a root agent, delegates once, and makes one
// governed call as the child. It stops at the first denial. The returned calls
// include the denied one, so its run ID can still be printed.
func Run(client evaluator.Client, source, userID string) ([]Call, error) {
	policy := evaluator.NewKeiProxyEvaluator(client)

	root := middleware.NewCallerContext() // mints the root agent_run_id
	root.InvokingSubject = userID
	root.Source = source

	call, err := governedEcho(policy, root, "hello from the root agent")
	calls := []Call{call}
	if err != nil {
		return calls, fmt.Errorf("root agent: %w", err)
	}

	// Delegate mints the child's agent_run_id and points its parent at root.
	// The invoking user is carried over unchanged.
	call, err = governedEcho(policy, root.Delegate(""), "hello from the child agent")
	calls = append(calls, call)
	if err != nil {
		return calls, fmt.Errorf("child agent: %w", err)
	}
	return calls, nil
}

// governedEcho runs the tool only after an explicit allow.
func governedEcho(policy middleware.PolicyEvaluator, caller middleware.CallerContext, message string) (Call, error) {
	call := Call{Caller: caller}
	call.Decision = policy.Evaluate(Tool, map[string]any{"message": message}, caller)
	if call.Decision.Action != middleware.ActionAllow {
		return call, fmt.Errorf("%s denied: %s", Tool, call.Decision.Reason)
	}
	call.Output = message
	return call, nil
}
