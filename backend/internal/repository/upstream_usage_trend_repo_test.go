package repository

import (
	"context"
	"database/sql"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/lib/pq"
	"github.com/stretchr/testify/require"
)

func newUpstreamTrendSQLMock(t *testing.T) (*sql.DB, sqlmock.Sqlmock) {
	t.Helper()
	db, mock, err := sqlmock.New(sqlmock.QueryMatcherOption(sqlmock.QueryMatcherRegexp))
	require.NoError(t, err)
	t.Cleanup(func() { _ = db.Close() })
	return db, mock
}

func upstreamTrendMockRows() *sqlmock.Rows {
	return sqlmock.NewRows([]string{
		"bucket_start", "requests", "upstream_base_cost", "upstream_cost",
		"billed_cost", "gross_profit", "unconverted_cost", "legacy_attributed_requests",
		"business_requests", "new_base_cost", "business_revenue", "new_unconverted_cost",
		"business_cost", "operational_cost", "operational_attempts", "business_unpriced",
		"operational_unpriced", "quota_only_count", "unattributed_count", "business_retry_cost", "business_retry_unpriced", "coverage_started_at", "reports_enabled",
	})
}

func TestUpstreamUsageTrendSQLPreservesCostAndAttributionSemantics(t *testing.T) {
	compactSQL := strings.Join(strings.Fields(upstreamUsageTrendSQL), " ")
	require.Contains(t, compactSQL, "COALESCE(ul.upstream_config_id, a.upstream_config_id)")
	require.Contains(t, compactSQL, "ul.group_id = ANY(p.group_ids)")
	require.Contains(t, compactSQL, "ul.upstream_config_id IS NULL AND a.upstream_config_id IS NOT NULL")
	require.Contains(t, compactSQL, "COALESCE(ul.account_stats_cost, ul.total_cost) AS upstream_base_cost")
	require.Contains(t, compactSQL, "COALESCE(ul.account_rate_multiplier, 1) AS account_rate_multiplier")
	require.Contains(t, compactSQL, "ul.upstream_cost_to_cny_rate > 0")
	require.Contains(t, compactSQL, "upstream_base_cost * account_rate_multiplier * cny_rate")
	require.Contains(t, compactSQL, "billed_cost * cny_rate")
	require.Contains(t, compactSQL, "cny_rate IS NULL THEN upstream_base_cost * account_rate_multiplier")
	require.Contains(t, compactSQL, "AT TIME ZONE 'UTC'")
	require.NotContains(t, compactSQL, "COALESCE(ul.upstream_cost_to_cny_rate, 1)")
}

