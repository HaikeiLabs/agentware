package modelcredential

import (
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/Azure/azure-sdk-for-go/sdk/azcore"
	"github.com/aws/smithy-go"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

const fixturePath = "../../../fixtures/kei/model-secret-refs.v1.json"

const key = "model-key-do-not-print"

type fixture struct {
	Valid []struct {
		Name   string            `json:"name"`
		Ref    string            `json:"ref"`
		Expect map[string]string `json:"expect"`
	} `json:"valid"`
	Invalid []struct {
		Name string `json:"name"`
		Ref  string `json:"ref"`
	} `json:"invalid"`
}

func loadFixture(t *testing.T) fixture {
	t.Helper()
	data, err := os.ReadFile(fixturePath)
	if errors.Is(err, fs.ErrNotExist) {
		wd, _ := os.Getwd()
		if strings.Contains(filepath.ToSlash(wd), "@v") {
			t.Skipf("fixtures ship with the repository, not the module zip: %v", err)
		}
	}
	if err != nil {
		t.Fatalf("read fixture: %v", err)
	}
	var f fixture
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatalf("decode fixture: %v", err)
	}
	return f
}

func TestFixtureValid(t *testing.T) {
	for _, c := range loadFixture(t).Valid {
		t.Run(c.Name, func(t *testing.T) {
			ref, err := ParseRef(c.Ref)
			if err != nil {
				t.Fatalf("ParseRef: %v", err)
			}
			got := map[string]string{}
			for k, v := range ref.fields() {
				if _, ok := c.Expect[k]; ok {
					got[k] = v
				}
			}
			if !reflect.DeepEqual(got, c.Expect) {
				t.Fatalf("got %v, want %v", got, c.Expect)
			}
		})
	}
}

func TestFixtureInvalid(t *testing.T) {
	for _, c := range loadFixture(t).Invalid {
		t.Run(c.Name, func(t *testing.T) {
			_, err := ParseRef(c.Ref)
			var e *Error
			if !errors.As(err, &e) || e.Code != CodeUnsupportedSecretRef {
				t.Fatalf("ParseRef error = %v, want %s", err, CodeUnsupportedSecretRef)
			}
			if c.Ref != "" && strings.Contains(err.Error(), c.Ref) {
				t.Fatal("error echoes the reference")
			}
		})
	}
}

func TestRefStringShowsTheBackendOnly(t *testing.T) {
	ref, err := ParseRef("aws-secrets-manager://us-east-1/kei/model-profiles/x-marker")
	if err != nil {
		t.Fatal(err)
	}
	if s := ref.String(); strings.Contains(s, "x-marker") || s != "aws-secrets-manager" {
		t.Fatalf("String() = %q", s)
	}
}

// --- fakes ----------------------------------------------------------------

type fakeAWS struct {
	value       *string
	err         error
	region, sid string
}

func (f *fakeAWS) GetSecretValue(_ context.Context, region, secretID string) (*string, error) {
	f.region, f.sid = region, secretID
	return f.value, f.err
}

type fakeAzure struct {
	value                *string
	err                  error
	vault, name, version string
}

func (f *fakeAzure) GetSecret(_ context.Context, vaultURL, name, version string) (*string, error) {
	f.vault, f.name, f.version = vaultURL, name, version
	return f.value, f.err
}

type fakeGCP struct {
	data []byte
	err  error
	name string
}

func (f *fakeGCP) AccessSecretVersion(_ context.Context, name string) ([]byte, error) {
	f.name = name
	return f.data, f.err
}

func ptr(s string) *string { return &s }

func wantCode(t *testing.T, err error, code, backend, ref string) {
	t.Helper()
	var e *Error
	if !errors.As(err, &e) {
		t.Fatalf("error = %v, want *Error", err)
	}
	if e.Code != code || e.Backend != backend {
		t.Fatalf("got %s/%s, want %s/%s (%v)", e.Code, e.Backend, code, backend, err)
	}
	if strings.Contains(err.Error(), ref) || strings.Contains(err.Error(), key) {
		t.Fatalf("error leaks the reference or value: %v", err)
	}
	if errors.Unwrap(err) != nil {
		t.Fatal("the SDK error must not be wrapped: it can echo the reference")
	}
}

const (
	awsRef   = "aws-secrets-manager://us-east-1/kei/model-profiles/0b7e1c2a"
	azureRef = "https://demo.vault.azure.net/secrets/openai"
	gcpRef   = "projects/my-project/secrets/openai"
)

