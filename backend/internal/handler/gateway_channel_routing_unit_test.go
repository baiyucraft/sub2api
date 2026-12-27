//go:build unit

package handler

import (
	"compress/gzip"
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	"github.com/Wei-Shaw/sub2api/internal/pkg/tlsfingerprint"
	middleware "github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

func TestGatewayChannelMappingSelectsMappedModel(t *testing.T) {
	gin.SetMode(gin.TestMode)
	const from, to = "claude-public-alias", "claude-sonnet-4-5"
	for _, endpoint := range []struct {
		path, content string
		call          func(*GatewayHandler, *gin.Context)
	}{
		{"/v1/messages", `"messages":[{"role":"user","content":"hi"}],"max_tokens":32`, (*GatewayHandler).Messages},
		{"/v1/messages/count_tokens", `"messages":[{"role":"user","content":"hi"}]`, (*GatewayHandler).CountTokens},
		{"/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`, (*GatewayHandler).ChatCompletions},
		{"/v1/responses", `"input":"hi"`, (*GatewayHandler).Responses},
	} {
		t.Run(endpoint.path, func(t *testing.T) {
			for _, fallback := range []bool{false, true} {
				if fallback && (endpoint.path == "/v1/messages" || endpoint.path == "/v1/messages/count_tokens") {
					continue
				}
				name := "same group"
				if fallback {
					name = "Claude Code fallback"
				}
				t.Run(name, func(t *testing.T) {
					upstream := &gatewayChannelRoutingUpstream{}
					h, apiKey := newGatewayChannelRoutingFixture(t, from, to, gatewayChannelRoutingFixtureOptions{fallback: fallback, upstream: upstream})
					recorder := httptest.NewRecorder()
					c, _ := gin.CreateTestContext(recorder)
					ctx := context.WithValue(context.Background(), ctxkey.Group, apiKey.Group)
					body := `{"model":"` + from + `",` + endpoint.content + `}`
					c.Request = httptest.NewRequest(http.MethodPost, endpoint.path, strings.NewReader(body)).WithContext(ctx)
					c.Request.Header.Set("Content-Type", "application/json")
					c.Set(string(middleware.ContextKeyAPIKey), apiKey)
					c.Set(string(middleware.ContextKeyUser), middleware.AuthSubject{UserID: apiKey.UserID, Concurrency: 10})

					endpoint.call(h, c)
					require.Equal(t, http.StatusOK, recorder.Code, recorder.Body.String())
					require.Equal(t, []string{to}, upstream.models)
					accountID, ok := c.Get(opsAccountIDKey)
					require.True(t, ok)
					require.Equal(t, int64(9412), accountID)
				})
			}
		})
	}
}

func TestGatewayChannelMappingKeepsFallbackBillingChannel(t *testing.T) {
	const from, to = "claude-public-alias", "claude-sonnet-4-5"
	h, apiKey := newGatewayChannelRoutingFixture(t, from, to, gatewayChannelRoutingFixtureOptions{fallback: true})
	ctx := context.WithValue(context.Background(), ctxkey.Group, apiKey.Group)
	_, route := h.resolveGatewayChannelRoute(ctx, apiKey, from)
	require.Equal(t, int64(9401), *route.groupID(apiKey))
	require.Equal(t, to, route.mapping.MappedModel)
	fields := route.usageFields(nil, from, to)
	require.Equal(t, int64(9420), fields.ChannelID)
	require.Equal(t, service.BillingModelSourceRequested, fields.BillingModelSource)
	require.Equal(t, from, fields.OriginalModel)
	require.Equal(t, from+"→"+to, fields.ModelMappingChain)
}

func TestGatewayChannelMappingRefreshesAfterPromptTooLong(t *testing.T) {
	gin.SetMode(gin.TestMode)
	const from, to = "claude-public-alias", "claude-sonnet-4-5"
	upstream := &gatewayChannelRoutingUpstream{promptTooLongAccountID: 9410}
	usage := &openAIWSUsageHandlerUsageLogRepoStub{created: make(chan *service.UsageLog, 2)}
	h, apiKey := newGatewayChannelRoutingFixture(t, from, to, gatewayChannelRoutingFixtureOptions{
		promptTooLongFallback: true,
		upstream:              upstream,
		usage:                 usage,
	})
	recorder := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(recorder)
	ctx := context.WithValue(context.Background(), ctxkey.Group, apiKey.Group)
	body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hi"}],"max_tokens":32}`, from)
	c.Request = httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(body)).WithContext(ctx)
	c.Request.Header.Set("Content-Type", "application/json")
	c.Set(string(middleware.ContextKeyAPIKey), apiKey)
	c.Set(string(middleware.ContextKeyUser), middleware.AuthSubject{UserID: apiKey.UserID, Concurrency: 10})

	h.Messages(c)

	require.Equal(t, http.StatusOK, recorder.Code, recorder.Body.String())
	require.Equal(t, []string{"claude-original-target", to}, upstream.models)
	require.Len(t, usage.created, 1)
	log := <-usage.created
	require.Equal(t, int64(9412), log.AccountID)
	require.NotNil(t, log.GroupID)
	require.Equal(t, *apiKey.Group.FallbackGroupIDOnInvalidRequest, *log.GroupID)
	require.NotNil(t, log.ChannelID)
	require.Equal(t, int64(9421), *log.ChannelID)
	require.Equal(t, from, log.RequestedModel)
}

func TestGatewayChannelMappingUsesMappedModelForPriorityAndStickySessions(t *testing.T) {
	const from, to = "claude-public-alias", "claude-sonnet-4-5"
	for _, tc := range []struct {
		name    string
		options gatewayChannelRoutingFixtureOptions
		wantID  int64
	}{
		{name: "group priority uses the mapped model", options: gatewayChannelRoutingFixtureOptions{preferMappedAccount: true}, wantID: 9414},
		{name: "sticky account supports the source only", options: gatewayChannelRoutingFixtureOptions{stickyAccountID: 9411}, wantID: 9412},
		{name: "sticky account is cooling down for the mapped model", options: gatewayChannelRoutingFixtureOptions{stickyAccountID: 9412, mappedAccountCooldown: true}, wantID: 9414},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tc.options.loadAware = true
			h, apiKey := newGatewayChannelRoutingFixture(t, from, to, tc.options)
			ctx := context.WithValue(context.Background(), ctxkey.Group, apiKey.Group)
			ctx, route := h.resolveGatewayChannelRoute(ctx, apiKey, from)
			selection, err := h.gatewayService.SelectAccountWithLoadAwareness(ctx, apiKey.GroupID, "sticky", route.mapping.MappedModel, nil, "", 0)
			require.NoError(t, err)
			if selection.ReleaseFunc != nil {
				defer selection.ReleaseFunc()
			}
			require.Equal(t, tc.wantID, selection.Account.ID)
		})
	}
}

