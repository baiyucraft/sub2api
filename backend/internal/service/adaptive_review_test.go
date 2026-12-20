//go:build unit

package service

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

// Simulate one physical pool with only its last slot free. Both old and new
// scheduler paths must see the same occupancy, and failed acquires signal demand.
type adaptiveSlotLedger struct {
	ConcurrencyCache
	limit, used, calls, rejected, releases int
}

func (l *adaptiveSlotLedger) AcquireAccountSlot(_ context.Context, _ int64, _ int, _ string) (bool, error) {
	l.calls++
	if l.used >= l.limit {
		l.rejected++
		return false, nil
	}
	l.used++
	return true, nil
}
func (l *adaptiveSlotLedger) ReleaseAccountSlot(_ context.Context, _ int64, _ string) error {
	l.releases++
	l.used--
	return nil
}
func (l *adaptiveSlotLedger) GetAccountsLoadBatch(_ context.Context, accounts []AccountWithConcurrency) (map[int64]*AccountLoadInfo, error) {
	out := make(map[int64]*AccountLoadInfo)
	for _, a := range accounts {
		out[a.ID] = &AccountLoadInfo{AccountID: a.ID, CurrentConcurrency: l.used, AdaptiveLimit: l.limit, LoadRate: l.used * 100 / l.limit}
	}
	return out, nil
}

func TestAdaptiveSharedLastSlotReplay(t *testing.T) {
	for _, advanced := range []string{"true", "false"} {
		for _, limit := range []int{1, 4} {
			for _, low := range []bool{false, true} {
				t.Run(fmt.Sprintf("advanced=%s/limit=%d/low=%t", advanced, limit, low), func(t *testing.T) {
					resetOpenAIAdvancedSchedulerSettingCacheForTest()
					defer resetOpenAIAdvancedSchedulerSettingCacheForTest()
					f := newAdaptiveFixture(t)
					first, second := adaptiveTestAccount(1, 0.2), adaptiveTestAccount(2, 0.2)
					if low {
						second.RateMultiplier = floatPtr(0.1)
					}
					for _, a := range []*Account{first, second} {
						a.GroupIDs = []int64{1}
						a.Priority = int(a.ID)
						a.Credentials["api_key"] = fmt.Sprint(a.ID)
						a.UpstreamConcurrencyLimit = limit
						if limit > 1 {
							a.UpstreamConcurrencyLimit = 8
							a.UpstreamAdaptiveConcurrency = AdaptiveConcurrencyPolicy{Ceiling: 8, Start: limit}
						}
					}
					ledger := &adaptiveSlotLedger{used: limit - 1, limit: limit}
					cfg := &config.Config{}
					cfg.Gateway.Scheduling.LoadBatchEnabled = true
					cfg.Gateway.OpenAIWS.LBTopK = 1
					cfg.Gateway.OpenAIWS.SchedulerScoreWeights.Priority = 1
					settings := NewSettingService(&adaptiveSettingRepo{}, nil)
					f.cfg.LowRateFirst = low
					settings.cacheAdaptiveSettings(f.cfg, time.Minute)
					svc := &OpenAIGatewayService{cfg: cfg, accountRepo: schedulerTestOpenAIAccountRepo{accounts: []Account{*first, *second}}, rateLimitService: newOpenAIAdvancedSchedulerRateLimitService(advanced), concurrencyService: NewConcurrencyService(ledger)}
					if !low {
						f.record(adaptiveIdentity(first, "gpt-test"), "overload", 1)
					}
					r := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth, settings: settings}
					ctx := WithAdaptiveConcurrency(context.WithValue(f.ctx, adaptiveRequestKey{}, r), true)
					groupID := int64(1)
					result, _, err := svc.SelectAccountWithScheduler(ctx, &groupID, "", "", "gpt-test", nil, OpenAIUpstreamTransportAny, false)
					require.NoError(t, err)
					require.NotNil(t, result)
					require.True(t, result.Acquired)
					require.EqualValues(t, 2, result.Account.ID)
					require.Equal(t, 1, ledger.calls)
					require.Zero(t, ledger.rejected, "borrowing must not signal unmet demand")
					require.Equal(t, limit, ledger.used)
					require.Zero(t, ledger.releases)
					result.ReleaseFunc()
					result.ReleaseFunc()
					require.Equal(t, 1, ledger.releases)
					require.Equal(t, limit-1, ledger.used)
				})
			}
		}
	}
}

