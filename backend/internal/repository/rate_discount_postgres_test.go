package repository

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/url"
	"os"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/lib/pq"
	"github.com/stretchr/testify/require"
)

// Run against an isolated PostgreSQL database. Each connection is pinned to
// the test schema, including those used by competing application instances.
func TestRateDiscountPostgres(t *testing.T) {
	dsn := os.Getenv("RATE_DISCOUNT_TEST_DSN")
	if dsn == "" {
		t.Skip("RATE_DISCOUNT_TEST_DSN is unset")
	}
	u, err := url.Parse(dsn)
	require.NoError(t, err)
	admin, err := sql.Open("postgres", dsn)
	require.NoError(t, err)
	defer admin.Close()
	schema := fmt.Sprintf("discount_%d", time.Now().UnixNano())
	_, err = admin.Exec("CREATE SCHEMA " + pq.QuoteIdentifier(schema))
	require.NoError(t, err)
	defer admin.Exec("DROP SCHEMA " + pq.QuoteIdentifier(schema) + " CASCADE")
	q := u.Query()
	q.Set("search_path", schema)
	u.RawQuery = q.Encode()
	db, err := sql.Open("postgres", u.String())
	require.NoError(t, err)
	defer db.Close()
	prev := timezone.Name()
	defer timezone.Init(prev)
	require.NoError(t, timezone.Init("Asia/Shanghai"))
	ctx := context.Background()
	exec := func(query string, args ...any) {
		t.Helper()
		_, err := db.Exec(query, args...)
		require.NoError(t, err)
	}
	exec(`CREATE TABLE users(id bigint PRIMARY KEY,deleted_at timestamptz,default_group_rate_percent numeric,restrict_public_groups boolean DEFAULT false);
 CREATE TABLE groups(id bigint PRIMARY KEY,deleted_at timestamptz,rate_multiplier numeric,status text DEFAULT 'active',subscription_type text DEFAULT 'standard',is_exclusive boolean DEFAULT false);
 CREATE TABLE user_subscriptions(user_id bigint,group_id bigint,deleted_at timestamptz,status text,expires_at timestamptz);
 CREATE TABLE user_allowed_groups(user_id bigint,group_id bigint);
 CREATE TABLE user_group_rate_multipliers(user_id bigint,group_id bigint,rate_percent numeric,rate_multiplier numeric);
 CREATE TABLE usage_logs(user_id bigint,group_id bigint,billing_type smallint,created_at timestamptz,actual_cost numeric,
 input_tokens int,output_tokens int,cache_creation_tokens int,cache_read_tokens int,account_stats_cost numeric,total_cost numeric,account_rate_multiplier numeric);
 INSERT INTO users(id) SELECT generate_series(1,8);
 INSERT INTO groups(id,rate_multiplier) VALUES (1,2),(2,0),(3,2);
 INSERT INTO user_group_rate_multipliers VALUES(1,3,100,NULL);`)
	for _, name := range []string{"209_user_usage_aggregation.sql", "317_user_rate_discount_activity.sql", "317_user_rate_discount_activity.sql"} {
		migration, err := os.ReadFile("../../migrations/" + name)
		require.NoError(t, err)
		exec(string(migration))
	}
	day := timezone.Today()
	start := day.AddDate(0, 0, -30)
	svc := service.NewRateDiscountService(db)
	read := func(id int64) *service.UserRateDiscountSnapshot {
		t.Helper()
		r, err := svc.GetUserSnapshot(ctx, id)
		require.NoError(t, err)
		return r
	}
	first := read(1)
	require.False(t, first.CoverageComplete)
	require.Nil(t, first.SpendUSD)
	require.Nil(t, first.RatePercent)
	exec(`INSERT INTO usage_logs(user_id,group_id,billing_type,created_at,actual_cost) VALUES
 (1,1,0,$1,120),(1,3,1,$2::timestamptz-interval '1 microsecond',80),
 (1,1,0,$1::timestamptz-interval '1 microsecond',7000),(1,1,0,$2,7000),
 (2,1,0,$1,199.9999999999),(3,1,0,$1,499.9999999999),(4,1,0,$1,500),
 (5,1,0,$1,1000),(6,1,0,$1,2000),(7,1,0,$1,5000)`, start, day)
	exec(`UPDATE usage_dashboard_user_backfill_state SET status='available',coverage_start=$1,coverage_end=$1`, start)
	agg := NewDashboardAggregationRepository(db)
	require.NoError(t, agg.AggregateUserUsageRange(ctx, start, day))
	settings, err := svc.GetSettings(ctx)
	require.NoError(t, err)
	require.Equal(t, service.DefaultRateDiscountTiers(), settings.ActiveTiers)
	for i, rate := range []float64{99, 0, 99, 98, 97, 96, 95, 0} {
		r := read(int64(i + 1))
		require.True(t, r.CoverageComplete)
		require.True(t, r.WindowStart.Equal(start))
		require.True(t, r.WindowEnd.Equal(day))
		require.True(t, r.NextRefreshAt.Equal(day.AddDate(0, 0, 1)))
		if rate == 0 {
			require.Nil(t, r.RatePercent)
			require.Equal(t, 200., *r.NextTierThreshold)
		} else {
			require.Equal(t, rate, *r.RatePercent)
		}
	}
	require.Nil(t, read(7).NextTierThreshold)
	require.Equal(t, 200., *read(1).SpendUSD)
	require.Equal(t, 500., *read(1).NextTierThreshold)
	repo := NewUserGroupRateRepository(db).(*userGroupRateRepository)
	rates, err := repo.GetEffectiveByUserID(ctx, 1)
	require.NoError(t, err)
	require.Equal(t, map[int64]float64{1: 1.98, 2: 0, 3: 2}, rates)
	manual, err := repo.GetPercentByUserID(ctx, 1)
	require.NoError(t, err)
	require.Equal(t, map[int64]float64{3: 100}, manual)
	rate, err := repo.GetByUserAndGroup(ctx, 1, 1)
	require.NoError(t, err)
	require.Equal(t, 1.98, *rate)
	// Two editors share the same revision. Exactly one change wins, and
	// retrying the winning request cannot create a third revision.
	ch := make(chan error, 2)
	for _, pct := range []float64{92, 93} {
		go func() {
			_, err := service.NewRateDiscountService(db).SaveSettings(ctx, service.RateDiscountSettingsInput{ExpectedVersion: 1, Tiers: []service.RateDiscountTier{{ThresholdUSD: 500, RatePercent: pct}}})
			ch <- err
		}()
	}
	a, b := <-ch, <-ch
	require.True(t, (a == nil && errors.Is(b, service.ErrRateDiscountVersionConflict)) || (b == nil && errors.Is(a, service.ErrRateDiscountVersionConflict)), "%v, %v", a, b)
	settings, err = svc.GetSettings(ctx)
	require.NoError(t, err)
	require.Equal(t, day.AddDate(0, 0, 1).Format(time.DateOnly), settings.EffectiveOn)
	retry, err := svc.SaveSettings(ctx, service.RateDiscountSettingsInput{ExpectedVersion: 1, Tiers: settings.PendingTiers})
	require.NoError(t, err)
	require.Equal(t, settings, retry)
	// Simulate crossing midnight by moving yesterday's frozen rows and due
	// configuration back a day. A late write behind the watermark stays frozen.
	exec(`INSERT INTO usage_logs(user_id,group_id,billing_type,created_at,actual_cost) VALUES(1,1,0,$1,300)`, day.Add(-time.Hour))
	exec(`UPDATE usage_dashboard_user_backfill_state SET status='building'`)
	building := agg.(*dashboardAggregationRepository)
	require.NoError(t, building.backfillUserUsageChunk(ctx, day.AddDate(0, 0, -1), day))
	require.ErrorContains(t, building.backfillUserUsageChunk(ctx, day.Add(-time.Hour), day.Add(time.Hour)), "coverage watermark")
	var separate bool
	require.NoError(t, db.QueryRow(`SELECT user_spend=80 AND spend_usd=300 FROM usage_dashboard_user_daily
JOIN user_rate_discount_late_usage USING (user_id,bucket_date) WHERE user_id=1 AND bucket_date=$1`, day.AddDate(0, 0, -1).Format(time.DateOnly)).Scan(&separate))
	require.True(t, separate)
	exec(`UPDATE usage_dashboard_user_backfill_state SET status='available'`)
	require.Equal(t, 200., *read(1).SpendUSD)
	exec(`UPDATE user_rate_discount_daily_snapshots SET qualification_date=qualification_date-1;
 UPDATE user_rate_discount_settings SET published_on=published_on-1,pending_effective_on=pending_effective_on-1;
 UPDATE usage_dashboard_user_backfill_state SET coverage_start=coverage_start+interval '1 second'`)
	stale := read(1)
	require.False(t, stale.CoverageComplete)
	require.Nil(t, stale.SpendUSD)
	require.Equal(t, 99., *stale.RatePercent)
	require.Equal(t, int64(1), stale.ConfigVersion)
	rate, err = repo.GetByUserAndGroup(ctx, 1, 1)
	require.NoError(t, err)
	require.Equal(t, 1.98, *rate)
	exec(`UPDATE usage_dashboard_user_backfill_state SET coverage_start=$1`, start)
	for range 2 {
		go func() { _, err := svc.GetSettings(ctx); ch <- err }()
	}
	require.NoError(t, <-ch)
	require.NoError(t, <-ch)
	final := read(1)
	require.Equal(t, 500., *final.SpendUSD)
	require.Equal(t, int64(2), final.ConfigVersion)
	require.Equal(t, settings.PendingTiers[0].RatePercent, *final.RatePercent)
	published, err := svc.GetSettings(ctx)
	require.NoError(t, err)
	require.Nil(t, published.PendingVersion)
	require.Equal(t, settings.PendingTiers, published.ActiveTiers)
}
