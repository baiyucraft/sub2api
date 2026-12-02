package handler

import (
	"context"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

type gatewayChannelRoute struct {
	mapping        service.ChannelMappingResult
	billingMapping service.ChannelMappingResult
	fallbackGroup  *service.Group
}

func (h *GatewayHandler) resolveGatewayChannelRoute(ctx context.Context, apiKey *service.APIKey, model string) (context.Context, gatewayChannelRoute) {
	ctx, mapping, fallbackGroup := h.gatewayService.ResolveGatewayChannelRouting(ctx, apiKey, model)
	route := gatewayChannelRoute{mapping: mapping, billingMapping: mapping, fallbackGroup: fallbackGroup}
	if fallbackGroup != nil {
		route.billingMapping, _ = h.gatewayService.ResolveChannelMappingAndRestrict(ctx, apiKey.GroupID, model)
	}
	return ctx, route
}

func (r gatewayChannelRoute) groupID(apiKey *service.APIKey) *int64 {
	if r.fallbackGroup != nil {
		return &r.fallbackGroup.ID
	}
	return apiKey.GroupID
}

func (r gatewayChannelRoute) classifyNoAccount(c *gin.Context, gateway *service.GatewayService, apiKey *service.APIKey, model, platform string) noAccountErrorClassification {
	if r.fallbackGroup != nil {
		apiKey = cloneAPIKeyWithGroup(apiKey, r.fallbackGroup)
		platform = r.fallbackGroup.Platform
	}
	return classifyNoAccountErrorFromGin(c, gateway, apiKey, r.mapping.MappedModel, clientRequestedModel(c, model), platform)
}

func (r gatewayChannelRoute) usageFields(c *gin.Context, model, upstreamModel string) service.ChannelUsageFields {
	fields := clientRequestedUsageFields(c, r.billingMapping, model, upstreamModel)
	if r.fallbackGroup != nil {
		fields.ModelMappingChain = r.mapping.BuildModelMappingChain(fields.OriginalModel, upstreamModel)
	}
	return fields
}
