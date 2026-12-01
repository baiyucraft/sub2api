package service

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptrace"
	"os"
	"strings"
	"testing"
	"testing/iotest"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	"github.com/Wei-Shaw/sub2api/internal/pkg/tlsfingerprint"
	"github.com/stretchr/testify/require"
)

func TestGeminiProbeUsageDiagnostics(t *testing.T) {
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	recorder := &operationalCostRecorder{billing: NewBillingService(&config.Config{}, nil), pending: make(chan OperationalCostEntry, 2)}
	old := operationalCosts.Swap(recorder)
	t.Cleanup(func() { operationalCosts.Store(old) })

	account := &Account{ID: 7, UpstreamConfigID: new(int64(9))}
	const requestBody = `{"contents":[{"parts":[{"text":"private-prompt"}]}]}`
	const responseBody = "data: {\"modelVersion\":\"gemini-fixture\",\"usageMetadata\":{\"promptTokenCount\":9557,\"ignored\":\"private-metadata\"}}\n\n" +
		"data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"private-answer\"}]},\"finishReason\":\"STOP\"}]," +
		"\"usageMetadata\":{\"promptTokenCount\":9559,\"cachedContentTokenCount\":0,\"candidatesTokenCount\":2,\"thoughtsTokenCount\":5,\"totalTokenCount\":9566}}\n\n"
	for _, tc := range []struct {
		name       string
		ctx        context.Context
		cost       bool
		diagnostic bool
	}{
		{
			name: "direct health",
			ctx: WithOperationalCostScope(
				context.WithValue(t.Context(), geminiHealthProbeRequestedModelKey{}, "public-model"),
				OperationalCostScope{Source: OperationalCostSourceHealthProbe, Account: account, Model: "gemini-3.8-flash", RoundID: "health-round"},
			),
			cost: true, diagnostic: true,
		},
		{
			name: "managed monitor",
			ctx: WithGeminiMonitorProbeDiagnostics(
				context.WithValue(t.Context(), ctxkey.ClientRequestID, "monitor-request"), 11, account, "public-model",
			),
			diagnostic: true,
		},
		{name: "regular gateway", ctx: t.Context()},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs.Reset()
			req, err := http.NewRequestWithContext(tc.ctx, http.MethodPost,
				"https://private-user:private-pass@gemini.example:8443/v1beta/models/gemini-3.8-flash:streamGenerateContent?key=private-query",
				strings.NewReader(requestBody))
			require.NoError(t, err)
			req.Header.Set("x-goog-api-key", "private-key")
			calls := 0
			resp, err := ObserveOperationalHTTPRequest(req, func(*http.Request) (*http.Response, error) {
				calls++
				return &http.Response{StatusCode: http.StatusOK,
					Header: http.Header{"Content-Type": {"text/event-stream"}, "X-Request-Id": {"upstream-request"}},
					Body:   io.NopCloser(iotest.OneByteReader(strings.NewReader(responseBody))),
				}, nil
			})
			require.NoError(t, err)
			actualBody, err := io.ReadAll(resp.Body)
			require.NoError(t, err)
			require.NoError(t, resp.Body.Close())
			require.Equal(t, responseBody, string(actualBody))
			require.Equal(t, 1, calls)

			if tc.cost {
				require.Len(t, recorder.pending, 1)
				entry := <-recorder.pending
				require.Equal(t, 9559, entry.Usage.Tokens.InputTokens)
				require.Equal(t, 7, entry.Usage.Tokens.OutputTokens)
			} else {
				require.Empty(t, recorder.pending)
			}
			if !tc.diagnostic {
				require.Empty(t, logs.String())
				return
			}
			require.NotContains(t, logs.String(), "private-")
			var event map[string]any
			for line := range strings.Lines(logs.String()) {
				if strings.Contains(line, `"msg":"gemini_probe_usage"`) {
					require.Nil(t, event, "one diagnostic per HTTP attempt")
					require.NoError(t, json.Unmarshal([]byte(line), &event))
				}
			}
			require.Equal(t, "gemini_probe_usage", event["msg"])
			require.Equal(t, "gemini.example", event["upstream_host"])
			require.EqualValues(t, len(requestBody), event["request_body_bytes"])
			require.Equal(t, "public-model", event["requested_model"])
			require.Equal(t, "gemini-3.8-flash", event["upstream_model"])
			require.Equal(t, "gemini-fixture", event["response_model_version"])
			require.Equal(t, "upstream-request", event["upstream_request_id"])
			require.Equal(t, map[string]any{
				"promptTokenCount": 9559.0, "cachedContentTokenCount": 0.0, "candidatesTokenCount": 2.0,
				"thoughtsTokenCount": 5.0, "totalTokenCount": 9566.0,
			}, event["usage_metadata"])
			if tc.cost {
				require.Equal(t, "health-round", event["round_id"])
			} else {
				require.Equal(t, 11.0, event["monitor_id"])
				require.Equal(t, "monitor-request", event["client_request_id"])
			}
		})
	}
}

