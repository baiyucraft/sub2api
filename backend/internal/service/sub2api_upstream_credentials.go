package service

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"time"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
)

const (
	UpstreamKeyCredentialStatusBound            = "bound"
	UpstreamKeyCredentialStatusMissing          = "missing"
	UpstreamKeyCredentialStatusRotationRequired = "rotation_required"
	Sub2APICredentialObservationExtraKey        = "sub2api_credential_observation"
	Sub2APIPendingCredentialsExtraKey           = "sub2api_pending_credentials"
)

// This observation contains only public key metadata. The only stored
// credential is the existing upstream_keys.key field.
type sub2APICredentialObservation struct {
	Status        string     `json:"status"`
	Prefix        string     `json:"prefix,omitempty"`
	Masked        string     `json:"masked,omitempty"`
	RotatedAt     *time.Time `json:"rotated_at,omitempty"`
	BoundRotation *time.Time `json:"bound_rotation,omitempty"`
	GroupIDs      []int64    `json:"group_ids,omitempty"`
}

type sub2APIPendingCredential struct {
	RemoteID  int64                        `json:"remote_id"`
	Name      string                       `json:"name"`
	GroupID   *int64                       `json:"group_id,omitempty"`
	GroupName string                       `json:"group_name,omitempty"`
	Platform  *string                      `json:"platform,omitempty"`
	Detection string                       `json:"detection,omitempty"`
	Rate      *float64                     `json:"rate,omitempty"`
	Observed  sub2APICredentialObservation `json:"observed"`
}

func readSub2APICredentialObservation(extra map[string]any) sub2APICredentialObservation {
	var observation sub2APICredentialObservation
	if value := extra[Sub2APICredentialObservationExtraKey]; value != nil {
		if raw, err := json.Marshal(value); err == nil {
			_ = json.Unmarshal(raw, &observation)
		}
	}
	return observation
}

func UpstreamKeyCredentialNeedsBinding(extra map[string]any) bool {
	value := extra[Sub2APICredentialObservationExtraKey]
	switch observed := value.(type) {
	case sub2APICredentialObservation:
		return observed.Status == UpstreamKeyCredentialStatusRotationRequired
	case map[string]any:
		return observed["status"] == UpstreamKeyCredentialStatusRotationRequired
	}
	return false
}

func readSub2APIPendingCredentials(config *UpstreamConfig) []sub2APIPendingCredential {
	var pending []sub2APIPendingCredential
	if value := config.Extra[Sub2APIPendingCredentialsExtraKey]; value != nil {
		if raw, err := json.Marshal(value); err == nil {
			_ = json.Unmarshal(raw, &pending)
		}
	}
	return pending
}

func projectSub2APICredential(key *UpstreamKey, observation sub2APICredentialObservation) {
	key.CredentialStatus = observation.Status
	key.RemoteKeyPrefix = observation.Prefix
	key.RemoteKeyMasked = observation.Masked
	key.RemoteKeyRotatedAt = observation.RotatedAt
	key.RemoteGroupIDs = observation.GroupIDs
}

func setSub2APICredentialObservation(key *UpstreamKey, observation sub2APICredentialObservation) {
	extra := make(map[string]any, len(key.Extra)+1)
	for name, value := range key.Extra {
		extra[name] = value
	}
	extra[Sub2APICredentialObservationExtraKey] = observation
	key.Extra = extra
	projectSub2APICredential(key, observation)
}

func listUpstreamKeyCredentials(config *UpstreamConfig, keys []UpstreamKey) []UpstreamKey {
	if config == nil || !IsSub2APIUpstreamProvider(config.Provider) {
		return keys
	}
	known := make(map[int64]bool, len(keys))
	for i := range keys {
		key := &keys[i]
		if key.RemoteKeyID != nil {
			known[*key.RemoteKeyID] = true
		}
		projectSub2APICredential(key, readSub2APICredentialObservation(key.Extra))
	}
	for _, pending := range readSub2APIPendingCredentials(config) {
		if known[pending.RemoteID] {
			continue
		}
		key := UpstreamKey{
			UpstreamConfigID: config.ID, RemoteKeyID: &pending.RemoteID, Name: pending.Name,
			UpstreamGroupID: pending.GroupID, UpstreamGroupName: pending.GroupName,
			Platform: pending.Platform, SourceRateMultiplier: pending.Rate, Status: StatusActive,
		}
		projectSub2APICredential(&key, pending.Observed)
		keys = append(keys, key)
	}
	return keys
}

