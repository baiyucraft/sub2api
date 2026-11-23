package service

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestResolveSub2APICredentialsRetainsRotatedBindingAndListsMissingKey(t *testing.T) {
	const oldSecret = "sk-12345-previous-secret"
	created := time.Date(2026, 11, 22, 0, 0, 0, 0, time.UTC)
	rotated := created.Add(time.Hour)
	config := &UpstreamConfig{ID: 2, Provider: UpstreamProviderSub2API}
	existing := []UpstreamKey{{
		ID: 91, UpstreamConfigID: config.ID, RemoteKeyID: ptrSub2APITestInt64(11),
		Key: oldSecret, KeyHash: HashUpstreamKey(oldSecret), CreatedAt: created,
	}}
	snapshot := &upstreamProviderSnapshot{
		KeysComplete: true,
		Keys: []UpstreamKey{
			{UpstreamConfigID: config.ID, RemoteKeyID: ptrSub2APITestInt64(11), RemoteKeyPrefix: "sk-12345", RemoteKeyRotatedAt: &rotated},
			{UpstreamConfigID: config.ID, RemoteKeyID: ptrSub2APITestInt64(12), RemoteKeyPrefix: "sk-67890", RemoteKeyMasked: "sk-67890****", Name: "new group"},
		},
	}

	resolveSub2APICredentials(config, snapshot, existing)

	require.True(t, snapshot.Partial)
	require.Equal(t, 1, snapshot.CredentialMissingCount)
	require.Equal(t, 1, snapshot.CredentialRotatedCount)
	require.Equal(t, 2, snapshot.UnresolvedKeyCount)
	require.Len(t, snapshot.Keys, 1)
	require.Equal(t, int64(11), *snapshot.Keys[0].RemoteKeyID)
	require.Equal(t, oldSecret, snapshot.Keys[0].Key)
	require.Equal(t, existing[0].KeyHash, snapshot.Keys[0].KeyHash)
	require.True(t, UpstreamKeyCredentialNeedsBinding(snapshot.Keys[0].Extra))
	config.Extra = snapshot.ExtraUpdates
	rawExtra, err := json.Marshal(config.Extra)
	require.NoError(t, err)
	require.NotContains(t, string(rawExtra), oldSecret)
	listed := listUpstreamKeyCredentials(config, snapshot.Keys)
	require.Len(t, listed, 2)
	require.Equal(t, UpstreamKeyCredentialStatusRotationRequired, listed[0].CredentialStatus)
	require.Equal(t, int64(12), *listed[1].RemoteKeyID)
	require.Equal(t, UpstreamKeyCredentialStatusMissing, listed[1].CredentialStatus)
	require.Empty(t, listed[1].Key)
}

func TestResolveSub2APICredentialsReusesAllBoundKeysWithoutPartialSync(t *testing.T) {
	const secret = "sk-12345-existing-key"
	remoteID := int64(11)
	config := &UpstreamConfig{ID: 2, Provider: UpstreamProviderSub2API}
	existing := []UpstreamKey{{RemoteKeyID: &remoteID, Key: secret}}
	snapshot := &upstreamProviderSnapshot{KeysComplete: true, Keys: []UpstreamKey{{
		RemoteKeyID: &remoteID, RemoteKeyPrefix: "sk-12345", RemoteKeyMasked: "sk-12345****",
	}}}

	resolveSub2APICredentials(config, snapshot, existing)

	require.False(t, snapshot.Partial)
	require.Zero(t, snapshot.UnresolvedKeyCount)
	require.Equal(t, 1, snapshot.FallbackKeyCount)
	require.Empty(t, snapshot.Warnings)
	require.Equal(t, secret, snapshot.Keys[0].Key)
	require.Equal(t, UpstreamKeyCredentialStatusBound, snapshot.Keys[0].CredentialStatus)
}

type sub2APICredentialBindingTestRepo struct {
	*upstreamConfigServiceRepo
	bound *UpstreamKey
}

func (r *sub2APICredentialBindingTestRepo) BindSub2APIKeyCredential(_ context.Context, _ *UpstreamConfig, key *UpstreamKey, _ map[string]any) error {
	r.bound = key
	return nil
}

func TestBindSub2APIKeyCredentialValidatesAndKeepsExistingIdentity(t *testing.T) {
	const oldSecret = "sk-12345-previous-secret"
	const newSecret = "sk-12345-next-secret"
	for _, status := range []int{http.StatusOK, http.StatusUnauthorized} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			var attempts atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
				attempts.Add(1)
				assert.Equal(t, sub2APIBillingPath, req.URL.Path)
				assert.Equal(t, "Bearer "+newSecret, req.Header.Get("Authorization"))
				w.WriteHeader(status)
				_, _ = fmt.Fprintf(w, `{"resolved_rate_multiplier":0.3,"upstream_echo":%q}`, newSecret)
			}))
			defer server.Close()
			rotated := time.Date(2026, 11, 23, 12, 0, 0, 0, time.UTC)
			config := UpstreamConfig{ID: 2, Provider: UpstreamProviderSub2API, SiteURL: server.URL, RechargeRate: 1}
			key := UpstreamKey{
				ID: 91, UpstreamConfigID: config.ID, RemoteKeyID: ptrSub2APITestInt64(11),
				Status: StatusActive, Key: oldSecret, KeyHash: HashUpstreamKey(oldSecret),
			}
			setSub2APICredentialObservation(&key, sub2APICredentialObservation{
				Status: UpstreamKeyCredentialStatusRotationRequired, Prefix: "sk-12345", RotatedAt: &rotated,
			})
			repo := &sub2APICredentialBindingTestRepo{
				upstreamConfigServiceRepo: &upstreamConfigServiceRepo{configs: []UpstreamConfig{config}, keys: []UpstreamKey{key}},
			}
			service := NewUpstreamConfigService(repo, nil, nil)

			bound, err := service.BindSub2APIKeyCredential(context.Background(), config.ID, *key.RemoteKeyID, newSecret)

			require.Equal(t, int32(1), attempts.Load())
			if status == http.StatusUnauthorized {
				require.Error(t, err)
				require.Equal(t, "UPSTREAM_KEY_CREDENTIAL_REJECTED", infraerrors.Reason(err))
				require.NotContains(t, err.Error(), newSecret)
				require.NotContains(t, err.Error(), oldSecret)
				require.Nil(t, bound)
				require.Nil(t, repo.bound)
				return
			}
			require.NoError(t, err)
			require.NotNil(t, repo.bound)
			require.Equal(t, key.ID, bound.ID)
			require.Equal(t, key.RemoteKeyID, bound.RemoteKeyID)
			require.Equal(t, newSecret, bound.Key)
			require.Equal(t, HashUpstreamKey(newSecret), bound.KeyHash)
			require.Equal(t, UpstreamKeyCredentialStatusBound, bound.CredentialStatus)
			require.False(t, UpstreamKeyCredentialNeedsBinding(bound.Extra))
			require.Equal(t, &rotated, readSub2APICredentialObservation(bound.Extra).BoundRotation)
			require.InDelta(t, 0.3, *bound.SourceRateMultiplier, 1e-9)
		})
	}
}
