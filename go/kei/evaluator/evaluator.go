// Package evaluator is a middleware.PolicyEvaluator backed by
// `kei-proxy authorize`.
//
// It is the Go port of pedro_agentware.kei.evaluator. All three SDK languages
// are held to the parity table in fixtures/kei/authorize-cases.v1.json (see
// docs/kei-proxy-evaluator-parity.md): the same proxy output yields the same
// Decision, reason class and enrollment everywhere.
//
// Fail closed: only an explicit allow/permit with exit 0 allows. Proxy stdout
// can carry a credential or an enrollment claim link and stderr is free-form,
// so neither is ever logged or copied into a reason.
package evaluator

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/haikeilabs/agentware/go/middleware"
)

// ReasonClass classifies every Decision the evaluator returns. A reason reads
// "kei-proxy <class>" or "kei-proxy <class>: <detail>".
type ReasonClass string

// Reason classes, shared with the Python and TypeScript ports.
const (
	ReasonAllow              ReasonClass = "allow"
	ReasonDeny               ReasonClass = "deny"
	ReasonEnrollmentRequired ReasonClass = "enrollment_required"
	ReasonUnknownDecision    ReasonClass = "unknown_decision"
	ReasonNoDecision         ReasonClass = "no_decision"
	ReasonMalformedResponse  ReasonClass = "malformed_response"
	ReasonEmptyResponse      ReasonClass = "empty_response"
	ReasonProxyError         ReasonClass = "proxy_error"
	ReasonExitMismatch       ReasonClass = "exit_mismatch"
	ReasonProxyUnavailable   ReasonClass = "proxy_unavailable"
	ReasonProxyTimeout       ReasonClass = "proxy_timeout"
	ReasonMissingToken       ReasonClass = "missing_token"
	ReasonPinMismatch        ReasonClass = "pin_mismatch"
)

// ReasonClasses lists every ReasonClass in contract order.
var ReasonClasses = []ReasonClass{
	ReasonAllow, ReasonDeny, ReasonEnrollmentRequired, ReasonUnknownDecision,
	ReasonNoDecision, ReasonMalformedResponse, ReasonEmptyResponse, ReasonProxyError,
	ReasonExitMismatch, ReasonProxyUnavailable, ReasonProxyTimeout, ReasonMissingToken,
	ReasonPinMismatch,
}

// Rule is the Decision rule when kei-proxy supplies no policy id.
const Rule = "kei-proxy"

// isAffirmative reports whether a normalized decision allows. kei-proxy says
// "allow"; older proxies say "permit". Everything else denies.
func isAffirmative(decision string) bool {
	return decision == "allow" || decision == "permit"
}

// AuthorizeError is an authorize call that produced no usable answer. Detail
// is built by this package and never contains proxy stdout or stderr.
type AuthorizeError struct {
	Class  ReasonClass
	Detail string
}

func (e *AuthorizeError) Error() string {
	return fmt.Sprintf("kei-proxy %s: %s", e.Class, e.Detail)
}

// AuthorizeRequest is the canonical audit context sent with one call.
type AuthorizeRequest struct {
	UserID           string
	Tool             string
	Action           string
	Resource         string
	SpanID           string
	InvokingSubject  string
	ParentSpan       string
	DelegationDepth  int
	AgentRunID       string
	ParentAgentRunID string
	// BindingVersion is the optional version of the installed tool binding
	// (from the tool manifest's binding version); when set it is sent on
	// authorize and kei-proxy denies binding_stale on a mismatch. Omitted
	// when empty.
	BindingVersion string
	AgentVersion   string
	Framework      string
	ToolArgsDigest string
	// ToolArgs and ToolContext are local-only inputs for connector plan evaluation.
	ToolArgs    map[string]any
	ToolContext map[string]any
	Resources   []string
	// ConnectorID and Capability name the exact connector target of a
	// harness-executed tool call, with Resource. Set both or neither, and
	// neither with ToolArgs: kei-proxy then derives the connector from the
	// registered plan. Sent by the socket client only.
	ConnectorID string
	Capability  string
	// WorkspaceID is accepted for parity; kei-proxy derives workspace scope
	// from the runtime token.
	WorkspaceID string
}

// Client is the single call the evaluator needs. Return the parsed authorize
// object, or an error (an *AuthorizeError keeps its class) to deny.
type Client interface {
	Authorize(ctx context.Context, req AuthorizeRequest) (map[string]any, error)
}

// KeiProxyEvaluator is a middleware.PolicyEvaluator over kei-proxy.
type ToolRegistrations interface {
	RegisteredAction(toolName string) (string, bool)
}

type KeiProxyEvaluator struct {
	client        Client
	defaultAction string
	registry      ToolRegistrations
	logger        *slog.Logger
}

var _ middleware.PolicyEvaluator = (*KeiProxyEvaluator)(nil)

// Option configures a KeiProxyEvaluator.
type Option func(*KeiProxyEvaluator)

// WithDefaultAction sets the deprecated fallback action used when no trusted
// tool registry is configured. Default "execute". args["action"] is ignored.
func WithDefaultAction(action string) Option {
	return func(e *KeiProxyEvaluator) { e.defaultAction = action }
}

// WithToolRegistry binds authorization inputs to trusted registered tool metadata.
func WithToolRegistry(registry ToolRegistrations) Option {
	return func(e *KeiProxyEvaluator) { e.registry = registry }
}