func resolveSub2APICredentials(config *UpstreamConfig, snapshot *upstreamProviderSnapshot, existing []UpstreamKey) {
	byRemoteID := make(map[int64]UpstreamKey, len(existing))
	for _, key := range existing {
		if key.RemoteKeyID != nil && key.Key != "" && !isMaskedUpstreamKey(key.Key) {
			byRemoteID[*key.RemoteKeyID] = key
		}
	}
	keys := make([]UpstreamKey, 0, len(snapshot.Keys))
	pending := make([]sub2APIPendingCredential, 0)
	for _, key := range snapshot.Keys {
		old, exists := UpstreamKey{}, false
		if key.RemoteKeyID != nil {
			old, exists = byRemoteID[*key.RemoteKeyID]
		}
		key.BaseURL = old.BaseURL
		if key.Key != "" && !isMaskedUpstreamKey(key.Key) {
			if key.RecoveredFromSeal {
				setSub2APICredentialObservation(&key, sub2APICredentialObservation{
					Status: UpstreamKeyCredentialStatusBound, Prefix: key.RemoteKeyPrefix, Masked: key.RemoteKeyMasked,
					RotatedAt: key.RemoteKeyRotatedAt, BoundRotation: key.RemoteKeyRotatedAt, GroupIDs: key.RemoteGroupIDs,
				})
			}
			keys = append(keys, key)
			continue
		}
		previous := readSub2APICredentialObservation(old.Extra)
		observed := sub2APICredentialObservation{
			Status: UpstreamKeyCredentialStatusBound, Prefix: key.RemoteKeyPrefix, Masked: key.RemoteKeyMasked,
			RotatedAt: key.RemoteKeyRotatedAt, BoundRotation: previous.BoundRotation, GroupIDs: key.RemoteGroupIDs,
		}
		if observed.RotatedAt == nil {
			observed.RotatedAt = previous.RotatedAt
		}
		if !exists {
			snapshot.Partial = true
			snapshot.CredentialMissingCount++
			if key.RemoteKeyID != nil {
				observed.Status = UpstreamKeyCredentialStatusMissing
				pending = append(pending, sub2APIPendingCredential{
					RemoteID: *key.RemoteKeyID, Name: key.Name, GroupID: key.UpstreamGroupID,
					GroupName: key.UpstreamGroupName, Platform: key.Platform, Detection: key.PlatformDetectionStatus,
					Rate: key.SourceRateMultiplier, Observed: observed,
				})
			}
			continue
		}
		if previous.Status == UpstreamKeyCredentialStatusRotationRequired ||
			!matchesSub2APICredentialDisplay(old.Key, observed) || sub2APICredentialRotated(old, observed) {
			snapshot.Partial = true
			observed.Status = UpstreamKeyCredentialStatusRotationRequired
			snapshot.CredentialRotatedCount++
		} else {
			snapshot.FallbackKeyCount++
		}
		key.Key, key.KeyHash = old.Key, old.KeyHash
		setSub2APICredentialObservation(&key, observed)
		keys = append(keys, key)
	}
	if snapshot.KeysComplete {
		if snapshot.ExtraUpdates == nil {
			snapshot.ExtraUpdates = make(map[string]any)
		}
		if len(pending) > 0 {
			snapshot.ExtraUpdates[Sub2APIPendingCredentialsExtraKey] = pending
		} else if config.Extra[Sub2APIPendingCredentialsExtraKey] != nil {
			snapshot.ExtraUpdates[Sub2APIPendingCredentialsExtraKey] = nil
		}
	}
	if snapshot.CredentialMissingCount > 0 {
		snapshot.Warnings = append(snapshot.Warnings, fmt.Sprintf("sub2api credentials missing: %d", snapshot.CredentialMissingCount))
	}
	if snapshot.CredentialRotatedCount > 0 {
		snapshot.Warnings = append(snapshot.Warnings, fmt.Sprintf("sub2api credentials rotated: %d", snapshot.CredentialRotatedCount))
	}
	snapshot.UnresolvedKeyCount += snapshot.CredentialMissingCount + snapshot.CredentialRotatedCount
	snapshot.Keys = keys
}

func matchesSub2APICredentialDisplay(secret string, observation sub2APICredentialObservation) bool {
	if observation.Prefix != "" && !strings.HasPrefix(secret, observation.Prefix) {
		return false
	}
	_, suffix, masked := strings.Cut(observation.Masked, "****")
	return !masked || strings.HasSuffix(secret, suffix)
}

