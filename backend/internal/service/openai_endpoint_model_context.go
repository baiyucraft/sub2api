package service

import "context"

type openAIEndpointAccountMappingKey struct{}

// WithOpenAIEndpointAccountMapping marks an endpoint that always applies
// ordinary account model mappings, including on Responses passthrough accounts.
func WithOpenAIEndpointAccountMapping(ctx context.Context, normalize bool) context.Context {
	return context.WithValue(ctx, openAIEndpointAccountMappingKey{}, normalize)
}

func openAIEndpointUpstreamModelFromContext(ctx context.Context, account *Account, model string) (string, bool) {
	if ctx == nil || account == nil {
		return "", false
	}
	normalize, ok := ctx.Value(openAIEndpointAccountMappingKey{}).(bool)
	if !ok {
		return "", false
	}
	upstreamModel := account.GetMappedModel(model)
	if normalize {
		upstreamModel = normalizeOpenAIModelForUpstream(account, upstreamModel)
	}
	return upstreamModel, true
}
