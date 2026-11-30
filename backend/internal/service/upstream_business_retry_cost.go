package service

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	"github.com/gin-gonic/gin"
	"github.com/tidwall/gjson"
)

func noteDiscardedResponsesCost(ctx context.Context, c *gin.Context, account *Account, model string, resp *http.Response, failure error, partial *OpenAIUsage) {
	if GetOpsCyberPolicy(c) != nil || resp == nil || operationalCosts.Load() == nil {
		return
	}
	key := getAPIKeyFromContext(c)
	requestID := operationalUpstreamRequestID(resp.Header)
	var failover *UpstreamFailoverError
	if errors.As(failure, &failover) {
		failover.recordCostOnce.Do(func() {
			body := failover.ResponseBody
			if failover.StreamFailedFrame != nil {
				body = failover.StreamFailedFrame.Payload
			}
			recordDiscardedBusinessUsage(ctx, account, key, model, "responses", requestID, resp.StatusCode, body, responsesRetryUsage(partial))
		})
		return
	}
	var body []byte
	if signal, ok := asOpenAICompactFallbackSignal(failure); ok {
		body = signal.payload
	}
	recordDiscardedBusinessUsage(ctx, account, key, model, "responses", requestID, resp.StatusCode, body, responsesRetryUsage(partial))
}

func responsesRetryUsage(usage *OpenAIUsage) OperationalCostUsage {
	if usage == nil {
		return OperationalCostUsage{}
	}
	return OperationalCostUsage{Tokens: usage.billingUsageTokens()}
}

// RecordBusinessFailoverCost consumes evidence carried by a discarded forward.
// Call it only where the forward result will not be recorded as regular usage.
func RecordBusinessFailoverCost(ctx context.Context, account *Account, key *APIKey, model, endpoint string, failure *UpstreamFailoverError) {
	if failure == nil || failure.PluginAdmissionRejected || account == nil || operationalCosts.Load() == nil {
		return
	}
	failure.recordCostOnce.Do(func() {
		body, status := failure.ResponseBody, failure.StatusCode
		if frame := failure.StreamFailedFrame; frame != nil {
			body, status = frame.Payload, http.StatusOK
		}
		if failure.costHTTPStatus != 0 {
			status = failure.costHTTPStatus
		}
		protocol := firstNonEmpty(failure.costProtocol, failedBusinessCostProtocol(account, endpoint, body))
		requestID := operationalUpstreamRequestID(failure.ResponseHeaders)
		partial := OperationalCostUsage{Tokens: failure.costUsage, Complete: failure.costUsageComplete}
		recordDiscardedBusinessUsage(ctx, account, key, model, protocol, requestID, status, body, partial)
	})
}

func failedBusinessCostProtocol(account *Account, endpoint string, payload []byte) string {
	switch {
	case gjson.GetBytes(payload, "usageMetadata").Exists(), gjson.GetBytes(payload, "response.usageMetadata").Exists():
		return "gemini"
	case gjson.GetBytes(payload, "response.usage").Exists():
		return "responses"
	case gjson.GetBytes(payload, "usage.prompt_tokens").Exists():
		return "chat_completions"
	case strings.HasSuffix(endpoint, "/messages"):
		return "anthropic"
	case strings.HasSuffix(endpoint, "/chat/completions"):
		return "chat_completions"
	case strings.HasSuffix(endpoint, "/responses"), strings.HasSuffix(endpoint, "/responses/compact"):
		return "responses"
	case strings.HasSuffix(endpoint, "/systemone"):
		return "typesafe_systemone"
	case account.Platform == PlatformAnthropic, account.Platform == PlatformAntigravity:
		return "anthropic"
	default:
		return "responses"
	}
}

func recordDiscardedBusinessUsage(ctx context.Context, account *Account, key *APIKey, model, protocol, requestID string, status int, body []byte, partial OperationalCostUsage) {
	if operationalCosts.Load() == nil || account == nil {
		return
	}
	capture := operationalUsageReader{entry: OperationalCostEntry{Protocol: protocol}}
	capture.captureJSON(body)
	usage := capture.entry.Usage
	if protocol == "responses" || protocol == "chat_completions" || protocol == "gemini" {
		usage.Tokens.InputTokens = max(0, usage.Tokens.InputTokens-usage.Tokens.CacheReadTokens)
	}
	if protocol == "gemini" {
		usage.Tokens.OutputTokens += usage.ReasoningTokens
	}
	if !usage.Complete {
		usage.Tokens = mergePartialRetryTokens(usage.Tokens, partial.Tokens)
		usage.Complete = partial.Complete
	}
	if !usage.Complete && usage.Tokens == (UsageTokens{}) {
		return
	}
	usage.Requests = 1
	round, _ := ctx.Value(ctxkey.ClientRequestID).(string)
	scope := OperationalCostScope{
		Source: OperationalCostSourceBusinessRetry, Account: account,
		RoundID: round, Model: model, Protocol: protocol, RequestID: requestID,
	}
	if key != nil {
		scope.GroupID = derefGroupID(key.GroupID)
		if key.Purpose == APIKeyPurposeManagedMonitor {
			scope.Source = OperationalCostSourceChannelMonitor
			scope.MonitorID = derefGroupID(key.ManagedMonitorID)
		}
	}
	RecordOperationalCost(WithOperationalCostScope(ctx, scope), OperationalCostEntry{HTTPStatus: status, Usage: usage})
}

func mergePartialRetryTokens(current, previous UsageTokens) UsageTokens {
	current.InputTokens = max(current.InputTokens, previous.InputTokens)
	current.OutputTokens = max(current.OutputTokens, previous.OutputTokens)
	current.CacheCreationTokens = max(current.CacheCreationTokens, previous.CacheCreationTokens)
	current.CacheReadTokens = max(current.CacheReadTokens, previous.CacheReadTokens)
	current.CacheCreation5mTokens = max(current.CacheCreation5mTokens, previous.CacheCreation5mTokens)
	current.CacheCreation1hTokens = max(current.CacheCreation1hTokens, previous.CacheCreation1hTokens)
	current.ImageInputTokens = max(current.ImageInputTokens, previous.ImageInputTokens)
	current.ImageOutputTokens = max(current.ImageOutputTokens, previous.ImageOutputTokens)
	return current
}
