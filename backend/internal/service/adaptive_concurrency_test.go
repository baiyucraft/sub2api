package service

import (
	"context"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestAdaptiveAdmissionTargetRevision(t *testing.T) {
	on := WithAdaptiveConcurrency(context.Background(), true)
	off := WithAdaptiveConcurrency(on, false)
	a := ConcurrencyTarget{Kind: ConcurrencyTargetUpstream, ID: 1, Limit: 30, Adaptive: AdaptiveConcurrencyPolicy{Ceiling: 20, Start: 4, Revision: 1}}
	b := a
	b.Adaptive.Revision++
	require.True(t, sameAdmissionTarget(on, a, b))
	b.Adaptive.Ceiling = 5
	require.False(t, sameAdmissionTarget(on, a, b))
	require.True(t, sameAdmissionTarget(off, a, b))
	b.Adaptive = a.Adaptive
	b.Adaptive.Start = 3
	require.False(t, sameAdmissionTarget(on, a, b))
	b.ID = 2
	require.False(t, sameAdmissionTarget(off, a, b))
}
func TestAdaptiveConcurrencyPolicy(t *testing.T) {
	on := WithAdaptiveConcurrency(context.Background(), true)
	off := WithAdaptiveConcurrency(on, false)
	require.False(t, AdaptiveConcurrencyEnabled(nil))
	require.False(t, AdaptiveConcurrencyEnabled(off))
	svc := NewConcurrencyService(nil)
	extra := map[string]any{"adaptive_concurrency": map[string]any{"enabled": true, "start": float64(3)}}
	a := &Account{ID: 1, Type: AccountTypeOAuth, Concurrency: 8, Extra: extra, UpdatedAt: time.Unix(120, 0)}
	require.Equal(t, AdaptiveConcurrencyPolicy{Ceiling: 8, Start: 3, Revision: 120000000}, a.SchedulingConcurrencyTarget().Adaptive)
	require.Equal(t, 3, svc.AdaptiveConcurrencyBatch(on, []*Account{nil, a})[a.ID])
	require.Equal(t, 8, svc.AdaptiveConcurrencyBatch(off, []*Account{a})[a.ID])
	require.Equal(t, 8, svc.AdaptiveConcurrencyBatch(context.Background(), []*Account{a})[a.ID])
	require.Equal(t, 8, a.Concurrency)
	for _, change := range []func(*Account){
		func(a *Account) { a.Type = AccountTypeAPIKey },
		func(a *Account) { a.Type = AccountTypeSetupToken },
		func(a *Account) { a.ParentAccountID = &a.ID },
		func(a *Account) { a.UpstreamConfigID = &a.ID },
		func(a *Account) { a.UpstreamKeyID = &a.ID },
		func(a *Account) { a.Concurrency = 0 },
		func(a *Account) { a.Extra = nil },
		func(a *Account) { a.Extra = map[string]any{"adaptive_concurrency": map[string]any{"enabled": "true"}} },
	} {
		copy := *a
		change(&copy)
		require.Zero(t, copy.SchedulingConcurrencyTarget().Adaptive)
	}
	for _, start := range []int{0, -1, 9} {
		extra["adaptive_concurrency"].(map[string]any)["start"] = start
		require.Equal(t, 8, svc.AdaptiveConcurrencyBatch(on, []*Account{a})[a.ID])
	}
}

func TestAdaptiveConcurrencySharedCeilingAndOptIn(t *testing.T) {
	on := WithAdaptiveConcurrency(context.Background(), true)
	svc := NewConcurrencyService(nil)
	for _, tt := range []struct {
		name                                                      string
		override, provider, start, configured, ceiling, effective int
	}{
		{"manual smaller", 5, 12, 0, 5, 5, 5},
		{"provider smaller", 12, 5, 0, 12, 5, 5},
		{"provider only", 0, 12, 3, 12, 12, 3},
		{"start bounded", 12, 5, 8, 12, 5, 5},
		{"finite override on unlimited", 9, 0, 2, 9, 9, 2},
		{"unlimited", 0, 0, 2, 0, 0, 0},
	} {
		t.Run(tt.name, func(t *testing.T) {
			snapshot := map[string]any{"status": "current", "semantics": "limited", "limit": tt.provider}
			if tt.provider == 0 {
				snapshot = map[string]any{"status": "current", "semantics": "unlimited", "raw_value": "0"}
			}
			cfg := &UpstreamConfig{ID: 11, Extra: map[string]any{
				UpstreamSchedulerConcurrencyOverrideKey: tt.override, upstreamConcurrencySnapshotKey: snapshot,
			}}
			a := UpstreamConcurrencyAccount(cfg)
			a.Extra = map[string]any{"adaptive_concurrency": map[string]any{"enabled": true, "start": 1}}
			require.Zero(t, a.SchedulingConcurrencyTarget().Adaptive, "child opt-in must be ignored")
			cfg.Extra["adaptive_concurrency"] = map[string]any{"enabled": true, "start": tt.start}
			a.ApplyUpstreamConcurrency(cfg)
			target := a.SchedulingConcurrencyTarget()
			require.Equal(t, tt.configured, target.Limit)
			require.Equal(t, tt.ceiling, target.Adaptive.Ceiling)
			require.Equal(t, tt.effective, svc.AdaptiveConcurrencyBatch(on, []*Account{a})[cfg.ID])
			require.Equal(t, tt.configured, svc.AdaptiveConcurrencyBatch(context.Background(), []*Account{a})[cfg.ID])
			require.Equal(t, tt.override, cfg.Extra[UpstreamSchedulerConcurrencyOverrideKey])
		})
	}
}
