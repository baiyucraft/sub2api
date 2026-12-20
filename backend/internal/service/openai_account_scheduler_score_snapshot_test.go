package service

import (
	"encoding/json"
	"math"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func schedulerScoreSnapshotFactor(t *testing.T, snapshot OpenAIAccountSchedulerScoreSnapshot, name string) OpenAIAccountSchedulerScoreFactor {
	t.Helper()
	for _, factor := range snapshot.Factors {
		if factor.Name == name {
			return factor
		}
	}
	t.Fatalf("scheduler score factor %q not found", name)
	return OpenAIAccountSchedulerScoreFactor{}
}

func TestBuildOpenAIAccountSchedulerScoreSnapshotExplainsLoadAndRuntimeAvailability(t *testing.T) {
	accounts := []*Account{{ID: 1}, {ID: 2}}
	weights := GatewayOpenAIWSSchedulerScoreWeightsView{Load: 1, Queue: 1, ErrorRate: 0.8, TTFT: 0.5}
	snapshots := buildOpenAIAccountSchedulerScoreSnapshot(accounts, map[int64]*AccountLoadInfo{
		1: {AccountID: 1, LoadRate: 20, WaitingCount: 2},
	}, weights, false, floatPtr(defaultOpenAIOAuthSchedulingRateMultiplier))

	load := schedulerScoreSnapshotFactor(t, snapshots[1], "load")
	require.True(t, load.Available)
	require.Equal(t, 20.0, load.Raw)
	require.InDelta(t, 0.8, load.Normalized, 1e-9)
	require.InDelta(t, weights.Load*load.Normalized, load.Contribution, 1e-9)

	queue := schedulerScoreSnapshotFactor(t, snapshots[1], "queue_depth")
	require.True(t, queue.Available)
	require.Equal(t, 2.0, queue.Raw)
	require.Equal(t, 0.0, queue.Normalized)

	missingLoad := schedulerScoreSnapshotFactor(t, snapshots[2], "load")
	require.False(t, missingLoad.Available)
	require.Equal(t, "load_snapshot_missing", missingLoad.Reason)
	require.False(t, schedulerScoreSnapshotFactor(t, snapshots[2], "queue_depth").Available)

	for _, snapshot := range snapshots {
		errorRate := schedulerScoreSnapshotFactor(t, snapshot, "error_rate")
		ttft := schedulerScoreSnapshotFactor(t, snapshot, "ttft")
		require.False(t, errorRate.Available)
		require.Equal(t, "runtime_stats_unavailable", errorRate.Reason)
		require.False(t, ttft.Available)
		require.Equal(t, "runtime_stats_unavailable", ttft.Reason)
		protocol := schedulerScoreSnapshotFactor(t, snapshot, "protocol_compatibility")
		require.False(t, protocol.Available)
		require.Equal(t, "request_context_unavailable", protocol.Reason)
		cache := schedulerScoreSnapshotFactor(t, snapshot, "cache_hit_rate")
		require.False(t, cache.Available)
		require.Equal(t, "runtime_stats_unavailable", cache.Reason)
		groupPriority := schedulerScoreSnapshotFactor(t, snapshot, "group_priority")
		require.False(t, groupPriority.Available)
		require.Equal(t, "group_context_unavailable", groupPriority.Reason)
	}
}

func TestBuildOpenAIAccountSchedulerScoreSnapshotExplainsQuotaFreshAndStale(t *testing.T) {
	now := time.Now()
	accounts := []*Account{
		{ID: 1, Extra: map[string]any{
			"codex_usage_updated_at": now.Add(-time.Minute).Format(time.RFC3339),
			"codex_7d_used_percent":  25.0,
			"codex_5h_used_percent":  40.0,
		}},
		{ID: 2, Extra: map[string]any{
			"codex_usage_updated_at": now.Add(-9 * time.Hour).Format(time.RFC3339),
			"codex_7d_used_percent":  80.0,
		}},
		{ID: 3},
	}
	weights := GatewayOpenAIWSSchedulerScoreWeightsView{QuotaHeadroom: 1}
	snapshots := buildOpenAIAccountSchedulerScoreSnapshot(accounts, nil, weights, false, floatPtr(defaultOpenAIOAuthSchedulingRateMultiplier))

	fresh := schedulerScoreSnapshotFactor(t, snapshots[1], "quota_headroom")
	require.True(t, fresh.Available)
	require.False(t, fresh.Stale)
	require.Empty(t, fresh.Reason)
	require.InDelta(t, 0.75, fresh.Raw, 1e-9)
	require.InDelta(t, 0.75, fresh.Normalized, 1e-9)

	stale := schedulerScoreSnapshotFactor(t, snapshots[2], "quota_headroom")
	require.False(t, stale.Available)
	require.True(t, stale.Stale)
	require.Equal(t, "quota_snapshot_stale", stale.Reason)

	missing := schedulerScoreSnapshotFactor(t, snapshots[3], "quota_headroom")
	require.False(t, missing.Available)
	require.False(t, missing.Stale)
	require.Equal(t, "quota_snapshot_missing", missing.Reason)
}

func TestBuildOpenAIAccountSchedulerScoreSnapshotExplainsStickyProjection(t *testing.T) {
	accounts := []*Account{{ID: 1}}
	weights := GatewayOpenAIWSSchedulerScoreWeightsView{Priority: 1, Previous: 2, SessionSticky: 3}
	snapshots := buildOpenAIAccountSchedulerScoreSnapshot(accounts, nil, weights, true, floatPtr(defaultOpenAIOAuthSchedulingRateMultiplier))
	snapshot := snapshots[1]

	require.True(t, snapshot.StickyWeightedEnabled)
	require.False(t, snapshot.StickyScoreInfinity)
	require.InDelta(t, snapshot.BaseScore+5, snapshot.StickyScore, 1e-9)
	previous := schedulerScoreSnapshotFactor(t, snapshot, "previous_response_sticky")
	require.True(t, previous.Available)
	require.Equal(t, "static_sticky_projection", previous.Reason)
	require.InDelta(t, 2, previous.Weight, 1e-9)
	require.InDelta(t, 2, previous.Contribution, 1e-9)
	session := schedulerScoreSnapshotFactor(t, snapshot, "sticky_session")
	require.True(t, session.Available)
	require.Equal(t, "static_sticky_projection", session.Reason)
	require.InDelta(t, 3, session.Weight, 1e-9)
	require.InDelta(t, 3, session.Contribution, 1e-9)
}

func TestBuildOpenAIAccountSchedulerScoreSnapshotUpstreamCostAvailability(t *testing.T) {
	weights := GatewayOpenAIWSSchedulerScoreWeightsView{UpstreamCost: 1.5}
	withoutSignal := buildOpenAIAccountSchedulerScoreSnapshot([]*Account{
		{ID: 1},
		{ID: 2, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, RateMultiplier: floatPtr(math.NaN())},
		{ID: 3, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, RateMultiplier: floatPtr(math.Inf(1))},
	}, nil, weights, false, floatPtr(defaultOpenAIOAuthSchedulingRateMultiplier))
	for _, snapshot := range withoutSignal {
		factor := schedulerScoreSnapshotFactor(t, snapshot, "upstream_multiplier")
		require.False(t, factor.Available)
		require.Equal(t, "upstream_rate_unavailable", factor.Reason)
		require.Zero(t, factor.Raw)
		require.Zero(t, factor.Weight)
		require.Zero(t, factor.Contribution)
		_, err := json.Marshal(snapshot.Factors)
		require.NoError(t, err)
	}

	now := time.Now()
	withSignal := buildOpenAIAccountSchedulerScoreSnapshot([]*Account{
		upstreamCostTestAccount(1, UpstreamBillingProbeStatusOK, 0.03, now.Add(-time.Minute), 30*time.Minute),
		upstreamCostTestAccount(2, UpstreamBillingProbeStatusOK, 0.8, now.Add(-time.Minute), 30*time.Minute),
	}, nil, weights, false, floatPtr(defaultOpenAIOAuthSchedulingRateMultiplier))
	for _, snapshot := range withSignal {
		factor := schedulerScoreSnapshotFactor(t, snapshot, "upstream_multiplier")
		require.True(t, factor.Available)
		require.Empty(t, factor.Reason)
		require.InDelta(t, weights.UpstreamCost, factor.Weight, 1e-9)
	}
}

func TestBuildOpenAIAccountSchedulerScoreSnapshotExplainsMixedUpstreamRates(t *testing.T) {
	now := time.Now()
	accounts := []*Account{
		{ID: 1, Platform: PlatformOpenAI, Type: AccountTypeAPIKey},
		upstreamCostTestAccount(2, UpstreamBillingProbeStatusOK, 0.25, now.Add(-time.Minute), 30*time.Minute),
	}
	weights := GatewayOpenAIWSSchedulerScoreWeightsView{Priority: 1, UpstreamCost: 1.5, Previous: 2, SessionSticky: 3}
	snapshots := buildOpenAIAccountSchedulerScoreSnapshot(accounts, nil, weights, true, nil)

	defaultRate := schedulerScoreSnapshotFactor(t, snapshots[1], "upstream_multiplier")
	require.True(t, defaultRate.Available)
	require.Equal(t, "billing_rate_fallback", defaultRate.Reason)
	require.Equal(t, 1.0, defaultRate.Raw)
	require.Equal(t, 1.5, defaultRate.Weight)
	require.InDelta(t, -0.25, defaultRate.Contribution, 1e-9)
	measuredRate := schedulerScoreSnapshotFactor(t, snapshots[2], "upstream_multiplier")
	require.True(t, measuredRate.Available)
	require.Empty(t, measuredRate.Reason)
	require.Equal(t, 0.25, measuredRate.Raw)
	require.Equal(t, 1.5, measuredRate.Weight)
	require.InDelta(t, 0.25, measuredRate.Contribution, 1e-9)

	for accountID, snapshot := range snapshots {
		var baseScore, stickyScore float64
		for _, factor := range snapshot.Factors {
			if factor.Reason != "static_sticky_projection" {
				baseScore += factor.Contribution
			}
			stickyScore += factor.Contribution
		}
		require.InDelta(t, snapshot.BaseScore, baseScore, 1e-9, "account %d", accountID)
		require.InDelta(t, snapshot.StickyScore, stickyScore, 1e-9, "account %d", accountID)
	}
}

func TestBuildOpenAIAccountSchedulerScoreSnapshotExplainsNeutralDefaultRates(t *testing.T) {
	accounts := []*Account{
		{ID: 1, Platform: PlatformOpenAI, Type: AccountTypeAPIKey},
		{ID: 2, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, RateMultiplier: floatPtr(-1)},
	}
	weights := GatewayOpenAIWSSchedulerScoreWeightsView{UpstreamCost: 1.5}
	snapshots := buildOpenAIAccountSchedulerScoreSnapshot(accounts, nil, weights, false, nil)
	for _, snapshot := range snapshots {
		factor := schedulerScoreSnapshotFactor(t, snapshot, "upstream_multiplier")
		require.True(t, factor.Available)
		require.Equal(t, "billing_rate_fallback", factor.Reason)
		require.Equal(t, 1.0, factor.Raw)
		require.Equal(t, openAIUpstreamCostNeutralFactor, factor.Normalized)
		require.Zero(t, factor.Weight)
		require.Zero(t, factor.Contribution)
	}
}

func TestBuildOpenAIAccountSchedulerScoreSnapshotExplainsResetWindow(t *testing.T) {
	end := time.Now().Add(time.Hour)
	accounts := []*Account{{ID: 1, SessionWindowEnd: &end}, {ID: 2}}
	weights := GatewayOpenAIWSSchedulerScoreWeightsView{Reset: 2}
	snapshots := buildOpenAIAccountSchedulerScoreSnapshot(accounts, nil, weights, false, nil)
	reset := schedulerScoreSnapshotFactor(t, snapshots[1], "reset")
	require.True(t, reset.Available)
	require.Positive(t, reset.Raw)
	require.Equal(t, 2.0, reset.Contribution)
	require.Zero(t, schedulerScoreSnapshotFactor(t, snapshots[1], "ttft").Raw)
	require.False(t, schedulerScoreSnapshotFactor(t, snapshots[2], "reset").Available)
}

func TestSchedulerScoreQuotaRawAndEffective(t *testing.T) {
	now := time.Now()
	stamp := func(delta time.Duration) string { return now.Add(delta).Format(time.RFC3339) }
	for _, weight := range []float64{0, 2} {
		accounts := []*Account{
			{ID: 1, Extra: map[string]any{"codex_usage_updated_at": stamp(-time.Minute), "codex_7d_used_percent": 25., "codex_5h_used_percent": 95.}},
			{ID: 2, Extra: map[string]any{"codex_usage_updated_at": stamp(-time.Minute), "codex_7d_used_percent": 25., "codex_5h_used_percent": 95., "codex_5h_reset_at": stamp(-time.Minute)}},
			{ID: 3, Extra: map[string]any{"codex_usage_updated_at": stamp(-time.Minute), "codex_7d_used_percent": 25., "codex_7d_reset_at": stamp(-time.Minute)}},
			{ID: 4, Extra: map[string]any{"codex_usage_updated_at": stamp(-9 * time.Hour), "codex_7d_used_percent": 95.}},
			{ID: 5, Extra: map[string]any{"unrelated": true}},
			{ID: 6, Extra: map[string]any{"codex_usage_updated_at": stamp(-time.Minute), "codex_5h_used_percent": 20.}},
		}
		scores := buildOpenAIAccountSchedulerScoreSnapshot(accounts, nil, GatewayOpenAIWSSchedulerScoreWeightsView{QuotaHeadroom: weight}, false, nil)
		for i, reason := range []string{"", "", "quota_window_reset", "quota_snapshot_stale", "quota_snapshot_missing", "quota_window_missing"} {
			factor := schedulerScoreSnapshotFactor(t, scores[int64(i+1)], "quota_headroom")
			require.Equal(t, reason, factor.Reason)
			require.Equal(t, reason == "", factor.Available)
			require.Equal(t, reason == "quota_snapshot_stale", factor.Stale)
			if factor.Available {
				require.Equal(t, .75, factor.Raw)
			}
			want := []float64{.375, .75, .5, .5, .5, .5}[i]
			require.Equal(t, want, factor.Normalized)
			require.Equal(t, want*weight, factor.Contribution)
			require.Equal(t, openAIQuotaHeadroomFactor(accounts[i], now), want)
		}
	}
}

func TestSchedulerScorePreferredRatePerGroup(t *testing.T) {
	group, other := int64(1), int64(2)
	a, b := adaptiveTestAccount(1, .1), adaptiveTestAccount(2, .8)
	a.AccountGroups = []AccountGroup{{GroupID: group, SchedulerPreferred: true}, {GroupID: other}}
	b.AccountGroups = []AccountGroup{{GroupID: group}, {GroupID: other, SchedulerPreferred: true}}
	w := GatewayOpenAIWSSchedulerScoreWeightsView{Priority: 1, UpstreamCost: 1.5, Previous: 2, SessionSticky: 3}
	for _, id := range []*int64{nil, &group, &other} {
		scores := openAIScoreScope{groupID: id}.build([]*Account{a, b}, nil, w, true, nil)
		for _, account := range []*Account{a, b} {
			snapshot := scores[account.ID]
			rate := schedulerScoreSnapshotFactor(t, snapshot, "upstream_multiplier")
			require.Equal(t, "upstream", rate.RateSource)
			require.Equal(t, *account.RateMultiplier, rate.Raw)
			if isAccountPreferredForGroup(account, id) {
				require.True(t, rate.PreferredExempt)
				require.Zero(t, rate.Weight)
				require.Zero(t, rate.Contribution)
			} else {
				require.False(t, rate.PreferredExempt)
				require.Equal(t, 1.5, rate.Weight)
				if account == a {
					require.Positive(t, rate.Contribution)
				} else {
					require.Negative(t, rate.Contribution)
				}
			}
			require.InDelta(t, 1+rate.Contribution, snapshot.BaseScore, 1e-9)
			require.InDelta(t, 6+rate.Contribution, snapshot.StickyScore, 1e-9)
		}
	}
}

func TestSchedulerScoreRateSources(t *testing.T) {
	oauth := upstreamCostTestOAuthAccount(1)
	oauth.RateMultiplier = floatPtr(.3)
	probe := upstreamCostTestAccount(2, UpstreamBillingProbeStatusOK, .2, time.Now().Add(-time.Minute), time.Hour)
	api := &Account{ID: 3, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, RateMultiplier: floatPtr(1)}
	missing := &Account{ID: 4, Platform: PlatformOpenAI, Type: AccountTypeAPIKey}
	scores := BuildOpenAIAccountSchedulerScoreSnapshot([]*Account{oauth, probe, api, missing}, nil)
	for i, want := range []string{"oauth_default", "probe", "account", "billing_default"} {
		factor := schedulerScoreSnapshotFactor(t, scores[int64(i+1)], "upstream_multiplier")
		require.Equal(t, want, factor.RateSource)
		require.Equal(t, i == 0 || i == 3, factor.Reason == "billing_rate_fallback")
	}
}