type gatewayChannelRoutingFixtureOptions struct {
	fallback              bool
	promptTooLongFallback bool
	loadAware             bool
	preferMappedAccount   bool
	stickyAccountID       int64
	mappedAccountCooldown bool
	upstream              service.HTTPUpstream
	usage                 service.UsageLogRepository
}

type gatewayChannelRoutingUpstream struct {
	models                 []string
	promptTooLongAccountID int64
}

func (u *gatewayChannelRoutingUpstream) Do(req *http.Request, _ string, accountID int64, _ int) (*http.Response, error) {
	var reader io.Reader = req.Body
	if req.Header.Get("Content-Encoding") == "gzip" {
		zr, err := gzip.NewReader(reader)
		if err != nil {
			return nil, err
		}
		defer zr.Close()
		reader = zr
	}
	payload, err := io.ReadAll(reader)
	if err != nil {
		return nil, err
	}
	model := gjson.GetBytes(payload, "model").String()
	u.models = append(u.models, model)
	if u.promptTooLongAccountID != 0 && accountID == u.promptTooLongAccountID {
		return &http.Response{
			StatusCode: http.StatusBadRequest,
			Header:     http.Header{"Content-Type": {"application/json"}},
			Body:       io.NopCloser(strings.NewReader(`{"error":{"message":"Prompt is too long"}}`)),
		}, nil
	}
	contentType := "application/json"
	body := fmt.Sprintf(`{"id":"msg_test","type":"message","role":"assistant","model":%q,"content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`, model)
	if strings.HasSuffix(req.URL.Path, "/count_tokens") {
		body = `{"input_tokens":1}`
	} else if gjson.GetBytes(payload, "stream").Bool() {
		contentType = "text/event-stream"
		body = strings.Join([]string{
			"event: message_start",
			fmt.Sprintf(`data: {"type":"message_start","message":{"id":"msg_test","type":"message","role":"assistant","model":%q,"content":[],"usage":{"input_tokens":1}}}`, model),
			"",
			"event: message_delta",
			`data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}`,
			"",
			"event: message_stop",
			`data: {"type":"message_stop"}`,
			"", "",
		}, "\n")
	}
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": {contentType}},
		Body:       io.NopCloser(strings.NewReader(body)),
	}, nil
}

func (u *gatewayChannelRoutingUpstream) DoWithTLS(req *http.Request, proxyURL string, accountID int64, concurrency int, _ *tlsfingerprint.Profile) (*http.Response, error) {
	return u.Do(req, proxyURL, accountID, concurrency)
}

