package service

import (
	"context"
	"maps"
	"testing"

	"github.com/stretchr/testify/require"
)

func adaptiveExtra(enabled bool, start any) map[string]any {
	return map[string]any{AdaptiveConcurrencyExtraKey: map[string]any{"enabled": enabled, "start": start}}
}

type adaptiveAccountRepo struct {
	AccountRepository
	account Account
	writes  int
}

func (r *adaptiveAccountRepo) GetByID(context.Context, int64) (*Account, error) {
	copy := r.account
	copy.Extra = maps.Clone(copy.Extra)
	return &copy, nil
}
func (r *adaptiveAccountRepo) GetByIDs(context.Context, []int64) ([]*Account, error) {
	return []*Account{&r.account, {ID: 2, Type: AccountTypeAPIKey, Concurrency: 10}}, nil
}
func (r *adaptiveAccountRepo) Update(_ context.Context, a *Account) error {
	r.writes++
	r.account = *a
	return nil
}
func (r *adaptiveAccountRepo) UpdateExtra(_ context.Context, _ int64, extra map[string]any) error {
	r.writes++
	maps.Copy(r.account.Extra, extra)
	return nil
}

func TestAdaptiveConcurrencyAccountConfig(t *testing.T) {
	ctx := context.Background()
	id := int64(1)
	repo := &adaptiveAccountRepo{account: Account{ID: id, Platform: PlatformAnthropic, Type: AccountTypeOAuth, Concurrency: 7, Extra: adaptiveExtra(false, 0)}}
	svc := &adminServiceImpl{accountRepo: repo}
	_, err := svc.UpdateAccount(ctx, id, &UpdateAccountInput{Extra: map[string]any{}})
	require.NoError(t, err)
	require.Equal(t, adaptiveExtra(false, 0)[AdaptiveConcurrencyExtraKey], repo.account.Extra[AdaptiveConcurrencyExtraKey])
	for _, raw := range []any{nil, true, "enabled", map[string]any{}, map[string]any{"start": 1}, map[string]any{"enabled": true, "start": 1, "secret": "x"}, map[string]any{"enabled": "false", "start": 0}} {
		_, err := svc.UpdateAccount(ctx, id, &UpdateAccountInput{Extra: map[string]any{AdaptiveConcurrencyExtraKey: raw}})
		require.Error(t, err)
	}
	for _, start := range []any{-1, 8, "3", true, 1.5, nil} {
		require.Error(t, svc.UpdateAccountExtra(ctx, id, adaptiveExtra(true, start)))
	}
	require.Error(t, svc.UpdateAccountExtra(ctx, id, map[string]any{"adaptive_scheduling": map[string]any{}}))
	require.Equal(t, 1, repo.writes)
	capacity := 12
	edited, err := svc.UpdateAccount(ctx, id, &UpdateAccountInput{Concurrency: &capacity, Extra: adaptiveExtra(true, 10.0)})
	require.NoError(t, err)
	require.Equal(t, adaptiveExtra(true, 10.0)[AdaptiveConcurrencyExtraKey], edited.Extra[AdaptiveConcurrencyExtraKey])
	require.NoError(t, svc.UpdateAccountExtra(ctx, id, adaptiveExtra(true, 0)))
	require.Equal(t, adaptiveExtra(true, 0)[AdaptiveConcurrencyExtraKey], repo.account.Extra[AdaptiveConcurrencyExtraKey])
	_, err = svc.BulkUpdateAccounts(ctx, &BulkUpdateAccountsInput{AccountIDs: []int64{1, 2}, Extra: adaptiveExtra(true, 1)})
	require.Error(t, err)
	require.Equal(t, 3, repo.writes)
	for _, account := range []Account{
		{Type: AccountTypeAPIKey, Concurrency: 5}, {Type: AccountTypeSetupToken, Concurrency: 5}, {Type: AccountTypeOAuth},
		{Type: AccountTypeOAuth, ParentAccountID: &id, Concurrency: 5}, {Type: AccountTypeOAuth, UpstreamConfigID: &id, Concurrency: 5},
		{Type: AccountTypeOAuth, UpstreamKeyID: &id, Concurrency: 5}, {Type: AccountTypeAPIKey, UpstreamConfigID: &id, UpstreamKeyID: &id, Concurrency: 5},
	} {
		require.Error(t, ValidateAccountAdaptiveConcurrency(&account, adaptiveExtra(true, 0)))
	}
	_, err = buildAccountForCreate(&CreateAccountInput{Type: AccountTypeAPIKey, Concurrency: 10}, adaptiveExtra(true, 1))
	require.Error(t, err)
}

func TestAdaptiveConcurrencyUpstreamConfig(t *testing.T) {
	ctx := context.Background()
	repo := &upstreamConfigServiceRepo{configs: []UpstreamConfig{{
		ID: 1, Name: "finite", Provider: UpstreamProviderOther, SiteURL: "https://example.invalid",
		Extra: map[string]any{upstreamConcurrencySnapshotKey: map[string]any{"status": "current", "semantics": "limited", "limit": 7}, "balance_cny": 42},
	}}}
	svc := NewUpstreamConfigService(repo, nil, nil)
	higher := 20
	_, err := svc.Update(ctx, 1, &UpstreamConfig{SchedulerConcurrencyOverride: &higher, Extra: adaptiveExtra(true, 8)})
	require.Error(t, err)
	result, err := svc.Update(ctx, 1, &UpstreamConfig{Extra: adaptiveExtra(true, 3)})
	require.NoError(t, err)
	require.Equal(t, 42, result.Extra["balance_cny"])
	require.Contains(t, result.Extra, upstreamConcurrencySnapshotKey)
	result, err = svc.Update(ctx, 1, &UpstreamConfig{Extra: adaptiveExtra(false, 0)})
	require.NoError(t, err)
	result, err = svc.Update(ctx, 1, &UpstreamConfig{Extra: map[string]any{"some_field": 1}})
	require.NoError(t, err)
	require.Equal(t, adaptiveExtra(false, 0)[AdaptiveConcurrencyExtraKey], result.Extra[AdaptiveConcurrencyExtraKey])
	snapshot := map[string]any{"status": "current", "semantics": "unlimited", "raw_value": 0}
	repo.configs[0].Extra[upstreamConcurrencySnapshotKey] = snapshot
	patch := adaptiveExtra(true, 1)
	patch[upstreamConcurrencySnapshotKey] = map[string]any{"status": "current", "semantics": "limited", "limit": 100}
	patch[UpstreamSchedulerConcurrencyOverrideKey] = 100
	_, err = svc.Update(ctx, 1, &UpstreamConfig{Extra: patch})
	require.Error(t, err)
	require.Equal(t, snapshot, repo.configs[0].Extra[upstreamConcurrencySnapshotKey])
}