func TestOperationalCostHTTPAttemptsAndTerminalUsage(t *testing.T) {
	recorder := &operationalCostRecorder{billing: NewBillingService(&config.Config{}, nil), pending: make(chan OperationalCostEntry, 4)}
	old := operationalCosts.Swap(recorder)
	t.Cleanup(func() { operationalCosts.Store(old) })
	upstreamID, keyID := int64(7), int64(9)
	rate := .25
	ctx := WithOperationalCostScope(context.Background(), OperationalCostScope{
		Source:  OperationalCostSourceConfidenceProbe,
		Account: &Account{ID: 4, Platform: PlatformOpenAI, UpstreamConfigID: &upstreamID, UpstreamKeyID: &keyID, RateMultiplier: &rate},
		RoundID: "probe-round",
	})
	for _, attempt := range []struct {
		path, body string
		code       int
		hasUsage   bool
	}{
		{"/v1/responses", `{"error":{"message":"Forbidden"}}`, http.StatusForbidden, false},
		{"/v1/responses", `{"error":{"message":"Bad Gateway"}}`, http.StatusBadGateway, false},
		{"/v1/responses", `{"error":{"message":"Unavailable"}}`, http.StatusServiceUnavailable, false},
		{"/v1/responses", "data: {\"type\":\"response.failed\",\"response\":{\"usage\":{\"input_tokens\":600,\"output_tokens\":22,\"input_tokens_details\":{\"cached_tokens\":300},\"output_tokens_details\":{\"reasoning_tokens\":11}}}}\n\n", http.StatusServiceUnavailable, true},
		{"/v1/chat/completions", "data: {\"choices\":[{\"finish_reason\":\"stop\"}]}\n\ndata: {\"choices\":[],\"usage\":{\"prompt_tokens\":300,\"completion_tokens\":3}}\n\ndata: [DONE]\n\n", http.StatusOK, true},
	} {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://upstream.example"+attempt.path, strings.NewReader(`{"model":"gpt-5.2"}`))
		require.NoError(t, err)
		resp, err := ObserveOperationalHTTPRequest(req, func(*http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: attempt.code, Header: http.Header{"Content-Type": {"text/event-stream"}, "X-Request-Id": {"probe-attempt"}},
				Body: io.NopCloser(strings.NewReader(attempt.body)),
			}, nil
		})
		require.NoError(t, err)
		body, err := io.ReadAll(resp.Body)
		require.NoError(t, err)
		require.Equal(t, attempt.body, string(body))
		require.NoError(t, resp.Body.Close())
		if !attempt.hasUsage {
			require.Len(t, recorder.pending, 1)
			entry := <-recorder.pending
			require.Equal(t, attempt.code, entry.HTTPStatus)
			require.Equal(t, "usage_incomplete", entry.Reason)
			require.Nil(t, entry.CostCNY)
		}
	}
	first, second := <-recorder.pending, <-recorder.pending
	require.Empty(t, recorder.pending, "EOF and Close must not produce duplicate rows")
	require.Equal(t, first.RoundID, second.RoundID)
	require.NotEqual(t, first.AttemptID, second.AttemptID)
	require.Equal(t, OperationalCostSourceConfidenceProbe, first.Source)
	require.Equal(t, "probe-attempt", first.RequestID)
	require.EqualValues(t, 7, first.UpstreamConfigID)
	require.Equal(t, "gpt-5.2", first.Model)
	require.Equal(t, http.StatusServiceUnavailable, first.HTTPStatus)
	require.Equal(t, "estimated", first.Status)
	require.Equal(t, "estimated", second.Status)
	require.Equal(t, 300, first.Usage.Tokens.InputTokens)
	require.Equal(t, 300, first.Usage.Tokens.CacheReadTokens)
	require.Equal(t, 11, first.Usage.ReasoningTokens)
	require.Equal(t, 3, second.Usage.Tokens.OutputTokens)
	require.InDelta(t, *first.BaseCost*.25, *first.CostCNY, 1e-12)
}

