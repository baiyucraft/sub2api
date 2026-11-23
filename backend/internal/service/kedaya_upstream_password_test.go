package service

import (
	"encoding/json"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestKedayaPasswordWriteAndRetain(t *testing.T) {
	const password = " kedaya-password-fixture "
	svc := &UpstreamConfigService{kedayaSecretEncryptor: authSessionEncryptorFake{}}
	cfg := &UpstreamConfig{
		Provider: UpstreamProviderKedaya, SiteURL: kedayaKeySealOrigin,
		AuthMode: UpstreamAuthModeManualJWT, KedayaPassword: password,
		Credentials: map[string]any{
			AccountCredentialSub2APIAccessToken:   "jwt-fixture",
			AccountCredentialSub2APILoginPassword: "legacy-fixture",
			kedayaPasswordCiphertextCredential:    "untrusted-slot",
		},
	}
	require.NoError(t, svc.prepareKedayaCredentials(cfg, nil))
	require.Empty(t, cfg.KedayaPassword)
	require.NotContains(t, cfg.Credentials, AccountCredentialSub2APILoginPassword)
	require.True(t, cfg.KedayaPasswordConfigured())
	actual, err := svc.kedayaPassword(cfg)
	require.NoError(t, err)
	require.Equal(t, password, actual)
	require.Equal(t, "jwt-fixture", cfg.Credentials[AccountCredentialSub2APIAccessToken])

	updated := *cfg
	updated.Credentials = mergePreservingUpstreamSecrets(cfg.Credentials, map[string]any{kedayaPasswordCiphertextCredential: "untrusted-slot"})
	require.NoError(t, svc.prepareKedayaCredentials(&updated, cfg))
	require.True(t, SameKedayaPassword(cfg, &updated))
	updated.KedayaPassword = "updated-fixture"
	require.NoError(t, svc.prepareKedayaCredentials(&updated, cfg))
	require.False(t, SameKedayaPassword(cfg, &updated))

	updated.Provider = UpstreamProviderSub2API
	require.NoError(t, svc.prepareKedayaCredentials(&updated, cfg))
	require.False(t, updated.KedayaPasswordConfigured())
	require.NotContains(t, updated.Credentials, kedayaPasswordCiphertextCredential)
}

func TestKedayaPasswordRejectsUntrustedOriginAndCiphertext(t *testing.T) {
	svc := &UpstreamConfigService{kedayaSecretEncryptor: authSessionEncryptorFake{}}
	cfg := &UpstreamConfig{Provider: UpstreamProviderKedaya, SiteURL: "https://example.com", KedayaPassword: "private-fixture"}
	require.ErrorContains(t, svc.prepareKedayaCredentials(cfg, nil), "https://kedaya.ai")
	cfg.SiteURL = kedayaKeySealOrigin
	cfg.Credentials = map[string]any{kedayaPasswordCiphertextCredential: "untrusted-slot"}
	require.ErrorContains(t, svc.prepareKedayaCredentials(cfg, nil), "password is required")
	require.NotContains(t, cfg.Credentials, kedayaPasswordCiphertextCredential)
}

func TestKedayaPasswordRequestAuditRedactsCredentials(t *testing.T) {
	const password = "kedaya-password-fixture"
	redacted := RedactAuditBody([]byte(`{"provider":"kedaya","kedaya_password":"`+password+`","credentials":{"sub2api_access_token":"token-fixture"}}`), "application/json")
	require.NotContains(t, redacted, password)
	require.NotContains(t, redacted, "token-fixture")
	var fields map[string]any
	require.NoError(t, json.Unmarshal([]byte(redacted), &fields))
	require.Equal(t, "kedaya", fields["provider"])
	require.Equal(t, auditRedactedPlaceholder, fields["kedaya_password"])
}
