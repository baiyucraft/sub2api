package admin

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/pagination"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

type upstreamConfigListHandlerRepo struct {
	service.UpstreamConfigRepository
	service.UpstreamOperationsRepository
	params  pagination.PaginationParams
	filter  service.UpstreamConfigListFilter
	configs []service.UpstreamConfig
}

func (r *upstreamConfigListHandlerRepo) List(_ context.Context, params pagination.PaginationParams, filter service.UpstreamConfigListFilter) ([]service.UpstreamConfig, *pagination.PaginationResult, error) {
	r.params = params
	r.filter = filter
	return r.configs, &pagination.PaginationResult{Total: int64(len(r.configs)), Page: params.Page, PageSize: params.PageSize}, nil
}

func (r *upstreamConfigListHandlerRepo) GetUpstreamSettings(context.Context) (*service.UpstreamSettings, error) {
	return &service.UpstreamSettings{BalanceLowThresholdCNY: 10}, nil
}

func TestUpstreamConfigListHandlerPassesFiltersAndSort(t *testing.T) {
	gin.SetMode(gin.TestMode)
	repo := &upstreamConfigListHandlerRepo{}
	handler := NewUpstreamConfigHandler(service.NewUpstreamConfigService(repo, nil, nil))
	router := gin.New()
	router.GET("/admin/upstream-configs", handler.List)

	recorder := httptest.NewRecorder()
	request := httptest.NewRequest(http.MethodGet, "/admin/upstream-configs?page=2&page_size=30&provider=newapi&status=active&search=main&sort_by=balance_cny&sort_order=desc", nil)
	router.ServeHTTP(recorder, request)

	require.Equal(t, http.StatusOK, recorder.Code)
	require.Equal(t, pagination.PaginationParams{Page: 2, PageSize: 30, SortBy: "balance_cny", SortOrder: "desc"}, repo.params)
	require.Equal(t, service.UpstreamConfigListFilter{
		Provider:             "newapi",
		Status:               "active",
		Search:               "main",
		BalanceSortAvailable: true,
	}, repo.filter)
}

func TestUpstreamConfigListHandlerUsesCurrentProviderBalanceTime(t *testing.T) {
	gin.SetMode(gin.TestMode)
	now := time.Now().UTC()
	fresh := now.Add(-time.Hour).Format(time.RFC3339)
	stale := now.Add(-48 * time.Hour).Format(time.RFC3339)
	tests := []struct {
		name, provider, sub2apiTime, newAPITime string
		balance                                 float64
		available, low                          bool
		reason                                  string
	}{
		{"fresh Sub2API with stale New API", service.UpstreamProviderSub2API, fresh, stale, 53.58, true, false, ""},
		{"fresh Kedaya below threshold", service.UpstreamProviderKedaya, fresh, stale, 5, true, true, ""},
		{"stale Sub2API with fresh New API", service.UpstreamProviderSub2API, stale, fresh, 5, false, false, "stale_snapshot"},
		{"fresh New API with stale Sub2API", service.UpstreamProviderNewAPI, stale, fresh, 10, true, false, ""},
		{"stale New API with fresh Sub2API", service.UpstreamProviderNewAPI, fresh, stale, 5, false, false, "stale_snapshot"},
		{"missing New API with fresh Sub2API", service.UpstreamProviderNewAPI, fresh, "", 5, false, false, "no_snapshot"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			extra := map[string]any{
				"balance_cny":               tt.balance,
				"sub2api_balance_synced_at": tt.sub2apiTime,
			}
			if tt.newAPITime != "" {
				extra["upstream_provider_snapshot"] = map[string]any{"synced_at": tt.newAPITime}
			}
			repo := &upstreamConfigListHandlerRepo{configs: []service.UpstreamConfig{{Provider: tt.provider, Extra: extra}}}
			handler := NewUpstreamConfigHandler(service.NewUpstreamConfigService(repo, nil, nil))
			router := gin.New()
			router.GET("/admin/upstream-configs", handler.List)

			recorder := httptest.NewRecorder()
			router.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, "/admin/upstream-configs", nil))

			require.Equal(t, http.StatusOK, recorder.Code)
			var response struct {
				Data struct {
					Items []service.UpstreamConfig `json:"items"`
				} `json:"data"`
			}
			require.NoError(t, json.Unmarshal(recorder.Body.Bytes(), &response))
			require.Len(t, response.Data.Items, 1)
			item := response.Data.Items[0]
			require.Equal(t, &tt.balance, item.BalanceCNY)
			require.Equal(t, tt.available, item.BalanceAvailable)
			require.Equal(t, tt.low, item.BalanceLow)
			require.Equal(t, tt.reason, item.BalanceUnavailableReason)
		})
	}
}

var _ service.UpstreamConfigRepository = (*upstreamConfigListHandlerRepo)(nil)
var _ service.UpstreamSettingsReader = (*upstreamConfigListHandlerRepo)(nil)
var _ service.UpstreamOperationsRepository = (*upstreamConfigListHandlerRepo)(nil)
