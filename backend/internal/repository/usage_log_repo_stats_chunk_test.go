package repository

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/stretchr/testify/require"
	"go.uber.org/zap"
)

func TestSplitUsageStatsWindowsPreservesCrossDayBoundaries(t *testing.T) {
	location := time.FixedZone("UTC+8", 8*60*60)
	start := time.Date(2026, 12, 1, 23, 0, 0, 0, location)
	end := time.Date(2026, 12, 3, 1, 0, 0, 0, location)

	windows := splitUsageStatsWindows(start, end)
	require.Len(t, windows, 3)
	require.Equal(t, start, windows[0].start)
	require.Equal(t, time.Date(2026, 12, 2, 0, 0, 0, 0, location), windows[0].end)
	require.Equal(t, windows[0].end, windows[1].start)
	require.Equal(t, time.Date(2026, 12, 3, 0, 0, 0, 0, location), windows[1].end)
	require.Equal(t, windows[1].end, windows[2].start)
	require.Equal(t, end, windows[2].end)
}

func TestSplitUsageStatsWindowsPreservesDSTBoundaryAndHalfOpenRange(t *testing.T) {
	location, err := time.LoadLocation("America/New_York")
	require.NoError(t, err)
	start := time.Date(2026, 3, 7, 23, 30, 0, 0, location)
	end := time.Date(2026, 3, 9, 0, 30, 0, 0, location)

	windows := splitUsageStatsWindows(start, end)
	require.Len(t, windows, 3)
	require.Equal(t, start, windows[0].start)
	require.Equal(t, time.Date(2026, 3, 8, 0, 0, 0, 0, location), windows[0].end)
	require.Equal(t, windows[0].end, windows[1].start)
	require.Equal(t, time.Date(2026, 3, 9, 0, 0, 0, 0, location), windows[1].end)
	require.Equal(t, windows[1].end, windows[2].start)
	require.Equal(t, end, windows[2].end)
}

func TestMergeUsageStatsCombinesTotalsEndpointsAndWeightedDuration(t *testing.T) {
	firstAccountCost := 2.5
	secondAccountCost := 1.5
	parts := []*UsageStats{
		{
			TotalRequests: 2, TotalInputTokens: 10, TotalOutputTokens: 20,
			TotalCacheTokens: 4, TotalCacheCreationTokens: 1, TotalCacheReadTokens: 3,
			TotalCost: 2, TotalActualCost: 1.8, TotalAccountCost: &firstAccountCost,
			AverageDurationMs:    100,
			Endpoints:            []EndpointStat{{Endpoint: "/v1/messages", Requests: 2, TotalTokens: 34, Cost: 2, ActualCost: 1.8, AccountCost: 2.5}},
			AccountCostBreakdown: &usagestats.AccountCostBreakdown{USD: usagestats.AccountCostAmounts{BusinessCost: 2}},
		},
		{
			TotalRequests: 1, TotalInputTokens: 5, TotalOutputTokens: 6,
			TotalCacheTokens: 2, TotalCacheCreationTokens: 2, TotalCacheReadTokens: 0,
			TotalCost: 1, TotalActualCost: 0.9, TotalAccountCost: &secondAccountCost,
			AverageDurationMs:    40,
			Endpoints:            []EndpointStat{{Endpoint: "/v1/messages", Requests: 1, TotalTokens: 13, Cost: 1, ActualCost: 0.9, AccountCost: 1.5}},
			AccountCostBreakdown: &usagestats.AccountCostBreakdown{USD: usagestats.AccountCostAmounts{OperationalCost: 0.25}},
		},
	}

	merged := mergeUsageStats(parts)
	require.Equal(t, int64(3), merged.TotalRequests)
	require.Equal(t, int64(15), merged.TotalInputTokens)
	require.Equal(t, int64(47), merged.TotalTokens)
	require.InDelta(t, 80, merged.AverageDurationMs, 1e-9)
	require.NotNil(t, merged.TotalAccountCost)
	require.InDelta(t, 4, *merged.TotalAccountCost, 1e-9)
	require.Len(t, merged.Endpoints, 1)
	require.Equal(t, int64(3), merged.Endpoints[0].Requests)
	require.InDelta(t, 2.25, merged.AccountCostBreakdown.USD.BusinessCost+merged.AccountCostBreakdown.USD.OperationalCost, 1e-9)
}

func TestGetStatsWithFiltersShortWindowUsesSingleQuery(t *testing.T) {
	db, mock := newSQLMock(t)
	repo := &usageLogRepository{sql: db}
	start := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	end := start.Add(24 * time.Hour)
	mock.ExpectQuery(`GROUP BY GROUPING SETS`).
		WithArgs(start, end).
		WillReturnRows(newUsageStatsRows())

	_, err := repo.GetStatsWithFilters(context.Background(), usagestats.UsageLogFilters{StartTime: &start, EndTime: &end})
	require.NoError(t, err)
	require.NoError(t, mock.ExpectationsWereMet())
}

func newUsageStatsRows() *sqlmock.Rows {
	return sqlmock.NewRows([]string{
		"inbound_grouped", "upstream_grouped", "inbound_endpoint", "upstream_endpoint",
		"requests", "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
		"cost", "actual_cost", "account_cost", "avg_duration_ms",
	})
}

func newUsageStatsRowsWithBreakdown() *sqlmock.Rows {
	return sqlmock.NewRows([]string{
		"inbound_grouped", "upstream_grouped", "inbound_endpoint", "upstream_endpoint",
		"requests", "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
		"cost", "actual_cost", "account_cost", "avg_duration_ms", "business_cost", "operational_cost", "day_no",
	})
}