func TestAdaptiveBorrowedSlotFinalAdmission(t *testing.T) {
	for _, mode := range []string{"session", "profit", "fresh_limit", "fresh_policy", "new_policy", "different", "different_full", "stale_key", "protection"} {
		t.Run(mode, func(t *testing.T) {
			f := newAdaptiveFixture(t)
			a, b := adaptiveTestAccount(1, .2), adaptiveTestAccount(2, .1)
			for _, acc := range []*Account{a, b} {
				acc.UpstreamConcurrencyLimit = 8
				acc.UpstreamAdaptiveConcurrency = AdaptiveConcurrencyPolicy{Ceiling: 6, Start: 3}
			}
			if mode == "different" || mode == "different_full" {
				*b.UpstreamConfigID = 21
			}
			if mode == "new_policy" {
				b.UpstreamAdaptiveConcurrency.Start = 2
			}
			f.record(adaptiveIdentity(a, "m"), "overload", 1)
			ledger := &upstreamCostTrackingConcurrencyCache{}
			capacity := NewConcurrencyService(ledger)
			ctx := WithAdaptiveConcurrency(f.ctx, true)
			if mode == "protection" {
				ctx = lockAdaptiveSelection(ctx)
			}
			r := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth}
			pick := func(ctx context.Context, deny map[int64]struct{}) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
				adaptiveCapture(ctx, []Account{*a, *b})
				chosen := a
				if _, ok := deny[1]; ok {
					require.True(t, cacheGuardTentativeSelection(ctx))
					chosen = b
					ledger.rejectAcquire = mode == "different_full"
				}
				got, err := capacity.AcquireTargetSlot(ctx, chosen.SchedulingConcurrencyTarget())
				require.NoError(t, err)
				if chosen == b {
					switch mode {
					case "fresh_limit":
						b.UpstreamConcurrencyLimit--
					case "fresh_policy":
						b.UpstreamAdaptiveConcurrency.Ceiling--
					case "stale_key":
						b.Credentials["api_key"] = "rotated"
					case "profit":
						got.ReleaseFunc()
						return nil, OpenAIAccountScheduleDecision{}, ErrNoAvailableAccounts
					}
				}
				return &AccountSelectionResult{Account: chosen, Acquired: got.Acquired, ReleaseFunc: got.ReleaseFunc}, OpenAIAccountScheduleDecision{}, nil
			}
			commit := func(sel *AccountSelectionResult) error {
				if mode == "session" && sel.Account.ID == 2 {
					sel.ReleaseFunc()
					sel.ReleaseFunc = nil
					return ErrNoAvailableAccounts
				}
				return nil
			}
			result, _, err := adaptiveSelect(ctx, r, nil, "m", nil, false, pick, nil, commit)
			require.NoError(t, err)
			require.True(t, result.Acquired)
			if mode == "different" {
				require.EqualValues(t, 2, result.Account.ID)
				require.Equal(t, 1, ledger.releaseCount(20))
			} else {
				require.EqualValues(t, 1, result.Account.ID)
				require.Zero(t, ledger.releaseCount(20))
			}
			result.ReleaseFunc()
			require.Equal(t, 1, ledger.releaseCount(20))
			if mode == "different" || mode == "different_full" {
				require.Equal(t, 2, ledger.totalAcquires())
				require.Equal(t, mode == "different", ledger.releaseCount(21) == 1)
			} else {
				require.Equal(t, 1, ledger.totalAcquires())
			}
		})
	}
}

type adaptiveFeedbackLedger struct {
	ConcurrencyCache
	health            *AdaptiveHealth
	generations       []int64
	success, overload []bool
}

func (l *adaptiveFeedbackLedger) AdaptiveHealthStore() *AdaptiveHealth { return l.health }
func (l *adaptiveFeedbackLedger) ObserveAdaptiveConcurrency(_ context.Context, _ ConcurrencyTarget, gen int64, success, overload bool) (*AdaptiveState, error) {
	l.generations = append(l.generations, gen)
	l.success = append(l.success, success)
	l.overload = append(l.overload, overload)
	return nil, nil
}
func (*adaptiveFeedbackLedger) GetAdaptiveConcurrencyBatch(context.Context, []ConcurrencyTarget) (map[string]int, error) {
	return nil, nil
}

