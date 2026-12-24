package admin

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/Wei-Shaw/sub2api/internal/repository"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

func adminStatsFixture(t *testing.T) (sqlmock.Sqlmock, *observer.ObservedLogs, func(context.Context, string) *httptest.ResponseRecorder) {
	t.Helper()
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	t.Cleanup(func() { _ = db.Close() })
	h := NewUsageHandler(service.NewUsageService(repository.NewUsageLogRepository(nil, db), nil, nil, nil),
		nil, nil, nil, service.NewExtraCostService(repository.NewExtraCostRepository(db)))
	core, logs := observer.New(zap.InfoLevel)
	base := zap.New(core)
	return mock, logs, func(ctx context.Context, query string) *httptest.ResponseRecorder {
		rec := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(rec)
		ctx = logger.IntoContext(ctx, base.With(zap.String("user_id", "secret-user")))
		c.Request = httptest.NewRequestWithContext(ctx, http.MethodGet, "/api/v1/admin/usage/stats?"+query, nil)
		c.Request.Header.Set("X-Request-ID", "secret-id")
		h.stats(c, base)
		return rec
	}
}

func adminAggregateRows() *sqlmock.Rows {
	return sqlmock.NewRows([]string{"in_group", "out_group", "in", "out", "requests", "input", "output",
		"created", "read", "cost", "actual", "account", "duration", "business", "operational"}).
		AddRow(1, 1, nil, nil, 90, 2, 3, 4, 5, 6.0, 5.0, 4.0, 20.0, 1.25, 0.75)
}

func expectAdminReportSQL(mock sqlmock.Sqlmock, pattern string) *sqlmock.ExpectedQuery {
	mock.ExpectBegin()
	mock.ExpectExec("SET LOCAL jit = off").WillReturnResult(sqlmock.NewResult(0, 0))
	query := mock.ExpectQuery(pattern)
	mock.ExpectRollback()
	return query
}

func TestAdminUsageStatsTimingWindowsAndCosts(t *testing.T) {
	mock, logs, run := adminStatsFixture(t)
	expectAdminReportSQL(mock, "GROUP BY GROUPING SETS").WillReturnRows(
		sqlmock.NewRows([]string{"in_group", "out_group", "in", "out", "requests", "input", "output",
			"created", "read", "cost", "actual", "account", "duration", "business", "operational", "day_no"}).
			AddRow(1, 1, nil, nil, 90, 2, 3, 4, 5, 6.0, 5.0, 4.0, 20.0, 1.25, 0.75, 2).
			AddRow(1, 1, nil, nil, 90, 2, 3, 4, 5, 6.0, 5.0, 4.0, 20.0, 1.25, 0.75, 1))
	expectAdminReportSQL(mock, "FROM cost_rows").WillReturnRows(sqlmock.NewRows([]string{"business", "operational"}).AddRow(3.5, 1.25))
	expectAdminReportSQL(mock, "FROM extra_cost_entries").WithArgs("2026-12-01", "2026-12-03").
		WillReturnRows(sqlmock.NewRows([]string{"sum"}).AddRow(2.5))
	rec := run(context.Background(), "start_date=2026-12-01&end_date=2026-12-02&timezone=Asia%2FShanghai&nocache=1")
	require.Equal(t, http.StatusOK, rec.Code)
	require.Contains(t, rec.Body.String(), `"total_account_cost":10.5`)
	require.NoError(t, mock.ExpectationsWereMet())
	require.Equal(t, 6, logs.Len())
	var windows []string
	var stages []string
	trace := logs.All()[0].ContextMap()["stats_trace_id"]
	require.NotEmpty(t, trace)
	for _, entry := range logs.All() {
		require.Equal(t, "admin_usage_stats_timing", entry.Message)
		fields := entry.ContextMap()
		require.Equal(t, trace, fields["stats_trace_id"])
		require.Equal(t, "2026-12-01", fields["start_date"])
		require.Equal(t, "2026-12-02", fields["end_date"])
		require.Equal(t, "none", fields["error_class"])
		require.GreaterOrEqual(t, fields["duration_ms"], 0.0)
		stage := fields["stage"].(string)
		stages = append(stages, stage)
		switch stage {
		case "request":
			require.Equal(t, "bypass", fields["cache"])
			require.Equal(t, "2026-12-03T00:00:00+08:00", fields["window_end"])
		case "usage_grouping_sets":
			windows = append(windows, fields["window_start"].(string))
			require.EqualValues(t, 2, fields["rows"])
			require.Equal(t, "2026-12-03T00:00:00+08:00", fields["window_end"])
		case "operational_cost_sum", "extra_cost_sum":
			require.EqualValues(t, 1, fields["rows"])
		}
	}
	require.ElementsMatch(t, []string{"2026-12-01T00:00:00+08:00"}, windows)
	require.ElementsMatch(t, []string{"usage_grouping_sets", "window_queries",
		"merge_windows", "operational_cost_sum", "extra_cost_sum", "request"}, stages)
}

