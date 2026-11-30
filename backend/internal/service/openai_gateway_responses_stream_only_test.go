package service

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/tlsfingerprint"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

const responsesStreamOnlyTestJSON = `{"id":"resp_stream_only","object":"response","model":"gpt-5.4","status":"completed","output":[],"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}`

type responsesStreamOnlyUpstream struct {
	httpUpstreamRecorder
	statuses []int
}

func (u *responsesStreamOnlyUpstream) Do(req *http.Request, proxyURL string, accountID int64, concurrency int) (*http.Response, error) {
	if _, err := u.httpUpstreamRecorder.Do(req, proxyURL, accountID, concurrency); err != nil {
		return nil, err
	}
	status := http.StatusOK
	contentType := "application/json"
	body := responsesStreamOnlyTestJSON
	if req.URL.Hostname() == "stream-only.example" {
		if gjson.GetBytes(u.lastBody, "stream").Type != gjson.True {
			status = http.StatusBadRequest
			body = `{"error":{"message":"stream must be true","type":"invalid_request_error"}}`
		} else if len(u.requests) <= len(u.statuses) {
			status = u.statuses[len(u.requests)-1]
			body = `{"error":{"message":"upstream temporarily unavailable","type":"server_error"}}`
		} else {
			contentType = "text/event-stream"
			body = `data: {"type":"response.completed","response":` + responsesStreamOnlyTestJSON + "}\n\n"
		}
	}
	return &http.Response{
		StatusCode: status,
		Header:     http.Header{"Content-Type": {contentType}},
		Body:       io.NopCloser(strings.NewReader(body)),
	}, nil
}

func (u *responsesStreamOnlyUpstream) DoWithTLS(req *http.Request, proxyURL string, accountID int64, concurrency int, _ *tlsfingerprint.Profile) (*http.Response, error) {
	return u.Do(req, proxyURL, accountID, concurrency)
}

func newResponsesStreamOnlyUpstreamAccount(id int64, host string, forceStream, passthrough bool) *Account {
	configID, keyID := int64(1), id
	return &Account{
		ID:               id,
		Platform:         PlatformOpenAI,
		Type:             AccountTypeAPIKey,
		Concurrency:      1,
		UpstreamConfigID: &configID,
		UpstreamKeyID:    &keyID,
		Credentials: map[string]any{
			"api_key":  "test-api-key",
			"base_url": "https://" + host,
		},
		Extra: map[string]any{
			"openai_responses_stream_only": forceStream,
			"openai_passthrough":           passthrough,
		},
	}
}

func newResponsesStreamOnlyTestContext(body []byte) (*gin.Context, *httptest.ResponseRecorder) {
	recorder := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(recorder)
	c.Request = httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewReader(body))
	c.Request.Header.Set("Accept", "application/json")
	SetOpenAIClientTransport(c, OpenAIClientTransportHTTP)
	return c, recorder
}

func TestOpenAIResponsesStreamOnlyForward(t *testing.T) {
	for name, passthrough := range map[string]bool{"native": false, "passthrough": true} {
		t.Run(name, func(t *testing.T) {
			for _, tt := range []struct {
				name        string
				streamField string
				forceStream bool
				clientSSE   bool
			}{
				{name: "default_rejects_non_streaming", streamField: `,"stream":false`},
				{name: "explicit_false", streamField: `,"stream":false`, forceStream: true},
				{name: "omitted", forceStream: true},
				{name: "streaming_client", streamField: `,"stream":true`, forceStream: true, clientSSE: true},
			} {
				t.Run(tt.name, func(t *testing.T) {
					body := []byte(`{"model":"gpt-5.4","input":"hello"` + tt.streamField + `}`)
					c, recorder := newResponsesStreamOnlyTestContext(body)
					upstream := &responsesStreamOnlyUpstream{}
					svc := &OpenAIGatewayService{cfg: &config.Config{}, httpUpstream: upstream}
					account := newResponsesStreamOnlyUpstreamAccount(12, "stream-only.example", tt.forceStream, passthrough)

					result, err := svc.Forward(context.Background(), c, account, body)

					require.Len(t, upstream.requests, 1)
					require.Equal(t, "/v1/responses", upstream.lastReq.URL.Path)
					require.Equal(t, tt.forceStream, gjson.GetBytes(upstream.lastBody, "stream").Bool())
					if !tt.forceStream {
						require.Error(t, err)
						require.Nil(t, result)
						require.Equal(t, http.StatusBadRequest, recorder.Code)
						return
					}
					require.NoError(t, err)
					require.NotNil(t, result)
					require.Equal(t, tt.clientSSE, result.Stream)
					require.Equal(t, 3, result.Usage.InputTokens)
					require.Equal(t, 2, result.Usage.OutputTokens)
					require.Equal(t, http.StatusOK, recorder.Code)
					if tt.clientSSE {
						require.Contains(t, recorder.Header().Get("Content-Type"), "text/event-stream")
						require.Contains(t, recorder.Body.String(), `"type":"response.completed"`)
						return
					}
					require.Equal(t, "text/event-stream", upstream.lastReq.Header.Get("Accept"))
					require.Contains(t, recorder.Header().Get("Content-Type"), "application/json")
					require.Equal(t, "resp_stream_only", gjson.GetBytes(recorder.Body.Bytes(), "id").String())
					require.Equal(t, "completed", gjson.GetBytes(recorder.Body.Bytes(), "status").String())
				})
			}
		})
	}
}

func TestOpenAIResponsesStreamOnlyForwardReevaluatesOnAccountRetry(t *testing.T) {
	for name, passthrough := range map[string]bool{"native": false, "passthrough": true} {
		t.Run(name, func(t *testing.T) {
			body := []byte(`{"model":"gpt-5.4","stream":false,"input":"hello"}`)
			c, recorder := newResponsesStreamOnlyTestContext(body)
			upstream := &responsesStreamOnlyUpstream{statuses: []int{http.StatusServiceUnavailable}}
			svc := &OpenAIGatewayService{cfg: &config.Config{}, httpUpstream: upstream}
			forced := newResponsesStreamOnlyUpstreamAccount(12, "stream-only.example", true, passthrough)
			native := newResponsesStreamOnlyUpstreamAccount(13, "native.example", false, passthrough)

			result, err := svc.Forward(context.Background(), c, forced, body)
			var failover *UpstreamFailoverError
			require.ErrorAs(t, err, &failover)
			require.Equal(t, http.StatusServiceUnavailable, failover.StatusCode)
			require.Nil(t, result)
			require.False(t, c.Writer.Written())

			result, err = svc.Forward(context.Background(), c, native, body)
			require.NoError(t, err)
			require.False(t, result.Stream)
			require.Len(t, upstream.requests, 2)
			require.Equal(t, "text/event-stream", upstream.requests[0].Header.Get("Accept"))
			require.NotEqual(t, "text/event-stream", upstream.requests[1].Header.Get("Accept"))
			require.Equal(t, gjson.True, gjson.GetBytes(upstream.bodies[0], "stream").Type)
			require.Equal(t, gjson.False, gjson.GetBytes(upstream.bodies[1], "stream").Type)
			require.Equal(t, gjson.False, gjson.GetBytes(body, "stream").Type)
			require.Equal(t, http.StatusOK, recorder.Code)
		})
	}
}
