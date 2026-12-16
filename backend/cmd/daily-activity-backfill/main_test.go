package main

import (
	"context"
	"database/sql"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
	"github.com/stretchr/testify/require"
)

func TestSpendDrawBackfillPostgres(t *testing.T) {
	dsn := os.Getenv("ACTIVITY_COST_TEST_DSN")
	if dsn == "" {
		t.Skip("ACTIVITY_COST_TEST_DSN is required for isolated PostgreSQL validation")
	}
	parsed, err := url.Parse(dsn)
	require.True(t, err == nil && strings.HasPrefix(parsed.Path, "/codex_activity_cost_"))
	db, err := sql.Open("postgres", dsn)
	require.NoError(t, err)
	defer db.Close()
	db.SetMaxOpenConns(1)
	var database string
	require.NoError(t, db.QueryRow(`SELECT current_database()`).Scan(&database))
	require.True(t, strings.HasPrefix(database, "codex_activity_cost_"))
	previous := timezone.Name()
	require.NoError(t, timezone.Init("Asia/Shanghai"))
	t.Cleanup(func() { require.NoError(t, timezone.Init(previous)) })
	_, err = db.Exec(`
SET search_path TO pg_temp;
SET TIME ZONE 'UTC';
CREATE TEMP TABLE settings(key text, value text, updated_at timestamptz DEFAULT '2026-09-01');
CREATE TEMP TABLE payment_orders(id bigint, user_id bigint, amount numeric, order_type text, status text, paid_at timestamptz, recharge_code text);
CREATE TEMP TABLE redeem_codes(id bigint, used_by bigint, type text, status text, value numeric, used_at timestamptz, code text);
CREATE TEMP TABLE activity_recharge_events(id bigint, user_id bigint, amount numeric, occurred_at timestamptz, source_type text);
CREATE TEMP TABLE user_affiliates(user_id bigint, inviter_id bigint);
CREATE TEMP TABLE activity_invitation_milestones(id bigint, inviter_id bigint, invitee_id bigint);
CREATE TEMP TABLE activity_reward_records(user_id bigint, activity_type text, period_date date, status text);
CREATE TEMP TABLE activity_draw_credits(user_id bigint, activity_type text, credit_index bigint, source text, UNIQUE(user_id,activity_type,credit_index));
CREATE TEMP TABLE usage_logs(user_id bigint, created_at timestamptz, actual_cost numeric);
CREATE TEMP TABLE usage_dashboard_user_daily(user_id bigint, bucket_date date, user_spend numeric);
CREATE TEMP TABLE usage_dashboard_user_hourly(user_id bigint, bucket_start timestamptz, user_spend numeric);
INSERT INTO settings(key,value) VALUES ('daily_activity_config','{"enabled":true,"daily_gift_threshold":10,"recharge_draw_threshold":50,"consumption_draw_threshold":50,"invite_qualification_amount":10,"invite_draw_required_count":5}'),
('daily_activity_started_at',EXTRACT(EPOCH FROM TIMESTAMPTZ '2026-09-04 00:15:47.123456+08')::text);
INSERT INTO activity_draw_credits VALUES (7,'spend_draw',0,'threshold');
INSERT INTO usage_logs VALUES (7,'2026-09-04 00:15:47.123455+08',500),(7,'2026-09-04 00:15:47.123456+08',50),
(7,'2026-09-05 23:59+08',60),(7,'2026-09-05 23:59+08',-30),(7,'2026-09-06 00:00+08',500);
INSERT INTO usage_dashboard_user_daily VALUES (7,'2026-09-04',500),(7,'2026-09-05',20),(8,'2026-09-05',100),(8,'2026-09-06',500);
INSERT INTO usage_dashboard_user_hourly VALUES (8,'2026-09-04 00:00+08',500),(8,'2026-09-04 01:00+08',120);`)
	require.NoError(t, err)
	ctx := context.Background()
	target := time.Date(2026, 9, 5, 0, 0, 0, 0, timezone.Location())
	built, rows, _, err := buildPlan(ctx, db, target)
	require.NoError(t, err)
	require.Len(t, rows, 2)
	require.Equal(t, int64(2), rows[0].spendEntitled)
	require.Equal(t, int64(4), rows[1].spendEntitled)
	require.Equal(t, 160.0, built.ConsumptionAmountTotal)
	require.Equal(t, int64(3), built.ConsumptionEarnedDraws)
	require.Equal(t, int64(5), built.ConsumptionToGrant)
	result, err := applyPlan(ctx, db, target, built.PlanSHA256)
	require.NoError(t, err)
	require.Equal(t, int64(5), result.ConsumptionGranted)
	require.Zero(t, result.PostcheckToGrant)
	_, err = applyPlan(ctx, db, target, built.PlanSHA256)
	require.ErrorContains(t, err, "checksum mismatch")
	repeated, err := applyPlan(ctx, db, target, result.PostcheckPlanSHA256)
	require.NoError(t, err)
	require.Zero(t, repeated.ConsumptionGranted)
}

func TestMissingCreditsNeverNegative(t *testing.T) {
	require.Equal(t, int64(3), missing(5, 2))
	require.Zero(t, missing(2, 5))
}

func TestCreditStateAnomaliesDetectsGaps(t *testing.T) {
	require.Zero(t, creditStateAnomalies(creditState{issued: 2, next: 2, min: nullableInt64Value(0)}))
	require.Equal(t, int64(1), creditStateAnomalies(creditState{issued: 2, next: 3, min: nullableInt64Value(0)}))
	require.Equal(t, int64(1), creditStateAnomalies(creditState{issued: 2, next: 2}))
}

func TestChecksumPlanChangesForGiftAndCreditState(t *testing.T) {
	base := plan{Mode: "dry-run", TargetDate: "2026-09-03", PlanSHA256: "ignored"}
	row := entitlementRow{userID: 7, recharge: creditState{issued: 1, next: 1, min: nullableInt64Value(0)}}
	first := checksumPlan(base, []entitlementRow{row}, nil)
	row.giftClaimed = true
	second := checksumPlan(base, []entitlementRow{row}, nil)
	require.NotEqual(t, first, second)
	row.giftClaimed = false
	row.recharge.min = nullableInt64Value(1)
	require.NotEqual(t, first, checksumPlan(base, []entitlementRow{row}, nil))
}

func TestSummarizeSeparatesTargetDayFromCumulativeEntitlement(t *testing.T) {
	target := time.Date(2026, time.September, 3, 0, 0, 0, 0, time.FixedZone("CST", 8*60*60))
	cfg := activityConfig{DailyGiftThreshold: 10, RechargeDrawThreshold: 50, ConsumptionDrawThreshold: 50, InviteQualificationAmount: 10, InviteDrawRequiredCount: 5}
	rows := []entitlementRow{{
		userID:               7,
		targetRechargeAmount: 100,
		targetRechargeEarned: 2,
		rechargeEntitled:     4,
		recharge:             creditState{issued: 3, next: 3, min: nullableInt64Value(0)},
	}}
	result := summarize(target, target.Add(-24*time.Hour), target.Add(-time.Hour), "cfg", cfg, rows, nil)
	require.Equal(t, int64(2), result.RechargeEarnedDraws)
	require.Equal(t, int64(4), result.RechargeEntitledThroughTarget)
	require.Equal(t, int64(1), result.RechargeToGrant)
	require.Equal(t, int64(1), result.DailyGiftQualifiedUsers)
}

func nullableInt64Value(value int64) (result sql.NullInt64) {
	result.Int64 = value
	result.Valid = true
	return result
}