func TestOperationalCostHTTPCancellationAndMissingUsage(t *testing.T) {
	recorder := &operationalCostRecorder{pending: make(chan OperationalCostEntry, 5)}
	old := operationalCosts.Swap(recorder)
	t.Cleanup(func() { operationalCosts.Store(old) })
	ctx, cancel := context.WithCancel(WithOperationalCostScope(context.Background(), OperationalCostScope{Source: OperationalCostSourceQuotaProbe}))
	for _, attempt := range []struct {
		method, path string
		wrote        bool
		wantRecord   bool
	}{
		{http.MethodGet, "/v1/models", false, false},
		{http.MethodPost, "/v1/responses", false, false},
		{http.MethodPost, "/v1/responses", true, true},
	} {
		req, err := http.NewRequestWithContext(ctx, attempt.method, "https://upstream.example"+attempt.path, nil)
		require.NoError(t, err)
		_, err = ObserveOperationalHTTPRequest(req, func(req *http.Request) (*http.Response, error) {
			if attempt.wrote {
				httptrace.ContextClientTrace(req.Context()).WroteHeaders()
			}
			return nil, context.DeadlineExceeded
		})
		require.ErrorIs(t, err, context.DeadlineExceeded)
		if attempt.wantRecord {
			row := <-recorder.pending
			require.Equal(t, "unknown", row.Status)
			require.Equal(t, "response_timeout", row.Reason)
			require.Nil(t, row.CostCNY)
		} else {
			require.Empty(t, recorder.pending)
		}
	}
	cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://upstream.example/v1/responses", nil)
	require.NoError(t, err)
	_, err = ObserveOperationalHTTPRequest(req, func(*http.Request) (*http.Response, error) { return nil, context.Canceled })
	require.ErrorIs(t, err, context.Canceled)
	require.Empty(t, recorder.pending)
}

func TestBusinessFailoverCostRecordsOnlyDiscardedUsage(t *testing.T) {
	recorder := &operationalCostRecorder{billing: NewBillingService(&config.Config{}, nil), pending: make(chan OperationalCostEntry, 4)}
	old := operationalCosts.Swap(recorder)
	t.Cleanup(func() { operationalCosts.Store(old) })
	configID, keyID := int64(7), int64(9)
	account := &Account{ID: 4, Platform: PlatformOpenAI, UpstreamConfigID: &configID, UpstreamKeyID: &keyID}
	key := &APIKey{GroupID: new(int64(22))}
	ctx := context.Background()
	failed := &UpstreamFailoverError{
		StatusCode:      http.StatusServiceUnavailable,
		ResponseBody:    []byte(`{"response":{"usage":{"input_tokens":200,"output_tokens":3,"input_tokens_details":{"cached_tokens":100}}}}`),
		ResponseHeaders: http.Header{"X-Request-Id": {"failed-attempt"}},
	}
	RecordBusinessFailoverCost(ctx, account, key, "gpt-5.2", "/v1/responses", failed)
	RecordBusinessFailoverCost(ctx, account, key, "gpt-5.2", "/v1/responses", failed)
	require.Len(t, recorder.pending, 1)
	entry := <-recorder.pending
	require.Equal(t, OperationalCostSourceBusinessRetry, entry.Source)
	require.EqualValues(t, 4, entry.AccountID)
	require.EqualValues(t, 7, entry.UpstreamConfigID)
	require.EqualValues(t, 22, entry.GroupID)
	require.Equal(t, "failed-attempt", entry.RequestID)
	require.Equal(t, "estimated", entry.Status)
	require.Equal(t, 100, entry.Usage.Tokens.InputTokens)
	require.Equal(t, 100, entry.Usage.Tokens.CacheReadTokens)

	partial := &UpstreamFailoverError{StatusCode: 529, costHTTPStatus: http.StatusOK, costProtocol: "anthropic", costUsage: UsageTokens{InputTokens: 20, CacheReadTokens: 7}}
	monitorKey := &APIKey{GroupID: key.GroupID, Purpose: APIKeyPurposeManagedMonitor, ManagedMonitorID: new(int64(9))}
	RecordBusinessFailoverCost(ctx, account, monitorKey, "claude-sonnet-5", "/v1/chat/completions", partial)
	RecordBusinessFailoverCost(ctx, account, key, "gpt-5.2", "/v1/responses", &UpstreamFailoverError{StatusCode: 503})
	require.Len(t, recorder.pending, 1)
	entry = <-recorder.pending
	require.Equal(t, OperationalCostSourceChannelMonitor, entry.Source)
	require.EqualValues(t, 9, entry.MonitorID)
	require.Equal(t, "anthropic", entry.Protocol)
	require.Equal(t, http.StatusOK, entry.HTTPStatus)
	require.Equal(t, "estimated", entry.Status)
	require.Equal(t, 7, entry.Usage.Tokens.CacheReadTokens)
	want := tryModelFilePricing(recorder.billing, entry.Model, UsageTokens{InputTokens: 20, CacheReadTokens: 7}, "", entry.OccurredAt, true)
	require.NotNil(t, want)
	require.InDelta(t, *want, *entry.CostCNY, 1e-12)
}

