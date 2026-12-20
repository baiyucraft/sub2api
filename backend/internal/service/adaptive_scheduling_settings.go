package service

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
)

const SettingKeyAdaptiveScheduling = "upstream_adaptive_scheduling"

type AdaptiveSchedulingSettings struct {
	Enabled                bool `json:"enabled"`
	RouteHealth            bool `json:"route_health"`
	AccountBreaker         bool `json:"account_breaker"`
	RecentOverload         bool `json:"recent_overload"`
	LowRateFirst           bool `json:"low_rate_first"`
	AdaptiveConcurrency    bool `json:"adaptive_concurrency"`
	RouteCooldownSeconds   int  `json:"route_cooldown_seconds"`
	AccountCooldownSeconds int  `json:"account_cooldown_seconds"`
	OverloadSeconds        int  `json:"overload_seconds"`
}

func DefaultAdaptiveSchedulingSettings() AdaptiveSchedulingSettings {
	return AdaptiveSchedulingSettings{
		Enabled: true, RouteHealth: true, AccountBreaker: true, RecentOverload: true,
		RouteCooldownSeconds: 15, AccountCooldownSeconds: 60, OverloadSeconds: 60,
	}
}

// EffectiveAdaptiveSettings returns a copy. A non-nil configuration can
// deliberately have every switch turned off.
func EffectiveAdaptiveSettings(settings *UpstreamManagementSettings) AdaptiveSchedulingSettings {
	defaults := DefaultAdaptiveSchedulingSettings()
	if settings == nil || settings.AdaptiveScheduling == nil {
		return defaults
	}
	cfg := *settings.AdaptiveScheduling
	if cfg.RouteCooldownSeconds == 0 {
		cfg.RouteCooldownSeconds = defaults.RouteCooldownSeconds
	}
	if cfg.AccountCooldownSeconds == 0 {
		cfg.AccountCooldownSeconds = defaults.AccountCooldownSeconds
	}
	if cfg.OverloadSeconds == 0 {
		cfg.OverloadSeconds = defaults.OverloadSeconds
	}
	return cfg
}

func validateAdaptiveSettings(cfg AdaptiveSchedulingSettings) error {
	for _, field := range []struct {
		name    string
		seconds int
		maximum int
	}{
		{"route_cooldown_seconds", cfg.RouteCooldownSeconds, 300},
		{"account_cooldown_seconds", cfg.AccountCooldownSeconds, 900},
		{"overload_seconds", cfg.OverloadSeconds, 86400},
	} {
		if field.seconds < 1 || field.seconds > field.maximum {
			return infraerrors.BadRequest("INVALID_ADAPTIVE_SCHEDULING", fmt.Sprintf("%s must be between 1 and %d seconds", field.name, field.maximum))
		}
	}
	return nil
}

// DecodeAdaptiveSettings overlays a partial object on the last persisted
// values (or defaults for legacy rows). JSON null must not impersonate false.
func DecodeAdaptiveSettings(raw []byte, base AdaptiveSchedulingSettings) (AdaptiveSchedulingSettings, error) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil || fields == nil {
		return AdaptiveSchedulingSettings{}, infraerrors.BadRequest("INVALID_ADAPTIVE_SCHEDULING", "adaptive_scheduling must be an object")
	}
	for _, value := range fields {
		if string(value) == "null" {
			return AdaptiveSchedulingSettings{}, infraerrors.BadRequest("INVALID_ADAPTIVE_SCHEDULING", "adaptive_scheduling fields cannot be null")
		}
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&base); err != nil {
		return AdaptiveSchedulingSettings{}, infraerrors.BadRequest("INVALID_ADAPTIVE_SCHEDULING", "invalid adaptive_scheduling field or type")
	}
	return base, validateAdaptiveSettings(base)
}

type cachedAdaptiveSettings struct {
	value     AdaptiveSchedulingSettings
	expiresAt time.Time
}

func (s *SettingService) cacheAdaptiveSettings(value AdaptiveSchedulingSettings, ttl time.Duration) {
	s.adaptiveSchedulingCache.Store(&cachedAdaptiveSettings{value: value, expiresAt: time.Now().Add(ttl)})
}

// AdaptiveSettings is the scheduler read path. A failed read disables all
// switches for a short retry interval. An absent setting is a legacy install.
func (s *SettingService) AdaptiveSettings(ctx context.Context) AdaptiveSchedulingSettings {
	cfg, _ := s.loadAdaptiveSettings(ctx, true)
	return cfg
}

func (s *SettingService) loadAdaptiveSettings(ctx context.Context, cached bool) (AdaptiveSchedulingSettings, error) {
	cfg := DefaultAdaptiveSchedulingSettings()
	if s == nil || s.settingRepo == nil {
		return cfg, nil
	}
	if snapshot := s.adaptiveSchedulingCache.Load(); cached && snapshot != nil && time.Now().Before(snapshot.expiresAt) {
		return snapshot.value, nil
	}
	// The management PUT holds this same lock through commit and publication.
	s.openAITTFTGuardUpdateMu.Lock()
	defer s.openAITTFTGuardUpdateMu.Unlock()
	if snapshot := s.adaptiveSchedulingCache.Load(); cached && snapshot != nil && time.Now().Before(snapshot.expiresAt) {
		return snapshot.value, nil
	}
	readCtx, cancel := context.WithTimeout(ctx, openAITTFTGuardConfigDBTimeout)
	defer cancel()
	raw, err := s.settingRepo.GetValue(readCtx, SettingKeyAdaptiveScheduling)
	if errors.Is(err, ErrSettingNotFound) {
		err = nil
	} else if err == nil {
		cfg, err = DecodeAdaptiveSettings([]byte(raw), cfg)
	}
	if err != nil {
		if ctx.Err() == nil {
			s.cacheAdaptiveSettings(AdaptiveSchedulingSettings{}, openAITTFTGuardConfigErrorTTL)
		}
		return AdaptiveSchedulingSettings{}, fmt.Errorf("read adaptive scheduling settings: %w", err)
	}
	s.cacheAdaptiveSettings(cfg, openAITTFTGuardConfigCacheTTL)
	return cfg, nil
}

func LowRateFirstEnabled(ctx context.Context, groupID *int64, settings *SettingService) bool {
	cfg := settings.AdaptiveSettings(ctx)
	if !cfg.Enabled {
		return false
	}
	if groupID != nil && *groupID > 0 {
		policy, ok := protectionPolicyForEvaluation(ctx, *groupID)
		if !ok && settings != nil {
			if policies := settings.adaptiveGroupPolicies.Load(); policies != nil {
				policy, ok = policies.ProtectionPolicy(*groupID)
			}
		}
		if ok && policy.LowRateFirst != nil {
			return *policy.LowRateFirst
		}
	}
	return cfg.LowRateFirst
}
