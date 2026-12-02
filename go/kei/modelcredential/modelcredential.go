// Package modelcredential reads a model profile's API key by its secret
// reference.
//
// The Kei runtime does not hand out model API keys. For an api_key model
// profile it returns where the key is stored (secret_ref), and the harness
// reads the key itself from the customer's credential store with its own
// cloud identity. ResolveModelCredential does that read.
//
// A reference is parsed with the runtime's grammar before any network call
// (the shared fixture fixtures/kei/model-secret-refs.v1.json):
//
//	AWS Secrets Manager  aws-secrets-manager://<region>/<secret-id>  (empty region: the default region)
//	Azure Key Vault      https://<vault-host>/secrets/<name>[/<version>]
//	GCP Secret Manager   projects/<project>/secrets/<name>[/versions/<n>]
//
// A reference that is empty, too long, looks like secret material (a key,
// token, JWT or URL with credentials) or fits no backend fails with
// CodeUnsupportedSecretRef. The read uses each cloud's standard SDK and
// default credential chain.
//
// The value is returned and nothing else: it is never logged, cached or put in
// an error. An *Error carries a closed Code and the Backend, never the
// reference or the value, and never wraps the SDK's error, which can echo the
// reference. The package does not cache: the caller keeps the key in memory
// and re-reads it (for example on a provider 401 and every 15 minutes).
package modelcredential