func TestOperationalCostPricesUsageBeforeTimeout(t *testing.T) {
	billing := NewBillingService(&config.Config{}, nil)
	recorder := &operationalCostRecorder{billing: billing, pending: make(chan OperationalCostEntry, 1)}
	at := time.Now()
	rate := .25
	reader := &operationalUsageReader{
		recorder: recorder,
		entry: OperationalCostEntry{
			Model: "gpt-5.2", Protocol: "responses", OccurredAt: at, AccountRateMultiplier: &rate,
		},
		price:     operationalCostPricing(billing, "gpt-5.2", nil, at),
		streaming: true,
	}
	reader.capture([]byte("data: {\"type\":\"response.in_progress\",\"usage\":{\"input_tokens\":8,\"output_tokens\":1}}\n\n"))
	reader.finish(context.DeadlineExceeded)
	got := <-recorder.pending
	require.False(t, got.Usage.Complete)
	require.Equal(t, "response_timeout", got.Reason)
	require.Equal(t, "estimated", got.Status)
	want := tryModelFilePricing(billing, "gpt-5.2", UsageTokens{InputTokens: 8, OutputTokens: 1}, "", at, true)
	require.NotNil(t, want)
	require.InDelta(t, *want*rate, *got.CostCNY, 1e-12)
}

func TestOperationalCostUsageProtocols(t *testing.T) {
	for _, tc := range []struct {
		protocol, body string
		input, output  int
		cacheRead      int
		cacheWrite     int
	}{
		{
			protocol: "anthropic",
			body: "data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":20,\"cache_read_input_tokens\":7,\"cache_creation_input_tokens\":3,\"output_tokens\":1}}}\n\n" +
				"data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":11}}\n\n",
			input: 20, output: 11, cacheRead: 7, cacheWrite: 3,
		},
		{
			protocol: "gemini",
			body:     "data: {\"response\":{\"usageMetadata\":{\"promptTokenCount\":20,\"cachedContentTokenCount\":7,\"candidatesTokenCount\":9,\"thoughtsTokenCount\":5,\"totalTokenCount\":34}}}\n\n",
			input:    13, output: 14, cacheRead: 7,
		},
		{
			protocol: "gemini",
			body:     "data: {\"usageMetadata\":{\"promptTokenCount\":20,\"thoughtsTokenCount\":5,\"totalTokenCount\":34}}\n\n",
			input:    20, output: 14,
		},
	} {
		t.Run(tc.protocol, func(t *testing.T) {
			r := &operationalUsageReader{
				recorder: &operationalCostRecorder{pending: make(chan OperationalCostEntry, 1)},
				entry:    OperationalCostEntry{Protocol: tc.protocol}, streaming: true,
			}
			for i := range len(tc.body) {
				r.capture([]byte(tc.body[i : i+1]))
			}
			r.finish(nil)
			got := <-r.recorder.pending
			require.True(t, got.Usage.Complete)
			require.Equal(t, tc.input, got.Usage.Tokens.InputTokens)
			require.Equal(t, tc.output, got.Usage.Tokens.OutputTokens)
			require.Equal(t, tc.cacheRead, got.Usage.Tokens.CacheReadTokens)
			require.Equal(t, tc.cacheWrite, got.Usage.Tokens.CacheCreationTokens)
			require.Equal(t, "missing_price", got.Reason)
		})
	}
}

