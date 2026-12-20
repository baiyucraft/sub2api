package service

import (
	"context"
	"errors"
	"testing"

	"github.com/stretchr/testify/require"
)

type adaptiveSettingRepo struct {
	upstreamManagementSettingRepoStub
	readCount int
	writeErr  error
}

func (r *adaptiveSettingRepo) GetValue(ctx context.Context, key string) (string, error) {
	if key == SettingKeyAdaptiveScheduling {
		r.readCount++
	}
	return r.upstreamManagementSettingRepoStub.GetValue(ctx, key)
}

func (r *adaptiveSettingRepo) SetMultiple(ctx context.Context, values map[string]string) error {
	if r.writeErr != nil {
		return r.writeErr
	}
	return r.upstreamManagementSettingRepoStub.SetMultiple(ctx, values)
}

func TestAdaptiveSettingsDefaultsCacheAndWriteBarrier(t *testing.T) {
	ctx := context.Background()
	want := AdaptiveSchedulingSettings{Enabled: true, RouteHealth: true, AccountBreaker: true, RecentOverload: true, RouteCooldownSeconds: 15, AccountCooldownSeconds: 60, OverloadSeconds: 60}
	require.Equal(t, want, EffectiveAdaptiveSettings(nil))
	require.Equal(t, want, EffectiveAdaptiveSettings(&UpstreamManagementSettings{}))
	repo := &adaptiveSettingRepo{}
	settings := NewSettingService(repo, nil)
	svc := NewUpstreamConfigService(nil, nil, nil)
	svc.SetHealthProbeDependencies(nil, settings)
	require.Equal(t, want, settings.AdaptiveSettings(ctx))
	require.Equal(t, want, settings.AdaptiveSettings(ctx))
	require.Equal(t, 1, repo.readCount)
	require.False(t, LowRateFirstEnabled(ctx, nil, settings))

	input := validUpstreamManagementSettings()
	input.AdaptiveScheduling = &AdaptiveSchedulingSettings{AdaptiveConcurrency: true, AccountCooldownSeconds: 88}
	require.NoError(t, svc.SetManagementSettings(ctx, input))
	want = AdaptiveSchedulingSettings{AdaptiveConcurrency: true, RouteCooldownSeconds: 15, AccountCooldownSeconds: 88, OverloadSeconds: 60}
	require.Equal(t, want, settings.AdaptiveSettings(ctx))
	require.Equal(t, 1, repo.readCount)
	require.Contains(t, repo.lastMultiple, SettingKeyAdaptiveScheduling)
	input.AdaptiveScheduling = nil
	require.NoError(t, svc.SetManagementSettings(ctx, input))
	require.NotContains(t, repo.lastMultiple, SettingKeyAdaptiveScheduling)
	got, err := svc.GetManagementSettings(ctx)
	require.NoError(t, err)
	require.Equal(t, want, *got.AdaptiveScheduling)
	got.AdaptiveScheduling.Enabled = true
	require.Equal(t, want, settings.AdaptiveSettings(ctx), "caller mutated its own copy")

	repo.writeErr = errors.New("write failed")
	require.Error(t, svc.SetManagementSettings(ctx, got))
	require.Equal(t, want, settings.AdaptiveSettings(ctx))
	repo.getValueErr = errors.New("read failed")
	require.Equal(t, AdaptiveSchedulingSettings{}, NewSettingService(repo, nil).AdaptiveSettings(ctx))
	repo.getValueErr = nil
	repo.values[SettingKeyAdaptiveScheduling] = `{"enabled":false,"route_health":false}`
	legacy := NewSettingService(repo, nil).AdaptiveSettings(ctx)
	require.False(t, legacy.Enabled)
	require.False(t, legacy.RouteHealth)
	require.True(t, legacy.AccountBreaker)
	require.False(t, legacy.LowRateFirst)
	require.Equal(t, 15, legacy.RouteCooldownSeconds)
	repo.values[SettingKeyAdaptiveScheduling] = `{"enabled":"false"}`
	require.Equal(t, AdaptiveSchedulingSettings{}, NewSettingService(repo, nil).AdaptiveSettings(ctx))
}

func TestAdaptiveSettingsGroupOverrideAndCapturedPolicy(t *testing.T) {
	ctx := context.Background()
	settings := NewSettingService(&upstreamManagementSettingRepoStub{}, nil)
	id, other := int64(7), int64(8)
	on, off := true, false
	repo := &schedulingProtectionRepoStub{records: []GroupSchedulingProtectionPolicyRecord{
		{TTFT: GroupTTFTGuardPolicyRecord{GroupID: id, GroupPlatform: PlatformOpenAI}, LowRateFirst: &on},
		{TTFT: GroupTTFTGuardPolicyRecord{GroupID: other, GroupPlatform: PlatformOpenAI}},
	}}
	policies := NewGroupSchedulingProtectionPolicyService(repo, settings, nil, nil)
	require.True(t, LowRateFirstEnabled(ctx, &id, settings))
	require.False(t, LowRateFirstEnabled(ctx, &other, settings))
	captured := withProtectionPolicyEvaluation(ctx, policies)
	owned, ok := policies.ProtectionPolicy(id)
	require.True(t, ok)
	*owned.LowRateFirst = false
	require.True(t, LowRateFirstEnabled(ctx, &id, settings))
	repo.records[0].LowRateFirst = &off
	require.NoError(t, policies.RefreshProtectionPolicies(ctx))
	require.False(t, LowRateFirstEnabled(ctx, &id, settings))
	require.True(t, LowRateFirstEnabled(captured, &id, settings))
	cfg := DefaultAdaptiveSchedulingSettings()
	cfg.LowRateFirst = true
	settings.cacheAdaptiveSettings(cfg, openAITTFTGuardConfigCacheTTL)
	require.True(t, LowRateFirstEnabled(ctx, &other, settings))
	require.False(t, LowRateFirstEnabled(ctx, &id, settings))
	cfg.Enabled = false
	settings.cacheAdaptiveSettings(cfg, openAITTFTGuardConfigCacheTTL)
	require.False(t, LowRateFirstEnabled(captured, &id, settings))
}

func TestAdaptiveSettingsRemoteInvalidation(t *testing.T) {
	ctx := context.Background()
	repo := &upstreamManagementSettingRepoStub{}
	reader := NewSettingService(repo, nil)
	writer := NewSettingService(repo, nil)
	bus := &schedulingProtectionFanoutBus{}
	NewGroupSchedulingProtectionPolicyService(&schedulingProtectionRepoStub{}, reader, nil, bus)
	writer.SetOpenAITTFTGuardInvalidationBus(bus)
	svc := NewUpstreamConfigService(nil, nil, nil)
	svc.SetHealthProbeDependencies(nil, writer)
	require.True(t, reader.AdaptiveSettings(ctx).Enabled)
	input := validUpstreamManagementSettings()
	input.AdaptiveScheduling = &AdaptiveSchedulingSettings{}
	require.NoError(t, svc.SetManagementSettings(ctx, input))
	require.False(t, reader.AdaptiveSettings(ctx).Enabled)
	require.False(t, reader.AdaptiveSettings(ctx).RouteHealth)
}
