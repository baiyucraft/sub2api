package service

import "testing"

func TestAPIKeyAuthSnapshotPreservesMonitorIdentity(t *testing.T) {
	svc := &APIKeyService{}
	monitorID := int64(7)
	key := &APIKey{User: &User{ID: 1}, Purpose: APIKeyPurposeManagedMonitor, ManagedMonitorID: &monitorID}
	snapshot := svc.snapshotFromAPIKey(t.Context(), key)
	cached, used, err := svc.applyAuthCacheEntry("test", &APIKeyAuthCacheEntry{Snapshot: snapshot})
	if err != nil || !used || cached == nil || cached.Purpose != APIKeyPurposeManagedMonitor ||
		cached.ManagedMonitorID == nil || *cached.ManagedMonitorID != monitorID {
		t.Fatalf("managed monitor identity did not survive the auth cache")
	}
	snapshot.Version = 29
	if _, used, err := svc.applyAuthCacheEntry("test", &APIKeyAuthCacheEntry{Snapshot: snapshot}); err != nil || used {
		t.Fatalf("expected auth cache without monitor identity to be reloaded")
	}
}

func TestAPIKeyServiceRejectsV28AuthSnapshotBeforeMergedPolicies(t *testing.T) {
	apiKey, used, err := (&APIKeyService{}).applyAuthCacheEntry("legacy-v28", &APIKeyAuthCacheEntry{
		Snapshot: &APIKeyAuthSnapshot{Version: 28},
	})
	if err != nil || used || apiKey != nil {
		t.Fatalf("expected ambiguous pre-merge v28 snapshot to be reloaded, got key=%v used=%v err=%v", apiKey, used, err)
	}
}

func TestAPIKeyService_RejectsV10AuthSnapshotWithoutModelAllowlist(t *testing.T) {
	groupID := int64(9)
	svc := &APIKeyService{}

	apiKey, ok, err := svc.applyAuthCacheEntry("k-legacy-models-list", &APIKeyAuthCacheEntry{
		Snapshot: &APIKeyAuthSnapshot{
			Version:  10,
			APIKeyID: 1,
			UserID:   2,
			GroupID:  &groupID,
			Status:   StatusActive,
			User: APIKeyAuthUserSnapshot{
				ID:          2,
				Status:      StatusActive,
				Role:        RoleUser,
				Balance:     10,
				Concurrency: 3,
			},
			Group: &APIKeyAuthGroupSnapshot{
				ID:               groupID,
				Name:             "openai",
				Platform:         PlatformOpenAI,
				Status:           StatusActive,
				SubscriptionType: SubscriptionTypeStandard,
				RateMultiplier:   1,
			},
		},
	})

	if err != nil {
		t.Fatalf("expected stale snapshot to be ignored without error, got %v", err)
	}
	if ok {
		t.Fatalf("expected v10 auth snapshot to be rejected after model_allowlist was added")
	}
	if apiKey != nil {
		t.Fatalf("expected no API key from stale snapshot, got %#v", apiKey)
	}
}

func TestAPIKeyService_RejectsV15AuthSnapshotWithoutReasoningEffortPolicy(t *testing.T) {
	svc := &APIKeyService{}

	apiKey, ok, err := svc.applyAuthCacheEntry("k-legacy-reasoning-mappings", &APIKeyAuthCacheEntry{
		Snapshot: &APIKeyAuthSnapshot{Version: 15},
	})

	if err != nil {
		t.Fatalf("expected stale snapshot to be ignored without error, got %v", err)
	}
	if ok {
		t.Fatal("expected v15 auth snapshot to be rejected after reasoning effort policy was added")
	}
	if apiKey != nil {
		t.Fatalf("expected no API key from stale snapshot, got %#v", apiKey)
	}
}