func TestOperationalCostOpenAIStreamUsage(t *testing.T) {
	for _, tt := range []struct {
		name, protocol, body string
		readErr              error
		complete             bool
		input, output        int
		reason               string
	}{
		{
			name: "Responses multiline usage and explicit zero", protocol: "responses",
			body:     "event: response.completed\r\ndata: {\"data\":{\"response\":{\"usage\":{\"input_tokens\":0,\r\ndata: \"output_tokens\":4}}}}\r\n\r\n",
			complete: true, output: 4, reason: "missing_price",
		},
		{
			name: "Responses usage split across events", protocol: "responses",
			body: "data: {\"type\":\"response.in_progress\",\"data\":{\"usage\":{\"input_tokens\":8,\"output_tokens\":1}}}\n\n" +
				"data: {\"type\":\"response.incomplete\",\"response\":{},\"usage\":{\"output_tokens\":5}}",
			complete: true, input: 8, output: 5, reason: "missing_price",
		},
		{
			name: "Responses timeout with progressive snapshot", protocol: "responses",
			body:    "data: {\"type\":\"response.in_progress\",\"usage\":{\"input_tokens\":8,\"output_tokens\":1}}\n\n",
			readErr: context.DeadlineExceeded, input: 8, output: 1, reason: "missing_price",
		},
		{
			name: "Responses finished without final output usage", protocol: "responses",
			body: "data: {\"type\":\"response.in_progress\",\"usage\":{\"input_tokens\":8,\"output_tokens\":1}}\n\n" +
				"data: {\"type\":\"response.completed\",\"response\":{\"usage\":{\"input_tokens\":8}}}\n\n",
			input: 8, output: 1, reason: "missing_price",
		},
		{
			name: "Responses preserves final usage over a later progressive event", protocol: "responses",
			body: "data: {\"type\":\"response.completed\",\"response\":{\"usage\":{\"input_tokens\":8,\"output_tokens\":5}}}\n\n" +
				"data: {\"type\":\"response.in_progress\",\"usage\":{\"input_tokens\":8,\"output_tokens\":1}}\n\n",
			complete: true, input: 8, output: 5, reason: "missing_price",
		},
		{
			name: "Chat usage after finish reason", protocol: "chat_completions",
			body: "data: {\"choices\":[{\"finish_reason\":null}],\"usage\":{\"prompt_tokens\":9}}\n\n" +
				"data: {\"choices\":[{\"finish_reason\":\"stop\"}]}\n\n" +
				"data: {\"data\":{\"choices\":[],\"usage\":{\"completion_tokens\":0}}}\n\n" +
				"data: [DONE]\n\n",
			complete: true, input: 9, reason: "missing_price",
		},
		{
			name: "Chat malformed input count stays incomplete", protocol: "chat_completions",
			body: "data: {\"choices\":[{\"finish_reason\":null}],\"usage\":{\"prompt_tokens\":\"0\"}}\n\n" +
				"data: {\"choices\":[],\"usage\":{\"completion_tokens\":4}}\n\n",
			output: 4, reason: "missing_price",
		},
	} {
		t.Run(tt.name, func(t *testing.T) {
			reader := &operationalUsageReader{
				recorder: &operationalCostRecorder{pending: make(chan OperationalCostEntry, 1)},
				entry:    OperationalCostEntry{Protocol: tt.protocol}, streaming: true,
			}
			for i := range len(tt.body) {
				reader.capture([]byte(tt.body[i : i+1]))
			}
			reader.finish(tt.readErr)
			entry := <-reader.recorder.pending
			require.Equal(t, tt.complete, entry.Usage.Complete)
			require.Equal(t, tt.input, entry.Usage.Tokens.InputTokens)
			require.Equal(t, tt.output, entry.Usage.Tokens.OutputTokens)
			require.Equal(t, tt.reason, entry.Reason)
		})
	}
}

func TestOperationalCostOpenAIStreamSkipsOversizedEvent(t *testing.T) {
	reader := &operationalUsageReader{
		recorder: &operationalCostRecorder{pending: make(chan OperationalCostEntry, 1)},
		entry:    OperationalCostEntry{Protocol: "responses"}, streaming: true,
	}
	reader.capture([]byte("event: response.completed\n" + strings.Repeat("data: "+strings.Repeat(" ", 8192)+"\n", 64)))
	reader.capture([]byte("data: {\"usage\":{\"input_tokens\":90,\"output_tokens\":90}}\n\n"))
	require.False(t, reader.inputSeen)
	require.False(t, reader.entry.Usage.Complete)
	reader.capture([]byte("data: {\"type\":\"response.completed\",\"response\":{\"usage\":{\"input_tokens\":9,\"output_tokens\":4}}}\n\n"))
	reader.finish(nil)
	entry := <-reader.recorder.pending
	require.True(t, entry.Usage.Complete)
	require.Equal(t, 9, entry.Usage.Tokens.InputTokens)
	require.Equal(t, 4, entry.Usage.Tokens.OutputTokens)
}

