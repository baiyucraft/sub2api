//go:build usagestatspg

package repository

import (
	"context"
	"database/sql"
	"os"
	"strings"
	"testing"
	"time"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/stretchr/testify/require"
	"go.uber.org/zap"
)

func usageStatsTestDB(t *testing.T) (*sql.DB, context.Context) {
	t.Helper()
	dsn := os.Getenv("SUB2API_USAGE_STATS_TEST_DSN")
	require.NotEmpty(t, dsn)
	require.Equal(t, "1", os.Getenv("SUB2API_USAGE_STATS_TEST_ISOLATED"))
	db, err := sql.Open("postgres", dsn)
	require.NoError(t, err)
	t.Cleanup(func() { require.NoError(t, db.Close()) })
	db.SetMaxOpenConns(1)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	t.Cleanup(cancel)
	var name string
	require.NoError(t, db.QueryRowContext(ctx, "SELECT current_database()").Scan(&name))
	require.Contains(t, strings.ToLower(name), "test")
	return db, usagestats.WithAdminTiming(ctx, zap.NewNop(), "", "")
}

func TestUsageStatsPostgresTransactionScope(t *testing.T) {
	db, ctx := usageStatsTestDB(t)
	setting := func(q sqlExecutor, expected string) {
		t.Helper()
		var jit string
		require.NoError(t, scanSingleRow(ctx, q, "SHOW jit", nil, &jit))
		require.Equal(t, expected, jit)
	}
	_, err := db.ExecContext(ctx, "SET jit = on")
	require.NoError(t, err)
	// Force even tiny plans over the threshold. Check the GUC directly too, as
	// some PostgreSQL builds accept jit=on but ship without the LLVM provider.
	_, err = db.ExecContext(ctx, "SET jit_above_cost=0")
	require.NoError(t, err)
	require.NoError(t, withUsageStatsSQL(ctx, db, func(q sqlExecutor) error {
		setting(q, "off")
		var ro string
		require.NoError(t, scanSingleRow(ctx, q, "SHOW transaction_read_only", nil, &ro))
		require.Equal(t, "on", ro)
		var plan string
		require.NoError(t, scanSingleRow(ctx, q, "EXPLAIN (ANALYZE, FORMAT JSON) SELECT SUM(i) FROM generate_series(1, 10) i", nil, &plan))
		require.NotContains(t, plan, `"JIT"`)
		return nil
	}))
	setting(db, "on")
	require.Error(t, withUsageStatsSQL(ctx, db, func(q sqlExecutor) error {
		_, err := q.ExecContext(ctx, "SELECT 1/0")
		return err
	}))
	setting(db, "on")
	short, cancel := context.WithTimeout(ctx, 100*time.Millisecond)
	defer cancel()
	require.Error(t, withUsageStatsSQL(short, db, func(q sqlExecutor) error {
		_, err := q.ExecContext(short, "SELECT pg_sleep(5)")
		return err
	}))
	require.ErrorIs(t, short.Err(), context.DeadlineExceeded)
	setting(db, "on")
	require.Zero(t, db.Stats().InUse)
	client := dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.Postgres, db)))
	tx, err := client.Tx(ctx)
	require.NoError(t, err)
	defer tx.Rollback()
	_, err = tx.ExecContext(ctx, "SET LOCAL jit=on; CREATE TEMP TABLE caller_owned(x int); INSERT INTO caller_owned VALUES(42)")
	require.NoError(t, err)
	outer := dbent.NewTxContext(ctx, tx)
	require.Error(t, withUsageStatsSQL(outer, db, func(q sqlExecutor) error {
		setting(q, "off")
		_, err := q.ExecContext(ctx, "SELECT 1/0")
		return err
	}))
	setting(tx, "on")
	inner, stop := context.WithCancel(outer)
	defer stop()
	err = withUsageStatsSQL(inner, tx, func(q sqlExecutor) error {
		setting(q, "off")
		stop()
		return inner.Err()
	})
	require.ErrorIs(t, err, context.Canceled)
	setting(tx, "on")
	var value int
	require.NoError(t, scanSingleRow(ctx, tx, "SELECT x FROM caller_owned", nil, &value))
	require.Equal(t, 42, value)
}

