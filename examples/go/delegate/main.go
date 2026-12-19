package main

import (
	"flag"
	"fmt"
	"log"

	"github.com/haikeilabs/agentware/examples/go/delegate/agent"
	"github.com/haikeilabs/agentware/go/kei/runtimesocket"
)

func main() {
	socketPath := flag.String("socket", "", "path to the kei-proxy Unix socket (overrides KEI_RUNTIME_SOCKET_PATH)")
	source := flag.String("source", "delegate", "session source: the namespace the user ID is linked in")
	userID := flag.String("user", "user-123", "ID of the user the agents act for")
	flag.Parse()

	// Always the socket client: the `kei-proxy authorize` subprocess client
	// does not send agent run IDs.
	client := &runtimesocket.AuthorizationClient{
		Source: *source,
		Socket: &runtimesocket.Client{SocketPath: *socketPath},
	}

	calls, err := agent.Run(client, *source, *userID)
	for i, call := range calls {
		name, parent := "root", "none"
		if i > 0 {
			name, parent = "child", call.Caller.ParentAgentRunID
		}
		fmt.Printf("%-5s agent_run_id=%s parent_agent_run_id=%s\n", name, call.Caller.AgentRunID, parent)
		fmt.Printf("      tool=%s decision=%s policy_id=%s reason_code=%s output=%q\n",
			agent.Tool, call.Decision.Action, call.Decision.Rule, call.Decision.ReasonCode, call.Output)
	}
	if err != nil {
		log.Fatal(err)
	}
}