func TestAdaptiveCrossAccountFeedbackOrder(t *testing.T) {
	for _, ws := range []bool{false, true} {
		t.Run(fmt.Sprintf("ws=%t", ws), func(t *testing.T) {
			f := newAdaptiveFixture(t)
			f.cfg.AdaptiveConcurrency = true
			ledger := &adaptiveFeedbackLedger{health: f.AdaptiveHealth}
			r := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth, capacity: NewConcurrencyService(ledger)}
			ctx := WithAdaptiveConcurrency(context.WithValue(f.ctx, adaptiveRequestKey{}, r), true)
			a, b := adaptiveTestAccount(1, .2), adaptiveTestAccount(2, .2)
			for _, acc := range []*Account{a, b} {
				acc.UpstreamConcurrencyLimit = 4
				acc.UpstreamAdaptiveConcurrency = AdaptiveConcurrencyPolicy{Ceiling: 4, Start: 2}
			}
			b.Credentials["api_key"] = "second"
			id := adaptiveIdentity(a, "m")
			f.record(adaptiveIdentity(b, "m"), "failure", 2)
			send := func(a *Account, code int) {
				require.NoError(t, BeginUpstreamCacheGuardSend(ctx, a, "m", "openai"))
				var err error
				if code != 200 {
					err = &UpstreamFailoverError{StatusCode: code}
				}
				if code == 502 {
					// Another admission to this shared pool must not retag
					// a delayed response that is already in flight.
					RecordAdaptiveConcurrencyAdmission(ctx, a.SchedulingConcurrencyTarget(), 99)
				}
				if ws {
					markAdaptiveWSWritten(ctx, a.ID)
					FinishAdaptiveWSTurn(ctx, a, "m", &OpenAIForwardResult{}, err)
				} else {
					req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/", nil)
					RecordAdaptiveHTTP(req, a.ID, &http.Response{StatusCode: code})
					FinishAdaptiveAttempt(ctx, a, &OpenAIForwardResult{}, err)
				}
			}
			RecordAdaptiveConcurrencyAdmission(ctx, a.SchedulingConcurrencyTarget(), 7)
			send(a, 503)
			RecordAdaptiveConcurrencyAdmission(ctx, a.SchedulingConcurrencyTarget(), 8)
			send(a, 502)
			require.Empty(t, ledger.generations)
			require.False(t, f.read(id).RecentOverload)
			RecordAdaptiveConcurrencyAdmission(ctx, b.SchedulingConcurrencyTarget(), 9)
			PrepareOpenAIUpstreamCacheGuardSend(ctx, b, "m", "openai")
			require.Equal(t, []int64{8}, ledger.generations, "A must settle before B starts a long stream")
			require.Equal(t, "open", f.read(id).RouteState, "the third failure precedes B's success")
			send(b, 200)
			if ws {
				RecordAdaptiveConcurrencyAdmission(ctx, b.SchedulingConcurrencyTarget(), 10)
				send(b, 200)
			}
			r.flush(ctx, true)
			r.flush(ctx, true)
			want := []int64{8, 9}
			if ws {
				want = append(want, 10)
			}
			require.Equal(t, want, ledger.generations)
			require.False(t, ledger.success[0])
			require.True(t, ledger.success[1])
			require.Equal(t, 3, f.read(id).Failures)
			require.False(t, f.read(id).RecentOverload)
		})
	}
}

func TestAdaptiveSwitchSettlesProbeAndIgnoresLocalCancellation(t *testing.T) {
	f := newAdaptiveFixture(t)
	a, b := adaptiveTestAccount(1, .2), adaptiveTestAccount(2, .2)
	b.Credentials["base_url"] = "https://other.invalid"
	id := adaptiveIdentity(a, "m")
	f.record(id, "shared_overload", 3)
	f.advance(16)
	r := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth}
	ctx, cancel := context.WithCancel(context.WithValue(f.ctx, adaptiveRequestKey{}, r))
	defer cancel()
	require.True(t, r.reserve(ctx, a, id))
	r.register(ctx, a, "m")
	markAdaptiveWSWritten(ctx, a.ID)
	FinishAdaptiveWSTurn(ctx, a, "m", nil, &UpstreamFailoverError{StatusCode: 503})
	require.True(t, f.read(id).Probe)
	r.register(ctx, b, "m")
	state := f.read(id)
	require.False(t, state.Probe)
	require.Equal(t, "open", state.RouteState)
	require.Equal(t, 30, state.RetryAfterSeconds)
	markAdaptiveWSWritten(ctx, b.ID)
	cancel()
	FinishAdaptiveWSTurn(ctx, b, "m", nil, context.Canceled)
	r.flush(ctx, true)
	require.Zero(t, f.read(adaptiveIdentity(b, "m")).Samples)
}