import (
	"context"
	"errors"
	"fmt"
	"math"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/Azure/azure-sdk-for-go/sdk/azcore"
	"github.com/aws/smithy-go"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Backends a reference can name.
const (
	BackendAWS   = "aws-secrets-manager"
	BackendAzure = "azure-key-vault"
	BackendGCP   = "gcp-secret-manager"
)

// Error codes.
const (
	CodeUnsupportedSecretRef     = "unsupported_secret_ref"
	CodeSecretAccessDenied       = "secret_access_denied"
	CodeSecretNotFound           = "secret_not_found"
	CodeSecretBackendUnavailable = "secret_backend_unavailable"
	CodeSecretValueEmpty         = "secret_value_empty"
)

// DefaultTimeout bounds a read when the context has no deadline.
const DefaultTimeout = 10 * time.Second

const maxRefBytes = 1024

// Error is a failed read. Its message never contains the reference or the
// value, and it wraps nothing.
type Error struct {
	Code    string
	Backend string
	msg     string
}

func (e *Error) Error() string { return e.Code + ": " + e.msg }

func newError(code, backend, msg string) *Error {
	return &Error{Code: code, Backend: backend, msg: msg}
}

func unsupported(why string) *Error { return newError(CodeUnsupportedSecretRef, "", why) }

// CredentialsUnavailableError reports that no cloud identity could be found by
// the default credential chain. It is classified as access denied.
type CredentialsUnavailableError struct{}

func (*CredentialsUnavailableError) Error() string { return "no cloud credentials found" }

// Ref is a parsed reference. String returns the backend only.
type Ref struct {
	Backend string
	// AWS: the region ("" for the default region) and the secret id.
	Region, SecretID string
	// Azure: https://<vault-host> and the secret name. GCP: SecretName is
	// projects/<p>/secrets/<s>.
	VaultURL, SecretName string
	// Azure or GCP: the version, "" for the current/latest one.
	Version string
}

// String returns the backend only, so a Ref is safe to log.
func (r Ref) String() string { return r.Backend }

func (r Ref) fields() map[string]string {
	switch r.Backend {
	case BackendAWS:
		return map[string]string{"backend": r.Backend, "region": r.Region, "secret_id": r.SecretID}
	case BackendAzure:
		return map[string]string{"backend": r.Backend, "vault_url": r.VaultURL, "secret_name": r.SecretName, "version": r.Version}
	default:
		return map[string]string{"backend": r.Backend, "secret_name": r.SecretName, "version": r.Version}
	}
}

// The runtime's secret-material checks.
var (
	secretPrefixes = []string{
		"ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_",
		"xoxb-", "xoxp-", "xoxa-", "xapp-",
		"sk_live_", "sk_test_", "pk_live_", "pk_test_", "sk-",
		"AKIA", "ASIA", "AIza",
		"-----BEGIN",
	}
	jwtShape       = regexp.MustCompile(`^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$`)
	urlCredentials = regexp.MustCompile(`^[a-z][a-z0-9+.-]*://[^/@\s]+:[^/@\s]+@`)
	gcpProject     = regexp.MustCompile(`^[a-z][a-z0-9-]{4,29}$`)
	gcpSecret      = regexp.MustCompile(`^[a-z][a-z0-9-]{0,254}$`)
	gcpVersion     = regexp.MustCompile(`^[0-9]+$`)
)

func looksLikeSecretMaterial(ref string) bool {
	if strings.ContainsAny(ref, "\r\n\t ") {
		return true
	}
	for _, p := range secretPrefixes {
		if strings.HasPrefix(ref, p) {
			return true
		}
	}
	if jwtShape.MatchString(ref) || urlCredentials.MatchString(ref) {
		return true
	}
	if len(ref) < 40 || strings.ContainsAny(ref, "/:.") {
		return false
	}
	freq := map[byte]float64{}
	for i := 0; i < len(ref); i++ {
		freq[ref[i]]++
	}
	entropy, total := 0.0, float64(len(ref))
	for _, n := range freq {
		p := n / total
		entropy -= p * math.Log2(p)
	}
	return entropy >= 3.5
}

// ParseRef parses a reference with the runtime's grammar; it makes no network
// call. The error is an *Error with CodeUnsupportedSecretRef.
func ParseRef(secretRef string) (Ref, error) {
	switch {
	case secretRef == "":
		return Ref{}, unsupported("the model profile has no secret reference")
	case len(secretRef) > maxRefBytes:
		return Ref{}, unsupported("the secret reference is too long")
	case looksLikeSecretMaterial(secretRef):
		return Ref{}, unsupported("the secret reference looks like secret material, not a location")
	case strings.HasPrefix(secretRef, "aws-secrets-manager://"):
		region, secretID, ok := strings.Cut(strings.TrimPrefix(secretRef, "aws-secrets-manager://"), "/")
		if !ok || secretID == "" {
			return Ref{}, unsupported("malformed aws-secrets-manager reference")
		}
		return Ref{Backend: BackendAWS, Region: region, SecretID: secretID}, nil
	case strings.HasPrefix(secretRef, "https://"):
		rest := strings.TrimPrefix(secretRef, "https://")
		host, path, _ := strings.Cut(rest, "/")
		// Stricter than a URL parser: no credentials, query or fragment.
		if host == "" || strings.ContainsAny(rest, "?#@") {
			return Ref{}, unsupported("malformed azure-key-vault reference")
		}
		parts := strings.Split(strings.Trim(path, "/"), "/")
		if len(parts) < 2 || len(parts) > 3 || parts[0] != "secrets" || parts[1] == "" {
			return Ref{}, unsupported("malformed azure-key-vault reference")
		}
		ref := Ref{Backend: BackendAzure, VaultURL: "https://" + host, SecretName: parts[1]}
		if len(parts) == 3 {
			ref.Version = parts[2]
		}
		return ref, nil
	case strings.HasPrefix(secretRef, "projects/"):
		s := strings.Split(secretRef, "/")
		if (len(s) != 4 && len(s) != 6) || s[0] != "projects" || s[2] != "secrets" ||
			!gcpProject.MatchString(s[1]) || !gcpSecret.MatchString(s[3]) {
			return Ref{}, unsupported("malformed gcp-secret-manager reference")
		}
		ref := Ref{Backend: BackendGCP, SecretName: "projects/" + s[1] + "/secrets/" + s[3]}
		if len(s) == 6 {
			if s[4] != "versions" || !gcpVersion.MatchString(s[5]) {
				return Ref{}, unsupported("malformed gcp-secret-manager reference")
			}
			ref.Version = s[5]
		}
		return ref, nil
	}
	return Ref{}, unsupported("the secret reference fits no supported backend (aws-secrets-manager, azure-key-vault, gcp-secret-manager)")
}

// AWSReader reads a Secrets Manager secret's string value; nil means the
// secret has no string value.
type AWSReader interface {
	GetSecretValue(ctx context.Context, region, secretID string) (*string, error)
}

// AzureReader reads a Key Vault secret; an empty version reads the current one.
type AzureReader interface {
	GetSecret(ctx context.Context, vaultURL, name, version string) (*string, error)
}

// GCPReader reads a Secret Manager secret version's payload.
type GCPReader interface {
	AccessSecretVersion(ctx context.Context, name string) ([]byte, error)
}

// Resolver reads references with the given readers. A nil reader uses the
// cloud's SDK with its default credential chain.
type Resolver struct {
	AWS   AWSReader
	Azure AzureReader
	GCP   GCPReader
}

// ResolveModelCredential reads the model key that secretRef names, with each
// cloud's default credential chain. It returns the value as stored (a JSON
// value is not unwrapped), or an *Error.
func ResolveModelCredential(ctx context.Context, secretRef string) (string, error) {
	return Resolver{}.Resolve(ctx, secretRef)
}

// Resolve reads the model key that secretRef names.
func (r Resolver) Resolve(ctx context.Context, secretRef string) (string, error) {
	ref, err := ParseRef(secretRef)
	if err != nil {
		return "", err
	}
	if _, ok := ctx.Deadline(); !ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, DefaultTimeout)
		defer cancel()
	}
	var value *string
	switch ref.Backend {
	case BackendAWS:
		reader := r.AWS
		if reader == nil {
			reader = sdkAWS{}
		}
		value, err = reader.GetSecretValue(ctx, ref.Region, ref.SecretID)
		if err == nil && value == nil {
			// A binary-only secret is not a model key (the runtime treats it as missing).
			return "", newError(CodeSecretNotFound, ref.Backend, "the aws-secrets-manager secret has no string value")
		}
	case BackendAzure:
		reader := r.Azure
		if reader == nil {
			reader = sdkAzure{}
		}
		value, err = reader.GetSecret(ctx, ref.VaultURL, ref.SecretName, ref.Version)
	case BackendGCP:
		reader := r.GCP
		if reader == nil {
			reader = sdkGCP{}
		}
		name := ref.SecretName + "/versions/" + ref.Version
		if ref.Version == "" {
			name = ref.SecretName + "/versions/latest"
		}
		var data []byte
		data, err = reader.AccessSecretVersion(ctx, name)
		if err == nil && utf8.Valid(data) {
			s := string(data)
			value = &s
		}
	}
	if err != nil {
		return "", classify(ref.Backend, err)
	}
	if value == nil || *value == "" {
		return "", newError(CodeSecretValueEmpty, ref.Backend, fmt.Sprintf("the %s secret is empty", ref.Backend))
	}
	return *value, nil
}

