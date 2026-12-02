//go:build unit

package service

import (
	"context"
	"net/http"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

func TestChannelRoutingPriceUsesOneMapping(t *testing.T) {
	gid := int64(10)
	for _, tc := range []struct {
		source string
		priced string
	}{
		{BillingModelSourceRequested, "a"},
		{BillingModelSourceChannelMapped, "b"},
		{BillingModelSourceResponse, "b"},
		{BillingModelSourceUpstream, "c"},
	} {
		t.Run(tc.source, func(t *testing.T) {
			channel := Channel{
				ID: 1, Status: StatusActive, GroupIDs: []int64{gid},
				RestrictModels: true, BillingModelSource: tc.source,
				ModelPricing: []ChannelModelPricing{{Platform: PlatformOpenAI, Models: []string{tc.priced}}},
				ModelMapping: map[string]map[string]string{PlatformOpenAI: {"a": "b", "b": "c"}},
			}
			channels := newTestChannelService(makeStandardRepo(channel, map[int64]string{gid: PlatformOpenAI}))
			ctx := context.Background()
			resolved := channels.ResolveChannelMapping(ctx, gid, "a")
			require.Equal(t, "b", resolved.MappedModel)
			ctx = WithChannelRoutingModel(ctx, &gid, "a", resolved)
			openAI := &OpenAIGatewayService{channelService: channels}
			gateway := &GatewayService{channelService: channels}
			require.False(t, openAI.checkChannelPricingRestriction(ctx, &gid, "b"))
			require.False(t, gateway.checkChannelPricingRestriction(ctx, &gid, "b"))

			account := &Account{Platform: PlatformOpenAI, Type: AccountTypeAPIKey}
			require.Equal(t, tc.source != BillingModelSourceUpstream, openAI.IsChannelRoutingOutboundModelAllowed(ctx, &gid, "b", "b"))
			account.Credentials = map[string]any{"model_mapping": map[string]any{"b": "c"}}
			if tc.source == BillingModelSourceUpstream {
				require.False(t, openAI.isUpstreamModelRestrictedByChannel(ctx, gid, account, "b", false))
			}
		})
	}
}

func TestCompactChannelRestrictionUsesActualOverrideModel(t *testing.T) {
	gid := int64(10)
	ch := Channel{
		ID: 1, Status: StatusActive, GroupIDs: []int64{gid},
		RestrictModels: true, BillingModelSource: BillingModelSourceUpstream,
		ModelPricing: []ChannelModelPricing{{Platform: PlatformOpenAI, Models: []string{"normal", "compact-allowed"}}},
	}
	svc := &OpenAIGatewayService{
		cfg:            &config.Config{Gateway: config.GatewayConfig{OpenAICompactModel: "compact-global"}},
		channelService: newTestChannelService(makeStandardRepo(ch, map[int64]string{gid: PlatformOpenAI})),
	}
	c := newOpenAICompactFallbackTestContext(t, "/v1/responses")
	c.Set("api_key", &APIKey{GroupID: &gid})
	MarkOpenAINativeCompactionV2(c)
	body := []byte(`{"model":"normal","input":[{"type":"compaction_trigger"}]}`)
	errBody := []byte(`{"error":{"code":"context_length_exceeded","message":"context window exceeded"}}`)
	account := &Account{Platform: PlatformOpenAI, Type: AccountTypeAPIKey}
	require.True(t, svc.isUpstreamModelRestrictedByChannel(c.Request.Context(), gid, account, "normal", true))
	retryBody, retryModel, retry := svc.prepareOpenAICompactFallbackRetry(c, account, "normal", body, http.StatusBadRequest, "context window exceeded", errBody, false)
	require.False(t, retry)
	require.Empty(t, retryModel)
	require.Equal(t, body, retryBody)

	account.Credentials = map[string]any{"compact_model_mapping": map[string]any{"normal": "compact-allowed"}}
	require.False(t, svc.isUpstreamModelRestrictedByChannel(c.Request.Context(), gid, account, "normal", true))
	_, retryModel, retry = svc.prepareOpenAICompactFallbackRetry(c, account, "normal", body, http.StatusBadRequest, "context window exceeded", errBody, false)
	require.True(t, retry)
	require.Equal(t, "compact-allowed", retryModel)
}
