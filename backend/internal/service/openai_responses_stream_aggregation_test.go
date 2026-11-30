package service

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/apicompat"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

func TestForcedResponsesStreamStopsAtTerminal(t *testing.T) {
	const created = "data: {\"type\":\"response.output_text.delta\",\"output_index\":0,\"content_index\":0,\"delta\":\"hello\"}\n\n"
	const message = "data: {\"type\":\"response.output_item.done\",\"output_index\":0,\"item\":{\"type\":\"message\",\"id\":\"msg_1\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hello\"}]}}\n\n"
	const tool = "data: {\"type\":\"response.output_item.done\",\"output_index\":1,\"item\":{\"type\":\"function_call\",\"id\":\"fc_1\",\"call_id\":\"call_1\",\"name\":\"lookup\",\"arguments\":\"{}\"}}\n\n"
	const completed = "event: response.completed\r\ndata: {\"response\":{\"id\":\"resp_test\",\"object\":\"response\",\"model\":\"upstream-model\",\"output\":[],\"usage\":{\"input_tokens\":3,\"output_tokens\":2}}}\r\n\r\n"
	for _, passthrough := range []bool{false, true} {
		reader, writer := io.Pipe()
		t.Cleanup(func() { _ = reader.Close(); _ = writer.Close() })
		go func() { _, _ = io.WriteString(writer, created+message+tool+completed) }()
		recorder := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(recorder)
		c.Request = httptest.NewRequest(http.MethodPost, "/v1/responses", nil)
		svc := &OpenAIGatewayService{cfg: &config.Config{Gateway: config.GatewayConfig{StreamDataIntervalTimeout: 2}}}
		resp := &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"text/plain"}}, Body: reader}
		result, err := svc.handleForcedResponsesStream(context.Background(), resp, c, &Account{Platform: PlatformOpenAI}, "client-model", "upstream-model", passthrough)
		require.NoError(t, err)
		require.False(t, result.upstreamIncomplete)
		require.Equal(t, "resp_test", result.responseID)
		require.Equal(t, 3, result.usage.InputTokens)
		require.Equal(t, 2, result.usage.OutputTokens)
		require.Equal(t, http.StatusOK, recorder.Code)
		require.Contains(t, recorder.Header().Get("Content-Type"), "application/json")
		require.Equal(t, "client-model", gjson.Get(recorder.Body.String(), "model").String())
		require.Equal(t, "hello", gjson.Get(recorder.Body.String(), "output.0.content.0.text").String())
		require.Equal(t, "function_call", gjson.Get(recorder.Body.String(), "output.1.type").String())
		require.Equal(t, "call_1", gjson.Get(recorder.Body.String(), "output.1.call_id").String())
		require.Equal(t, "{}", gjson.Get(recorder.Body.String(), "output.1.arguments").String())
	}
}

func TestForcedResponsesStreamRejectsInvalidTerminal(t *testing.T) {
	const progress = "data: {\"type\":\"response.in_progress\",\"response\":{\"id\":\"resp_partial\",\"usage\":{\"input_tokens\":3}}}\n\n"
	const failed = "data: {\"type\":\"response.failed\",\"response\":{\"id\":\"resp_partial\",\"error\":{\"code\":\"overloaded\",\"message\":\"Model provider is overloaded\"}}}\n\n"
	const incomplete = "event: response.incomplete\ndata: {\"response\":{\"id\":\"resp_partial\",\"object\":\"response\",\"status\":\"incomplete\",\"output\":[],\"usage\":{\"input_tokens\":0,\"output_tokens\":0}}}\n\n"
	const malformedWithUsage = "data: {\"type\":\"response.completed\",\"response\":{\"usage\":{\"input_tokens\":3}}}"
	const bareFailed = `{"id":"resp_partial","object":"response","status":"failed","usage":{"input_tokens":3}}`
	const bareInProgress = `{"id":"resp_partial","object":"response","status":"in_progress","usage":{"input_tokens":3}}`
	const bareIncomplete = `{"id":"resp_partial","object":"response","status":"incomplete","usage":{"input_tokens":3}}`
	for _, tc := range []struct {
		name       string
		body       string
		limit      int64
		status     int
		wantTokens int
		failover   bool
	}{
		{name: "missing terminal", body: progress, status: http.StatusBadGateway, wantTokens: 3},
		{name: "invalid completed payload", body: "data: {\"type\":\"response.completed\",\"response\":[]}\n\n", status: http.StatusBadGateway},
		{name: "invalid completed payload with usage", body: malformedWithUsage + "\n\n", status: http.StatusBadGateway, wantTokens: 3},
		{name: "usable terminal after malformed terminal", body: malformedWithUsage + "\n" + incomplete, status: http.StatusOK, wantTokens: 3},
		{name: "done sentinel alone", body: "data: [DONE]\n\n", status: http.StatusBadGateway},
		{name: "size with prior usage", body: progress + strings.Repeat("x", 20), limit: int64(len(progress) + 10), status: http.StatusBadGateway, wantTokens: 3},
		{name: "failed after usage", body: progress + failed, status: http.StatusBadGateway, wantTokens: 3},
		{name: "failed before usage", body: failed, failover: true},
		{name: "incomplete response", body: progress + incomplete, status: http.StatusOK, wantTokens: 3},
		{name: "failed JSON response", body: bareFailed, status: http.StatusBadGateway, wantTokens: 3},
		{name: "in-progress JSON response", body: bareInProgress, status: http.StatusBadGateway, wantTokens: 3},
		{name: "incomplete JSON response", body: bareIncomplete, status: http.StatusOK, wantTokens: 3},
		{name: "completed event carrying failed response", body: `data: {"type":"response.completed","response":` + bareFailed + "}\n\n", status: http.StatusBadGateway, wantTokens: 3},
	} {
		for _, passthrough := range []bool{false, true} {
			t.Run(tc.name+map[bool]string{false: "/native", true: "/passthrough"}[passthrough], func(t *testing.T) {
				recorder := httptest.NewRecorder()
				c, _ := gin.CreateTestContext(recorder)
				c.Request = httptest.NewRequest(http.MethodPost, "/v1/responses", nil)
				svc := &OpenAIGatewayService{cfg: &config.Config{Gateway: config.GatewayConfig{UpstreamResponseReadMaxBytes: tc.limit}}}
				resp := &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: io.NopCloser(strings.NewReader(tc.body))}
				result, err := svc.handleForcedResponsesStream(context.Background(), resp, c, &Account{Platform: PlatformOpenAI}, "gpt-test", "gpt-test", passthrough)
				if tc.failover {
					var failover *UpstreamFailoverError
					require.ErrorAs(t, err, &failover)
					require.False(t, c.Writer.Written())
				} else {
					require.Equal(t, tc.status, recorder.Code)
					require.Contains(t, recorder.Header().Get("Content-Type"), "application/json")
					if tc.status == http.StatusOK {
						require.NoError(t, err)
						require.Equal(t, "incomplete", gjson.Get(recorder.Body.String(), "status").String())
					} else {
						require.Error(t, err)
						require.Equal(t, "upstream_error", gjson.Get(recorder.Body.String(), "error.type").String())
					}
				}
				if tc.wantTokens > 0 {
					require.NotNil(t, result)
					require.True(t, result.upstreamIncomplete)
					require.Equal(t, tc.wantTokens, result.usage.InputTokens)
				} else {
					require.Nil(t, result)
				}
			})
		}
	}
}