func newGatewayChannelRoutingFixture(t *testing.T, from, to string, opts gatewayChannelRoutingFixtureOptions) (*GatewayHandler, *service.APIKey) {
	t.Helper()
	primary := &service.Group{ID: 9400, Hydrated: true, Platform: service.PlatformAnthropic, Status: service.StatusActive}
	target := primary
	if opts.fallback || opts.promptTooLongFallback {
		target = &service.Group{ID: 9401, Hydrated: true, Platform: service.PlatformAnthropic, Status: service.StatusActive}
	}
	if opts.fallback {
		primary.ClaudeCodeOnly = true
		primary.FallbackGroupID = &target.ID
	}
	if opts.promptTooLongFallback {
		primary.FallbackGroupIDOnInvalidRequest = &target.ID
	}
	if opts.preferMappedAccount {
		target.ModelRoutingEnabled = true
		target.ModelRouting = map[string][]int64{from: {9412}, to: {9414}}
	}
	newAccount := func(id int64, priority int, model string) *service.Account {
		return &service.Account{
			ID: id, Platform: service.PlatformAnthropic, Type: service.AccountTypeAPIKey,
			Status: service.StatusActive, Schedulable: true, Concurrency: 1, Priority: priority,
			AccountGroups: []service.AccountGroup{{AccountID: id, GroupID: target.ID}},
			Credentials:   map[string]any{"api_key": "test-key", "model_mapping": map[string]any{model: model}},
		}
	}
	channel := service.Channel{
		ID: 9421, Status: service.StatusActive, GroupIDs: []int64{target.ID},
		ModelMapping:       map[string]map[string]string{service.PlatformAnthropic: {from: to, to: "claude-third-model"}},
		BillingModelSource: service.BillingModelSourceRequested, RestrictModels: true,
		ModelPricing: []service.ChannelModelPricing{{Platform: service.PlatformAnthropic, Models: []string{from}}},
	}
	channels := []service.Channel{channel}
	const primaryModel = "claude-original-target"
	if target != primary {
		channels = append(channels, service.Channel{
			ID: 9420, Status: service.StatusActive, GroupIDs: []int64{primary.ID},
			ModelMapping:       map[string]map[string]string{service.PlatformAnthropic: {from: primaryModel}},
			BillingModelSource: service.BillingModelSourceRequested,
		})
	}
	channelService := service.NewChannelService(&openAIWSUsageHandlerChannelRepoStub{
		channels: channels, groupPlatforms: map[int64]string{primary.ID: primary.Platform, target.ID: target.Platform},
	}, nil, nil, nil, nil)
	groupRepo := &groupMapRepo{fakeGroupRepo: &fakeGroupRepo{}, groups: map[int64]*service.Group{primary.ID: primary, target.ID: target}}
	mappedAccount := newAccount(9412, 2, to)
	if opts.mappedAccountCooldown {
		mappedAccount.Extra = map[string]any{"model_rate_limits": map[string]any{
			to: map[string]any{"rate_limit_reset_at": time.Now().Add(time.Hour).UTC().Format(time.RFC3339)},
		}}
	}
	accounts := []*service.Account{
		newAccount(9411, 1, from), mappedAccount, newAccount(9413, 1, "claude-third-model"), newAccount(9414, 3, to),
	}
	if opts.promptTooLongFallback {
		accounts = append(accounts, &service.Account{
			ID: 9410, Platform: service.PlatformAntigravity, Type: service.AccountTypeOAuth,
			Status: service.StatusActive, Schedulable: true, Concurrency: 1,
			AccountGroups: []service.AccountGroup{{AccountID: 9410, GroupID: primary.ID}},
			Extra:         map[string]any{"mixed_scheduling": true},
			Credentials: map[string]any{
				"access_token": "test-token", "project_id": "test-project",
				"model_mapping": map[string]any{primaryModel: primaryModel},
			},
		})
	}
	schedulerCache := &groupScopedSchedulerCache{fakeSchedulerCache: &fakeSchedulerCache{accounts: accounts}}
	cfg := &config.Config{RunMode: config.RunModeSimple}
	cfg.Gateway.Scheduling.LoadBatchEnabled = opts.loadAware
	billing := service.NewBillingCacheService(nil, nil, nil, nil, nil, nil, cfg, nil)
	t.Cleanup(billing.Stop)
	concurrency := service.NewConcurrencyService(&fakeConcurrencyCache{})
	var cache service.GatewayCache
	if opts.stickyAccountID != 0 {
		cache = &stickyWritebackCache{accountID: opts.stickyAccountID}
	}
	gateway := service.NewGatewayService(
		nil, groupRepo, opts.usage, nil, nil, nil, nil, cache, cfg,
		service.NewSchedulerSnapshotService(schedulerCache, nil, nil, nil, nil),
		concurrency, service.NewBillingService(cfg, nil), nil, billing, nil, opts.upstream, &service.DeferredService{}, nil, nil, nil, nil, nil, nil, channelService, nil, nil, nil, nil,
	)
	h := &GatewayHandler{
		gatewayService: gateway, billingCacheService: billing,
		concurrencyHelper:  NewConcurrencyHelper(concurrency, SSEPingFormatClaude, 0),
		maxAccountSwitches: 1, cfg: cfg,
	}
	if opts.promptTooLongFallback {
		h.antigravityGatewayService = service.NewAntigravityGatewayService(
			nil, nil, nil, &service.AntigravityTokenProvider{}, nil, opts.upstream, nil, nil,
		)
	}
	key := &service.APIKey{
		ID: 9430, UserID: 9431, GroupID: &primary.ID, Group: primary, Status: service.StatusActive,
		User: &service.User{ID: 9431, Concurrency: 10, Balance: 100},
	}
	return h, key
}
