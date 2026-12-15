package service

import (
	"context"
	"errors"
	"log/slog"
	"math"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
)

// BillingRateSnapshot freezes the base multiplier for an admitted billing
// identity. Peak pricing continues to use the request or turn pricing time.
type BillingRateSnapshot struct {
	UserID            int64               `json:"user_id"`
	GroupID           int64               `json:"group_id"`
	Multiplier        float64             `json:"multiplier"`
	ExplicitZero      bool                `json:"explicit_zero"`
	RateSource        UserGroupRateSource `json:"rate_source"`
	RateConfigVersion int64               `json:"rate_config_version,omitempty"`
}

type billingRateSnapshotKey struct{}

func WithBillingRateSnapshot(ctx context.Context, rate BillingRateSnapshot) context.Context {
	return context.WithValue(ctx, billingRateSnapshotKey{}, rate)
}

func BillingRateSnapshotFromContext(ctx context.Context) (BillingRateSnapshot, bool) {
	if ctx == nil {
		return BillingRateSnapshot{}, false
	}
	rate, ok := ctx.Value(billingRateSnapshotKey{}).(BillingRateSnapshot)
	return rate, ok
}

func (r BillingRateSnapshot) Matches(userID, groupID int64) bool {
	return r.UserID == userID && r.GroupID == groupID &&
		r.Multiplier >= 0 && !math.IsNaN(r.Multiplier) && !math.IsInf(r.Multiplier, 0) &&
		(!r.ExplicitZero || r.Multiplier == 0)
}

// ResolveBillingRate confirms a new billing identity before forwarding.
func (s *BillingCacheService) ResolveBillingRate(ctx context.Context, user *User, apiKey *APIKey, group *Group) (BillingRateSnapshot, error) {
	if billing, ok := ChannelCustomizationBillingSnapshotFromContext(ctx); ok {
		apiKey = billing.APIKey
		group = apiKey.Group
	}
	rate := BillingRateSnapshot{Multiplier: 1}
	rate.RateSource = UserGroupRateSourceGroupDefault
	if s.cfg != nil {
		rate.Multiplier = s.cfg.Default.RateMultiplier
	}
	if user != nil {
		rate.UserID = user.ID
	}
	if !billingGroupMatchesKey(apiKey, group) {
		return BillingRateSnapshot{}, ErrBillingServiceUnavailable.WithCause(errors.New("billing group identity is unresolved"))
	}
	if group == nil {
		return rate, nil
	}
	rate.GroupID = group.ID
	rate.Multiplier = group.RateMultiplier
	if s.userGroupRateRepo == nil && (s.userGroupRateResolver == nil || s.userGroupRateResolver.repo == nil) {
		// Standalone gateways without a user-rate repository have no overrides.
		// Production supplies the repository through Wire.
		return rate, nil
	}
	if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple && !simpleModeKeyRateLimitBillingEnabled(s.cfg, apiKey) {
		// Simple mode without monetary windows only records usage.
		resolved := s.userGroupRateResolver.ResolveWithProvenance(ctx, rate.UserID, rate.GroupID, rate.Multiplier)
		rate.Multiplier, rate.ExplicitZero, rate.RateSource, rate.RateConfigVersion = resolved.Multiplier, resolved.ExplicitZero, resolved.Source, resolved.ActivityConfigVersion
		return rate, nil
	}
	start := time.Now()
	resolved, err := s.userGroupRateResolver.ResolveStrictDetailed(ctx, rate.UserID, rate.GroupID, rate.Multiplier)
	requestID, _ := ctx.Value(ctxkey.RequestID).(string)
	if err != nil {
		slog.Warn("billing.rate_resolution_failed", "request_id", requestID, "user_id", rate.UserID,
			"group_id", rate.GroupID, "elapsed_ms", time.Since(start).Milliseconds(), "error", err)
		return BillingRateSnapshot{}, ErrBillingServiceUnavailable.WithCause(err)
	}
	slog.Debug("billing.rate_resolved", "request_id", requestID, "user_id", rate.UserID,
		"group_id", rate.GroupID, "elapsed_ms", time.Since(start).Milliseconds())
	rate.Multiplier, rate.ExplicitZero, rate.RateSource, rate.RateConfigVersion = resolved.Multiplier, resolved.ExplicitZero, resolved.Source, resolved.ActivityConfigVersion
	if !rate.Matches(rate.UserID, rate.GroupID) {
		return BillingRateSnapshot{}, ErrBillingServiceUnavailable.WithCause(errors.New("invalid billing rate"))
	}
	return rate, nil
}

func billingGroupMatchesKey(apiKey *APIKey, group *Group) bool {
	if apiKey == nil {
		return true
	}
	if apiKey.GroupID == nil {
		return group == nil
	}
	return group != nil && group.ID == *apiKey.GroupID
}

func profitControlBillingRate(ctx context.Context, group *Group, pricingAt time.Time, resolve func(context.Context, int64, int64, float64) (float64, bool)) (float64, bool) {
	if billing, ok := ChannelCustomizationBillingSnapshotFromContext(ctx); ok {
		group = billing.APIKey.Group
	}
	userID, _ := ctx.Value(ctxkey.UserID).(int64)
	if group == nil {
		if rate, ok := BillingRateSnapshotFromContext(ctx); ok && rate.Matches(userID, 0) {
			return rate.Multiplier, rate.ExplicitZero
		}
		return 1, false
	}
	multiplier, zero := group.RateMultiplier, false
	if userID > 0 {
		multiplier, zero = resolve(ctx, userID, group.ID, multiplier)
	}
	return multiplier * group.PeakMultiplierAt(pricingAt), zero
}

func (s *BillingCacheService) requiresBillingRateSnapshot(apiKey *APIKey) bool {
	return s != nil && s.userGroupRateRepo != nil &&
		(s.cfg == nil || s.cfg.RunMode != config.RunModeSimple || simpleModeKeyRateLimitBillingEnabled(s.cfg, apiKey))
}

func (s *BillingCacheService) validateSettlementRate(ctx context.Context, user *User, apiKey *APIKey, upstreamRequestID string) error {
	var userID, groupID int64
	if user != nil {
		userID = user.ID
	}
	if apiKey != nil && apiKey.GroupID != nil {
		groupID = *apiKey.GroupID
	}
	rate, present := BillingRateSnapshotFromContext(ctx)
	if present && rate.Matches(userID, groupID) &&
		(groupID == 0 || (apiKey.Group != nil && apiKey.Group.ID == groupID)) {
		return nil
	}
	if !present && (groupID == 0 || !s.requiresBillingRateSnapshot(apiKey)) {
		return nil
	}
	err := errors.New("billing rate snapshot missing or mismatched")
	slog.Error("billing.rate_snapshot_invalid", "request_id", resolveUsageBillingRequestID(ctx, upstreamRequestID),
		"user_id", userID, "group_id", groupID, "snapshot_present", present, "error", err)
	return err
}