// WithLogger sets the logger for class-level diagnostics. Default slog.Default().
func WithLogger(logger *slog.Logger) Option {
	return func(e *KeiProxyEvaluator) { e.logger = logger }
}

// NewKeiProxyEvaluator builds an evaluator over client, typically a *CLIClient.
func NewKeiProxyEvaluator(client Client, opts ...Option) *KeiProxyEvaluator {
	e := &KeiProxyEvaluator{client: client, defaultAction: "execute", logger: slog.Default()}
	for _, opt := range opts {
		opt(e)
	}
	return e
}

// Evaluate authorizes toolName via kei-proxy and translates the answer.
//
// span_id, agent_version, framework and workspace_id are read from
// caller.Metadata; framework falls back to caller.Source.
func (e *KeiProxyEvaluator) Evaluate(toolName string, args map[string]any, caller middleware.CallerContext) middleware.Decision {
	resources := ResourcesTouched(toolName, args)
	resource := toolName
	if len(resources) > 0 {
		resource = resources[0]
	}
	action := e.defaultAction
	if e.registry != nil {
		registeredAction, ok := e.registry.RegisteredAction(toolName)
		if !ok || registeredAction == "" {
			return decision(middleware.ActionDeny, reason(ReasonDeny, "tool is not in the trusted tool registry"), "", nil, nil, "tool_not_registered", "")
		}
		action, resource = registeredAction, toolName
	}
	userID := caller.InvokingSubject
	if userID == "" {
		userID = caller.UserID
	}
	framework := caller.Metadata["framework"]
	if framework == "" {
		framework = caller.Source
	}
	req := AuthorizeRequest{
		UserID:           userID,
		Tool:             toolName,
		Action:           action,
		Resource:         resource,
		SpanID:           caller.Metadata["span_id"],
		InvokingSubject:  userID,
		ParentSpan:       caller.ParentSpan,
		DelegationDepth:  caller.DelegationDepth,
		AgentRunID:       caller.AgentRunID,
		ParentAgentRunID: caller.ParentAgentRunID,
		AgentVersion:     caller.Metadata["agent_version"],
		Framework:        framework,
		ToolArgsDigest:   ToolArgsDigest(args),
		Resources:        resources,
		WorkspaceID:      caller.Metadata["workspace_id"],
	}

	response, err := e.client.Authorize(context.Background(), req)
	if err != nil {
		var ae *AuthorizeError
		if errors.As(err, &ae) {
			e.logger.Warn("kei-proxy authorize denied", "tool", toolName, "class", string(ae.Class))
			return decision(middleware.ActionDeny, reason(ae.Class, ae.Detail), "", nil, nil, "", "")
		}
		e.logger.Warn("kei-proxy authorize failed, denying", "tool", toolName, "error", err)
		return decision(middleware.ActionDeny, reason(ReasonProxyError, "authorize failed: "+err.Error()), "", nil, nil, "", "")
	}

	normalized := ""
	if d, ok := response["decision"]; ok && d != nil {
		normalized = strings.ToLower(strings.TrimSpace(stringify(d)))
	}
	proxyReason := optionalString(response["reason"])
	policyID := optionalString(response["policy_id"])
	if policyID == "" {
		policyID = optionalString(response["policy"])
	}

	if isAffirmative(normalized) {
		return decision(middleware.ActionAllow, reason(ReasonAllow, proxyReason), policyID, nil, nil, optionalString(response["reason_code"]), optionalString(response["hint"]))
	}

	carried, _ := response["enrollment"].(map[string]any)
	connectCarried, _ := response["connect"].(map[string]any)
	var (
		class      ReasonClass
		detail     string
		enrollment map[string]any
		connect    map[string]any
	)
	switch normalized {
	case "":
		class = ReasonNoDecision
	case "deny":
		class, detail, enrollment, connect = ReasonDeny, proxyReason, carried, connectCarried
	case "enrollment_required":
		class, detail, enrollment, connect = ReasonEnrollmentRequired, proxyReason, carried, connectCarried
		if detail == "" {
			detail = "enrollment is required before this call"
		}
	default:
		class = ReasonUnknownDecision
		detail = "'" + normalized + "'"
		if proxyReason != "" {
			detail += " (" + proxyReason + ")"
		}
	}

	e.logger.Debug("kei-proxy denied", "tool", toolName, "class", string(class))
	return decision(middleware.ActionDeny, reason(class, detail), policyID, enrollment, connect, optionalString(response["reason_code"]), optionalString(response["hint"]))
}

func decision(action middleware.Action, reasonText, policyID string, enrollment, connect map[string]any, reasonCode, hint string) middleware.Decision {
	rule := policyID
	if rule == "" {
		rule = Rule
	}
	return middleware.Decision{
		Action:     action,
		Rule:       rule,
		Reason:     reasonText,
		ReasonCode: reasonCode,
		Hint:       hint,
		Enrollment: enrollment,
		Connect:    connect,
		Timestamp:  time.Now(),
	}
}

func reason(class ReasonClass, detail string) string {
	if detail == "" {
		return "kei-proxy " + string(class)
	}
	return "kei-proxy " + string(class) + ": " + detail
}

func optionalString(v any) string {
	if v == nil {
		return ""
	}
	return stringify(v)
}

// stringify renders a decoded JSON scalar the way Python's str() would for
// the values kei-proxy emits: integral floats without a fraction.
func stringify(v any) string {
	if f, ok := v.(float64); ok && f == float64(int64(f)) {
		return fmt.Sprint(int64(f))
	}
	return fmt.Sprint(v)
}