func TestQueryUpstreamUsageTrendFiltersConfigAndScansCosts(t *testing.T) {
	db, mock := newUpstreamTrendSQLMock(t)
	now := time.Date(2026, 7, 10, 6, 35, 0, 0, time.UTC)
	configID := int64(42)
	groupIDs := []int64{2, 5}
	bucket := time.Date(2026, 7, 9, 7, 0, 0, 0, time.UTC)

	mock.ExpectQuery(`WITH params AS`).
		WithArgs(
			time.Date(2026, 7, 9, 7, 0, 0, 0, time.UTC),
			time.Date(2026, 7, 10, 7, 0, 0, 0, time.UTC),
			"1 hour",
			"hour",
			&configID,
			pq.Array(groupIDs),
			now,
		).
		WillReturnRows(upstreamTrendMockRows().
			AddRow(bucket, 3, 14.0, 21.0, 35.0, 14.0, 5.5, 2, 0, 0, 0, 0, 0, 2.5, 1, 0, 0, 0, 0, 0, 0, nil, false))

	trend, err := QueryUpstreamUsageTrend(context.Background(), db, usagestats.UpstreamUsageTrendQuery{
		UpstreamConfigID: &configID,
		GroupIDs:         groupIDs,
		Range:            usagestats.UpstreamUsageTrendRange24H,
		Now:              now,
	})
	require.NoError(t, err)
	require.Equal(t, usagestats.UpstreamUsageTrendRange24H, trend.Range)
	require.Equal(t, usagestats.UpstreamUsageTrendCurrency, trend.Currency)
	require.Equal(t, time.Date(2026, 7, 10, 7, 0, 0, 0, time.UTC), trend.EndAt)
	require.Equal(t, int64(2), trend.LegacyAttributedRequests)
	require.Len(t, trend.Points, 1)
	point := trend.Points[0]
	require.False(t, point.Costs.ReportsEnabled)
	require.Equal(t, 2.5, point.Costs.OperationalCost)
	point.Costs = nil
	require.Equal(t, usagestats.UpstreamUsageTrendPoint{
		Bucket:           "2026-07-09T07:00:00Z",
		Requests:         3,
		UpstreamBaseCost: 14,
		UpstreamCost:     21,
		BilledCost:       35,
		GrossProfit:      14,
		UnconvertedCost:  5.5,
	}, point)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestQueryUpstreamUsageTrendSupportsUnfilteredDailyRange(t *testing.T) {
	db, mock := newUpstreamTrendSQLMock(t)
	now := time.Date(2026, 7, 10, 23, 59, 0, 0, time.UTC)

	mock.ExpectQuery(`(?s)generate_series.*p\.upstream_config_id IS NULL.*ORDER BY b\.bucket_start ASC`).
		WithArgs(
			time.Date(2026, 7, 4, 0, 0, 0, 0, time.UTC),
			time.Date(2026, 7, 11, 0, 0, 0, 0, time.UTC),
			"1 day",
			"day",
			nil,
			nil,
			now,
		).
		WillReturnRows(upstreamTrendMockRows())

	trend, err := QueryUpstreamUsageTrend(context.Background(), db, usagestats.UpstreamUsageTrendQuery{
		Range: usagestats.UpstreamUsageTrendRange7D,
		Now:   now,
	})
	require.NoError(t, err)
	require.NotNil(t, trend.Points)
	require.Empty(t, trend.Points)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestQueryUpstreamUsageTrendRejectsInvalidRangeBeforeQuery(t *testing.T) {
	db, mock := newUpstreamTrendSQLMock(t)

	trend, err := QueryUpstreamUsageTrend(context.Background(), db, usagestats.UpstreamUsageTrendQuery{
		Range: "90d",
		Now:   time.Now(),
	})
	require.Nil(t, trend)
	require.ErrorContains(t, err, "unsupported upstream usage trend range")
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestQueryUpstreamUsageTrendReturnsQueryError(t *testing.T) {
	db, mock := newUpstreamTrendSQLMock(t)
	wantErr := errors.New("query failed")
	mock.ExpectQuery(`WITH params AS`).WillReturnError(wantErr)

	trend, err := QueryUpstreamUsageTrend(context.Background(), db, usagestats.UpstreamUsageTrendQuery{
		Range: usagestats.UpstreamUsageTrendRange30D,
		Now:   time.Date(2026, 7, 10, 0, 0, 0, 0, time.UTC),
	})
	require.Nil(t, trend)
	require.ErrorIs(t, err, wantErr)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestQueryUpstreamUsageTrendReturnsScanError(t *testing.T) {
	db, mock := newUpstreamTrendSQLMock(t)
	mock.ExpectQuery(`WITH params AS`).WillReturnRows(upstreamTrendMockRows().
		AddRow("not-a-time", 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, nil, false))

	trend, err := QueryUpstreamUsageTrend(context.Background(), db, usagestats.UpstreamUsageTrendQuery{
		Range: usagestats.UpstreamUsageTrendRange24H,
		Now:   time.Date(2026, 7, 10, 0, 0, 0, 0, time.UTC),
	})
	require.Nil(t, trend)
	require.Error(t, err)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestQueryUpstreamUsageTrendCountsProbeOnlyAndIncompleteBuckets(t *testing.T) {
	db, mock := newUpstreamTrendSQLMock(t)
	now := time.Date(2026, 7, 10, 10, 0, 0, 0, time.UTC)
	mock.ExpectQuery(`WITH params AS`).WillReturnRows(upstreamTrendMockRows().
		AddRow(now.Add(-2*time.Hour), 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1.5, 1, 0, 0, 0, 0, 0, 0, now.Add(-24*time.Hour), true).
		AddRow(now.Add(-time.Hour), 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.25, 0.5, 2, 1, 1, 0, 0, 0.25, 1, now.Add(-24*time.Hour), true))
	trend, err := QueryUpstreamUsageTrend(context.Background(), db, usagestats.UpstreamUsageTrendQuery{Now: now})
	require.NoError(t, err)
	require.Len(t, trend.Points, 2)
	require.Equal(t, now.Add(-24*time.Hour), trend.StartAt)
	require.Equal(t, now, trend.EndAt)
	require.EqualValues(t, 0, trend.Points[0].Requests)
	require.Zero(t, trend.Points[0].BilledCost)
	require.Equal(t, 1.5, trend.Points[0].UpstreamCost)
	require.Equal(t, -1.5, *trend.Points[0].Costs.ProfitAfterOperations)
	require.EqualValues(t, 2, trend.Points[1].Costs.UnpricedCount)
	require.Equal(t, 0.75, trend.Points[1].Costs.KnownTotalCost)
	require.Equal(t, 0.25, trend.Points[1].Costs.BusinessRetryCost)
	require.EqualValues(t, 1, trend.Points[1].Costs.BusinessRetryUnpriced)
	require.Nil(t, trend.Points[1].Costs.ProfitAfterOperations)
	require.NoError(t, mock.ExpectationsWereMet())
}