type observedHealthProbeTransport struct {
	upstreamHealthProbeHTTPStub
}

func (s *observedHealthProbeTransport) Do(req *http.Request, proxy string, accountID int64, concurrency int) (*http.Response, error) {
	return ObserveOperationalHTTPRequest(req, func(observed *http.Request) (*http.Response, error) {
		return s.upstreamHealthProbeHTTPStub.Do(observed, proxy, accountID, concurrency)
	})
}

func (s *observedHealthProbeTransport) DoWithTLS(req *http.Request, proxy string, accountID int64, concurrency int, _ *tlsfingerprint.Profile) (*http.Response, error) {
	return s.Do(req, proxy, accountID, concurrency)
}

type observedAntigravityProbeTransport struct {
	queuedHTTPUpstreamStub
}

func (s *observedAntigravityProbeTransport) Do(req *http.Request, proxy string, accountID int64, concurrency int) (*http.Response, error) {
	return ObserveOperationalHTTPRequest(req, func(observed *http.Request) (*http.Response, error) {
		return s.queuedHTTPUpstreamStub.Do(observed, proxy, accountID, concurrency)
	})
}

func TestOperationalCostAntigravityReadsUsageAfterCandidateFinish(t *testing.T) {
	recorder := &operationalCostRecorder{billing: NewBillingService(&config.Config{}, nil), pending: make(chan OperationalCostEntry, 1)}
	old := operationalCosts.Swap(recorder)
	t.Cleanup(func() { operationalCosts.Store(old) })
	frames := "data: {\"response\":{\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"42\"}]},\"finishReason\":\"STOP\"}]}}\n\n" +
		"data: {\"response\":{\"usageMetadata\":{\"promptTokenCount\":20,\"candidatesTokenCount\":9,\"totalTokenCount\":29}}}\n\n"
	transport := &observedAntigravityProbeTransport{queuedHTTPUpstreamStub: queuedHTTPUpstreamStub{
		responses: []*http.Response{{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       io.NopCloser(iotest.OneByteReader(strings.NewReader(frames))),
		}},
	}}
	upstreamID, keyID := int64(7), int64(9)
	account := &Account{
		ID: 700, Platform: PlatformAntigravity, Type: AccountTypeOAuth, Concurrency: 1,
		UpstreamConfigID: &upstreamID, UpstreamKeyID: &keyID,
		Credentials: map[string]any{
			"access_token": "test-token", "expires_at": time.Now().Add(time.Hour).Format(time.RFC3339), "project_id": "test-project",
			"model_mapping": map[string]any{"probe-gemini": "gemini-3.6-flash"},
		},
	}
	ctx := WithOperationalCostScope(context.Background(), OperationalCostScope{Source: OperationalCostSourceHealthProbe, Account: account})
	svc := &AntigravityGatewayService{tokenProvider: NewAntigravityTokenProvider(nil, nil, nil), httpUpstream: transport}
	result, err := svc.TestConnectionWithPromptStreaming(ctx, account, "probe-gemini", "answer with 42")
	require.NoError(t, err)
	require.Equal(t, "42", result.Text)
	require.Equal(t, "STOP", result.FinishReason)
	require.Len(t, recorder.pending, 1)
	entry := <-recorder.pending
	require.Equal(t, "gemini-3.6-flash", entry.Model)
	require.True(t, entry.Usage.Complete)
	require.Equal(t, 9, entry.Usage.Tokens.OutputTokens)
	require.Equal(t, "estimated", entry.Status)
}

func TestOperationalCostMatchesGatewayModelFallback(t *testing.T) {
	billing := NewBillingService(&config.Config{}, nil)
	at := time.Now()
	require.NotNil(t, operationalCostPricing(billing, "unlisted-claude-opus", nil, at))
	price := operationalCostPricing(billing, "grok-4.7", nil, at)
	require.NotNil(t, price)
	require.Equal(t, PricingSourceFallback, price.Source)
}