func sub2APICredentialRotated(key UpstreamKey, observed sub2APICredentialObservation) bool {
	if observed.RotatedAt == nil {
		return false
	}
	if observed.BoundRotation != nil {
		return observed.RotatedAt.After(*observed.BoundRotation)
	}
	// Rows imported before this feature have no recorded credential version.
	return !key.CreatedAt.IsZero() && observed.RotatedAt.After(key.CreatedAt)
}

type sub2APICredentialBindingRepository interface {
	BindSub2APIKeyCredential(ctx context.Context, config *UpstreamConfig, key *UpstreamKey, extraUpdates map[string]any) error
}

func (s *UpstreamConfigService) BindSub2APIKeyCredential(ctx context.Context, configID, remoteID int64, secret string) (*UpstreamKey, error) {
	secret = strings.TrimSpace(secret)
	if configID <= 0 || remoteID <= 0 || len(secret) < 8 || len(secret) > 512 ||
		isMaskedUpstreamKey(secret) || strings.ContainsAny(secret, " \r\n\t") {
		return nil, infraerrors.BadRequest("UPSTREAM_KEY_CREDENTIAL_INVALID", "a complete upstream API key is required")
	}
	unlock := s.lockUpstreamConfigSync(configID)
	defer unlock()
	var bound *UpstreamKey
	bind := func(lockCtx context.Context) error {
		var err error
		bound, err = s.bindSub2APICredentialLocked(lockCtx, configID, remoteID, secret)
		return err
	}
	if locker, ok := s.repo.(upstreamConfigSyncLockRepository); ok {
		err := locker.WithUpstreamConfigSyncLock(ctx, configID, bind)
		return bound, err
	}
	err := bind(ctx)
	return bound, err
}

func (s *UpstreamConfigService) bindSub2APICredentialLocked(ctx context.Context, configID, remoteID int64, secret string) (*UpstreamKey, error) {
	config, err := s.repo.GetByID(ctx, configID)
	if err != nil {
		return nil, err
	}
	keys, err := s.repo.ListKeys(ctx, configID)
	if err != nil {
		return nil, err
	}
	var key *UpstreamKey
	var observation sub2APICredentialObservation
	pending := readSub2APIPendingCredentials(config)
	if IsSub2APIUpstreamProvider(config.Provider) {
		for i := range keys {
			if keys[i].RemoteKeyID != nil && *keys[i].RemoteKeyID == remoteID {
				candidate := readSub2APICredentialObservation(keys[i].Extra)
				if candidate.Status != "" && keys[i].Status == StatusActive {
					key, observation = &keys[i], candidate
				}
				break
			}
		}
		if key == nil {
			for _, item := range pending {
				if item.RemoteID == remoteID {
					key = &UpstreamKey{UpstreamConfigID: configID, RemoteKeyID: &remoteID, Name: item.Name,
						UpstreamGroupID: item.GroupID, UpstreamGroupName: item.GroupName, Platform: item.Platform,
						DetectedPlatform: item.Platform, PlatformDetectionStatus: item.Detection,
						SourceRateMultiplier: item.Rate, Status: StatusActive}
					observation = item.Observed
					break
				}
			}
		}
	}
	if key == nil {
		return nil, infraerrors.NotFound("UPSTREAM_KEY_CREDENTIAL_NOT_OBSERVED", "upstream key is not available for credential binding")
	}
	if observation.Prefix == "" || !matchesSub2APICredentialDisplay(secret, observation) {
		return nil, infraerrors.BadRequest("UPSTREAM_KEY_CREDENTIAL_REJECTED", "credential did not match the upstream key")
	}
	rate, err := s.verifySub2APIBoundCredential(ctx, config, key, secret)
	if err != nil {
		return nil, err
	}
	if rate != nil {
		key.SourceRateMultiplier = rate
	}
	if key.SourceRateMultiplier == nil {
		return nil, infraerrors.BadRequest("UPSTREAM_KEY_CREDENTIAL_RATE_UNAVAILABLE", "upstream key has no verified group rate")
	}
	actualRate, err := NormalizeUpstreamActualRate(*key.SourceRateMultiplier, config.RechargeRate)
	if err != nil {
		return nil, infraerrors.BadRequest("UPSTREAM_KEY_CREDENTIAL_RATE_UNAVAILABLE", "upstream key has no verified group rate")
	}
	key.RateMultiplier = &actualRate
	key.Key, key.KeyHash = secret, HashUpstreamKey(secret)
	observation.Status = UpstreamKeyCredentialStatusBound
	observation.BoundRotation = observation.RotatedAt
	setSub2APICredentialObservation(key, observation)
	if err := normalizeAndValidateUpstreamKey(key); err != nil {
		return nil, err
	}
	repo, ok := s.repo.(sub2APICredentialBindingRepository)
	if !ok {
		return nil, infraerrors.InternalServer("UPSTREAM_KEY_CREDENTIAL_SAVE_FAILED", "failed to save upstream key credential")
	}
	remaining := make([]sub2APIPendingCredential, 0, len(pending))
	for _, item := range pending {
		if item.RemoteID != remoteID {
			remaining = append(remaining, item)
		}
	}
	updates := map[string]any{Sub2APIPendingCredentialsExtraKey: nil}
	if len(remaining) > 0 {
		updates[Sub2APIPendingCredentialsExtraKey] = remaining
	}
	if err := repo.BindSub2APIKeyCredential(ctx, config, key, updates); err != nil {
		return nil, err
	}
	if _, err := s.reconcileUpstreamAccounts(ctx, config, []UpstreamKey{*key}); err != nil {
		return nil, infraerrors.InternalServer("UPSTREAM_KEY_ACCOUNT_RECONCILE_FAILED", "credential saved; upstream account will be reconciled by synchronization")
	}
	return key, nil
}