func TestGetStatsWithFiltersLongWindowPropagatesSegmentQueryFailure(t *testing.T) {
	db, mock := newSQLMock(t)
	repo := &usageLogRepository{sql: db}
	mock.MatchExpectationsInOrder(false)
	mock.ExpectQuery(`(?s)FROM usage_logs ul`).WillDelayFor(20 * time.Millisecond).WillReturnError(errors.New("synthetic query failure"))
	mock.ExpectQuery(`(?s)FROM usage_logs ul`).WillDelayFor(20 * time.Millisecond).WillReturnError(errors.New("synthetic query failure"))

	start := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	end := time.Date(2026, 12, 3, 0, 0, 0, 0, time.UTC)
	_, err := repo.GetStatsWithFilters(context.Background(), usagestats.UsageLogFilters{StartTime: &start, EndTime: &end})
	require.Error(t, err)
	require.Contains(t, err.Error(), "usage stats segment")
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestGetStatsWithFiltersLongWindowAddsOperationalLedgerOnceAfterMerge(t *testing.T) {
	db, mock := newSQLMock(t)
	repo := &usageLogRepository{sql: db}
	mock.ExpectQuery(`(?s)SELECT DISTINCT oc.request_id.*LEFT JOIN monitor_requests.*generate_series.*GROUP BY GROUPING SETS`).
		WithArgs(sqlmock.AnyArg(), sqlmock.AnyArg(), sqlmock.AnyArg()).
		WillReturnRows(newUsageStatsRowsWithBreakdown().
			AddRow(1, 1, nil, nil, 1, 2, 3, 4, 5, 6.0, 5.0, 4.0, 20.0, 1.25, 0.75, 2).
			AddRow(1, 1, nil, nil, 1, 2, 3, 4, 5, 6.0, 5.0, 4.0, 20.0, 2.0, 1.0, 1))
	mock.ExpectQuery(`(?s)FROM cost_rows`).
		WithArgs(sqlmock.AnyArg(), sqlmock.AnyArg()).
		WillReturnRows(sqlmock.NewRows([]string{"business", "operational"}).AddRow(3.5, 1.25))

	start := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	end := time.Date(2026, 12, 3, 0, 0, 0, 0, time.UTC)
	stats, err := repo.GetStatsWithFilters(context.Background(), usagestats.UsageLogFilters{
		StartTime:                   &start,
		EndTime:                     &end,
		IncludeAccountCostBreakdown: true,
	})
	require.NoError(t, err)
	require.NotNil(t, stats.AccountCostBreakdown)
	require.InDelta(t, 6.75, stats.AccountCostBreakdown.USD.BusinessCost, 1e-9)
	require.InDelta(t, 3.0, stats.AccountCostBreakdown.USD.OperationalCost, 1e-9)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestAdminUsageStatsBoundedCalendarAndLedgerFailure(t *testing.T) {
	db, mock := newSQLMock(t)
	repo := &usageLogRepository{sql: db}
	ctx := usagestats.WithAdminTiming(context.Background(), zap.NewNop(), "", "")
	start := time.Date(2024, 1, 1, 0, 0, 0, 0, time.UTC)
	edge := start.AddDate(0, 0, usageStatsBatchDays)
	end := edge.AddDate(0, 0, 2)
	for i, pattern := range []string{`width_bucket`, `generate_series`} {
		mock.ExpectBegin()
		mock.ExpectExec("SET LOCAL jit = off").WillReturnResult(sqlmock.NewResult(0, 0))
		mock.ExpectQuery(pattern).WithArgs([]time.Time{start, edge}[i], []time.Time{edge, end}[i], sqlmock.AnyArg()).WillReturnRows(newUsageStatsRowsWithBreakdown())
		mock.ExpectRollback()
	}
	failure := errors.New("ledger read failed")
	mock.ExpectBegin()
	mock.ExpectExec("SET LOCAL jit = off").WillReturnResult(sqlmock.NewResult(0, 0))
	mock.ExpectQuery("FROM cost_rows").WithArgs(start, end).WillReturnError(failure)
	mock.ExpectRollback()
	stats, err := repo.GetStatsWithFilters(ctx, UsageLogFilters{StartTime: &start, EndTime: &end, IncludeAccountCostBreakdown: true})
	require.Nil(t, stats)
	require.ErrorIs(t, err, failure)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestAdminUsageStatsLocalSettingFailure(t *testing.T) {
	db, mock := newSQLMock(t)
	ctx := usagestats.WithAdminTiming(context.Background(), zap.NewNop(), "", "")
	failure := errors.New("setting failed")
	mock.ExpectBegin()
	mock.ExpectExec("SET LOCAL jit = off").WillReturnError(failure)
	mock.ExpectRollback()
	require.ErrorIs(t, withUsageStatsSQL(ctx, db, func(sqlExecutor) error { t.Fatal("read after setup failure"); return nil }), failure)
	require.NoError(t, mock.ExpectationsWereMet())
	// Wrappers without a transaction contract must not receive a bare SET.
	q := struct{ sqlExecutor }{db}
	mock.ExpectQuery("SELECT 1").WillReturnRows(sqlmock.NewRows([]string{"one"}).AddRow(1))
	var one int
	require.NoError(t, withUsageStatsSQL(ctx, q, func(x sqlExecutor) error { return scanSingleRow(ctx, x, "SELECT 1", nil, &one) }))
	require.Equal(t, 1, one)
	require.NoError(t, mock.ExpectationsWereMet())
}
