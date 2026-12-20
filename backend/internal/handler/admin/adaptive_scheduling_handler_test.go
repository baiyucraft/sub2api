package admin

import (
	"context"
	"encoding/json"
	"maps"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func adaptiveRequestHTTP(t *testing.T, handler gin.HandlerFunc, path, body string, status int) (map[string]any, map[string]any) {
	t.Helper()
	rec := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(rec)
	c.Params = gin.Params{{Key: "id", Value: "7"}}
	method := http.MethodPut
	if body == "" {
		method = http.MethodGet
	}
	c.Request = httptest.NewRequest(method, path, strings.NewReader(body))
	c.Request.Header.Set("Content-Type", "application/json")
	handler(c)
	require.Equal(t, status, rec.Code, rec.Body.String())
	var resp struct {
		Data map[string]any `json:"data"`
	}
	require.NoError(t, json.Unmarshal(rec.Body.Bytes(), &resp))
	return resp.Data, c.GetStringMap("audit_extra")
}

func TestAdaptiveSchedulingManagementHTTP(t *testing.T) {
	repo := &upstreamManagementPlatformsSettingRepo{values: map[string]string{}}
	svc := service.NewUpstreamConfigService(nil, nil, nil)
	settings := service.NewSettingService(repo, nil)
	svc.SetHealthProbeDependencies(nil, settings)
	h := NewUpstreamConfigHandler(svc)
	data, _ := adaptiveRequestHTTP(t, h.GetUpstreamManagementSettings, "/settings", "", 200)
	cfg := data["adaptive_scheduling"].(map[string]any)
	require.Equal(t, map[string]any{
		"enabled": true, "route_health": true, "account_breaker": true, "recent_overload": true,
		"low_rate_first": false, "adaptive_concurrency": false,
		"route_cooldown_seconds": float64(15), "account_cooldown_seconds": float64(60), "overload_seconds": float64(60),
	}, cfg)
	for _, raw := range []string{
		`false`, `null`, `{"route_health":null}`, `{"enabled":"false"}`, `{"unknown":true}`, `{"route_cooldown_seconds":1.5}`,
		`{"route_cooldown_seconds":0}`, `{"route_cooldown_seconds":301}`, `{"account_cooldown_seconds":901}`, `{"overload_seconds":86401}`,
	} {
		adaptiveRequestHTTP(t, h.PutUpstreamManagementSettings, "/settings", `{"adaptive_scheduling":`+raw+`}`, 400)
	}
	require.Zero(t, repo.writes)
	data, audit := adaptiveRequestHTTP(t, h.PutUpstreamManagementSettings, "/settings", `{"adaptive_scheduling":{"enabled":false,"route_health":false,"low_rate_first":true,"route_cooldown_seconds":49}}`, 200)
	cfg = data["adaptive_scheduling"].(map[string]any)
	require.Equal(t, false, cfg["enabled"])
	require.Equal(t, true, cfg["account_breaker"])
	require.Equal(t, false, audit["adaptive_scheduling_enabled"])
	require.Equal(t, true, audit["low_rate_first"])
	first := repo.values[service.SettingKeyAdaptiveScheduling]
	require.NotEmpty(t, first)
	adaptiveRequestHTTP(t, h.PutUpstreamManagementSettings, "/settings", `{}`, 200)
	adaptiveRequestHTTP(t, h.PutUpstreamManagementSettings, "/probe-settings", `{"adaptive_scheduling":{"enabled":true}}`, 200)
	require.Equal(t, first, repo.values[service.SettingKeyAdaptiveScheduling])
	adaptiveRequestHTTP(t, h.PutUpstreamManagementSettings, "/settings", `{"adaptive_scheduling":{"adaptive_concurrency":true}}`, 200)
	got := settings.AdaptiveSettings(context.Background())
	require.False(t, got.Enabled)
	require.False(t, got.RouteHealth)
	require.True(t, got.AdaptiveConcurrency)
	require.Equal(t, 49, got.RouteCooldownSeconds)
}

type adaptiveGroupRepo struct {
	row    service.GroupSchedulingProtectionPolicyRecord
	writes int
}

func (r *adaptiveGroupRepo) Get(context.Context, int64) (*service.GroupSchedulingProtectionPolicyRecord, error) {
	copy := r.row
	return &copy, nil
}
func (r *adaptiveGroupRepo) List(context.Context) ([]service.GroupSchedulingProtectionPolicyRecord, error) {
	return []service.GroupSchedulingProtectionPolicyRecord{r.row}, nil
}
func (r *adaptiveGroupRepo) Put(_ context.Context, _ int64, w service.GroupSchedulingProtectionPolicyWrite) (bool, error) {
	r.writes++
	if w.LowRateFirst != nil || w.ClearLowRateFirst {
		r.row.LowRateFirst = w.LowRateFirst
	}
	return true, nil
}

func TestAdaptiveSchedulingGroupPolicyHTTP(t *testing.T) {
	repo := &adaptiveGroupRepo{row: service.GroupSchedulingProtectionPolicyRecord{TTFT: service.GroupTTFTGuardPolicyRecord{GroupID: 7, GroupName: "primary", GroupPlatform: service.PlatformOpenAI}}}
	settings := service.NewSettingService(nil, nil)
	h := &GroupHandler{}
	h.SetSchedulingProtectionPolicyService(service.NewGroupSchedulingProtectionPolicyService(repo, settings, nil, nil))
	path := "/groups/7/upstream-protection-policy"
	const base = `{"ttft":{"mode":"inherit"},"cache":{"mode":"inherit"},"priority":"inherit"`
	id := int64(7)
	for _, tc := range []struct {
		suffix    string
		want      any
		effective bool
	}{
		{`,"low_rate_first":true}`, true, true},
		{`}`, true, true},
		{`,"low_rate_first":false}`, false, false},
		{`}`, false, false},
		{`,"low_rate_first":null}`, nil, false},
	} {
		data, audit := adaptiveRequestHTTP(t, h.PutSchedulingProtectionPolicy, path, base+tc.suffix, 200)
		require.Equal(t, tc.want, data["low_rate_first"])
		if tc.want == nil {
			require.Equal(t, true, audit["low_rate_first_inherit"])
		} else if tc.suffix != "}" {
			require.Equal(t, tc.want, audit["low_rate_first"])
		}
		data, _ = adaptiveRequestHTTP(t, h.GetSchedulingProtectionPolicy, path, "", 200)
		require.Equal(t, tc.want, data["low_rate_first"])
		require.Equal(t, tc.effective, service.LowRateFirstEnabled(context.Background(), &id, settings))
	}
	adaptiveRequestHTTP(t, h.PutSchedulingProtectionPolicy, path, base+`,"low_rate_first":"false"}`, 400)
	require.Equal(t, 5, repo.writes)
}

type adaptiveConfigRepo struct {
	service.UpstreamConfigRepository
	cfg    service.UpstreamConfig
	writes int
}

func (r *adaptiveConfigRepo) GetByID(context.Context, int64) (*service.UpstreamConfig, error) {
	cfg := r.cfg
	cfg.Extra = maps.Clone(cfg.Extra)
	return &cfg, nil
}
func (r *adaptiveConfigRepo) Update(_ context.Context, cfg *service.UpstreamConfig) error {
	r.cfg = *cfg
	r.writes++
	return nil
}

type adaptiveAdminAccount struct {
	service.AdminService
	account service.Account
}

func (r *adaptiveAdminAccount) UpdateAccount(_ context.Context, _ int64, input *service.UpdateAccountInput) (*service.Account, error) {
	if err := service.ValidateAccountAdaptiveConcurrency(&r.account, input.Extra); err != nil {
		return nil, err
	}
	r.account.Extra = input.Extra
	return &r.account, nil
}

func TestAdaptiveSchedulingExtraHTTP(t *testing.T) {
	repo := &adaptiveConfigRepo{cfg: service.UpstreamConfig{ID: 7, Name: "one", SiteURL: "https://example.invalid", Provider: service.UpstreamProviderOther, Extra: map[string]any{service.UpstreamSchedulerConcurrencyOverrideKey: 8}}}
	up := NewUpstreamConfigHandler(service.NewUpstreamConfigService(repo, nil, nil))
	acct := &adaptiveAdminAccount{account: service.Account{ID: 7, Type: service.AccountTypeOAuth, Platform: service.PlatformAnthropic, Concurrency: 8}}
	accountHandler := &AccountHandler{adminService: acct}
	for _, handler := range []gin.HandlerFunc{up.Update, accountHandler.Update} {
		for _, body := range []string{
			`{"extra":{"adaptive_concurrency":{"enabled":true,"start":9}}}`,
			`{"extra":{"adaptive_concurrency":{"enabled":true,"start":1,"debug":true}}}`,
			`{"extra":{"adaptive_concurrency":{"enabled":false,"start":"1"}}}`,
			`{"extra":{"adaptive_scheduling":{"route_state":"healthy"}}}`,
		} {
			_, audit := adaptiveRequestHTTP(t, handler, "/config/7", body, 400)
			require.Empty(t, audit)
		}
		data, audit := adaptiveRequestHTTP(t, handler, "/config/7", `{"extra":{"adaptive_concurrency":{"enabled":true,"start":3}}}`, 200)
		require.Equal(t, map[string]any{"enabled": true, "start": float64(3)}, data["extra"].(map[string]any)["adaptive_concurrency"])
		require.Equal(t, map[string]any{"adaptive_concurrency_enabled": true, "adaptive_concurrency_start": 3}, audit)
	}
	require.Equal(t, 1, repo.writes)
	acct.account.Type = service.AccountTypeAPIKey
	adaptiveRequestHTTP(t, accountHandler.Update, "/accounts/7", `{"extra":{"adaptive_concurrency":{"enabled":true,"start":0}}}`, 400)
}
