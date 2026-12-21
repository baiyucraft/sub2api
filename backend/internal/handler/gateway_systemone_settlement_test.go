//go:build unit

package handler

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	middleware "github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

type systemOneSettlementChannelRepo struct {
	service.ChannelRepository
	ch       service.Channel
	platform string
}

func (r *systemOneSettlementChannelRepo) ListAll(context.Context) ([]service.Channel, error) {
	return []service.Channel{r.ch}, nil
}
func (r *systemOneSettlementChannelRepo) GetGroupPlatforms(context.Context, []int64) (map[int64]string, error) {
	return map[int64]string{9300: r.platform}, nil
}

type systemOneSettlementSubscriptions struct {
	service.UserSubscriptionRepository
	sub    *service.UserSubscription
	groups []int64
}

func (s *systemOneSettlementSubscriptions) GetActiveByUserIDAndGroupID(_ context.Context, userID, groupID int64) (*service.UserSubscription, error) {
	s.groups = append(s.groups, groupID)
	return s.sub, nil
}

type systemOneSettlementRates struct {
	service.UserGroupRateRepository
}

func (*systemOneSettlementRates) GetPercentByUserAndGroupStrict(context.Context, int64, int64) (*float64, error) {
	return nil, nil
}
func (*systemOneSettlementRates) GetRPMOverrideByUserAndGroup(context.Context, int64, int64) (*int, error) {
	return nil, nil
}

type systemOneSettlementUsage struct {
	service.UsageLogRepository
	logs []*service.UsageLog
}

func (s *systemOneSettlementUsage) Create(_ context.Context, row *service.UsageLog) (bool, error) {
	s.logs = append(s.logs, row)
	return true, nil
}

type systemOneSettlementBilling struct {
	service.UsageBillingRepository
	commands []*service.UsageBillingCommand
}

func (s *systemOneSettlementBilling) Apply(_ context.Context, cmd *service.UsageBillingCommand) (*service.UsageBillingApplyResult, error) {
	s.commands = append(s.commands, cmd)
	return &service.UsageBillingApplyResult{Applied: true}, nil
}

