//go:build unit

package handler

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"testing"

	middleware2 "github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestOpenAIHTTPChannelMappedModelForSelectionAndRetry(t *testing.T) {
	gin.SetMode(gin.TestMode)
	for _, endpoint := range []struct {
		path, body, sourceModel, destinationModel, accountType string
		run                                                    func(*OpenAIGatewayHandler, *gin.Context)
		respond                                                func(pluginAdmissionHandlerAttempt) *http.Response
		passthroughUpstreamModel                               string
	}{
		{"/v1/responses", `{"model":"gpt-5.1","input":"test"}`, "gpt-5.1", "gpt-5.2", service.AccountTypeOAuth, (*OpenAIGatewayHandler).Responses, nil, ""},
		{"/v1/chat/completions", `{"model":"gpt-5.1","messages":[{"role":"user","content":"test"}]}`, "gpt-5.1", "gpt-5.2", service.AccountTypeOAuth, (*OpenAIGatewayHandler).ChatCompletions, nil, ""},
		{"/v1/messages", `{"model":"gpt-5.1","max_tokens":16,"messages":[{"role":"user","content":"test"}]}`, "gpt-5.1", "gpt-5.2", service.AccountTypeOAuth, (*OpenAIGatewayHandler).Messages, nil, ""},
		{"/v1/messages/count_tokens", `{"model":"gpt-5.1","messages":[{"role":"user","content":"test"}]}`, "gpt-5.1", "gpt-5.2", service.AccountTypeOAuth, (*OpenAIGatewayHandler).CountTokens, pluginAdmissionExtendedResponse, ""},
		{"/v1/responses/input_tokens", `{"model":"gpt-5.1","input":"test"}`, "gpt-5.1", "gpt-5.2", service.AccountTypeOAuth, (*OpenAIGatewayHandler).ResponsesInputTokens, pluginAdmissionExtendedResponse, "gpt-5.4"},
		{"/v1/embeddings", `{"model":"text-embedding-3-small","input":"test"}`, "text-embedding-3-small", "text-embedding-3-large", service.AccountTypeAPIKey, (*OpenAIGatewayHandler).Embeddings, pluginAdmissionExtendedResponse, "text-embedding-ada-002"},
		{"/v1/alpha/search", `{"model":"gpt-5.1","query":"test"}`, "gpt-5.1", "gpt-5.2", service.AccountTypeAPIKey, (*OpenAIGatewayHandler).AlphaSearch, pluginAdmissionExtendedResponse, "gpt-5.4"},
		{"/v1/images/generations", `{"model":"public-image","prompt":"test","size":"1024x1024"}`, "public-image", "gpt-image-1", service.AccountTypeAPIKey, (*OpenAIGatewayHandler).Images, pluginAdmissionExtendedResponse, "gpt-image-2"},
	} {
		t.Run(endpoint.path, func(t *testing.T) {
			accounts := pluginAdmissionExtendedAccounts(endpoint.accountType)
			upstreamModel := endpoint.destinationModel
			if endpoint.passthroughUpstreamModel != "" {
				upstreamModel = endpoint.passthroughUpstreamModel
				for i := range accounts {
					accounts[i].Extra["openai_passthrough"] = true
					accounts[i].Extra["openai_passthrough_model_filter"] = true
					accounts[i].Extra["openai_responses_supported"] = true
				}
			}
			accounts[0].Credentials["model_mapping"] = map[string]any{endpoint.sourceModel: upstreamModel}
			for i := 1; i < len(accounts); i++ {
				accounts[i].Credentials["model_mapping"] = map[string]any{endpoint.destinationModel: upstreamModel}
			}
			recorder := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(recorder)
			c.Request = httptest.NewRequest(http.MethodPost, endpoint.path, bytes.NewBufferString(endpoint.body))
			c.Request.Header.Set("Content-Type", "application/json")
			setPluginAdmissionHandlerAuth(c)
			apiKey, _ := middleware2.GetAPIKeyFromContext(c)
			apiKey.Group.AllowImageGeneration = true
			apiKey.Group.MessagesDispatchModelConfig.ExactModelMappings = map[string]string{endpoint.sourceModel: "gpt-5.3-codex"}
			channel := service.NewChannelService(&openAIWSUsageHandlerChannelRepoStub{
				channels: []service.Channel{{
					ID: 1, Status: service.StatusActive, GroupIDs: []int64{*apiKey.GroupID},
					BillingModelSource: service.BillingModelSourceUpstream, RestrictModels: true,
					ModelPricing: []service.ChannelModelPricing{{Platform: service.PlatformOpenAI, Models: []string{upstreamModel}}},
					ModelMapping: map[string]map[string]string{
						service.PlatformOpenAI: {endpoint.sourceModel: endpoint.destinationModel},
					},
				}},
				groupPlatforms: map[int64]string{*apiKey.GroupID: service.PlatformOpenAI},
			}, nil, nil, nil, nil)
			upstream := &pluginAdmissionHandlerUpstream{
				reject:  func(attempt pluginAdmissionHandlerAttempt) bool { return attempt.accountID == 2 },
				respond: endpoint.respond,
			}
			h := newPluginAdmissionHandlerWithChannel(t, upstream, accounts, 0, channel)

			endpoint.run(h, c)

			require.Equal(t, http.StatusOK, recorder.Code, recorder.Body.String())
			requirePluginAdmissionAttempts(t, upstream, 2, 3)
			for _, attempt := range upstream.snapshot() {
				require.Equal(t, upstreamModel, attempt.model)
			}
		})
	}
}
