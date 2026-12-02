package service

import (
	"context"

	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
)

type gatewayChannelFallbackKey struct{}

type gatewayChannelFallback struct {
	fromGroupID int64
	group       *Group
}

// ResolveGatewayChannelRouting resolves the channel mapping for the group that
// will schedule the request. A client-only fallback changes account selection
// without changing the API key used for billing.
func (s *GatewayService) ResolveGatewayChannelRouting(ctx context.Context, apiKey *APIKey, model string) (context.Context, ChannelMappingResult, *Group) {
	groupID := apiKey.GroupID
	var fallbackGroup *Group
	if groupID != nil && apiKey.Group != nil && apiKey.Group.ClaudeCodeOnly && apiKey.Group.FallbackGroupID != nil {
		group, resolvedID, err := s.checkClaudeCodeRestriction(s.withGroupContext(ctx, apiKey.Group), groupID)
		if err == nil && resolvedID != nil && *resolvedID != *groupID && group != nil {
			ctx = context.WithValue(ctx, gatewayChannelFallbackKey{}, gatewayChannelFallback{fromGroupID: *groupID, group: group})
			if source, ok := CompositeRouteSourceFromContext(ctx); ok && source == CompositeRouteSourceAccount {
				// The account claim belongs to the original group. Its resolved
				// protocol still determined which request handler was entered.
				ctx = context.WithValue(ctx, ctxkey.CompositeRouteSource, "")
			}
			groupID = resolvedID
			fallbackGroup = group
		}
	}
	mapping, _ := s.ResolveChannelMappingAndRestrict(ctx, groupID, model)
	return WithChannelRoutingModel(ctx, groupID, model, mapping), mapping, fallbackGroup
}

func gatewayChannelResponseModel(ctx context.Context, model string) string {
	routing, ok := ctx.Value(channelRoutingModelKey{}).(channelRoutingModel)
	if ok && routing.mapping.Mapped && routing.mapping.MappedModel == model {
		return routing.sourceModel
	}
	return model
}
