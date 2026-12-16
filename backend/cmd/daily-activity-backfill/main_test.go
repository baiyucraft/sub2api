package main

import (
	"context"
	"database/sql"
	"fmt"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
	"github.com/Wei-Shaw/sub2api/internal/repository"
	"github.com/Wei-Shaw/sub2api/migrations"
	"github.com/stretchr/testify/require"
)

func spendDrawBackfillDB(t *testing.T) *sql.DB {
	t.Helper()
	dsn := os.Getenv("ACTIVITY_COST_TEST_DSN")
	if dsn == "" {
		t.Skip("ACTIVITY_COST_TEST_DSN is required for isolated PostgreSQL validation")
	}
	parsed, err := url.Parse(dsn)
	require.True(t, err == nil && strings.HasPrefix(parsed.Path, "/codex_activity_cost_"))
	db, err := sql.Open("postgres", dsn)
	require.NoError(t, err)
	t.Cleanup(func() { _ = db.Close() })
	db.SetMaxOpenConns(1)
	var database string
	require.NoError(t, db.QueryRow(`SELECT current_database()`).Scan(&database))
	require.True(t, strings.HasPrefix(database, "codex_activity_cost_"))
	previous := timezone.Name()
	require.NoError(t, timezone.Init("Asia/Shanghai"))
	t.Cleanup(func() { require.NoError(t, timezone.Init(previous)) })
	return db
}