// Invoke the real handler with the context the group-mapping and composite middleware leave behind.
// P is the public alias, A is the inbound handler model, B the channel target, C the wire model.
// Deliberately use synthetic names outside the global fallback price list.
func TestSystemOneChannelSettlement(t *testing.T) {
	const a = "route-route-a"
	const b = "route-channel-b"
	const p = "route-public-p"
	const c1 = "route-wire-c1"
	const c2 = "route-wire-c2"
	const body = `{"model":"route-route-a","state":{"model":"stay"},"questions":{"q":{"type":"noul","instructions":"Evaluate"}}}`
	const success = `{"model":"route-reported","answers":{"q":{"type":"noul"}},"usage":{"input_tokens":12,"output_tokens":2}}`
	for _, tc := range []struct {
		name                       string
		channel, composite, retry  bool
		originalPrice, targetPrice string
		wire                       []string
		status                     int
	}{
		{"control_original_subscription", false, false, false, a, a, []string{a}, 200},
		{"cancel_after_response", false, false, false, a, a, []string{a}, 200},
		{"original_price_only", false, false, false, a, "", []string{a}, 200},
		{"target_price_only", false, false, false, "", a, nil, 400},
		{"unpriced_no_io", false, false, false, "", "", nil, 400},
		{"channel_identity_B_equals_C", true, false, false, b, b, []string{b}, 200},
		{"channel_retry_C1_to_C2", true, false, true, b, b, []string{c1, c2}, 200},
		{"only_public_priced_but_channel_mapped", true, true, false, p, "", nil, 400},
		{"public_P_route_A_channel_B_account_C", true, true, true, p, "", []string{c1, c2}, 200},
	} {
		t.Run(tc.name, func(t *testing.T) {
			price := func(name string) []service.ChannelModelPricing {
				if name == "" {
					return nil
				}
				in, out := 0.01, 0.02
				return []service.ChannelModelPricing{{Platform: service.PlatformTypeSafe, Models: []string{name}, BillingMode: service.BillingModeToken, InputPrice: &in, OutputPrice: &out}}
			}
			group := &service.Group{ID: 9300, Hydrated: true, Platform: service.PlatformTypeSafe, Status: service.StatusActive, RateMultiplier: 9, ModelPricing: price(tc.targetPrice)}
			original := &service.Group{ID: 9700, Hydrated: true, Platform: service.PlatformTypeSafe, Status: service.StatusActive, SubscriptionType: service.SubscriptionTypeSubscription, RateMultiplier: 2, ModelPricing: price(tc.originalPrice)}
			ch := service.Channel{ID: 9611, Status: service.StatusActive, GroupIDs: []int64{group.ID}, BillingModelSource: service.BillingModelSourceChannelMapped}
			if tc.composite {
				group.Platform = service.PlatformComposite
				if tc.name != "only_public_priced_but_channel_mapped" {
					ch.BillingModelSource = service.BillingModelSourceRequested
				}
			}
			if tc.channel {
				ch.ModelMapping = map[string]map[string]string{service.PlatformTypeSafe: {a: b, b: "route-do-not-map-twice"}}
			}
			channels := service.NewChannelService(&systemOneSettlementChannelRepo{ch: ch, platform: group.Platform}, nil, nil, nil, nil)
			cfg := &config.Config{RunMode: config.RunModeStandard}
			cfg.Default.RateMultiplier = 1
			cfg.Gateway.MaxBodySize = 1 << 20
			cfg.Gateway.Scheduling.FallbackWaitTimeout = 20 * time.Millisecond
			cfg.Gateway.Scheduling.FallbackMaxWaiting = 2
			sub := &service.UserSubscription{ID: 9701, UserID: 9303, GroupID: original.ID, Status: service.SubscriptionStatusActive, ExpiresAt: time.Now().Add(time.Hour)}
			subscriptions := &systemOneSettlementSubscriptions{sub: sub}
			logs := &systemOneSettlementUsage{}
			billingRepo := &systemOneSettlementBilling{}
			rates := &systemOneSettlementRates{}
			billing := service.NewBillingCacheService(nil, nil, subscriptions, nil, nil, rates, cfg, nil)
			t.Cleanup(billing.Stop)
			prices := service.NewBillingService(cfg, nil)
			resolver := service.NewModelPricingResolver(channels, prices)
			cache := &systemOneForkConcurrencyCache{}
			concurrency := service.NewConcurrencyService(cache)
			repo := &systemOneForkAccountRepo{}
			accounts := []*service.Account{systemOneForkAccount(1, true)}
			if tc.retry {
				accounts = append(accounts, systemOneForkAccount(2, true))
			}
			for i, acct := range accounts {
				if tc.channel {
					wire := b
					if tc.retry {
						wire = []string{c1, c2}[i]
					}
					acct.Credentials["model_mapping"] = map[string]any{b: wire}
					acct.Extra = map[string]any{"allowed_models": []any{b}}
				} else {
					acct.Credentials["model_mapping"] = map[string]any{a: a}
				}
			}
			snapshot := service.NewSchedulerSnapshotService(&fakeSchedulerCache{accounts: accounts}, nil, repo, nil, nil)
			var wires []string
			var cancel context.CancelFunc
			var ids []int64
			transport := &systemOneForkUpstream{do: func(req *http.Request, id int64) (*http.Response, error) {
				sent, err := io.ReadAll(req.Body)
				require.NoError(t, err)
				wires = append(wires, gjson.GetBytes(sent, "model").String())
				ids = append(ids, id)
				require.Equal(t, "stay", gjson.GetBytes(sent, "state.model").String())
				require.Equal(t, "/v1/systemone", req.URL.Path)
				if tc.retry && len(wires) == 1 {
					return systemOneForkResponse(429, "1"), nil
				}
				resp := systemOneForkResponse(200, "")
				resp.Header.Set("X-Request-Id", "systemOneSettlement-fixture")
				resp.Body = io.NopCloser(strings.NewReader(success))
				if tc.name == "cancel_after_response" {
					cancel()
				}
				return resp, nil
			}}
			gateway := service.NewGatewayService(repo, &fakeGroupRepo{group: group}, logs, billingRepo, nil, subscriptions, rates, nil, cfg, snapshot, concurrency, prices, nil, billing, nil, transport, service.NewDeferredService(repo, nil, time.Minute), nil, nil, nil, nil, nil, nil, channels, resolver, nil, nil, nil)
			h := &GatewayHandler{gatewayService: gateway, billingCacheService: billing, settingService: service.NewSettingService(nil, cfg), concurrencyHelper: NewConcurrencyHelper(concurrency, SSEPingFormatClaude, 0), maxAccountSwitches: 3, cfg: cfg}
			c, w := newSystemOneHandlerContext(body)
			user := &service.User{ID: sub.UserID, Concurrency: 10, Balance: 100}
			key := &service.APIKey{ID: 9302, UserID: user.ID, User: user, GroupID: &group.ID, Group: group, Status: service.StatusActive}
			authKey := *key
			authKey.GroupID = &original.ID
			authKey.Group = original
			ctx := context.WithValue(c.Request.Context(), ctxkey.Group, group)
			ctx, cancel = context.WithCancel(ctx)
			defer cancel()
			ctx = service.WithChannelCustomizationBillingSnapshot(ctx, &authKey, sub, true)
			requested := a
			if tc.composite {
				requested = p
				ctx = service.WithCompositeRouteDecision(ctx, service.CompositeRouteDecision{Matched: true, PublicModel: p, TargetPlatform: service.PlatformTypeSafe, UpstreamModel: a})
			}
			c.Request = c.Request.WithContext(ctx)
			c.Set(string(middleware.ContextKeyAPIKey), key)
			c.Set(string(middleware.ContextKeyUser), middleware.AuthSubject{UserID: user.ID, Concurrency: 10})
			h.SystemOne(c)
			require.Equal(t, []int64{original.ID}, subscriptions.groups)
			rate, ok := service.BillingRateSnapshotFromContext(c.Request.Context())
			require.True(t, ok)
			require.Equal(t, original.ID, rate.GroupID)
			require.Equal(t, cache.acquired, cache.released)
			require.Equal(t, cache.waiting, cache.unwaiting)
			require.Equal(t, tc.status, w.Code, w.Body.String())
			require.Equal(t, tc.wire, wires)
			if tc.status != 200 {
				require.Empty(t, billingRepo.commands)
				require.Empty(t, logs.logs)
				require.Contains(t, w.Body.String(), "pricing")
				return
			}
			if tc.retry {
				require.Equal(t, []int64{1, 2}, ids)
			}
			require.Len(t, billingRepo.commands, 1)
			require.Len(t, logs.logs, 1)
			log, cmd := logs.logs[0], billingRepo.commands[0]
			require.Equal(t, &original.ID, log.GroupID)
			require.Equal(t, &sub.ID, log.SubscriptionID)
			require.Equal(t, &sub.ID, cmd.SubscriptionID)
			require.Equal(t, service.HashUsageRequestPayload([]byte(body)), cmd.RequestPayloadHash)
			require.Equal(t, requested, log.RequestedModel)
			require.Equal(t, &wires[len(wires)-1], log.UpstreamModel)
			require.Equal(t, ids[len(ids)-1], cmd.AccountID)
			require.Equal(t, 12, cmd.InputTokens)
			require.Equal(t, 2, cmd.OutputTokens)
			require.Zero(t, cmd.BalanceCost)
			require.InDelta(t, 0.32, cmd.SubscriptionCost, 1e-8)
			require.InDelta(t, 0.32, log.ActualCost, 1e-8)
			if tc.channel {
				require.NotNil(t, log.ModelMappingChain)
				require.Contains(t, *log.ModelMappingChain, b)
			}
		})
	}
}
