package service

import (
	"context"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/stretchr/testify/require"
)

func TestReleaseMidnightCatchupAndReplay(t *testing.T) {
	cut := time.Date(2026, 12, 16, 16, 0, 0, 0, time.UTC)
	oldDay, previous := activityDay(cut.Add(-time.Nanosecond))
	newDay, today := activityDay(cut)
	_, end := activityPeriod(oldDay)
	start, _ := activityPeriod(newDay)
	require.Equal(t, end, start)
	require.Equal(t, "2026-12-16", previous)
	require.Equal(t, "2026-12-17", today)
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	service := &RateDiscountService{db: db, aggregateTimezone: rateDiscountTimezone}
	columns := []string{"tiers", "version", "pending", "next", "effective", "updated", "published", "reason"}
	for _, published := range []string{previous, today} {
		mock.ExpectBegin()
		mock.ExpectQuery("FROM user_rate_discount_settings WHERE id=1 FOR UPDATE").WillReturnRows(
			sqlmock.NewRows(columns).AddRow([]byte("[]"), 12, nil, nil, "", cut, published, ""))
		mock.ExpectQuery("clock_timestamp.*Asia/Shanghai").WillReturnRows(
			sqlmock.NewRows([]string{"today", "tomorrow"}).AddRow(today, "2026-12-18"))
		if published == previous {
			mock.ExpectQuery("SELECT EXISTS.*usage_dashboard_user_backfill_state").WithArgs(today).
				WillReturnRows(sqlmock.NewRows([]string{"covered"}).AddRow(true))
			mock.ExpectExec("INSERT INTO user_rate_discount_daily_snapshots.*ON CONFLICT").WithArgs(today, "[]", int64(12)).
				WillReturnResult(sqlmock.NewResult(0, 1))
			mock.ExpectExec("DELETE FROM user_rate_discount_late_usage").WithArgs(today).WillReturnResult(sqlmock.NewResult(0, 0))
			mock.ExpectExec("UPDATE user_rate_discount_settings SET published_on").WithArgs(today, "").WillReturnResult(sqlmock.NewResult(0, 1))
		}
		mock.ExpectCommit()
		_, err := service.GetSettings(context.Background())
		require.NoError(t, err)
	}
	require.NoError(t, mock.ExpectationsWereMet())
}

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
