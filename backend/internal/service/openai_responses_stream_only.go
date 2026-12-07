package service

import (
	"fmt"
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"
	"github.com/tidwall/gjson"
	"github.com/tidwall/sjson"
)

const OpenAIResponsesStreamOnlyExtraKey = "openai_responses_stream_only"

func shouldForceOpenAIResponsesUpstreamStream(c *gin.Context, account *Account) bool {
	if !account.isOpenAIResponsesStreamOnly() || c == nil || c.Request == nil ||
		c.Request.URL == nil || c.Request.Method != http.MethodPost || GetOpenAIClientTransport(c) == OpenAIClientTransportWS ||
		!strings.HasSuffix(strings.TrimRight(c.Request.URL.Path, "/"), "/responses") {
		return false
	}
	return true
}

func (account *Account) isOpenAIResponsesStreamOnly() bool {
	if !account.IsUpstreamBound() || !account.IsOpenAIApiKey() {
		return false
	}
	enabled, _ := account.Extra[OpenAIResponsesStreamOnlyExtraKey].(bool)
	return enabled
}

func forceOpenAIResponsesUpstreamStream(body []byte) ([]byte, error) {
	if gjson.GetBytes(body, "stream").Type == gjson.True {
		return body, nil
	}
	updated, err := sjson.SetBytes(body, "stream", true)
	if err != nil {
		return nil, fmt.Errorf("set upstream Responses stream: %w", err)
	}
	return updated, nil
}