func TestUsageStatsPostgresDailyAttribution(t *testing.T) {
	db, ctx := usageStatsTestDB(t)
	tx, err := db.BeginTx(ctx, nil)
	require.NoError(t, err)
	defer tx.Rollback()
	_, err = tx.ExecContext(ctx, `
 CREATE TEMP TABLE api_keys(id bigint PRIMARY KEY,purpose text);
 CREATE TEMP TABLE usage_logs(created_at timestamptz,request_id text,api_key_id bigint,
  inbound_endpoint text,upstream_endpoint text,duration_ms int,total_cost numeric,account_stats_cost numeric,
  operational_monitor_id bigint, user_id bigint DEFAULT 1, account_id bigint DEFAULT 1, model text DEFAULT 'm',
  actual_cost numeric DEFAULT 1,account_rate_multiplier numeric DEFAULT 2,request_type int DEFAULT 1,
  upstream_cost_unknown boolean DEFAULT false,input_tokens int DEFAULT 1,output_tokens int DEFAULT 2,
  cache_creation_tokens int DEFAULT 3,cache_read_tokens int DEFAULT 4);
 CREATE TEMP TABLE upstream_operational_cost_entries(request_id text,source text,occurred_at timestamptz,cost_cny numeric,
  reason text DEFAULT 'local_gateway_usage_pending', status text DEFAULT 'estimated', account_id bigint DEFAULT 1,
  provider text,model text DEFAULT 'm',protocol text,http_status int,upstream_config_id bigint,upstream_key_id bigint,
  currency text,to_cny_rate numeric,account_rate_multiplier numeric,usage jsonb,base_cost numeric);
 INSERT INTO api_keys VALUES (1,'general'),(2,'general'),(3,'managed_monitor');
 INSERT INTO usage_logs(created_at,request_id,api_key_id,inbound_endpoint,upstream_endpoint,duration_ms,total_cost,account_stats_cost,operational_monitor_id) VALUES
 ('2026-03-07 23:29-05','outside',1,'a','b',1,100,NULL,NULL),
 ('2026-03-07 23:30-05','same',1,NULL,'u',10,99,1,NULL),
 ('2026-03-08 00:00-05','same',2,' ','u',20,2,NULL,NULL),
 ('2026-03-08 04:00-04','',1,'unknown',' u ',NULL,3,NULL,NULL),
 ('2026-03-08 23:59-04',NULL,3,'a',' ',40,4,NULL,NULL),
 ('2026-03-09 00:00-04','tagged',1,' a ',NULL,NULL,5,NULL,1),
 ('2026-03-09 00:01-04','/skip',1,'/v1/images/batches',NULL,50,6,NULL,NULL),
 ('2026-03-09 00:31-04','end',1,'a','b',1,100,NULL,NULL);
 INSERT INTO upstream_operational_cost_entries(request_id,source,occurred_at,cost_cny) VALUES
 ('same','channel_monitor','2026-01-01',90),('same','channel_monitor','2026-01-02',90),
 ('outside','channel_monitor','2026-03-08 16:00-04',99),('tagged','channel_monitor','2026-03-08 06:00-04',99),
 ('independent','channel_monitor','2026-03-08 06:00-04',7),('','business_retry','2026-03-08 06:00-04',8),
 ('','channel_monitor','2026-03-08 06:00-04',9);
 `)
	require.NoError(t, err)
	zone, err := time.LoadLocation("America/New_York")
	require.NoError(t, err)
	start := time.Date(2026, 3, 7, 23, 30, 0, 0, zone)
	end := time.Date(2026, 3, 9, 0, 31, 0, 0, zone)
	repo := newUsageLogRepositoryWithSQL(nil, tx)
	f := UsageLogFilters{StartTime: &start, EndTime: &end, IncludeAccountCostBreakdown: true}
	stats, err := repo.GetStatsWithFilters(ctx, f)
	require.NoError(t, err)
	require.EqualValues(t, 6, stats.TotalRequests)
	require.Equal(t, 42.0, *stats.TotalAccountCost)
	require.Equal(t, 14.0, stats.AccountCostBreakdown.USD.BusinessCost)
	require.Equal(t, 40.0, stats.AccountCostBreakdown.USD.OperationalCost)
	require.InDelta(t, (10.+3*30+2*50)/6, stats.AverageDurationMs, 1e-9)
	require.Len(t, stats.EndpointPaths, 3)
	require.Equal(t, "unknown -> u", stats.EndpointPaths[0].Endpoint)
	require.EqualValues(t, 3, stats.EndpointPaths[0].Requests)
	// A spring-forward interval spanning three dates can still be exactly
	// 24 hours. Keep its existing single-window average over non-null rows.
	short := f
	shortEnd := start.Add(24 * time.Hour)
	short.EndTime = &shortEnd
	one, err := repo.GetStatsWithFilters(ctx, short)
	require.NoError(t, err)
	require.Equal(t, 30.0, one.AverageDurationMs)
	require.Equal(t, stats.AccountCostBreakdown, one.AccountCostBreakdown)
	// Preserve empty days and DST boundaries in the binary-search calendar too.
	earlier := start.AddDate(0, 0, -10)
	f.StartTime = &earlier
	wide, err := repo.GetStatsWithFilters(ctx, f)
	require.NoError(t, err)
	require.EqualValues(t, 7, wide.TotalRequests)
	require.Equal(t, 240.0, wide.AccountCostBreakdown.USD.OperationalCost)
	f.StartTime = &start
	f.UserID = 1
	byUser, err := repo.GetStatsWithFilters(ctx, f)
	require.NoError(t, err)
	require.Equal(t, 6.0, byUser.AccountCostBreakdown.USD.BusinessCost)
	require.Equal(t, 24.0, byUser.AccountCostBreakdown.USD.OperationalCost)
	// The reference one-day query retains the independent EXISTS expression.
	var daily []*UsageStats
	for _, w := range splitUsageStatsWindows(start, end) {
		sub := f
		sub.StartTime, sub.EndTime = &w.start, &w.end
		row, err := repo.GetStatsWithFilters(ctx, sub)
		require.NoError(t, err)
		daily = append(daily, row)
	}
	require.Equal(t, mergeUsageStats(daily), byUser)
	f.RequestID = "same"
	same, err := repo.GetStatsWithFilters(ctx, f)
	require.NoError(t, err)
	require.EqualValues(t, 2, same.TotalRequests)
	require.Equal(t, 6.0, same.AccountCostBreakdown.USD.OperationalCost)
	f.IncludeAccountCostBreakdown = false
	limited, err := repo.GetStatsWithFilters(ctx, f)
	require.NoError(t, err)
	require.Nil(t, limited.AccountCostBreakdown)
	same.AccountCostBreakdown = nil
	require.Equal(t, same, limited)
	f.UserID = 2
	f.IncludeAccountCostBreakdown = true
	empty, err := repo.GetStatsWithFilters(ctx, f)
	require.NoError(t, err)
	require.Zero(t, *empty.TotalAccountCost)
	require.Zero(t, empty.TotalRequests)
	require.NotNil(t, empty.AccountCostBreakdown)
}