func TestAdaptiveClaudeFallbackGroupAndModel(t *testing.T) {
	for _, guard := range []bool{false, true} {
		for _, tc := range []struct {
			name             string
			low, star, route bool
			want             int64
		}{
			{"fallback_on", true, false, false, 2},
			{"fallback_off", false, false, false, 1},
			{"fallback_star", true, true, false, 1},
			{"mapped_model_open", false, false, true, 2},
		} {
			t.Run(fmt.Sprintf("guard=%t/%s", guard, tc.name), func(t *testing.T) {
				f := newAdaptiveFixture(t)
				source, dest := int64(99), int64(100)
				sourceGroup := &Group{ID: source, Platform: PlatformComposite, ClaudeCodeOnly: true, FallbackGroupID: &dest}
				destGroup := &Group{ID: dest, Platform: PlatformAnthropic, Hydrated: true, Status: StatusActive}
				a, b := adaptiveTestAccount(1, .6), adaptiveTestAccount(2, .2)
				*b.UpstreamConfigID = 21
				for _, acc := range []*Account{a, b} {
					acc.Platform = PlatformAnthropic
					acc.Priority = int(acc.ID)
					acc.AccountGroups = []AccountGroup{{AccountID: acc.ID, GroupID: dest}, {AccountID: acc.ID, GroupID: source}}
					acc.UpstreamConcurrencyLimit = 2
					acc.Credentials["model_mapping"] = map[string]any{"claude-sonnet-4-5": "mapped-final"}
				}
				a.AccountGroups[0].SchedulerPreferred = tc.star
				a.AccountGroups[1].SchedulerPreferred = tc.low && !tc.star
				groupRepo := &r5MultiGroupRepo{byID: map[int64]*Group{source: sourceGroup, dest: destGroup}}
				accountRepo := &r5FallbackAccountRepo{genericPoolTestAccountRepo{accounts: []Account{*a, *b}}}
				cfg := &config.Config{}
				cfg.Gateway.Scheduling.LoadBatchEnabled = true
				svc := &GatewayService{cfg: cfg, groupRepo: groupRepo, accountRepo: accountRepo, concurrencyService: NewConcurrencyService(&upstreamCostTrackingConcurrencyCache{})}
				settings := NewSettingService(&adaptiveSettingRepo{}, nil)
				settings.cacheAdaptiveSettings(f.cfg, time.Minute)
				other := !tc.low
				settings.adaptiveGroupPolicies.Store(&GroupSchedulingProtectionPolicyService{loadedAt: time.Now(), snapshot: map[int64]GroupSchedulingProtectionResolvedPolicy{
					source: {GroupID: source, LowRateFirst: &other}, dest: {GroupID: dest, LowRateFirst: &tc.low},
				}})
				ctx := f.ctx
				if guard {
					var runner *UpstreamCacheGuardRunner
					_, ctx, runner, _ = cacheGuardSelectionFixture(t, false, []float64{90, 90}, nil, false, time.Time{}, nil)
					reader := newProtectionPlatformScopeResolver()
					reader.selected[PlatformAnthropic] = true
					reader.groups[dest] = PlatformAnthropic
					runner.SetProtectionPolicyResolver(reader)
				}
				ctx = WithCompositeRouteDecision(ctx, CompositeRouteDecision{Matched: true, GroupID: source, TargetPlatform: PlatformOpenAI, UpstreamModel: "wrong"})
				ctx = WithChannelRoutingModel(ctx, &dest, "alias", ChannelMappingResult{Mapped: true, MappedModel: "claude-sonnet-4-5"})
				if tc.route {
					f.cfg.RecentOverload = false
					require.Equal(t, "mapped-final", adaptiveModel(a, "claude-sonnet-4-5"))
					f.record(adaptiveIdentity(a, "mapped-final"), "shared_overload", 3)
				}
				r := &adaptiveRequest{cfg: f.cfg, settings: settings, health: f.AdaptiveHealth}
				ctx = context.WithValue(ctx, adaptiveRequestKey{}, r)
				result, err := svc.SelectAccountWithLoadAwareness(ctx, &source, "conversation", "alias", nil, "", 0)
				require.NoError(t, err)
				require.NotNil(t, result)
				require.True(t, result.Acquired)
				defer result.ReleaseFunc()
				require.Equal(t, tc.want, result.Account.ID)
				require.NotNil(t, result.EffectiveGroup)
				require.Equal(t, dest, result.EffectiveGroup.ID)
				require.Equal(t, guard, result.cacheGuardProtectedSelection)
			})
		}
	}
}