func (s *UpstreamConfigService) verifySub2APIBoundCredential(ctx context.Context, config *UpstreamConfig, key *UpstreamKey, secret string) (*float64, error) {
	verifyFailed := infraerrors.New(http.StatusBadGateway, "UPSTREAM_KEY_CREDENTIAL_VERIFY_FAILED", "could not verify the upstream key")
	proxyURL, err := s.resolveUpstreamConfigProxyURL(ctx, config)
	if err != nil {
		return nil, verifyFailed
	}
	client, err := sub2APIHTTPClient(proxyURL)
	if err != nil {
		return nil, verifyFailed
	}
	return verifySub2APICredentialAt(ctx, client, sub2APICredentialForwardingURL(config, key), secret)
}

func sub2APICredentialForwardingURL(config *UpstreamConfig, key *UpstreamKey) string {
	baseURL := config.EffectiveAPIURL()
	if key.BaseURL != nil && *key.BaseURL != "" {
		baseURL = *key.BaseURL
	}
	return baseURL
}

func verifySub2APICredentialAt(ctx context.Context, client *http.Client, baseURL, secret string) (*float64, error) {
	verifyFailed := infraerrors.New(http.StatusBadGateway, "UPSTREAM_KEY_CREDENTIAL_VERIFY_FAILED", "could not verify the upstream key")
	rejected := infraerrors.BadRequest("UPSTREAM_KEY_CREDENTIAL_REJECTED", "credential was rejected by the upstream API")
	verificationClient := *client
	verificationClient.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	endpoint, err := buildSub2APIURL(baseURL, sub2APIBillingPath)
	if err != nil {
		return nil, verifyFailed
	}
	var billing sub2APIBillingResponse
	svc := &Sub2APIUpstreamRateSyncService{}
	status, err := svc.doJSON(ctx, &verificationClient, http.MethodGet, endpoint, secret, nil, &billing)
	if status == http.StatusUnauthorized || status == http.StatusForbidden {
		return nil, rejected
	}
	if err != nil {
		return nil, verifyFailed
	}
	if status == http.StatusOK && billing.ResolvedRateMultiplier != nil {
		rate, rateErr := validateSub2APIRate(*billing.ResolvedRateMultiplier)
		if rateErr == nil {
			return &rate, nil
		}
		return nil, verifyFailed
	}
	if status != http.StatusNotFound && status != http.StatusMethodNotAllowed && status != http.StatusNotImplemented {
		return nil, verifyFailed
	}
	endpoint, err = buildSub2APIURL(baseURL, "/v1/models")
	if err != nil {
		return nil, verifyFailed
	}
	var models struct {
		Data []json.RawMessage `json:"data"`
	}
	status, err = svc.doJSON(ctx, &verificationClient, http.MethodGet, endpoint, secret, nil, &models)
	if status == http.StatusUnauthorized || status == http.StatusForbidden {
		return nil, rejected
	}
	if err != nil || status != http.StatusOK || models.Data == nil {
		return nil, verifyFailed
	}
	return nil, nil
}
