package service

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestRateDiscountValidationAndManualRatePrecedence(t *testing.T) {
	require.NoError(t, ValidateRateDiscountTiers(DefaultRateDiscountTiers()))
	require.Error(t, ValidateRateDiscountTiers([]RateDiscountTier{{ThresholdUSD: 500, RatePercent: 98}, {ThresholdUSD: 200, RatePercent: 99}}))
	require.Error(t, ValidateRateDiscountTiers([]RateDiscountTier{{ThresholdUSD: 200, RatePercent: 101}}))

	activityPercent := 95.0
	freeActivityPercent := 0.0
	zero := 0.0
	hundred := 100.0
	defaultPercent := 50.0
	groupPercent := 100.0
	for _, tc := range []struct {
		name       string
		pricing    UserGroupRatePricing
		wantRate   float64
		wantZero   bool
		wantSource UserGroupRateSource
	}{
		{name: "activity fallback", pricing: UserGroupRatePricing{ActivityRatePercent: &activityPercent, ActivityCoverageReady: true, ActivityConfigVersion: 4}, wantRate: .95, wantSource: UserGroupRateSourceActivity},
		{name: "zero payable activity is not manual explicit zero", pricing: UserGroupRatePricing{ActivityRatePercent: &freeActivityPercent, ActivityCoverageReady: true, ActivityConfigVersion: 4}, wantZero: false, wantSource: UserGroupRateSourceActivity},
		{name: "manual default zero", pricing: UserGroupRatePricing{DefaultRatePercent: &zero, ActivityRatePercent: &activityPercent, ActivityCoverageReady: true}, wantZero: true, wantSource: UserGroupRateSourceManualDefault},
		{name: "manual default one hundred", pricing: UserGroupRatePricing{DefaultRatePercent: &hundred, ActivityRatePercent: &activityPercent, ActivityCoverageReady: true}, wantRate: 1, wantSource: UserGroupRateSourceManualDefault},
		{name: "manual group overrides default and activity", pricing: UserGroupRatePricing{GroupRatePercent: &groupPercent, DefaultRatePercent: &defaultPercent, ActivityRatePercent: &activityPercent, ActivityCoverageReady: true}, wantRate: 1, wantSource: UserGroupRateSourceManualGroup},
		{name: "incomplete coverage skips activity", pricing: UserGroupRatePricing{ActivityRatePercent: &activityPercent}, wantRate: 1, wantSource: UserGroupRateSourceGroupDefault},
	} {
		t.Run(tc.name, func(t *testing.T) {
			resolved := ResolveUserGroupRatePricing(1, tc.pricing)
			require.Equal(t, tc.wantRate, resolved.Multiplier)
			require.Equal(t, tc.wantZero, resolved.ExplicitZero)
			require.Equal(t, tc.wantSource, resolved.Source)
			if tc.wantSource == UserGroupRateSourceActivity {
				require.Equal(t, int64(4), resolved.ActivityConfigVersion)
			}
		})
	}
}

func TestRateDiscountSpendBoundaries(t *testing.T) {
	tiers := DefaultRateDiscountTiers()
	tests := []struct{ spend, threshold, rate float64 }{
		{199.9999, 0, 0}, {200, 200, 99}, {499.9999, 200, 99}, {500, 500, 98},
		{999.9999, 500, 98}, {1000, 1000, 97}, {2000, 2000, 96}, {5000, 5000, 95},
	}
	for _, tt := range tests {
		tier, next := rateDiscountTierForSpend(tt.spend, tiers)
		if tt.rate == 0 {
			require.Nil(t, tier)
		} else {
			require.Equal(t, tt.threshold, tier.ThresholdUSD)
			require.Equal(t, tt.rate, tier.RatePercent)
		}
		if tt.spend < 5000 {
			require.NotNil(t, next)
		} else {
			require.Nil(t, next)
		}
	}
}
