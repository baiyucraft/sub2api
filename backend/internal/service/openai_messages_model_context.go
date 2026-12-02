package service

import (
	"context"
	"strings"
)

type openAIMessagesModelContextKey struct{}

type openAIMessagesModelContext struct {
	requestModel  string
	dispatchModel string
	countTokens   bool
}

// WithOpenAIMessagesRoutingModels records the models used by the Messages
// forwarding path so channel restrictions can evaluate the actual upstream model.
func WithOpenAIMessagesRoutingModels(ctx context.Context, requestModel, dispatchModel string, countTokens bool) context.Context {
	return context.WithValue(ctx, openAIMessagesModelContextKey{}, openAIMessagesModelContext{
		requestModel:  strings.TrimSpace(requestModel),
		dispatchModel: dispatchModel,
		countTokens:   countTokens,
	})
}

func (s *OpenAIGatewayService) openAIMessagesUpstreamModelFromContext(ctx context.Context, account *Account) (string, bool) {
	if ctx == nil || account == nil {
		return "", false
	}
	models, ok := ctx.Value(openAIMessagesModelContextKey{}).(openAIMessagesModelContext)
	if !ok {
		return "", false
	}
	if !models.countTokens {
		rawUpstreamModel := normalizeOpenAIModelForUpstream(account, resolveOpenAIForwardModel(account, models.requestModel, models.dispatchModel))
		routingModel := ""
		if account.routesByModel() {
			routingModel = rawUpstreamModel
		}
		if s.resolveUpstreamProtocolFor(ctx, account, APIProtocolAnthropic, routingModel) == APIProtocolAnthropic {
			return rawUpstreamModel, true
		}
	}
	requestModel := NormalizeOpenAICompatRequestedModel(models.requestModel)
	return normalizeOpenAIModelForUpstream(account, resolveOpenAIForwardModel(account, requestModel, models.dispatchModel)), true
}