func TestAdaptiveHealthDisabledDomainDoesNotBlockProbe(t *testing.T) {
	for _, skipAccount := range []bool{false, true} {
		t.Run(fmt.Sprintf("skipAccount=%t", skipAccount), func(t *testing.T) {
			f := newAdaptiveFixture(t)
			id := AdaptiveID{AccountID: 1, Platform: "p", Route: "r", Key: "a"}
			independent := id
			independent.Route = ""
			f.record(independent, "failure", 20)
			peer := id
			peer.AccountID, peer.Key = 2, "b"
			f.record(peer, "shared_overload", 3)
			on, off := f.cfg, f.cfg
			on.RecentOverload, off.RecentOverload = false, false
			on.AccountBreaker, on.RouteHealth = !skipAccount, skipAccount
			off.AccountBreaker, off.RouteHealth = skipAccount, !skipAccount
			active, other := id.withPolicy(on), id.withPolicy(off)
			f.advance(15)
			if skipAccount {
				token := f.Claim(f.ctx, active)
				require.NotEmpty(t, token, "account cooling down cannot block route")
				f.Observe(f.ctx, active, token, "cancel", on)
			}
			f.advance(45)
			otherToken := f.Claim(f.ctx, other)
			require.NotEmpty(t, otherToken)
			state := f.read(active)
			require.False(t, state.Probe)
			require.Zero(t, state.RetryAfterSeconds)
			require.False(t, state.RecentOverload)
			require.True(t, adaptiveNeedsProbe(state, on))
			if skipAccount {
				require.Equal(t, "route_half_open", state.Reason)
				require.Equal(t, 3, state.Samples)
			} else {
				require.Equal(t, "account_half_open", state.Reason)
				require.Equal(t, 20, state.Samples)
			}
			token := f.Claim(f.ctx, active)
			require.NotEmpty(t, token)
			require.Empty(t, f.Claim(f.ctx, active))
			require.True(t, f.Renew(f.ctx, active, token))
			require.True(t, adaptiveBlocked(f.read(active), on))
			event := f.Observe(f.ctx, active, token, "success", on)
			require.NotNil(t, event)
			require.False(t, event.Probe)
			require.Zero(t, event.Samples)
			require.True(t, f.read(other).Probe, "the disabled domain keeps its own lease")
			require.True(t, f.Renew(f.ctx, other, otherToken))
			f.Observe(f.ctx, other, otherToken, "cancel", off)
			require.False(t, f.read(other).Probe)
		})
	}
}

func TestAdaptiveDisabledDomainAlternativesAndLegacyProjection(t *testing.T) {
	f := newAdaptiveFixture(t)
	a, b := adaptiveTestAccount(1, .5), adaptiveTestAccount(2, .2)
	b.Credentials["pool_mode"] = true
	config := f.cfg
	config.RecentOverload = false
	for _, legacy := range []bool{true, false} {
		config.AccountBreaker = legacy
		r := &adaptiveRequest{cfg: config, legacyPool: legacy}
		states := map[int64]AdaptiveState{1: {}, 2: {AccountState: "half_open", Probe: true}}
		canSwitch := func() bool {
			_, allowed := adaptiveAlternatives(r, openAIAdvancedSchedulerRuntimeSettings{}, nil, "m", a, []Account{*a, *b}, states, nil, true, false)
			return len(allowed) == 1
		}
		require.True(t, canSwitch())
		states[2] = AdaptiveState{RouteState: "half_open"}
		require.False(t, canSwitch())
		r.cfg.RouteHealth = false
		require.True(t, canSwitch())
		r.cfg.RecentOverload = true
		states[2] = AdaptiveState{RecentOverload: true}
		require.False(t, canSwitch())
	}
	id := adaptiveIdentity(b, "m")
	f.record(id, "failure", 20)
	f.advance(60)
	token := f.Claim(f.ctx, id)
	require.NotEmpty(t, token)
	defer f.Observe(f.ctx, id, token, "cancel", f.cfg)
	settings := NewSettingService(&adaptiveSettingRepo{}, nil)
	config.AccountBreaker = true
	settings.cacheAdaptiveSettings(config, time.Minute)
	settings.openAIAPIKeyHealthBreakerCache.Store(&cachedOpenAIAPIKeyHealthBreakerSettings{explicit: true, expiresAt: time.Now().Add(time.Minute)})
	svc := &RateLimitService{settingService: settings}
	capacity := NewConcurrencyService(&adaptiveFeedbackLedger{health: f.AdaptiveHealth})
	view := svc.AdaptiveAccountProjections(f.ctx, capacity, []Account{*b}, "")[b.ID]
	require.Equal(t, "legacy_pool", view.Source)
	require.Equal(t, "unknown", view.AccountState)
	require.Empty(t, view.Reason)
	require.False(t, view.Probe)
	require.Zero(t, view.RetryAfterSeconds)
	require.Zero(t, view.Samples)
	require.Zero(t, view.Failures)
	group := int64(1)
	low := true
	settings.adaptiveGroupPolicies.Store(&GroupSchedulingProtectionPolicyService{loadedAt: time.Now(), snapshot: map[int64]GroupSchedulingProtectionResolvedPolicy{group: {GroupID: group, LowRateFirst: &low}}})
	groupView := svc.AdaptiveGroupProjection(f.ctx, view, &group)
	require.True(t, groupView.LowRateFirst)
	require.Equal(t, "legacy_pool", groupView.Source)
}

