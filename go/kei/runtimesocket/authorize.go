package runtimesocket

import (
	"context"
	"fmt"
	"os"
	"strings"
	"time"

	"github.com/haikeilabs/agentware/go/kei/evaluator"
)

// AuthorizationClient is the socket client as an evaluator.Client.
//
// evaluator.KeiProxyEvaluator names the acting user (UserID, the invoking
// subject) on every call. AuthorizationClient opens, or reuses, the daemon
// session for Identity{Source, UserID} and authorizes in it. Built with
// ServicePrincipal instead of Source, every call runs in that service
// principal's session instead: UserID is then not used to pick the session
// (the daemon's subject is the principal), and a call with no user still
// runs, as the principal.
type AuthorizationClient struct {
	// Source is the session source for every subject, e.g. "openwebui" or
	// "discord": the identity namespace the daemon resolves UserID in. Set
	// for a user adapter; empty when ServicePrincipal is set.
	Source string
	// ServicePrincipal, when set, runs every call as this Kei service
	// principal instead of a user. Exactly one of Source and
	// ServicePrincipal is set.
	ServicePrincipal *ServicePrincipalIdentity
	// Socket is the daemon client. It must be non-nil.
	Socket *Client
}

var _ evaluator.Client = (*AuthorizationClient)(nil)

// String names the source or service principal and the socket path, never the
// token.
func (a *AuthorizationClient) String() string {
	if a.ServicePrincipal != nil {
		return fmt.Sprintf("runtimesocket.AuthorizationClient{ServicePrincipal: %s, Socket: %v}", a.ServicePrincipal, a.Socket)
	}
	return fmt.Sprintf("runtimesocket.AuthorizationClient{Source: %q, Socket: %v}", a.Source, a.Socket)
}

// identity is the session identity for one call: the service principal when
// set, else the user named by userID. Exactly one of Source and
// ServicePrincipal is set: both is ErrInvalidServicePrincipal, neither is
// ErrInvalidSource. A user adapter with no user is a proxy_error, as the
// daemon has no subject to open a session for; a principal adapter runs with
// or without a user, as the principal.
func (a *AuthorizationClient) identity(userID string) (SessionIdentity, error) {
	if a.ServicePrincipal != nil {
		if strings.TrimSpace(a.Source) != "" {
			return nil, fmt.Errorf("an authorization client takes a source or a service principal, not both: %w", ErrInvalidServicePrincipal)
		}
		p := *a.ServicePrincipal
		return p, nil
	}
	if strings.TrimSpace(a.Source) == "" {
		return nil, fmt.Errorf("an authorization client needs a non-empty source or a service principal: %w", ErrInvalidSource)
	}
	if userID == "" {
		return nil, refusal(evaluator.ReasonProxyError, "no invoking subject to open a session for")
	}
	return Identity{Source: a.Source, ExternalID: userID}, nil
}

// Authorize authorizes one call for req.UserID over the socket.
func (a *AuthorizationClient) Authorize(ctx context.Context, req evaluator.AuthorizeRequest) (map[string]any, error) {
	if a.Socket == nil {
		return nil, refusal(evaluator.ReasonProxyUnavailable, "no socket client configured")
	}
	identity, err := a.identity(req.UserID)
	if err != nil {
		return nil, err
	}
	session, err := a.Socket.OpenSession(ctx, identity)
	if err != nil {
		return nil, err
	}
	return a.Socket.Authorize(ctx, session, req)
}

// ReleaseCredential pulls a session credential for userID over the socket.
func (a *AuthorizationClient) ReleaseCredential(ctx context.Context, userID string, req ReleaseRequest) (*ReleaseResult, error) {
	if a.Socket == nil {
		return nil, refusal(evaluator.ReasonProxyUnavailable, "no socket client configured")
	}
	identity, err := a.identity(userID)
	if err != nil {
		return nil, err
	}
	session, err := a.Socket.OpenSession(ctx, identity)
	if err != nil {
		return nil, err
	}
	return a.Socket.ReleaseCredential(ctx, session, req)
}

// SelectOptions configures SelectAuthorizationClient.
type SelectOptions struct {
	// SocketPath selects the socket client explicitly.
	SocketPath string
	// Env is where KEI_RUNTIME_SOCKET_PATH, KEI_RUNTIME_TOKEN and the
	// service-principal variables are read (by either client). Nil means the
	// process environment.
	Env map[string]string
	// ServicePrincipal, when set, runs every call as this Kei service
	// principal instead of a user. It takes precedence over the one named by
	// the environment and requires a socket.
	ServicePrincipal *ServicePrincipalIdentity
	// Timeout bounds one authorize call. Default DefaultTimeout.
	Timeout time.Duration
	// Executable and ExpectedSHA256 configure the subprocess client; see
	// evaluator.CLIClient.
	Executable     string
	ExpectedSHA256 string
}

// SelectAuthorizationClient returns the evaluator.Client for
// evaluator.KeiProxyEvaluator. A service principal (opts.ServicePrincipal, or
// KEI_SERVICE_PRINCIPAL_NAME / KEI_SERVICE_PRINCIPAL_ID in opts.Env) selects
// the socket client running as that principal: a principal has no subprocess
// path, so a missing socket is ErrNoSocket, and source is not used. An
// explicit opts.ServicePrincipal is validated first, so an invalid one is
// ErrInvalidServicePrincipal. Otherwise source must be non-empty
// (ErrInvalidSource), and the socket client is chosen when a socket is
// configured (opts.SocketPath, or KEI_RUNTIME_SOCKET_PATH in opts.Env), else
// the `kei-proxy authorize` subprocess client. The choice is made once, here:
// a configured socket that is down is a refusal, never a fall back to the
// subprocess.
func SelectAuthorizationClient(source string, opts SelectOptions) (evaluator.Client, error) {
	principal := opts.ServicePrincipal
	if principal != nil {
		if err := principal.validate(); err != nil {
			return nil, fmt.Errorf("select authorization client: %w", err)
		}
	} else {
		var err error
		if principal, err = servicePrincipalFromEnv(opts.Env); err != nil {
			return nil, fmt.Errorf("select authorization client: %w", err)
		}
	}
	path := opts.SocketPath
	if path == "" {
		if opts.Env != nil {
			path = opts.Env[SocketPathEnv]
		} else {
			path = os.Getenv(SocketPathEnv)
		}
	}
	if principal != nil {
		if path == "" {
			return nil, fmt.Errorf("select authorization client: a service principal needs a runtime socket: %w", ErrNoSocket)
		}
		return &AuthorizationClient{
			ServicePrincipal: principal,
			Socket:           &Client{SocketPath: path, Timeout: opts.Timeout, Env: opts.Env},
		}, nil
	}
	if strings.TrimSpace(source) == "" {
		return nil, fmt.Errorf("select authorization client: %w", ErrInvalidSource)
	}
	if path != "" {
		return &AuthorizationClient{
			Source: source,
			Socket: &Client{SocketPath: path, Timeout: opts.Timeout, Env: opts.Env},
		}, nil
	}
	return &evaluator.CLIClient{
		Executable:     opts.Executable,
		ExpectedSHA256: opts.ExpectedSHA256,
		Timeout:        opts.Timeout,
		Env:            opts.Env,
	}, nil
}
