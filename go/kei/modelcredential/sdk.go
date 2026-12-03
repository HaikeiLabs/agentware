package modelcredential

import (
	"context"
	"errors"

	secretmanager "cloud.google.com/go/secretmanager/apiv1"
	"cloud.google.com/go/secretmanager/apiv1/secretmanagerpb"
	"github.com/Azure/azure-sdk-for-go/sdk/azidentity"
	"github.com/Azure/azure-sdk-for-go/sdk/security/keyvault/azsecrets"
	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/secretsmanager"
)

// sdkAWS reads with aws-sdk-go-v2 and its default credential chain
// (environment, IRSA web identity, instance role, SSO profile).
type sdkAWS struct{}

func (sdkAWS) GetSecretValue(ctx context.Context, region, secretID string) (*string, error) {
	var opts []func(*config.LoadOptions) error
	if region != "" {
		opts = append(opts, config.WithRegion(region))
	}
	cfg, err := config.LoadDefaultConfig(ctx, opts...)
	if err != nil {
		return nil, &CredentialsUnavailableError{}
	}
	if _, err := cfg.Credentials.Retrieve(ctx); err != nil {
		return nil, &CredentialsUnavailableError{}
	}
	out, err := secretsmanager.NewFromConfig(cfg).GetSecretValue(ctx, &secretsmanager.GetSecretValueInput{SecretId: aws.String(secretID)})
	if err != nil {
		return nil, err
	}
	return out.SecretString, nil
}

// sdkAzure reads with azsecrets and DefaultAzureCredential.
type sdkAzure struct{}

func (sdkAzure) GetSecret(ctx context.Context, vaultURL, name, version string) (*string, error) {
	cred, err := azidentity.NewDefaultAzureCredential(nil)
	if err != nil {
		return nil, &CredentialsUnavailableError{}
	}
	client, err := azsecrets.NewClient(vaultURL, cred, nil)
	if err != nil {
		return nil, err
	}
	resp, err := client.GetSecret(ctx, name, version, nil)
	if err != nil {
		var auth *azidentity.AuthenticationFailedError
		if errors.As(err, &auth) {
			return nil, &CredentialsUnavailableError{}
		}
		return nil, err
	}
	return resp.Value, nil
}

// sdkGCP reads with the Secret Manager client and Application Default
// Credentials.
type sdkGCP struct{}

func (sdkGCP) AccessSecretVersion(ctx context.Context, name string) ([]byte, error) {
	client, err := secretmanager.NewClient(ctx)
	if err != nil {
		return nil, &CredentialsUnavailableError{}
	}
	defer func() { _ = client.Close() }()
	resp, err := client.AccessSecretVersion(ctx, &secretmanagerpb.AccessSecretVersionRequest{Name: name})
	if err != nil {
		return nil, err
	}
	return resp.GetPayload().GetData(), nil
}