func TestForcedResponsesStreamLimitsUpstreamBeforeRestoringTools(t *testing.T) {
	const added = "data: {\"type\":\"response.output_item.added\",\"output_index\":0,\"item\":{\"id\":\"item_test\",\"type\":\"function_call\",\"call_id\":\"call_test\",\"name\":\"example_tool\"}}\n\n"
	const completed = "data: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_test\",\"object\":\"response\",\"output\":[],\"usage\":{\"input_tokens\":3}}}\n\n"
	delta := "data: {\"type\":\"response.function_call_arguments.delta\",\"item_id\":\"item_test\",\"output_index\":0,\"delta\":\"" + strings.Repeat("a", 256) + "\"}\n\n"
	for _, tc := range []struct {
		name string
		body string
		code int
	}{
		{name: "within limit", body: added + delta + completed, code: http.StatusOK},
		{name: "over limit before restoration", body: added + strings.Repeat(delta, 4) + completed, code: http.StatusBadGateway},
	} {
		t.Run(tc.name, func(t *testing.T) {
			recorder := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(recorder)
			c.Request = httptest.NewRequest(http.MethodPost, "/v1/responses", nil)
			setOpenAIResponsesClientToolMapping(c, apicompat.ResponsesClientToolMapping{CustomTools: map[string]bool{"example_tool": true}})
			svc := &OpenAIGatewayService{cfg: &config.Config{Gateway: config.GatewayConfig{
				UpstreamResponseReadMaxBytes: int64(len(added + delta + completed)),
			}}}
			resp := &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: io.NopCloser(strings.NewReader(tc.body))}
			defer func() { _ = resp.Body.Close() }()
			result, err := svc.handleForcedResponsesStream(context.Background(), resp, c, &Account{Platform: PlatformOpenAI}, "gpt-test", "gpt-test", false)
			require.Equal(t, tc.code, recorder.Code)
			if tc.code == http.StatusOK {
				require.NoError(t, err)
				require.Equal(t, 3, result.usage.InputTokens)
			} else {
				require.ErrorContains(t, err, "Upstream response too large")
				require.Nil(t, result)
			}
		})
	}
}

func TestForcedResponsesUpstreamBodyClosesStalledHTTPBody(t *testing.T) {
	upstreamCanceled := make(chan struct{})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush()
		select {
		case <-r.Context().Done():
			close(upstreamCanceled)
		case <-ctx.Done():
		}
	}))
	defer server.Close()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, server.URL, nil)
	require.NoError(t, err)
	resp, err := server.Client().Do(req)
	require.NoError(t, err)
	defer resp.Body.Close()
	body := &forcedResponsesUpstreamBody{body: resp.Body, remaining: 10, interval: 20 * time.Millisecond}
	_, err = body.Read(make([]byte, 1))
	require.ErrorIs(t, err, errForcedResponsesStreamIdle)
	select {
	case <-upstreamCanceled:
	case <-ctx.Done():
		t.Fatal("upstream request was not closed on idle timeout")
	}
}