func TestAdminUsageStatsTimingErrorsAndCancellation(t *testing.T) {
	for _, test := range []struct {
		name, class string
		err         error
	}{
		{"driver", "error", errors.New("secret-driver-argument")},
		{"cancel", "canceled", context.Canceled},
		{"timeout", "deadline_exceeded", context.DeadlineExceeded},
	} {
		t.Run(test.name, func(t *testing.T) {
			mock, logs, run := adminStatsFixture(t)
			ctx := context.Background()
			switch test.err {
			case context.Canceled:
				var cancel context.CancelFunc
				ctx, cancel = context.WithCancel(ctx)
				cancel()
			case context.DeadlineExceeded:
				var cancel context.CancelFunc
				ctx, cancel = context.WithDeadline(ctx, time.Now().Add(-time.Second))
				defer cancel()
			default:
				expectAdminReportSQL(mock, "GROUP BY GROUPING SETS").WillReturnError(test.err)
			}
			rec := run(ctx, "nocache=1&user_id=123&api_key_id=456&account_id=789&request_id=secret-filter&model=secret-model")
			require.Equal(t, http.StatusInternalServerError, rec.Code)
			require.NoError(t, mock.ExpectationsWereMet())
			require.Equal(t, 2, logs.Len())
			for i, entry := range logs.All() {
				fields := entry.ContextMap()
				require.Equal(t, test.class, fields["error_class"])
				require.NotContains(t, entry.Message, "secret")
				require.NotContains(t, fields, "user_id")
				require.NotContains(t, fields, "account_id")
				require.NotContains(t, fields, "api_key_id")
				for _, v := range fields {
					if s, ok := v.(string); ok {
						require.NotContains(t, s, "secret")
					}
				}
				if i == 0 {
					require.Equal(t, "usage_grouping_sets", fields["stage"])
					require.EqualValues(t, 0, fields["rows"])
				} else {
					require.Equal(t, "request", fields["stage"])
				}
			}
		})
	}
}

func TestAdminUsageStatsTimingSkipsInvalidDateText(t *testing.T) {
	mock, logs, run := adminStatsFixture(t)
	rec := run(context.Background(), "start_date=secret-value&end_date=2026-12-02")
	require.Equal(t, http.StatusBadRequest, rec.Code)
	require.NoError(t, mock.ExpectationsWereMet())
	require.Equal(t, 1, logs.Len())
	fields := logs.All()[0].ContextMap()
	require.Empty(t, fields["start_date"])
	require.Equal(t, "invalid_request", fields["error_class"])
}

func TestAdminUsageStatsTimingPartialRows(t *testing.T) {
	mock, logs, run := adminStatsFixture(t)
	rows := adminAggregateRows().AddRow(0, 1, "private", nil, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11).
		RowError(1, errors.New("partial result"))
	expectAdminReportSQL(mock, "GROUP BY GROUPING SETS").WillReturnRows(rows)
	rec := run(context.Background(), "nocache=1")
	require.Equal(t, http.StatusInternalServerError, rec.Code)
	require.NoError(t, mock.ExpectationsWereMet())
	require.Equal(t, 2, logs.Len())
	query := logs.All()[0].ContextMap()
	require.EqualValues(t, 1, query["rows"])
	require.Equal(t, "error", query["error_class"])
}

func TestAdminUsageStatsTimingSnapshotHit(t *testing.T) {
	mock, logs, run := adminStatsFixture(t)
	expectAdminReportSQL(mock, "GROUP BY GROUPING SETS").WillReturnRows(adminAggregateRows())
	const query = "start_date=2026-01-02&end_date=2026-01-02&user_id=872834&snapshot_mode="
	require.Equal(t, http.StatusOK, run(context.Background(), query+"refresh").Code)
	require.NoError(t, mock.ExpectationsWereMet())
	loaded := logs.TakeAll()
	require.Len(t, loaded, 3)
	require.Equal(t, "usage_grouping_sets", loaded[0].ContextMap()["stage"])
	require.Equal(t, loaded[0].ContextMap()["stats_trace_id"], loaded[2].ContextMap()["stats_trace_id"])
	require.Equal(t, http.StatusOK, run(context.Background(), query+"prefer").Code)
	require.Equal(t, 2, logs.Len())
	require.Equal(t, "snapshot_load", logs.All()[0].ContextMap()["stage"])
	hit := logs.All()[1].ContextMap()
	require.Equal(t, "hit", hit["cache"])
	require.NotEqual(t, loaded[0].ContextMap()["stats_trace_id"], hit["stats_trace_id"])
}

func TestAdminUsageStatsTimingRequiresOptIn(t *testing.T) {
	core, logs := observer.New(zap.InfoLevel)
	ctx := logger.IntoContext(context.Background(), zap.New(core))
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	t.Cleanup(func() { _ = db.Close() })
	mock.ExpectQuery("GROUP BY GROUPING SETS").WillReturnRows(sqlmock.NewRows([]string{"unused"}))
	_, err = repository.NewUsageLogRepository(nil, db).GetStatsWithFilters(ctx, usagestats.UsageLogFilters{UserID: 1})
	require.NoError(t, err)
	require.NoError(t, mock.ExpectationsWereMet())
	require.Zero(t, logs.Len())
}
