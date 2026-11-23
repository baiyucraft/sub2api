package service

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func invalidEncryptedContentContext(t *testing.T, method, path string) (*gin.Context, *httptest.ResponseRecorder) {
	t.Helper()
	gin.SetMode(gin.TestMode)
	req := httptest.NewRequest(method, path, nil)
	req.Header.Set("originator", "codex_chatgpt_desktop")
	rec := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(rec)
	c.Request = req
	SetOpenAIClientTransport(c, OpenAIClientTransportHTTP)
	return c, rec
}

func TestIsOpenAIHTTPInvalidEncryptedContentIsNarrow(t *testing.T) {
	payload := []byte(`{"type":"response.failed","response":{"error":{"type":"invalid_request_error","code":"invalid_encrypted_content","message":"state cannot be continued"}}}`)
	account := &Account{Platform: PlatformOpenAI}

	tests := []struct {
		name       string
		method     string
		path       string
		transport  OpenAIClientTransport
		originator string
		body       []byte
		want       bool
	}{
		{name: "native http responses", method: http.MethodPost, path: "/v1/responses", transport: OpenAIClientTransportHTTP, originator: "codex_chatgpt_desktop", body: payload, want: true},
		{name: "other client", method: http.MethodPost, path: "/v1/responses", transport: OpenAIClientTransportHTTP, originator: "other-sdk", body: payload},
		{name: "chat completions path", method: http.MethodPost, path: "/v1/chat/completions", transport: OpenAIClientTransportHTTP, originator: "codex_chatgpt_desktop", body: payload},
		{name: "get request", method: http.MethodGet, path: "/v1/responses", transport: OpenAIClientTransportHTTP, originator: "codex_chatgpt_desktop", body: payload},
		{name: "websocket transport", method: http.MethodPost, path: "/v1/responses", transport: OpenAIClientTransportWS, originator: "codex_chatgpt_desktop", body: payload},
		{name: "different error code", method: http.MethodPost, path: "/v1/responses", transport: OpenAIClientTransportHTTP, originator: "codex_chatgpt_desktop", body: []byte(`{"type":"response.failed","response":{"error":{"code":"server_error","message":"invalid_encrypted_content"}}}`)},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			c, _ := invalidEncryptedContentContext(t, tc.method, tc.path)
			c.Request.Header.Set("originator", tc.originator)
			SetOpenAIClientTransport(c, tc.transport)
			require.Equal(t, tc.want, isCodexHTTPResponsesStream(c, account) && isOpenAIStreamInvalidEncryptedContent(tc.body, "response.failed"))
		})
	}
}

func TestNewOpenAIInvalidEncryptedContentErrorContract(t *testing.T) {
	account := &Account{ID: 42, Platform: PlatformOpenAI}
	payload := []byte(`{"type":"response.failed","response":{"error":{"code":"invalid_encrypted_content","message":"state cannot be continued"}}}`)
	svc := &OpenAIGatewayService{}

	retry := svc.newOpenAIInvalidEncryptedContentError(nil, account, false, "req-1", payload, "state cannot be continued", false)
	require.Equal(t, OpenAIInvalidEncryptedContentReason, retry.Reason)
	require.Equal(t, GatewayFailureScopeRequest, retry.Scope)
	require.Equal(t, GatewayFailureStageInference, retry.Stage)
	require.Equal(t, NextAccountRetry, retry.NextAccountAction)
	require.Equal(t, http.StatusBadRequest, retry.ClientStatusCode)
	require.Equal(t, PlatformOpenAI, retry.StreamFailedFrame.Platform)
	require.False(t, retry.ShouldReportAccountScheduleFailure())

	stop := svc.newOpenAIInvalidEncryptedContentError(nil, account, false, "req-1", payload, "state cannot be continued", true)
	require.Equal(t, NextAccountStop, stop.NextAccountAction)
}

func TestCodexHTTPInvalidEncryptedContentStream(t *testing.T) {
	const bareError = "event: error\ndata: {\"type\":\"error\",\"code\":\"invalid_encrypted_content\",\"message\":\"Please try again\"}\n\n"
	const failed = "event: response.failed\ndata: {\"type\":\"response.failed\",\"sequence_number\":42,\"response\":{\"id\":\"resp_original\",\"status\":\"failed\",\"error\":{\"type\":\"invalid_request_error\",\"code\":\"invalid_encrypted_content\",\"message\":\"State cannot be continued\"},\"usage\":{\"input_tokens\":7,\"output_tokens\":2}}}\n\n"
	const output = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"first output\"}\n\n"
	const created = "data: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_original\"}}\n\n"
	account := &Account{ID: 42, Platform: PlatformOpenAI, Type: AccountTypeAPIKey}
	svc := &OpenAIGatewayService{}

	for _, path := range []string{"standard", "passthrough"} {
		for _, tc := range []struct {
			name   string
			prefix string
			action NextAccountAction
		}{
			{name: "before output", prefix: created + bareError, action: NextAccountRetry},
			{name: "after output", prefix: output + bareError, action: NextAccountStop},
		} {
			t.Run(path+"/"+tc.name, func(t *testing.T) {
				c, rec := invalidEncryptedContentContext(t, http.MethodPost, "/v1/responses")
				resp := &http.Response{
					StatusCode: http.StatusOK,
					Body:       io.NopCloser(strings.NewReader(tc.prefix + failed)),
					Header:     make(http.Header),
				}
				var usage *OpenAIUsage
				var streamErr error
				if path == "passthrough" {
					result, err := svc.handleStreamingResponsePassthrough(c.Request.Context(), resp, c, account, time.Now(), "model", "model")
					usage, streamErr = result.usage, err
				} else {
					result, err := svc.handleStreamingResponse(c.Request.Context(), resp, c, account, time.Now(), "model", "model")
					usage, streamErr = result.usage, err
				}
				var failoverErr *UpstreamFailoverError
				require.ErrorAs(t, streamErr, &failoverErr)
				require.Equal(t, OpenAIInvalidEncryptedContentReason, failoverErr.Reason)
				require.Equal(t, tc.action, failoverErr.NextAccountAction)
				require.EqualValues(t, 7, usage.InputTokens)
				require.EqualValues(t, 2, usage.OutputTokens)
				if tc.action == NextAccountRetry {
					require.False(t, c.Writer.Written())
					require.False(t, failoverErr.StreamFailedFrame.Delivered)
					return
				}
				require.True(t, failoverErr.StreamFailedFrame.Delivered)
				require.Contains(t, rec.Body.String(), `"id":"resp_original"`)
				require.Contains(t, rec.Body.String(), `"sequence_number":42`)
				require.Contains(t, rec.Body.String(), "first output")
				require.NotContains(t, rec.Body.String(), "Please try again")
				require.NotContains(t, rec.Body.String(), "event: error")
				require.Equal(t, 1, strings.Count(rec.Body.String(), `"type":"response.failed"`))
			})
		}
	}
}