func TestOperationalCostPricesDeepSeekV41FlashAlias(t *testing.T) {
	billing := NewBillingService(&config.Config{}, nil)
	recorder := &operationalCostRecorder{billing: billing}
	rate, unit := 0.3, 1.0
	for _, hour := range []int{2, 12} {
		at := time.Date(2026, 11, 30, hour, 0, 0, 0, time.UTC)
		entry := OperationalCostEntry{
			Model: "deepseek-v4.1-flash", OccurredAt: at, AccountRateMultiplier: &rate, ToCNYRate: &unit,
			Usage: OperationalCostUsage{Complete: true, Tokens: UsageTokens{InputTokens: 1000, OutputTokens: 500, CacheReadTokens: 1000}},
		}
		priceOperationalCost(recorder, &entry, operationalCostPricing(billing, entry.Model, nil, at), "", "", false, 1)
		require.Equal(t, "estimated", entry.Status)
		require.Equal(t, "deepseek-v4.1-flash", entry.Model)
		require.InDelta(t, 0.000453*deepseekPeakMultiplierAt(at)*rate, *entry.CostCNY, 1e-12)
		require.NotNil(t, entry.Usage.Pricing)
	}
}

func TestOperationalCostPreservesSupplierAmountAndUsage(t *testing.T) {
	for _, tc := range []struct {
		provider, body, status, reason string
		rate                           *float64
		amount                         float64
		units                          float64
	}{
		{provider: "exa", body: `{"costDollars":{"total":0.005}}`, status: "unknown", reason: "missing_conversion"},
		{provider: "exa", body: `{"costDollars":{"total":0.005}}`, status: "billed", reason: "supplier_reported", rate: new(7.0), amount: .035},
		{provider: "tavily", body: `{"usage":{"credits":2}}`, status: "unknown", reason: "missing_supplier_contract_price", units: 2},
	} {
		t.Run(tc.provider+"/"+tc.reason, func(t *testing.T) {
			recorder := &operationalCostRecorder{pending: make(chan OperationalCostEntry, 1)}
			reader := &operationalUsageReader{
				recorder: recorder,
				entry: OperationalCostEntry{
					Source: OperationalCostSourceExternalSearch, Provider: tc.provider, Protocol: "search", ToCNYRate: tc.rate,
				},
			}
			reader.capture([]byte(tc.body))
			reader.finish(nil)
			actual := <-recorder.pending
			require.True(t, actual.Usage.Complete)
			require.Equal(t, tc.status, actual.Status)
			require.Equal(t, tc.reason, actual.Reason)
			require.Equal(t, tc.units, actual.Usage.Units)
			if tc.provider == "exa" {
				require.Equal(t, "USD", actual.Currency)
				require.InDelta(t, .005, *actual.BaseCost, 1e-12)
			}
			if tc.status == "billed" {
				require.InDelta(t, tc.amount, *actual.CostCNY, 1e-12)
			} else {
				require.Nil(t, actual.CostCNY)
			}
		})
	}
}

func TestOperationalCostPricesThirdPartyMeasuredUsage(t *testing.T) {
	cfg := &config.Config{Pricing: config.PricingConfig{OperationalSuppliers: map[string]config.OperationalSupplierPricing{
		"brave":    {Currency: "CNY", UnitPrice: map[string]float64{"requests": .01}},
		"tavily":   {Currency: "USD", ToCNYRate: new(7.0), UnitPrice: map[string]float64{"credits": .002}},
		"exa":      {Currency: "USD", ToCNYRate: new(7.0), UnitPrice: map[string]float64{"requests": .50}},
		"typesafe": {Currency: "CNY", UnitPrice: map[string]float64{"input_tokens": .000001, "output_tokens": .000002}},
	}}}
	billing := NewBillingService(cfg, nil)
	for _, tc := range []struct {
		provider, protocol, body, state, reason string
		httpStatus                              int
		amount                                  float64
	}{
		{"brave", "search", `{}`, "estimated", "supplier_contract", 200, .01},
		{"brave", "search", `{}`, "unknown", "missing_supplier_usage", 503, 0},
		{"tavily", "search", `{"usage":{"credits":3}}`, "estimated", "supplier_contract", 200, .042},
		{"tavily", "search", `{}`, "unknown", "missing_supplier_usage", 200, 0},
		{"exa", "search", `{"costDollars":{"total":0.005}}`, "billed", "supplier_reported", 200, .035},
		{"typesafe", "typesafe_systemone", `{"usage":{"input_tokens":1000,"output_tokens":500}}`, "estimated", "supplier_contract", 200, .002},
	} {
		t.Run(tc.provider+"/"+tc.reason, func(t *testing.T) {
			recorder := &operationalCostRecorder{billing: billing, pending: make(chan OperationalCostEntry, 1)}
			source := OperationalCostSourceExternalSearch
			if tc.protocol == "typesafe_systemone" {
				source = OperationalCostSourceExternalModeration
			}
			reader := &operationalUsageReader{recorder: recorder, entry: OperationalCostEntry{
				Source: source, Provider: tc.provider, Protocol: tc.protocol, HTTPStatus: tc.httpStatus,
				Usage: OperationalCostUsage{Requests: 1},
			}}
			reader.capture([]byte(tc.body))
			reader.finish(nil)
			actual := <-recorder.pending
			require.Equal(t, tc.state, actual.Status)
			require.Equal(t, tc.reason, actual.Reason)
			if tc.state == "unknown" {
				require.Nil(t, actual.CostCNY)
			} else {
				require.InDelta(t, tc.amount, *actual.CostCNY, 1e-12)
			}
			if tc.state == "estimated" {
				require.Equal(t, cfg.Pricing.OperationalSuppliers[tc.provider].UnitPrice, actual.Usage.Pricing.UnitPrice)
			}
		})
	}
}