var (
	awsDenied   = map[string]bool{"AccessDeniedException": true, "AccessDenied": true, "UnrecognizedClientException": true, "InvalidClientTokenId": true, "ExpiredTokenException": true, "ExpiredToken": true}
	awsNotFound = map[string]bool{"ResourceNotFoundException": true}
)

// classify maps an SDK error to the closed codes. The SDK error is dropped:
// it can echo the reference.
func classify(backend string, err error) *Error {
	var e *Error
	if errors.As(err, &e) {
		return e
	}
	denied := newError(CodeSecretAccessDenied, backend, backend+" refused the read; grant read on the model-key secret to this harness's identity")
	notFound := newError(CodeSecretNotFound, backend, "the "+backend+" secret or version does not exist")
	var creds *CredentialsUnavailableError
	if errors.As(err, &creds) {
		return denied
	}
	var api smithy.APIError
	if errors.As(err, &api) {
		switch {
		case awsDenied[api.ErrorCode()]:
			return denied
		case awsNotFound[api.ErrorCode()]:
			return notFound
		}
	}
	var resp *azcore.ResponseError
	if errors.As(err, &resp) {
		switch resp.StatusCode {
		case http.StatusUnauthorized, http.StatusForbidden:
			return denied
		case http.StatusNotFound:
			return notFound
		}
	}
	if s, ok := status.FromError(err); ok {
		switch s.Code() {
		case codes.PermissionDenied, codes.Unauthenticated:
			return denied
		case codes.NotFound:
			return notFound
		}
	}
	return newError(CodeSecretBackendUnavailable, backend, backend+" did not answer; check network egress and retry")
}
