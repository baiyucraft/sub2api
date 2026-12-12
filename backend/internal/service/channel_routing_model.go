package service

import "context"

type channelRoutingModelKey struct{}

type channelRoutingModel struct {
	groupID          int64
	sourceModel      string
	resolvedPlatform string
	mapping          ChannelMappingResult
}

// WithChannelRoutingModel carries the mapping used to build the outbound
// request so pricing checks can use the same source and target as scheduling.
func WithChannelRoutingModel(ctx context.Context, groupID *int64, sourceModel string, mapping ChannelMappingResult) context.Context {
	if groupID == nil || sourceModel == "" {
		return context.WithValue(ctx, channelRoutingModelKey{}, channelRoutingModel{})
	}
	platform, _ := ResolvedTargetPlatformFromContext(ctx)
	return context.WithValue(ctx, channelRoutingModelKey{}, channelRoutingModel{
		groupID: *groupID, sourceModel: sourceModel, resolvedPlatform: platform, mapping: mapping,
	})
}

func channelRoutingModelFromContext(ctx context.Context, groupID *int64) (channelRoutingModel, bool) {
	if groupID == nil {
		return channelRoutingModel{}, false
	}
	model, ok := ctx.Value(channelRoutingModelKey{}).(channelRoutingModel)
	return model, ok && model.groupID == *groupID && model.sourceModel != ""
}

func (s *ChannelService) isRoutingPriceRestricted(ctx context.Context, groupID *int64, model string) bool {
	if s == nil || groupID == nil || model == "" {
		return false
	}
	resolved, ok := channelRoutingModelFromContext(ctx, groupID)
	if !ok {
		resolved.sourceModel = model
	}
	currentPlatform, _ := ResolvedTargetPlatformFromContext(ctx)
	// Composite pools reuse the request context across several concrete platforms.
	if !ok || resolved.resolvedPlatform != currentPlatform {
		resolved.mapping = s.ResolveChannelMapping(ctx, *groupID, resolved.sourceModel)
	}
	billingModel := billingModelForRestriction(resolved.mapping.BillingModelSource, resolved.sourceModel, resolved.mapping.MappedModel)
	return billingModel != "" && s.IsModelRestricted(ctx, *groupID, billingModel)
}
