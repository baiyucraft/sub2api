package service

import (
	"context"
	"time"
)

// This is a point-in-time diagnostic, not a contribution to the static score.
// An account can serve multiple models. Never project one model's health onto
// all the others when the admin did not specify a model.
type AdaptiveProjection struct {
	Source                string `json:"source"`
	Reason                string `json:"reason"`
	RouteState            string `json:"route_state"`
	AccountState          string `json:"account_state"`
	Failures              int    `json:"failures"`
	Samples               int    `json:"samples"`
	RetryAfterSeconds     int    `json:"retry_after_seconds"`
	Probe                 bool   `json:"probe"`
	RecentOverload        bool   `json:"recent_overload"`
	ConfiguredConcurrency int    `json:"configured_concurrency"`
	EffectiveConcurrency  int    `json:"effective_concurrency"`
	LowRateFirst          bool   `json:"low_rate_first"`
}

func (s *RateLimitService) AdaptiveAdminContext(ctx context.Context) context.Context {
	if s == nil || s.settingService == nil {
		return ctx
	}
	cfg := s.settingService.AdaptiveSettings(ctx)
	return WithAdaptiveConcurrency(ctx, cfg.Enabled && cfg.AdaptiveConcurrency)
}
func (s *RateLimitService) AdaptiveAccountProjections(ctx context.Context, capacity *ConcurrencyService, accounts []Account, model string) map[int64]*AdaptiveProjection {
	if s == nil || s.settingService == nil || len(accounts) == 0 {
		return nil
	}
	cfg := s.settingService.AdaptiveSettings(ctx)
	policy := adaptiveRequest{cfg: cfg, legacyPool: s.settingService.hasExplicitPoolBreaker(ctx)}
	ctx, cancel := context.WithTimeout(ctx, 250*time.Millisecond)
	defer cancel()
	ptrs := make([]*Account, len(accounts))
	ids := make([]AdaptiveID, len(accounts))
	for i := range accounts {
		a := &accounts[i]
		ptrs[i] = a
		actual := ""
		if model != "" {
			actual = adaptiveModel(a, model)
		}
		ids[i] = adaptiveIdentity(a, actual).withPolicy(policy.policy(a))
	}
	limits := capacity.AdaptiveConcurrencyBatch(WithAdaptiveConcurrency(ctx, cfg.Enabled && cfg.AdaptiveConcurrency), ptrs)
	var states map[int64]AdaptiveState
	if cfg.Enabled {
		states = capacity.adaptiveHealthStore().Read(ctx, ids)
	}
	views := make(map[int64]*AdaptiveProjection, len(ids))
	for i, id := range ids {
		a := ptrs[i]
		state, available := states[a.ID]
		v := &AdaptiveProjection{Source: "global", RouteState: "unknown", AccountState: "unknown", ConfiguredConcurrency: a.SchedulingConcurrencyTarget().Limit, EffectiveConcurrency: limits[a.ID], LowRateFirst: cfg.Enabled && cfg.LowRateFirst}
		if available {
			v.Reason, v.Failures, v.Samples = state.Reason, state.Failures, state.Samples
			v.RetryAfterSeconds, v.Probe = state.RetryAfterSeconds, state.Probe
			v.RecentOverload = cfg.RecentOverload && state.RecentOverload
			if id.Route != "" && cfg.RouteHealth {
				v.RouteState = state.RouteState
			}
			if cfg.AccountBreaker {
				v.AccountState = state.AccountState
			}
		}
		if !cfg.Enabled {
			v.Source = "disabled"
		} else if policy.legacyPool && isOpenAIAPIKeyHealthBreakerAccount(a) {
			v.Source = "legacy_pool"
			v.AccountState = "unknown"
		}
		views[id.AccountID] = v
	}
	return views
}

func (s *RateLimitService) AdaptiveGroupProjection(ctx context.Context, v *AdaptiveProjection, groupID *int64) *AdaptiveProjection {
	if s == nil || s.settingService == nil || v == nil {
		return nil
	}
	view := *v
	if groupID != nil && view.Source != "disabled" {
		view.LowRateFirst = LowRateFirstEnabled(ctx, groupID, s.settingService)
		if policies := s.settingService.adaptiveGroupPolicies.Load(); policies != nil {
			if p, ok := policies.ProtectionPolicy(*groupID); ok && p.LowRateFirst != nil && view.Source != "legacy_pool" {
				view.Source = "group"
			}
		}
	}
	return &view
}

func (s *UpstreamConfigService) AdaptiveUpstreamProjections(ctx context.Context, capacity *ConcurrencyService, configs []UpstreamConfig) map[int64]*AdaptiveProjection {
	if s == nil || s.settingService == nil || len(configs) == 0 {
		return nil
	}
	cfg := s.settingService.AdaptiveSettings(ctx)
	ptrs := make([]*Account, len(configs))
	for i := range configs {
		ptrs[i] = UpstreamConcurrencyAccount(&configs[i])
	}
	limits := capacity.AdaptiveConcurrencyBatch(WithAdaptiveConcurrency(ctx, cfg.Enabled && cfg.AdaptiveConcurrency), ptrs)
	views := make(map[int64]*AdaptiveProjection, len(configs))
	for _, a := range ptrs {
		if a == nil {
			continue
		}
		target := a.SchedulingConcurrencyTarget()
		v := &AdaptiveProjection{Source: "upstream", RouteState: "unknown", AccountState: "unknown", ConfiguredConcurrency: target.Limit, EffectiveConcurrency: limits[a.ID]}
		if !cfg.Enabled || !cfg.AdaptiveConcurrency || target.Adaptive.Ceiling <= 0 {
			v.Source = "disabled"
		}
		views[a.ID] = v
	}
	return views
}
