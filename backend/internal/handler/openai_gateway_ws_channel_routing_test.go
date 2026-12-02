package handler

import (
	"context"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

func TestOpenAIResponsesWebSocket_ChannelMappedModelSurvivesSameTurnFailover(t *testing.T) {
	for _, mode := range []string{service.OpenAIWSIngressModeCtxPool, service.OpenAIWSIngressModePassthrough} {
		t.Run(mode, func(t *testing.T) {
			runOpenAIResponsesWebSocketUsageLimitCase(t, mode, nil, false, "public-alias")
		})
	}
}

func TestOpenAIResponsesWebSocket_MappedTargetMustBeSupportedOnLaterTurn(t *testing.T) {
	for _, mode := range []string{service.OpenAIWSIngressModeCtxPool, service.OpenAIWSIngressModePassthrough} {
		t.Run(mode, func(t *testing.T) {
			runOpenAIResponsesWebSocketUsageLogCase(t, openAIResponsesWSUsageLogCase{
				firstPayload:  `{"type":"response.create","model":"gpt-5.6-sol","stream":false}`,
				secondPayload: `{"type":"response.create","model":"second-alias","stream":false}`,
				ingressMode:   mode,
				channelMapping: map[string]string{
					"second-alias": "gpt-5.6-terra",
				},
				accountModelMapping: map[string]any{
					"gpt-5.6-sol":  "gpt-5.6-sol",
					"second-alias": "gpt-5.6-sol",
				},
				secondTurnCloseExpected: true,
				closeReason:             "model switch requires reconnect",
			})
		})
	}
}

func TestOpenAIResponsesWebSocket_LaterTurnChecksActualOutboundPricing(t *testing.T) {
	for _, mode := range []string{service.OpenAIWSIngressModeCtxPool, service.OpenAIWSIngressModePassthrough} {
		t.Run(mode, func(t *testing.T) {
			// Native mode uses the account-mapped model, while passthrough sends the channel target.
			wantReconnect := mode == service.OpenAIWSIngressModeCtxPool
			got := runOpenAIResponsesWebSocketUsageLogCase(t, openAIResponsesWSUsageLogCase{
				firstPayload:  `{"type":"response.create","model":"gpt-5.6-sol","stream":false}`,
				secondPayload: `{"type":"response.create","model":"second-alias","stream":false}`,
				ingressMode:   mode,
				channelMapping: map[string]string{
					"second-alias": "gpt-5.6-terra",
				},
				billingModelSource: service.BillingModelSourceUpstream,
				accountModelMapping: map[string]any{
					"gpt-5.6-sol":   "gpt-5.6-sol",
					"gpt-5.6-terra": "gpt-5.6-sol",
				},
				afterFirstUpstreamRequest: func(channelSvc *service.ChannelService) error {
					restrictModels := true
					prices := []service.ChannelModelPricing{
						{Platform: service.PlatformOpenAI, Models: []string{"gpt-5.6-terra"}},
					}
					_, err := channelSvc.Update(context.Background(), 7701, &service.UpdateChannelInput{
						ModelPricing:   &prices,
						RestrictModels: &restrictModels,
					})
					return err
				},
				secondTurnCloseExpected: wantReconnect,
				closeReason:             "model switch requires reconnect",
			})
			if !wantReconnect {
				require.Len(t, got.upstreamPayloads, 2)
				require.Equal(t, "gpt-5.6-terra", gjson.GetBytes(got.upstreamPayloads[1], "model").String())
				require.Equal(t, "second-alias", got.logs[1].RequestedModel)
			}
		})
	}
}