type adaptiveRateSettingsRepo struct {
	openAIAdvancedSchedulerSettingRepoStub
}

func (r *adaptiveRateSettingsRepo) SetMultiple(_ context.Context, values map[string]string) error {
	for k, v := range values {
		r.values[k] = v
	}
	return nil
}
func (r *adaptiveRateSettingsRepo) GetAll(_ context.Context) (map[string]string, error) {
	return r.values, nil
}

func TestAdaptiveOAuthSchedulingRateSaveAndColdRead(t *testing.T) {
	const key = SettingKeyOpenAIOAuthSchedulingRateMultiplier
	for _, tc := range []struct {
		name, previous string
		omitted        bool
		input          *float64
		want           float64
		source         string
	}{
		{"missing", "", true, floatPtr(1), 1, "oauth_default"},
		{"omitted", "0.73", true, nil, .73, "oauth_setting"},
		{"clear", "0.73", false, nil, .3, "account"},
		{"zero", "0.73", false, floatPtr(0), 0, "oauth_setting"},
		{"explicit one", "", false, floatPtr(1), 1, "oauth_setting"},
		{"override", "1", false, floatPtr(.4), .4, "oauth_setting"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			resetOpenAIAdvancedSchedulerSettingCacheForTest()
			defer resetOpenAIAdvancedSchedulerSettingCacheForTest()
			ctx := context.Background()
			repo := &adaptiveRateSettingsRepo{openAIAdvancedSchedulerSettingRepoStub{values: map[string]string{}}}
			if tc.previous != "" {
				repo.values[key] = tc.previous
			}
			settings := NewSettingService(repo, &config.Config{})
			svc := &RateLimitService{settingService: settings}
			gateway := &OpenAIGatewayService{rateLimitService: svc}
			oauth := upstreamCostTestOAuthAccount(1)
			oauth.RateMultiplier = floatPtr(.3)
			_ = gateway.openAIAdvancedSchedulerRuntimeSettings(ctx)
			omitted := OmittedSettingKeys{}
			if tc.omitted {
				omitted[key] = struct{}{}
			}
			require.NoError(t, settings.UpdateSettingsOmitting(ctx, &SystemSettings{OpenAIOAuthSchedulingRateMultiplier: tc.input}, omitted))
			if tc.name == "missing" {
				require.NotContains(t, repo.values, key)
			}
			for _, cold := range []bool{false, true} {
				if cold {
					resetOpenAIAdvancedSchedulerSettingCacheForTest()
				}
				rates := gateway.openAIAdvancedSchedulerRuntimeSettings(ctx)
				rate, known := rates.adaptiveRate(oauth)
				require.Equal(t, tc.source != "oauth_default", known)
				if known {
					require.Equal(t, tc.want, rate)
				}
				scores := svc.BuildOpenAIAccountSchedulerScoreSnapshot(ctx, []*Account{oauth}, nil)
				factor := schedulerScoreSnapshotFactor(t, scores[1], "upstream_multiplier")
				require.Equal(t, tc.source, factor.RateSource)
				require.Equal(t, tc.want, factor.Raw)
				require.Equal(t, tc.source == "oauth_default", factor.Reason == "billing_rate_fallback")
				require.Equal(t, .3, oauth.BillingRateMultiplier())
			}
		})
	}
}