func TestSpendDrawBackfillPostgres(t *testing.T) {
	db := spendDrawBackfillDB(t)
	_, err := db.Exec(`
SET search_path TO pg_temp;
SET TIME ZONE 'UTC';
CREATE TEMP TABLE settings(key text, value text, updated_at timestamptz DEFAULT '2026-09-01');
CREATE TEMP TABLE payment_orders(id bigint, user_id bigint, amount numeric, order_type text, status text, paid_at timestamptz, recharge_code text);
CREATE TEMP TABLE redeem_codes(id bigint, used_by bigint, type text, status text, value numeric, used_at timestamptz, code text);
CREATE TEMP TABLE activity_recharge_events(id bigint, user_id bigint, amount numeric, occurred_at timestamptz, source_type text);
CREATE TEMP TABLE user_affiliates(user_id bigint, inviter_id bigint);
CREATE TEMP TABLE activity_invitation_milestones(id bigint, inviter_id bigint, invitee_id bigint);
CREATE TEMP TABLE activity_reward_records(user_id bigint, activity_type text, period_date date, status text);
CREATE TEMP TABLE activity_draw_credits(user_id bigint, activity_type text, credit_index bigint, source varchar(64), created_at timestamptz DEFAULT NOW(), UNIQUE(user_id,activity_type,credit_index));
CREATE TEMP TABLE activity_spend_floors(user_id bigint, activity_date date, covered_from timestamptz, amount numeric, PRIMARY KEY(user_id,activity_date,covered_from));
CREATE TEMP TABLE usage_logs(user_id bigint, created_at timestamptz, actual_cost numeric);
CREATE TEMP TABLE usage_dashboard_user_daily(user_id bigint, bucket_date date, user_spend numeric);
CREATE TEMP TABLE usage_dashboard_user_hourly(user_id bigint, bucket_start timestamptz, user_spend numeric);
CREATE TEMP TABLE usage_dashboard_user_backfill_state(id smallint, status text, coverage_start timestamptz, coverage_end timestamptz);
CREATE TEMP TABLE user_rate_discount_late_usage(user_id bigint, bucket_date date, spend_usd numeric);
INSERT INTO settings(key,value) VALUES ('daily_activity_config','{"enabled":true,"daily_gift_threshold":10,"recharge_draw_threshold":50,"consumption_draw_threshold":50,"invite_qualification_amount":10,"invite_draw_required_count":5}'),
('daily_activity_started_at',EXTRACT(EPOCH FROM TIMESTAMPTZ '2026-09-04 00:15:47.123456+08')::text);
INSERT INTO activity_draw_credits(user_id,activity_type,credit_index,source) VALUES (7,'spend_draw',0,'threshold');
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
	require.Equal(t, int64(1), built.ConsumptionFloorUsersToUpdate)
	var count int64
	require.NoError(t, db.QueryRow(`SELECT COUNT(*) FROM activity_spend_floors`).Scan(&count))
	require.Zero(t, count)
	_, err = db.Exec(`UPDATE usage_logs SET actual_cost=50.0000000001 WHERE actual_cost=50`)
	require.NoError(t, err)
	_, err = applyPlan(ctx, db, target, built.PlanSHA256)
	require.ErrorContains(t, err, "checksum mismatch")
	built, _, _, err = buildPlan(ctx, db, target)
	require.NoError(t, err)
	result, err := applyPlan(ctx, db, target, built.PlanSHA256)
	require.NoError(t, err)
	require.Equal(t, int64(5), result.ConsumptionGranted)
	require.Zero(t, result.PostcheckToGrant)
	require.NoError(t, db.QueryRow(`SELECT COUNT(*) FROM activity_spend_floors WHERE user_id=7 AND
(activity_date='2026-09-04' AND amount=50.0000000001 AND covered_from='2026-09-04 00:15:47.123456+08'
 OR activity_date='2026-09-05' AND amount=60 AND covered_from='2026-09-05 00:00+08')`).Scan(&count))
	require.Equal(t, int64(2), count)
	require.NoError(t, db.QueryRow(`SELECT COUNT(*) FROM activity_draw_credits WHERE source='backfill:2026-09-05'`).Scan(&count))
	require.Equal(t, int64(5), count)
	_, err = applyPlan(ctx, db, target, built.PlanSHA256)
	require.ErrorContains(t, err, "checksum mismatch")
	repeated, err := applyPlan(ctx, db, target, result.PostcheckPlanSHA256)
	require.NoError(t, err)
	require.Zero(t, repeated.ConsumptionGranted)
	require.Equal(t, result.PostcheckPlanSHA256, repeated.PostcheckPlanSHA256)
	_, err = db.Exec(`DELETE FROM usage_logs WHERE created_at < '2026-09-06 00:00+08'; UPDATE usage_logs SET actual_cost=50`)
	require.NoError(t, err)
	next := target.AddDate(0, 0, 1)
	built, rows, _, err = buildPlan(ctx, db, next)
	require.NoError(t, err)
	require.Equal(t, int64(3), rows[0].spendEntitled)
	require.Equal(t, int64(1), missing(rows[0].spendEntitled, rows[0].spend.issued))
	require.Equal(t, int64(10), missing(rows[1].spendEntitled, rows[1].spend.issued))
	require.Equal(t, int64(11), built.ConsumptionToGrant)
	result, err = applyPlan(ctx, db, next, built.PlanSHA256)
	require.NoError(t, err)
	require.Equal(t, int64(11), result.ConsumptionGranted)
	_, err = db.Exec(`UPDATE settings SET value=replace(value,'"consumption_draw_threshold":50','"consumption_draw_threshold":100'), updated_at='2026-09-06 01:00+08' WHERE key='daily_activity_config'; DELETE FROM usage_logs`)
	require.NoError(t, err)
	built, rows, _, err = buildPlan(ctx, db, next)
	require.NoError(t, err)
	require.Zero(t, rows[0].spendEntitled)
	require.Zero(t, built.ConsumptionToGrant)
}

func TestSpendDrawBackfillLateUsagePostgres(t *testing.T) {
	db := spendDrawBackfillDB(t)
	ctx := context.Background()
	exec := func(query string, args ...any) {
		t.Helper()
		_, err := db.Exec(query, args...)
		require.NoError(t, err)
	}
	schema := fmt.Sprintf("spend_backfill_%d", time.Now().UnixNano())
	exec(`CREATE SCHEMA ` + schema)
	t.Cleanup(func() { exec(`DROP SCHEMA ` + schema + ` CASCADE`) })
	exec(`SET search_path TO ` + schema + `;
SET TIME ZONE 'UTC';
CREATE TABLE users(id bigint PRIMARY KEY);
INSERT INTO users VALUES (1),(2),(3);
CREATE TABLE settings(key text PRIMARY KEY, value text, updated_at timestamptz);
CREATE TABLE payment_orders(id bigint, user_id bigint, amount numeric, order_type text, status text, paid_at timestamptz, recharge_code text);
CREATE TABLE redeem_codes(id bigint, used_by bigint, type text, status text, value numeric, used_at timestamptz, code text);
CREATE TABLE activity_recharge_events(id bigint, user_id bigint, amount numeric, occurred_at timestamptz, source_type text);
CREATE TABLE user_affiliates(user_id bigint, inviter_id bigint);
CREATE TABLE usage_logs(user_id bigint, created_at timestamptz, actual_cost numeric, input_tokens int, output_tokens int,
 cache_creation_tokens int, cache_read_tokens int, account_stats_cost numeric, total_cost numeric, account_rate_multiplier numeric);`)
	for _, name := range []string{"209_user_usage_aggregation.sql", "260_daily_activity_rewards.sql", "317_user_rate_discount_activity.sql", "318_activity_spend_floors.sql"} {
		migration, err := migrations.FS.ReadFile(name)
		require.NoError(t, err)
		exec(string(migration))
	}
	var today time.Time
	require.NoError(t, db.QueryRow(`SELECT date_trunc('day', statement_timestamp(), 'Asia/Shanghai')`).Scan(&today))
	day := today.In(timezone.Location()).AddDate(0, 0, -2)
	noon := day.Add(12 * time.Hour)
	next := day.AddDate(0, 0, 1)
	exec(`INSERT INTO settings VALUES ('daily_activity_config','{"enabled":true,"daily_gift_threshold":10,"recharge_draw_threshold":50,"consumption_draw_threshold":50,"invite_qualification_amount":10,"invite_draw_required_count":5}',$1)`, day)
	exec(`UPDATE settings SET value=EXTRACT(EPOCH FROM $1::timestamptz)::text WHERE key='daily_activity_started_at'`, day)
	exec(`UPDATE usage_dashboard_user_backfill_state SET status='available', coverage_start=$1, coverage_end=$1`, day)
	exec(`INSERT INTO usage_logs(user_id,created_at,actual_cost) VALUES (1,$1,49),(2,$1,48),(3,$1,49)`, day)
	aggregator := repository.NewDashboardAggregationRepository(db)
	require.NotNil(t, aggregator)
	require.NoError(t, aggregator.AggregateUserUsageRange(ctx, day, noon))
	exec(`INSERT INTO usage_logs(user_id,created_at,actual_cost) VALUES (1,$1,1),(2,$1,1),(3,$2,1)`, noon.Add(-time.Microsecond), noon)
	for range 2 {
		require.NoError(t, aggregator.AggregateUserUsageRange(ctx, day, next))
	}
	require.NoError(t, aggregator.EnsureUserUsageBackfill(ctx))
	var separate bool
	require.NoError(t, db.QueryRow(`SELECT SUM(user_spend)=147 AND (SELECT SUM(spend_usd)=2 FROM user_rate_discount_late_usage) FROM usage_dashboard_user_daily`).Scan(&separate))
	require.True(t, separate)
	before, _, _, err := buildPlan(ctx, db, day)
	require.NoError(t, err)
	require.Equal(t, int64(2), before.ConsumptionToGrant)
	exec(`DELETE FROM usage_logs`)
	built, rows, _, err := buildPlan(ctx, db, day)
	require.NoError(t, err)
	require.Equal(t, before.PlanSHA256, built.PlanSHA256)
	require.Len(t, rows, 3)
	require.Equal(t, 50., rows[0].targetSpendAmount)
	require.Equal(t, 49., rows[1].targetSpendAmount)
	require.Equal(t, 50., rows[2].targetSpendAmount)
	require.Equal(t, int64(1), built.ConsumptionFloorUsersToUpdate)
	result, err := applyPlan(ctx, db, day, built.PlanSHA256)
	require.NoError(t, err)
	require.Equal(t, int64(2), result.ConsumptionGranted)
	exec(`DELETE FROM user_rate_discount_late_usage`)
	repeat, rows, _, err := buildPlan(ctx, db, day)
	require.NoError(t, err)
	require.Equal(t, int64(1), rows[0].spendEntitled)
	require.Zero(t, repeat.ConsumptionFloorUsersToUpdate)
	replayed, err := applyPlan(ctx, db, day, repeat.PlanSHA256)
	require.NoError(t, err)
	require.Zero(t, replayed.ConsumptionGranted)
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
