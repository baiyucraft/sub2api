package admin

import (
	"encoding/json"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestKeySuffixNeverReturnsShortSecret(t *testing.T) {
	require.Equal(t, "***", keySuffix("abc123"))
	require.Equal(t, "456789", keySuffix("sk-123456789"))
}

func TestKedayaPasswordIsWriteOnly(t *testing.T) {
	const plaintext = "kedaya-plaintext-fixture"
	const ciphertext = "kedaya-ciphertext-fixture"
	var request upstreamConfigRequest
	require.NoError(t, json.Unmarshal([]byte(`{"provider":"kedaya","kedaya_password":"`+plaintext+`"}`), &request))
	config := upstreamConfigFromRequest(request)
	require.Equal(t, plaintext, config.KedayaPassword)
	config.Credentials = map[string]any{"kedaya_password_ciphertext": ciphertext}
	response := sanitizeUpstreamConfig(config)
	require.Equal(t, true, response["credentials_status"].(gin.H)["has_kedaya_password"])
	encoded, err := json.Marshal(response)
	require.NoError(t, err)
	require.NotContains(t, string(encoded), plaintext)
	require.NotContains(t, string(encoded), ciphertext)
}

func TestSanitizeUpstreamKeyIncludesMissingState(t *testing.T) {
	missingSince := time.Date(2026, 7, 12, 10, 30, 0, 0, time.UTC)
	rate := 0.42
	sourceRate := 0.84
	got := sanitizeUpstreamKey(&service.UpstreamKey{
		ID:                   42,
		RateMultiplier:       &rate,
		SourceRateMultiplier: &sourceRate,
		Status:               service.UpstreamKeyStatusStale,
		MissingCount:         3,
		MissingSince:         &missingSince,
	})

	require.Equal(t, &rate, got["rate_multiplier"])
	require.NotContains(t, got, "effective_cost_multiplier")
	require.NotContains(t, got, "raw_rate_multiplier")
	require.NotContains(t, got, "rate_multiplier_source")
	require.Equal(t, service.UpstreamKeyStatusStale, got["status"])
	require.Equal(t, 3, got["missing_count"])
	require.Equal(t, &missingSince, got["missing_since"])
}

func TestSanitizeUpstreamKeyHidesImagePricingSnapshot(t *testing.T) {
	price := 0.12
	got := sanitizeUpstreamKey(&service.UpstreamKey{
		Extra: map[string]any{
			service.Sub2APIImagePricingSnapshotExtraKey: map[string]any{"image_price_1k": price},
			"safe_note": "visible",
		},
		ImagePricing: &service.UpstreamKeyImagePricing{
			Supported: true, Status: service.UpstreamKeyImagePricingStatusAvailable, Currency: "USD",
			FinalCost1K: &price,
		},
	})
	require.NotContains(t, got["extra"], service.Sub2APIImagePricingSnapshotExtraKey)
	pricing, ok := got["image_pricing"].(gin.H)
	require.True(t, ok)
	require.Equal(t, service.UpstreamKeyImagePricingStatusAvailable, pricing["status"])
}

func TestSanitizeUpstreamKeyHidesLCodexImageCapabilitySnapshot(t *testing.T) {
	const completeKey = "sk-complete-lcodex-secret-key"
	got := sanitizeUpstreamKey(&service.UpstreamKey{
		Key: completeKey,
		Extra: map[string]any{
			service.LCodexImageCapabilitySnapshotExtraKey: map[string]any{"allow_image_generation": true},
			"safe_note": "visible",
		},
		ImagePricing: &service.UpstreamKeyImagePricing{Supported: true, Status: service.UpstreamKeyImagePricingStatusPartial, Currency: "USD"},
	})
	require.NotContains(t, got["extra"], service.LCodexImageCapabilitySnapshotExtraKey)
	require.Equal(t, "visible", got["extra"].(map[string]any)["safe_note"])
	pricing := got["image_pricing"].(gin.H)
	require.Equal(t, service.UpstreamKeyImagePricingStatusPartial, pricing["status"])
	require.Nil(t, pricing["final_cost_1k"])
	encoded, err := json.Marshal(got)
	require.NoError(t, err)
	require.NotContains(t, string(encoded), completeKey)
	require.NotContains(t, string(encoded), service.LCodexImageCapabilitySnapshotExtraKey)
}

func TestSanitizeUpstreamKeyCredentialObservation(t *testing.T) {
	const completeKey = "sk-12345-long-private-credential"
	key := &service.UpstreamKey{
		Key:              completeKey,
		RemoteKeyMasked:  "sk-12345****",
		CredentialStatus: "bound",
		Extra: map[string]any{
			"sub2api_credential_observation": map[string]any{"secret": completeKey},
			"sub2api_pending_credentials":    []string{completeKey},
		},
	}
	got := sanitizeUpstreamKey(key)
	require.Equal(t, "bound", got["credential_status"])
	require.Equal(t, "sk-12345****", got["key_masked"])
	require.Empty(t, got["extra"])
	encoded, err := json.Marshal(got)
	require.NoError(t, err)
	require.NotContains(t, string(encoded), completeKey)

	key.RemoteKeyMasked = completeKey
	require.NotContains(t, sanitizeUpstreamKey(key), "key_masked")
}

func TestUpstreamSyncRunDTORecoversCredentialAndModelCounts(t *testing.T) {
	result := upstreamSyncRunDTO(service.UpstreamSyncRun{
		ID: 42,
		Results: []service.UpstreamSyncRecord{
			{
				Provider: service.UpstreamProviderSub2API,
				Warnings: []string{
					"sub2api credentials missing: 2",
					"sub2api credentials rotated: 3",
					"sub2api billing authentication failures: 17",
					"sub2api model sync failures: 16",
				},
			},
			{Provider: service.UpstreamProviderNewAPI, Warnings: []string{"sub2api credentials missing: 3"}},
		},
	})
	encoded, err := json.Marshal(result)
	require.NoError(t, err)
	require.Contains(t, string(encoded), `"id":42`)
	require.Contains(t, string(encoded), `"credential_missing_count":2`)
	require.Contains(t, string(encoded), `"credential_rotated_count":3`)
	require.Contains(t, string(encoded), `"billing_auth_failed_count":17`)
	require.Contains(t, string(encoded), `"model_sync_failed":16`)
	require.NotContains(t, string(encoded), `"credential_missing_count":3`)
}

func TestUpstreamCredentialsStatusLCodexDoesNotExposeSecrets(t *testing.T) {
	got := upstreamCredentialsStatus(map[string]any{
		service.AccountCredentialLCodexLoginIdentifier: "user@example.com",
		service.AccountCredentialLCodexLoginPassword:   "secret-password",
	})
	require.NotContains(t, got, "has_lcodex_login_identifier")
	require.NotContains(t, got, "has_lcodex_login_password")
	require.NotContains(t, got, service.AccountCredentialLCodexLoginIdentifier)
	require.NotContains(t, got, service.AccountCredentialLCodexLoginPassword)
	encoded, err := json.Marshal(got)
	require.NoError(t, err)
	require.NotContains(t, string(encoded), "user@example.com")
	require.NotContains(t, string(encoded), "secret-password")
}
