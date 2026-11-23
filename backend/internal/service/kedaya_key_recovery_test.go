package service

import (
	"context"
	"fmt"
	"net/http"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestKedayaRecoveryUsesConfiguredPasswordForBothOperations(t *testing.T) {
	t.Setenv("KEDAYA_KEY_REVEAL_PASSWORD_FILE", "missing-legacy-password-file")
	service := &UpstreamConfigService{kedayaSecretEncryptor: authSessionEncryptorFake{}}
	cfg := &UpstreamConfig{
		Provider: UpstreamProviderKedaya, SiteURL: kedayaKeySealOrigin,
		AuthMode: UpstreamAuthModeManualJWT, KedayaPassword: kedayaFixturePassword,
	}
	require.NoError(t, service.prepareKedayaCredentials(cfg, nil))
	seal, reveal, err := service.kedayaRecoveryPasswords(cfg, "")
	require.NoError(t, err)
	require.Equal(t, kedayaFixturePassword, seal)
	require.Equal(t, seal, reveal)
}

func TestKedayaRecoveryVerifiesRotationBeforeBinding(t *testing.T) {
	const remoteID int64 = 19
	const prefix = "sk-Synth"
	const mask = prefix + "****"
	observedAt := time.Date(2026, 11, 24, 1, 0, 0, 0, time.UTC)
	rate := 1.5
	for _, tt := range []struct {
		name       string
		forwarding string
		change     time.Duration
		probe      int
		bound      bool
		calls      []string
	}{
		{"bind verified current key", "https://forward.example", 0, http.StatusOK, true, []string{"seal", "billing", "detail"}},
		{"reject changed version", "https://forward.example", time.Second, http.StatusOK, false, []string{"seal", "billing", "detail"}},
		{"reject invalid forwarding credential", "https://forward.example", 0, http.StatusUnauthorized, false, []string{"seal", "billing"}},
		{"skip HTTP forwarding", "http://forward.example", 0, 0, false, nil},
	} {
		t.Run(tt.name, func(t *testing.T) {
			cfg := &UpstreamConfig{ID: 1, Provider: UpstreamProviderSub2API, SiteURL: kedayaKeySealOrigin, APIURL: &tt.forwarding}
			id := remoteID
			old := UpstreamKey{ID: 99, RemoteKeyID: &id, Key: "sk-old-key", KeyHash: HashUpstreamKey("sk-old-key")}
			snapshot := &upstreamProviderSnapshot{
				KeysComplete: true, sealAccessToken: "test-session",
				Keys: []UpstreamKey{{RemoteKeyID: &id, RemoteKeyPrefix: prefix, RemoteKeyMasked: mask,
					RemoteKeyRotatedAt: &observedAt, RemoteHasSealedSecret: true, SourceRateMultiplier: &rate}},
			}
			var calls []string
			client := &http.Client{Transport: kedayaSealRoundTripFunc(func(req *http.Request) (*http.Response, error) {
				switch req.URL.Path {
				case "/api/v1/user/api-keys/19/secret-seal":
					calls = append(calls, "seal")
					require.Equal(t, "Bearer test-session", req.Header.Get("Authorization"))
					return kedayaSealReply(http.StatusOK, `{"code":0,"data":`+kedayaFixtureSealJSON+`}`), nil
				case sub2APIBillingPath:
					calls = append(calls, "billing")
					require.Equal(t, "Bearer "+kedayaFixturePlaintext, req.Header.Get("Authorization"))
					return kedayaSealReply(tt.probe, `{"resolved_rate_multiplier":2.5}`), nil
				case "/api/v1/keys/19":
					calls = append(calls, "detail")
					body := fmt.Sprintf(`{"code":0,"data":{"id":%d,"key_prefix":%q,"key_masked":%q,"key_rotated_at":%q,"has_sealed_secret":true,"status":"active"}}`, id, prefix, mask, observedAt.Add(tt.change).Format(time.RFC3339Nano))
					return kedayaSealReply(http.StatusOK, body), nil
				default:
					t.Fatalf("unexpected upstream request %s", req.URL.Path)
					return nil, nil
				}
			})}
			svc := &UpstreamConfigService{}
			svc.recoverKedayaKeyCandidates(context.Background(), client, cfg, snapshot, map[int64]UpstreamKey{id: old}, []int{0}, kedayaFixturePassword, "")
			require.Equal(t, tt.calls, calls)
			resolveSub2APICredentials(cfg, snapshot, []UpstreamKey{old})
			key := snapshot.Keys[0]
			if tt.bound {
				require.Same(t, cfg, snapshot.sealedRecoveryConfig)
				require.True(t, key.RecoveredFromSeal)
				require.Equal(t, old.ID, key.ID)
				require.Equal(t, old.KeyHash, key.PreviousCredentialHash)
				require.Equal(t, kedayaFixturePlaintext, key.Key)
				require.Equal(t, UpstreamKeyCredentialStatusBound, key.CredentialStatus)
				require.Equal(t, observedAt, *readSub2APICredentialObservation(key.Extra).BoundRotation)
				require.Equal(t, 2.5, *key.SourceRateMultiplier)
			} else {
				require.Nil(t, snapshot.sealedRecoveryConfig)
				require.Equal(t, old.Key, key.Key)
				require.Equal(t, UpstreamKeyCredentialStatusRotationRequired, key.CredentialStatus)
				require.NotEmpty(t, snapshot.Warnings)
			}
		})
	}
}
