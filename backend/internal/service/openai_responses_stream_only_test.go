package service

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestOpenAIResponsesStreamOnlyRequestScope(t *testing.T) {
	for _, path := range []string{"/v1/responses", "/openai/v1/responses", "/v1/responses/compact", "/v1/responses/input_tokens"} {
		for _, transport := range []OpenAIClientTransport{OpenAIClientTransportHTTP, OpenAIClientTransportWS} {
			t.Run(path+"/"+string(transport), func(t *testing.T) {
				c, _ := gin.CreateTestContext(httptest.NewRecorder())
				c.Request = httptest.NewRequest(http.MethodPost, path, nil)
				SetOpenAIClientTransport(c, transport)
				account := newResponsesStreamOnlyUpstreamAccount(12, "stream-only.example", true, false)
				want := transport == OpenAIClientTransportHTTP && (path == "/v1/responses" || path == "/openai/v1/responses")
				require.Equal(t, want, shouldForceOpenAIResponsesUpstreamStream(c, account))
				account.UpstreamKeyID = nil
				require.False(t, shouldForceOpenAIResponsesUpstreamStream(c, account))
			})
		}
	}
}
