package service

import "context"

type channelRoutingModelKey struct{}

type channelRoutingModel struct {
	groupID     int64
	sourceModel string
	mapping     ChannelMappingResult
}

// WithChannelRoutingModel carries the mapping used to build the outbound
// request so pricing checks can use the same source and target as scheduling.
func WithChannelRoutingModel(ctx context.Context, groupID *int64, sourceModel string, mapping ChannelMappingResult) context.Context {
	if groupID == nil || sourceModel == "" {
		return context.WithValue(ctx, channelRoutingModelKey{}, channelRoutingModel{})
	}
	return context.WithValue(ctx, channelRoutingModelKey{}, channelRoutingModel{
		groupID: *groupID, sourceModel: sourceModel, mapping: mapping,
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
		resolved.mapping = s.ResolveChannelMapping(ctx, *groupID, model)
	}
	billingModel := billingModelForRestriction(resolved.mapping.BillingModelSource, resolved.sourceModel, resolved.mapping.MappedModel)
	return billingModel != "" && s.IsModelRestricted(ctx, *groupID, billingModel)
}
