package admin

import (
	"context"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

type dashboardUsageRepoCacheProbe struct {
	service.UsageLogRepository
	trendCalls      atomic.Int32
	usersTrendCalls atomic.Int32
	costCalls       atomic.Int32
	costTrendCalls  atomic.Int32
}

func (r *dashboardUsageRepoCacheProbe) GetUpstreamCostBreakdown(context.Context, time.Time, time.Time) (*usagestats.UpstreamCostBreakdown, error) {
	r.costCalls.Add(1)
	return &usagestats.UpstreamCostBreakdown{OperationalCost: 2}, nil
}

func (r *dashboardUsageRepoCacheProbe) GetUpstreamCostTrend(context.Context, time.Time, time.Time, string) ([]usagestats.TrendDataPoint, error) {
	r.costTrendCalls.Add(1)
	return nil, nil
}

type dashboardExtraCostProbe struct {
	extraCostHandlerRepositoryStub
}

func (dashboardExtraCostProbe) DailySums(context.Context, *time.Time, *time.Time) (map[string]float64, error) {
	return map[string]float64{"2026-03-12": 1.25}, nil
}

func (r *dashboardUsageRepoCacheProbe) GetUsageTrendWithFilters(
	ctx context.Context,
	startTime, endTime time.Time,
	granularity string,
	userID, apiKeyID, accountID, groupID int64,
	model string,
	requestType *int16,
	stream *bool,
	billingType *int8,
) ([]usagestats.TrendDataPoint, error) {
	r.trendCalls.Add(1)
	return []usagestats.TrendDataPoint{{
		Date:        "2026-03-11",
		Requests:    1,
		TotalTokens: 2,
		Cost:        3,
		ActualCost:  4,
	}}, nil
}

func (r *dashboardUsageRepoCacheProbe) GetUserUsageTrend(
	ctx context.Context,
	startTime, endTime time.Time,
	granularity string,
	limit int,
	metric string,
) ([]usagestats.UserUsageTrendPoint, error) {
	r.usersTrendCalls.Add(1)
	return []usagestats.UserUsageTrendPoint{{
		Date:       "2026-03-11",
		UserID:     1,
		Email:      "cache@test.dev",
		Requests:   2,
		Tokens:     20,
		Cost:       2,
		ActualCost: 1,
	}}, nil
}

func resetDashboardReadCachesForTest() {
	dashboardTrendCache = newSnapshotCache(30 * time.Second)
	dashboardUsersTrendCache = newSnapshotCache(30 * time.Second)
	dashboardAPIKeysTrendCache = newSnapshotCache(30 * time.Second)
	dashboardModelStatsCache = newSnapshotCache(30 * time.Second)
	dashboardGroupStatsCache = newSnapshotCache(30 * time.Second)
	dashboardSnapshotV2Cache = newSnapshotCache(30 * time.Second)
}

func TestDashboardHandler_GetUsageTrend_UsesCache(t *testing.T) {
	t.Cleanup(resetDashboardReadCachesForTest)
	resetDashboardReadCachesForTest()

	gin.SetMode(gin.TestMode)
	repo := &dashboardUsageRepoCacheProbe{}
	dashboardSvc := service.NewDashboardService(repo, nil, nil, nil)
	handler := NewDashboardHandler(dashboardSvc, nil)
	router := gin.New()
	router.GET("/admin/dashboard/trend", handler.GetUsageTrend)

	req1 := httptest.NewRequest(http.MethodGet, "/admin/dashboard/trend?start_date=2026-03-01&end_date=2026-03-07&granularity=day", nil)
	rec1 := httptest.NewRecorder()
	router.ServeHTTP(rec1, req1)
	require.Equal(t, http.StatusOK, rec1.Code)
	require.Equal(t, "miss", rec1.Header().Get("X-Snapshot-Cache"))

	req2 := httptest.NewRequest(http.MethodGet, "/admin/dashboard/trend?start_date=2026-03-01&end_date=2026-03-07&granularity=day", nil)
	rec2 := httptest.NewRecorder()
	router.ServeHTTP(rec2, req2)
	require.Equal(t, http.StatusOK, rec2.Code)
	require.Equal(t, "hit", rec2.Header().Get("X-Snapshot-Cache"))
	require.Equal(t, int32(1), repo.trendCalls.Load())
}

func TestDashboardHandler_GetSnapshotV2_IndependentCostSections(t *testing.T) {
	t.Cleanup(resetDashboardReadCachesForTest)
	resetDashboardReadCachesForTest()
	gin.SetMode(gin.TestMode)
	repo := &dashboardUsageRepoCacheProbe{}
	handler := NewDashboardHandler(service.NewDashboardService(repo, nil, nil, nil), nil, service.NewExtraCostService(&dashboardExtraCostProbe{}))
	router := gin.New()
	router.GET("/admin/dashboard/snapshot-v2", handler.GetSnapshotV2)

	const base = "/admin/dashboard/snapshot-v2?start_date=2026-03-11&end_date=2026-03-12&include_stats=false&include_model_stats=false"
	request := func(query string) string {
		rec := httptest.NewRecorder()
		router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, base+query, nil))
		require.Equal(t, http.StatusOK, rec.Code, rec.Body.String())
		return rec.Body.String()
	}
	response := request("&include_upstream_costs=false&include_upstream_cost_trend=false")
	require.NotContains(t, response, "upstream_costs")
	require.Contains(t, response, `"extra_cost":1.25`)
	require.EqualValues(t, 0, repo.costCalls.Load())
	require.EqualValues(t, 0, repo.costTrendCalls.Load())

	response = request("&include_trend=false&include_upstream_costs=true")
	require.Contains(t, response, "upstream_costs")
	require.EqualValues(t, 1, repo.costCalls.Load())
	require.EqualValues(t, 0, repo.costTrendCalls.Load())
	require.EqualValues(t, 1, repo.trendCalls.Load())

	request("")
	require.EqualValues(t, 2, repo.costCalls.Load())
	require.EqualValues(t, 1, repo.costTrendCalls.Load())
}