func TestAWS(t *testing.T) {
	f := &fakeAWS{value: ptr(key)}
	got, err := Resolver{AWS: f}.Resolve(context.Background(), awsRef)
	if err != nil || got != key || f.region != "us-east-1" || f.sid != "kei/model-profiles/0b7e1c2a" {
		t.Fatalf("got %q, %v, region %q, id %q", got, err, f.region, f.sid)
	}
	f = &fakeAWS{value: ptr(key)}
	if _, err := (Resolver{AWS: f}).Resolve(context.Background(), "aws-secrets-manager:///openai-key"); err != nil || f.region != "" {
		t.Fatalf("empty region: %v, region %q", err, f.region)
	}
	cases := []struct {
		name  string
		value *string
		err   error
		code  string
	}{
		{"denied", nil, &smithy.GenericAPIError{Code: "AccessDeniedException", Message: "denied " + awsRef}, CodeSecretAccessDenied},
		{"bad token", nil, &smithy.GenericAPIError{Code: "UnrecognizedClientException"}, CodeSecretAccessDenied},
		{"not found", nil, &smithy.GenericAPIError{Code: "ResourceNotFoundException", Message: awsRef}, CodeSecretNotFound},
		{"throttled", nil, &smithy.GenericAPIError{Code: "ThrottlingException"}, CodeSecretBackendUnavailable},
		{"network", nil, errors.New("dial tcp: " + awsRef), CodeSecretBackendUnavailable},
		{"binary only", nil, nil, CodeSecretNotFound},
		{"empty", ptr(""), nil, CodeSecretValueEmpty},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := Resolver{AWS: &fakeAWS{value: c.value, err: c.err}}.Resolve(context.Background(), awsRef)
			wantCode(t, err, c.code, BackendAWS, awsRef)
		})
	}
}

func TestAzure(t *testing.T) {
	f := &fakeAzure{value: ptr(key)}
	got, err := Resolver{Azure: f}.Resolve(context.Background(), azureRef)
	if err != nil || got != key || f.vault != "https://demo.vault.azure.net" || f.name != "openai" || f.version != "" {
		t.Fatalf("got %q, %v, %+v", got, err, f)
	}
	f = &fakeAzure{value: ptr(key)}
	if _, err := (Resolver{Azure: f}).Resolve(context.Background(), azureRef+"/abc123"); err != nil || f.version != "abc123" {
		t.Fatalf("version: %v, %q", err, f.version)
	}
	cases := []struct {
		name  string
		value *string
		err   error
		code  string
	}{
		{"forbidden", nil, &azcore.ResponseError{StatusCode: http.StatusForbidden, ErrorCode: "Forbidden"}, CodeSecretAccessDenied},
		{"unauthorized", nil, &azcore.ResponseError{StatusCode: http.StatusUnauthorized}, CodeSecretAccessDenied},
		{"not found", nil, &azcore.ResponseError{StatusCode: http.StatusNotFound, ErrorCode: "SecretNotFound"}, CodeSecretNotFound},
		{"busy", nil, &azcore.ResponseError{StatusCode: http.StatusServiceUnavailable}, CodeSecretBackendUnavailable},
		{"empty", ptr(""), nil, CodeSecretValueEmpty},
		{"nil", nil, nil, CodeSecretValueEmpty},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := Resolver{Azure: &fakeAzure{value: c.value, err: c.err}}.Resolve(context.Background(), azureRef)
			wantCode(t, err, c.code, BackendAzure, azureRef)
		})
	}
}

func TestGCP(t *testing.T) {
	f := &fakeGCP{data: []byte(key)}
	got, err := Resolver{GCP: f}.Resolve(context.Background(), gcpRef)
	if err != nil || got != key || f.name != gcpRef+"/versions/latest" {
		t.Fatalf("got %q, %v, name %q", got, err, f.name)
	}
	f = &fakeGCP{data: []byte(key)}
	if _, err := (Resolver{GCP: f}).Resolve(context.Background(), gcpRef+"/versions/3"); err != nil || f.name != gcpRef+"/versions/3" {
		t.Fatalf("version: %v, %q", err, f.name)
	}
	cases := []struct {
		name string
		data []byte
		err  error
		code string
	}{
		{"denied", nil, status.Error(codes.PermissionDenied, "denied "+gcpRef), CodeSecretAccessDenied},
		{"unauthenticated", nil, status.Error(codes.Unauthenticated, "no creds"), CodeSecretAccessDenied},
		{"not found", nil, status.Error(codes.NotFound, gcpRef), CodeSecretNotFound},
		{"unavailable", nil, status.Error(codes.Unavailable, "busy"), CodeSecretBackendUnavailable},
		{"empty", []byte{}, nil, CodeSecretValueEmpty},
		{"not utf-8", []byte{0xff, 0xfe}, nil, CodeSecretValueEmpty},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := Resolver{GCP: &fakeGCP{data: c.data, err: c.err}}.Resolve(context.Background(), gcpRef)
			wantCode(t, err, c.code, BackendGCP, gcpRef)
		})
	}
}

func TestBadReferenceMakesNoCall(t *testing.T) {
	f := &fakeAWS{value: ptr(key)}
	_, err := Resolver{AWS: f}.Resolve(context.Background(), "sk-"+strings.Repeat("a", 40))
	var e *Error
	if !errors.As(err, &e) || e.Code != CodeUnsupportedSecretRef || f.sid != "" {
		t.Fatalf("err %v, called with %q", err, f.sid)
	}
}

func TestCredentialErrorsAreAccessDenied(t *testing.T) {
	_, err := Resolver{AWS: &fakeAWS{err: &CredentialsUnavailableError{}}}.Resolve(context.Background(), awsRef)
	wantCode(t, err, CodeSecretAccessDenied, BackendAWS, awsRef)
}
