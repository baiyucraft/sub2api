package service

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

// Exercise the real scheduler entry, with Redis state and an in-memory
// admission ledger. No model calls, charge events, or simulated usage.
func TestAdaptiveReplaySchedulerEntry(t *testing.T) {
	for _, advanced := range []string{"false", "true"} {
		t.Run("advanced_"+advanced, func(t *testing.T) {
			resetOpenAIAdvancedSchedulerSettingCacheForTest()
			defer resetOpenAIAdvancedSchedulerSettingCacheForTest()
			f := newAdaptiveFixture(t)
			now := time.Now()
			first := upstreamCostTestAccount(1, UpstreamBillingProbeStatusOK, 0.2, now.Add(-time.Minute), time.Hour)
			second := upstreamCostTestAccount(2, UpstreamBillingProbeStatusOK, 0.2, now.Add(-time.Minute), time.Hour)
			for _, a := range []*Account{first, second} {
				a.Schedulable = true
				a.Status = StatusActive
				a.Concurrency = 2
				a.Priority = int(a.ID)
				a.GroupIDs = []int64{1}
			}
			ledger := &upstreamCostTrackingConcurrencyCache{loadMap: map[int64]*AccountLoadInfo{1: {AccountID: 1}, 2: {AccountID: 2}}}
			cfg := &config.Config{}
			cfg.Gateway.Scheduling.LoadBatchEnabled = true
			cfg.Gateway.OpenAIWS.LBTopK = 1
			cfg.Gateway.OpenAIWS.SchedulerScoreWeights.Priority = 1
			svc := &OpenAIGatewayService{
				accountRepo:        schedulerTestOpenAIAccountRepo{accounts: []Account{*first, *second}},
				cfg:                cfg,
				rateLimitService:   newOpenAIAdvancedSchedulerRateLimitService(advanced),
				concurrencyService: NewConcurrencyService(ledger),
			}
			groupID := int64(1)
			replay := func(ctx context.Context) int64 {
				sel, _, err := svc.SelectAccountWithScheduler(ctx, &groupID, "", "", "gpt-test", nil, OpenAIUpstreamTransportAny, false)
				require.NoError(t, err)
				require.NotNil(t, sel)
				require.True(t, sel.Acquired)
				sel.ReleaseFunc()
				return sel.Account.ID
			}
			baseline := replay(f.ctx)
			f.record(AdaptiveID{AccountID: baseline, Platform: PlatformOpenAI}, "overload", 1)
			runtime := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth, pending: make(map[int64]*adaptiveAttempt)}
			ctx := context.WithValue(f.ctx, adaptiveRequestKey{}, runtime)
			defer runtime.flush(ctx, true)
			alternative := replay(ctx)
			require.NotEqual(t, baseline, alternative)
			runtime.cfg.Enabled = false
			require.Equal(t, baseline, replay(ctx))
			require.Equal(t, ledger.totalAcquires(), ledger.releaseCount(1)+ledger.releaseCount(2))
			t.Logf("selections=3 success=3 baseline=%d adaptive=%d disabled=%d upstream_requests=0 TTFT/cache/cost/margin=unknown", baseline, alternative, baseline)
		})
	}
}

func TestAdaptiveReplayJointProtection(t *testing.T) {
	for _, advanced := range []bool{false, true} {
		for _, priority := range []string{SchedulingPriorityCacheFirst, SchedulingPriorityTTFTFirst} {
			for _, locked := range []bool{false, true} {
				t.Run(fmt.Sprintf("advanced=%t/%s/locked=%t", advanced, priority, locked), func(t *testing.T) {
					var residence time.Time
					if locked {
						residence = time.Now().Add(time.Hour)
					}
					svc, ctx, _, sticky := cacheGuardSelectionFixture(t, advanced, []float64{95, 25, 90, 88}, map[int64]bool{2: true}, false, residence, nil)
					crossPriorityAdvancedMode(svc, advanced, true)
					accounts := crossPriorityConfigureAccounts(t, svc, 1, 2, 3, 4)
					for i, cost := range []float64{.10, .01, .02, .10} {
						accounts[i].RateMultiplier = &cost
					}
					cfg := enabledOpenAITTFTGuardConfig(20*time.Second, 5)
					svc.SetGroupSchedulingProtectionPolicyResolver(jointPolicyResolver{priority: priority, cfg: cfg})
					coldCandidateReportTTFT(t, svc, ctx, 3, 60000, 5)
					f := newAdaptiveFixture(t)
					f.record(adaptiveIdentity(&accounts[0], "gpt-test"), "overload", 1)
					r := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth, pending: make(map[int64]*adaptiveAttempt)}
					ctx = context.WithValue(ctx, adaptiveRequestKey{}, r)
					defer r.flush(ctx, true)
					group := int64(100)
					result, _, err := svc.SelectAccountWithScheduler(ctx, &group, "", "conversation", "gpt-test", nil, OpenAIUpstreamTransportAny, false)
					require.NoError(t, err)
					require.NotNil(t, result)
					if result.ReleaseFunc != nil {
						defer result.ReleaseFunc()
					}
					require.True(t, result.Acquired)
					if locked {
						require.Equal(t, int64(1), result.Account.ID)
						require.Equal(t, int64(1), sticky.sessionBindings[svc.openAISessionCacheKey("conversation")])
					} else {
						require.Equal(t, int64(4), result.Account.ID, "cheap protected or slow accounts cannot displace the eligible same-rate candidate")
					}
				})
			}
		}
	}
}