func TestOperationalCostPreservesUsageForWrongHealthAnswer(t *testing.T) {
	recorder := &operationalCostRecorder{billing: NewBillingService(&config.Config{}, nil), pending: make(chan OperationalCostEntry, 1)}
	old := operationalCosts.Swap(recorder)
	t.Cleanup(func() { operationalCosts.Store(old) })
	upstream := &observedHealthProbeTransport{upstreamHealthProbeHTTPStub: upstreamHealthProbeHTTPStub{
		answerWrap: func(string) string { return "Not a valid arithmetic answer." },
	}}
	groupID, upstreamID, keyID := int64(8), int64(7), int64(9)
	account := &Account{
		ID: 700, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Concurrency: 1,
		Credentials: map[string]any{"api_key": "test-secret", "base_url": "https://provider.example"},
		GroupIDs:    []int64{groupID}, UpstreamConfigID: &upstreamID, UpstreamKeyID: &keyID,
	}
	svc := &AccountTestService{httpUpstream: upstream, cfg: &config.Config{}}
	result, err := svc.RunUpstreamHealthProbe(context.Background(), account, "gpt-5.2")
	require.Error(t, err)
	require.Equal(t, "probe_response_mismatch", result.Reason)
	require.Len(t, recorder.pending, 1)
	entry := <-recorder.pending
	require.Equal(t, OperationalCostSourceHealthProbe, entry.Source)
	require.Equal(t, upstreamID, entry.UpstreamConfigID)
	require.Zero(t, entry.GroupID, "probe pricing must not inherit a sales group")
	require.True(t, entry.Usage.Complete)
	require.Positive(t, entry.Usage.Tokens.InputTokens)
	require.Equal(t, "estimated", entry.Status)
	require.NotNil(t, entry.CostCNY)
	require.Positive(t, *entry.CostCNY)
}

type operationalCostRetryRepo struct {
	attempts chan OperationalCostEntry
}

func (r *operationalCostRetryRepo) InsertOperationalCost(_ context.Context, entry OperationalCostEntry) error {
	alreadyTried := len(r.attempts) != 0
	r.attempts <- entry
	if !alreadyTried {
		return context.DeadlineExceeded
	}
	return nil
}

func TestOperationalCostWriteRetryUsesOriginalAttempt(t *testing.T) {
	repo := &operationalCostRetryRepo{attempts: make(chan OperationalCostEntry, 2)}
	spool := t.TempDir()
	entry := OperationalCostEntry{AttemptID: "attempt", RoundID: "round", Status: "unknown"}
	initial := &operationalCostRecorder{repo: repo, spool: spool}
	require.NoError(t, initial.persistPending(entry))
	initial.replayPending(context.Background())
	files, err := os.ReadDir(spool)
	require.NoError(t, err)
	require.Len(t, files, 1, "failed writes must leave the original record on disk")

	ctx, cancel := context.WithCancel(context.Background())
	restarted := &operationalCostRecorder{repo: repo, spool: spool, done: make(chan struct{})}
	go restarted.writeLoop(ctx)
	t.Cleanup(func() {
		cancel()
		<-restarted.done
	})
	require.Eventually(t, func() bool {
		files, err := os.ReadDir(spool)
		return err == nil && len(files) == 0
	}, 4*time.Second, 20*time.Millisecond)
	require.Len(t, repo.attempts, 2)
	require.Equal(t, entry, <-repo.attempts)
	require.Equal(t, entry, <-repo.attempts)
}