func TestUsageStatsPostgresPendingMonitorLookups(t *testing.T) {
	db, ctx := usageStatsTestDB(t)
	tx, err := db.BeginTx(ctx, nil)
	require.NoError(t, err)
	defer tx.Rollback()
	// A temporary sequence observes scans even across the report savepoint.
	// The unpriced attempt has a matching gateway row, but needs no lookup.
	_, err = tx.ExecContext(ctx, `
 CREATE TEMP SEQUENCE usage_probes;
 CREATE TEMP VIEW usage_logs AS
 SELECT id AS request_id FROM (VALUES ('seen'), ('seen'), (NULL)) AS u(id)
 WHERE nextval('pg_temp.usage_probes') > 0;
 CREATE TEMP TABLE upstream_operational_cost_entries(
  request_id text, source text DEFAULT 'channel_monitor', status text DEFAULT 'unknown',
  reason text DEFAULT 'local_gateway_usage_pending', cost_cny numeric, occurred_at timestamptz,
  account_id bigint, group_id bigint, provider text, model text, protocol text, http_status int,
  upstream_config_id bigint, upstream_key_id bigint, currency text, to_cny_rate numeric,
  account_rate_multiplier numeric, usage jsonb, base_cost numeric);
 INSERT INTO upstream_operational_cost_entries(request_id) VALUES ('seen'), ('missing');
 INSERT INTO upstream_operational_cost_entries(source,status,reason,currency,base_cost)
 VALUES ('external_search','unknown','missing_conversion','USD',2);
 `)
	require.NoError(t, err)
	repo := newUsageLogRepositoryWithSQL(nil, tx)
	check := func(wantLookup bool, wantOperational float64) {
		t.Helper()
		var costs usagestats.AccountCostBreakdown
		require.NoError(t, repo.addUsageOperationalLedgerCosts(ctx, UsageLogFilters{}, &costs))
		require.Equal(t, 2.0, costs.USD.BusinessCost)
		require.Equal(t, wantOperational, costs.USD.OperationalCost)
		var called bool
		require.NoError(t, tx.QueryRowContext(ctx, "SELECT is_called FROM pg_temp.usage_probes").Scan(&called))
		require.Equal(t, wantLookup, called)
	}
	check(false, 0)
	_, err = tx.ExecContext(ctx, `
 INSERT INTO upstream_operational_cost_entries(request_id,status,cost_cny)
 VALUES ('seen','billed',90), ('missing','estimated',3), ('missing','billed',4), ('','estimated',5);
 INSERT INTO upstream_operational_cost_entries(request_id,status,cost_cny,usage,base_cost,account_rate_multiplier,to_cny_rate)
 VALUES ('converted','estimated',0,'{"pricing":{"basis":"effective_token_price"}}',4,0.5,2);
 `)
	require.NoError(t, err)
	check(true, 14)
}