type dashboardScopedUsageRepo struct {
	dashboardUsageRepoCacheProbe
	filters []usagestats.UsageLogFilters
}

func (r *dashboardScopedUsageRepo) GetUsageTrendWithUsageFilters(_ context.Context, _, _ time.Time, _ string, filters usagestats.UsageLogFilters) ([]usagestats.TrendDataPoint, error) {
	r.filters = append(r.filters, filters)
	return nil, nil
}

func TestDashboardHandler_ReportSnapshotSeparatesUsageFilters(t *testing.T) {
	dashboardSnapshotV2ReportCache.Clear()
	t.Cleanup(dashboardSnapshotV2ReportCache.Clear)
	gin.SetMode(gin.TestMode)
	repo := &dashboardScopedUsageRepo{}
	handler := NewDashboardHandler(service.NewDashboardService(repo, nil, nil, nil), nil)
	router := gin.New()
	router.GET("/admin/dashboard/snapshot-v2", handler.GetSnapshotV2)

	const base = "/admin/dashboard/snapshot-v2?start_date=2026-03-11&end_date=2026-03-12&include_stats=false&include_model_stats=false&snapshot_mode=prefer"
	for _, tc := range []struct {
		query string
		cache string
	}{
		{"&upstream_config_id=41&request_id=req-a&billing_mode=token", "miss"},
		{"&upstream_config_id=42&request_id=req-a&billing_mode=token", "miss"},
		{"&upstream_config_id=42&request_id=req-b&billing_mode=token", "miss"},
		{"&upstream_config_id=42&request_id=req-b&billing_mode=image", "miss"},
		{"&upstream_config_id=42&request_id=req-b&billing_mode=image", "hit"},
	} {
		rec := httptest.NewRecorder()
		router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, base+tc.query, nil))
		require.Equal(t, http.StatusOK, rec.Code, rec.Body.String())
		require.Equal(t, tc.cache, rec.Header().Get("X-Snapshot-Cache"))
	}
	require.Len(t, repo.filters, 4)
	require.Equal(t, int64(41), repo.filters[0].UpstreamConfigID)
	require.Equal(t, int64(42), repo.filters[1].UpstreamConfigID)
	require.Equal(t, "req-a", repo.filters[1].RequestID)
	require.Equal(t, "req-b", repo.filters[2].RequestID)
	require.Equal(t, "token", repo.filters[2].BillingMode)
	require.Equal(t, "image", repo.filters[3].BillingMode)
	require.Zero(t, repo.costCalls.Load())
	require.Zero(t, repo.costTrendCalls.Load())
}

func TestDashboardHandler_GetUserUsageTrend_UsesCache(t *testing.T) {
	t.Cleanup(resetDashboardReadCachesForTest)
	resetDashboardReadCachesForTest()

	gin.SetMode(gin.TestMode)
	repo := &dashboardUsageRepoCacheProbe{}
	dashboardSvc := service.NewDashboardService(repo, nil, nil, nil)
	handler := NewDashboardHandler(dashboardSvc, nil)
	router := gin.New()
	router.GET("/admin/dashboard/users-trend", handler.GetUserUsageTrend)

	req1 := httptest.NewRequest(http.MethodGet, "/admin/dashboard/users-trend?start_date=2026-03-01&end_date=2026-03-07&granularity=day&limit=8", nil)
	rec1 := httptest.NewRecorder()
	router.ServeHTTP(rec1, req1)
	require.Equal(t, http.StatusOK, rec1.Code)
	require.Equal(t, "miss", rec1.Header().Get("X-Snapshot-Cache"))

	req2 := httptest.NewRequest(http.MethodGet, "/admin/dashboard/users-trend?start_date=2026-03-01&end_date=2026-03-07&granularity=day&limit=8", nil)
	rec2 := httptest.NewRecorder()
	router.ServeHTTP(rec2, req2)
	require.Equal(t, http.StatusOK, rec2.Code)
	require.Equal(t, "hit", rec2.Header().Get("X-Snapshot-Cache"))
	require.Equal(t, int32(1), repo.usersTrendCalls.Load())

	for _, tc := range []struct {
		metric, cache string
		calls         int32
	}{
		{"actual_cost", "miss", 2},
		{"actual_cost", "hit", 2},
		{"tokens", "hit", 2},
	} {
		req := httptest.NewRequest(http.MethodGet, "/admin/dashboard/users-trend?start_date=2026-03-01&end_date=2026-03-07&granularity=day&limit=8&metric="+tc.metric, nil)
		rec := httptest.NewRecorder()
		router.ServeHTTP(rec, req)
		require.Equal(t, http.StatusOK, rec.Code)
		require.Equal(t, tc.cache, rec.Header().Get("X-Snapshot-Cache"))
		require.Equal(t, tc.calls, repo.usersTrendCalls.Load())
	}
}
