//go:build unit

package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

type retryProbeHandler struct {
	mu            sync.Mutex
	calls         int
	requestIDs    []string
	logRequestIDs []string
	failures      int
	cancelFirst   context.CancelFunc
	switches      int
}

type unknownMonitorRepo struct {
	ChannelMonitorRepository
	monitor      *ChannelMonitor
	rows         []*ChannelMonitorHistoryRow
	insertCalls  int
	markCalls    int
	insertCtx    context.Context
	markCtx      context.Context
	beforeInsert func(context.Context) error
	afterInsert  func()
	beforeMark   func(context.Context) error
	insertErr    error
	markErr      error
}

func (r *unknownMonitorRepo) GetByID(context.Context, int64) (*ChannelMonitor, error) {
	return r.monitor, nil
}

func (r *unknownMonitorRepo) InsertHistoryBatch(ctx context.Context, rows []*ChannelMonitorHistoryRow) error {
	r.insertCalls++
	r.insertCtx = ctx
	if err := ctx.Err(); err != nil {
		return err
	}
	if r.beforeInsert != nil {
		if err := r.beforeInsert(ctx); err != nil {
			return err
		}
	}
	if r.insertErr != nil {
		return r.insertErr
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	r.rows = append(r.rows, rows...)
	if r.afterInsert != nil {
		r.afterInsert()
	}
	return nil
}

func (r *unknownMonitorRepo) MarkChecked(ctx context.Context, _ int64, _ time.Time) error {
	r.markCalls++
	r.markCtx = ctx
	if err := ctx.Err(); err != nil {
		return err
	}
	if r.beforeMark != nil {
		if err := r.beforeMark(ctx); err != nil {
			return err
		}
	}
	return r.markErr
}

type failingMonitorDecryptor struct{}

func (failingMonitorDecryptor) Encrypt(string) (string, error) { return "", nil }
func (failingMonitorDecryptor) Decrypt(string) (string, error) {
	return "", context.Canceled
}

func (h *retryProbeHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	h.mu.Lock()
	h.calls++
	call := h.calls
	h.requestIDs = append(h.requestIDs, r.Header.Get("X-Client-Request-ID"))
	h.logRequestIDs = append(h.logRequestIDs, r.Header.Get("X-Request-ID"))
	cancel := h.cancelFirst
	if call == 1 {
		h.cancelFirst = nil
	}
	h.mu.Unlock()
	if cancel != nil {
		cancel()
	}
	var body map[string]any
	_ = json.NewDecoder(r.Body).Decode(&body)
	_ = r.Body.Close()
	if h.switches > 0 {
		w.Header().Set("X-Sub2API-Monitor-Switches", fmt.Sprintf("%d", h.switches))
	}
	if call <= h.failures {
		http.Error(w, "temporary gateway failure", http.StatusBadGateway)
		return
	}
	_ = json.NewEncoder(w).Encode(map[string]any{
		"choices": []map[string]any{{
			"message": map[string]string{"content": answerFromOpenAIRequest(body)},
		}},
	})
}

func TestRunCheckForModel_GatewaySwitchWithinDefaultToleranceIsOperational(t *testing.T) {
	h := &retryProbeHandler{switches: 1}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	swapMonitorHTTPClient(t)

	res := runCheckForModelWithRetry(
		context.Background(), MonitorProviderOpenAI, srv.URL, "sk-test", "gpt-test", nil, 1, 0,
	)
	require.Equal(t, MonitorStatusOperational, res.Status)
	require.Equal(t, 1, res.AccountSwitchCount)
}

func TestFinalizeOperationalOrDegraded_ToleranceBoundaries(t *testing.T) {
	policy := channelMonitorDegradedPolicy{Threshold: 60 * time.Second, RetryTolerance: 2, SwitchTolerance: 3}
	res := finalizeOperationalOrDegraded(&CheckResult{AccountSwitchCount: 3}, time.Second, 1000, policy)
	require.Equal(t, MonitorStatusOperational, res.Status)

	res = finalizeOperationalOrDegraded(&CheckResult{RetryCount: 3}, time.Second, 1000, policy)
	require.Equal(t, MonitorStatusDegraded, res.Status)
	require.Contains(t, res.Message, "重试")

	res = finalizeOperationalOrDegraded(&CheckResult{AccountSwitchCount: 4}, time.Second, 1000, policy)
	require.Equal(t, MonitorStatusDegraded, res.Status)
	require.Contains(t, res.Message, "换号")

	res = finalizeOperationalOrDegraded(&CheckResult{}, 60*time.Second, 60000, policy)
	require.Equal(t, MonitorStatusDegraded, res.Status)
	require.Contains(t, res.Message, "慢响应")
}

func TestRunCheckForModelWithRetry_RetrySuccessIsDegradedAndUsesNewRequestIDs(t *testing.T) {
	h := &retryProbeHandler{failures: 1}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	swapMonitorHTTPClient(t)

	retryDelay := 30 * time.Millisecond
	res := runCheckForModelWithRetry(
		context.Background(), MonitorProviderOpenAI, srv.URL, "sk-test", "gpt-test", &CheckOptions{managedLocal: true}, 3, retryDelay,
		channelMonitorDegradedPolicy{Threshold: 60 * time.Second, RetryTolerance: 0, SwitchTolerance: 3},
	)
	require.Equal(t, MonitorStatusDegraded, res.Status)
	require.Contains(t, res.Message, "重试")
	require.NotNil(t, res.LatencyMs)
	require.GreaterOrEqual(t, *res.LatencyMs, int(retryDelay.Milliseconds()))

	h.mu.Lock()
	defer h.mu.Unlock()
	require.Equal(t, 2, h.calls)
	require.Len(t, h.requestIDs, 2)
	require.NotEmpty(t, h.requestIDs[0])
	require.NotEqual(t, h.requestIDs[0], h.requestIDs[1])
	require.Equal(t, h.requestIDs, h.logRequestIDs)
}

func TestRunCheckForModel_PreservesManualGatewayRequestID(t *testing.T) {
	h := &retryProbeHandler{}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	swapMonitorHTTPClient(t)

	result := runCheckForModel(context.Background(), MonitorProviderOpenAI, srv.URL, "key", "model", &CheckOptions{
		ExtraHeaders: map[string]string{"x-request-id": "custom"},
	})
	require.Equal(t, MonitorStatusOperational, result.Status)

	h.mu.Lock()
	defer h.mu.Unlock()
	require.Equal(t, []string{"custom"}, h.logRequestIDs)
	require.Equal(t, []string{result.requestID}, h.requestIDs)
}

func TestRunCheckForModelWithRetry_LegacyToleranceStillMarksRecoveryDegraded(t *testing.T) {
	h := &retryProbeHandler{failures: 1}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	swapMonitorHTTPClient(t)

	res := runCheckForModelWithRetry(
		context.Background(), MonitorProviderOpenAI, srv.URL, "sk-test", "gpt-test", nil, 3, time.Millisecond,
		channelMonitorDegradedPolicy{Threshold: 60 * time.Second, RetryTolerance: 2, SwitchTolerance: 3},
	)
	require.Equal(t, MonitorStatusDegraded, res.Status)
	require.Equal(t, 1, res.RetryCount)
}

func TestRunCheckForModelWithRetry_SkipsThirdAttemptWithTwoSecondsRemaining(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), 63*time.Second)
		defer cancel()
		calls := 0
		requestIDs := make([]string, 0, 2)
		originalClient := monitorHTTPClient
		monitorHTTPClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			calls++
			requestIDs = append(requestIDs, req.Header.Get("X-Client-Request-ID"))
			_ = req.Body.Close()
			if calls > 2 {
				t.Fatal("retry should stop after the second timeout")
			}
			time.Sleep(30*time.Second + time.Duration(calls-1)*500*time.Millisecond)
			return nil, fmt.Errorf("attempt %d: %w", calls, context.DeadlineExceeded)
		})}
		defer func() { monitorHTTPClient = originalClient }()

		options := &CheckOptions{
			probeBudget:  channelMonitorProbeBudget{First: 31 * time.Second},
			monitorID:    42,
			ExtraHeaders: map[string]string{"x-client-request-id": "custom"},
		}
		result := runCheckForModelWithRetry(ctx, MonitorProviderOpenAI, "https://monitor.invalid", "key", "model", options, 3, 0)
		require.Equal(t, 2, calls)
		require.Len(t, requestIDs, 2)
		require.NotEqual(t, requestIDs[0], requestIDs[1])
		require.NotEqual(t, "custom", requestIDs[1])
		require.Equal(t, requestIDs[1], result.requestID)
		require.EqualValues(t, 42, result.monitorID)
		require.Equal(t, MonitorStatusError, result.Status)
		require.Contains(t, result.Message, "attempt 2")
		require.Equal(t, 1, result.RetryCount)
		require.Equal(t, 60_500, *result.LatencyMs)
		require.True(t, result.retryBudgetExhausted)
	})
}

// A shortened deadline makes the second check observable while the
// underlying context still accepts work.
type monitorBudgetDeadlineContext struct {
	context.Context
	deadline atomic.Int64
}

func (c *monitorBudgetDeadlineContext) Deadline() (time.Time, bool) {
	return time.Unix(0, c.deadline.Load()), true
}

func TestRunCheckForModelWithRetry_RechecksBudgetAfterDelay(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx := &monitorBudgetDeadlineContext{Context: context.Background()}
		ctx.deadline.Store(time.Now().Add(12 * time.Second).UnixNano())
		calls := 0
		originalClient := monitorHTTPClient
		monitorHTTPClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			calls++
			_ = req.Body.Close()
			return &http.Response{
				StatusCode: http.StatusServiceUnavailable,
				Body:       io.NopCloser(strings.NewReader("last upstream error")),
			}, nil
		})}
		defer func() { monitorHTTPClient = originalClient }()

		retryStarted := time.Now()
		go func() {
			time.Sleep(250 * time.Millisecond)
			ctx.deadline.Store(retryStarted.Add(5 * time.Second).UnixNano())
		}()
		options := &CheckOptions{probeBudget: channelMonitorProbeBudget{First: 10 * time.Second}}
		result := runCheckForModelWithRetry(ctx, MonitorProviderOpenAI, "https://monitor.invalid", "key", "model", options, 3, 500*time.Millisecond)
		require.GreaterOrEqual(t, time.Since(retryStarted), 500*time.Millisecond)
		require.Equal(t, 1, calls)
		require.Equal(t, http.StatusServiceUnavailable, result.httpStatus)
		require.Equal(t, "http_status", result.failureStage)
		require.Contains(t, result.Message, "last upstream error")
		require.True(t, result.retryBudgetExhausted)
	})
}

func TestRunCheckForModelWithRetry_ConsecutiveUnavailableResponsesKeepLastError(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls++
		http.Error(w, fmt.Sprintf("unavailable %d", calls), http.StatusServiceUnavailable)
	}))
	t.Cleanup(srv.Close)
	swapMonitorHTTPClient(t)

	result := runCheckForModelWithRetry(context.Background(), MonitorProviderOpenAI, srv.URL, "key", "model", nil, 3, time.Millisecond)
	require.Equal(t, MonitorStatusError, result.Status)
	require.Equal(t, 2, result.RetryCount)
	require.False(t, result.retryBudgetExhausted)
	require.Equal(t, http.StatusServiceUnavailable, result.httpStatus)
	require.Contains(t, result.Message, "upstream HTTP 503: unavailable 3")
}

func TestRunCheckForModelWithRetry_ExpandsBudgetAndKeepsQuestion(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var bodies [][]byte
		var requestIDs []string
		originalClient := monitorHTTPClient
		monitorHTTPClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			body, err := io.ReadAll(req.Body)
			require.NoError(t, err)
			_ = req.Body.Close()
			bodies = append(bodies, body)
			requestIDs = append(requestIDs, req.Header.Get("X-Client-Request-ID"))
			deadline, ok := req.Context().Deadline()
			require.True(t, ok)
			if len(bodies) == 1 {
				require.Equal(t, 60*time.Second, time.Until(deadline))
				<-req.Context().Done()
				return nil, req.Context().Err()
			}
			require.Len(t, bodies, 2)
			require.Equal(t, 90*time.Second, time.Until(deadline))
			time.Sleep(75 * time.Second)
			var fields map[string]any
			require.NoError(t, json.Unmarshal(body, &fields))
			answer := fmt.Sprintf(`{"choices":[{"delta":{"content":%q},"finish_reason":"stop"}]}`, answerFromOpenAIRequest(fields))
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{"Content-Type": {"text/event-stream"}},
				Body:       io.NopCloser(strings.NewReader(monitorSSEFrame(answer))),
			}, nil
		})}
		defer func() { monitorHTTPClient = originalClient }()

		result := runCheckForModelWithRetry(context.Background(), MonitorProviderOpenAI, "https://monitor.invalid", "key", "model", nil, 3, 500*time.Millisecond)
		require.Equal(t, bodies[0], bodies[1])
		require.NotEqual(t, requestIDs[0], requestIDs[1])
		require.Equal(t, MonitorStatusDegraded, result.Status)
		require.Equal(t, 1, result.RetryCount)
		require.GreaterOrEqual(t, *result.LatencyMs, 135_500)
		require.Equal(t, 75_000, *result.TTFTMs)
		require.Contains(t, result.Message, "第 1 次等待响应头超时")
		require.Contains(t, result.Message, "第 2 次完成")
	})
}

func TestRunCheckForModelWithRetry_UsesErrorSpecificRules(t *testing.T) {
	tests := []struct {
		name, body, contentType, retryAfter, stage string
		status, calls                              int
		elapsed                                    time.Duration
		readError                                  error
	}{
		{name: "not found", status: 404, calls: 1, stage: "model_or_route"},
		{name: "missing account pool", status: 503, body: `{"error":{"message":"No available accounts"}}`, calls: 1, stage: "account_pool"},
		{name: "missing Gemini account pool", status: 503, body: `{"error":{"code":503,"message":"No available Gemini accounts: no schedulable accounts","status":"UNAVAILABLE"}}`, calls: 1, stage: "account_pool"},
		{name: "missing account pool after heartbeat", status: 200, body: monitorSSEFrame(`{"type":"error","error":{"type":"api_error","message":"No available accounts"}}`), contentType: "text/event-stream", calls: 1, stage: "account_pool"},
		{name: "temporary SSE error", status: 200, body: monitorSSEFrame(`{"type":"error","error":{"type":"overloaded_error"}}`), contentType: "text/event-stream", calls: 2, stage: "stream_temporary_error"},
		{name: "request timeout", status: 408, calls: 2, stage: "http_status"},
		{name: "rate limit", status: 429, retryAfter: "7", calls: 2, stage: "http_status", elapsed: 7 * time.Second},
		{name: "rate limit beyond budget", status: 429, retryAfter: "31", calls: 1, stage: "http_status"},
		{name: "empty complete", status: 200, body: monitorSSEFrame(monitorSSEChatStop), contentType: "text/event-stream", calls: 2, stage: "empty_response"},
		{name: "broken stream", status: 200, body: monitorSSEFrame(monitorSSEChatTwo), contentType: "text/event-stream", calls: 2, stage: "stream_incomplete"},
		{name: "truncated SSE frame", status: 200, body: monitorSSEFrame(monitorSSEChatTwo) + "data: {\"choices\":[", contentType: "text/event-stream", calls: 2, stage: "stream_read"},
		{name: "HTTP2 reset after text", status: 200, body: monitorSSEFrame(monitorSSEChatTwo), contentType: "text/event-stream", calls: 2, stage: "stream_read", readError: errors.New("stream error: stream ID 5; INTERNAL_ERROR; received from peer")},
		{name: "truncated", status: 200, body: monitorSSEFrame(`{"choices":[{"finish_reason":"length"}]}`), contentType: "text/event-stream", calls: 1, stage: "output_truncated"},
		{name: "safety", status: 200, body: monitorSSEFrame(`{"choices":[{"finish_reason":"content_filter"}]}`), contentType: "text/event-stream", calls: 1, stage: "content_blocked"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				calls := 0
				originalClient := monitorHTTPClient
				monitorHTTPClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
					_ = req.Body.Close()
					calls++
					var body io.Reader = strings.NewReader(tt.body)
					if tt.readError != nil {
						body = io.MultiReader(body, monitorRetryErrorReader{tt.readError})
					}
					return &http.Response{
						StatusCode: tt.status,
						Header:     http.Header{"Content-Type": {tt.contentType}, "Retry-After": {tt.retryAfter}},
						Body:       io.NopCloser(body),
					}, nil
				})}
				defer func() { monitorHTTPClient = originalClient }()
				attemptLimit := 2
				if tt.stage == "empty_response" {
					attemptLimit = 3
				}
				result := runCheckForModelWithRetry(context.Background(), MonitorProviderOpenAI, "https://monitor.invalid", "key", "model", nil, attemptLimit, 0)
				require.Equal(t, tt.calls, calls)
				require.Equal(t, tt.stage, result.failureStage)
				require.Equal(t, int(tt.elapsed.Milliseconds()), *result.LatencyMs)
			})
		})
	}
}

type monitorRetryErrorReader struct{ err error }

func (r monitorRetryErrorReader) Read([]byte) (int, error) { return 0, r.err }

func TestRunCheckForModelWithRetry_RecordsUsageFromTimedOutHeartbeatStream(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		recorder := &operationalCostRecorder{
			billing: NewBillingService(&config.Config{}, nil),
			pending: make(chan OperationalCostEntry, 2),
		}
		oldRecorder := operationalCosts.Swap(recorder)
		defer operationalCosts.Store(oldRecorder)
		calls := 0
		originalClient := monitorHTTPClient
		monitorHTTPClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			calls++
			_ = req.Body.Close()
			reader, writer := io.Pipe()
			go func() {
				if calls == 1 {
					_, _ = io.WriteString(writer, monitorSSEFrame(`{"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":0,"totalTokenCount":10}}`))
					for req.Context().Err() == nil {
						time.Sleep(time.Second)
						if _, err := io.WriteString(writer, ": heartbeat\n\n"); err != nil {
							break
						}
					}
					_ = writer.CloseWithError(req.Context().Err())
					return
				}
				_, _ = io.WriteString(writer, monitorSSEFrame(`{"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":0,"totalTokenCount":10}}`))
				_ = writer.Close()
			}()
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{"Content-Type": {"text/event-stream"}},
				Body:       reader,
			}, nil
		})}
		defer func() { monitorHTTPClient = originalClient }()
		ctx := WithOperationalCostScope(context.Background(), OperationalCostScope{
			Source: OperationalCostSourceChannelMonitor, VerifiedExternalMonitor: true,
		})
		result := runCheckForModelWithRetry(ctx, MonitorProviderGemini, "https://monitor.invalid", "key", "model",
			&CheckOptions{probeBudget: channelMonitorProbeBudget{First: 2 * time.Second, Increment: time.Second}}, 2, 0)
		require.Equal(t, 2, calls)
		require.Equal(t, "empty_response", result.failureStage)
		require.Nil(t, result.TTFTMs)
		require.Contains(t, result.Message, "第 1 次等待首字超时")
		require.Len(t, recorder.pending, 2)
		first, second := <-recorder.pending, <-recorder.pending
		require.Equal(t, first.RoundID, second.RoundID)
		require.NotEqual(t, first.RequestID, second.RequestID)
		require.Equal(t, 10, first.Usage.Tokens.InputTokens)
		require.Equal(t, 10, second.Usage.Tokens.InputTokens)
	})
}

func TestRunCheckForModelWithRetry_AccumulatesSwitchesAcrossAttempts(t *testing.T) {
	h := &retryProbeHandler{failures: 1, switches: 2}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	swapMonitorHTTPClient(t)

	res := runCheckForModelWithRetry(
		context.Background(), MonitorProviderOpenAI, srv.URL, "sk-test", "gpt-test", nil, 3, time.Millisecond,
		channelMonitorDegradedPolicy{Threshold: 60 * time.Second, RetryTolerance: 2, SwitchTolerance: 3},
	)
	require.Equal(t, MonitorStatusDegraded, res.Status)
	require.Equal(t, 4, res.AccountSwitchCount)
	require.Contains(t, res.Message, "换号")
}

func TestRunCheckForModelWithRetry_AttemptBounds(t *testing.T) {
	for _, tc := range []struct {
		name     string
		attempts int
	}{
		{name: "one", attempts: 1},
		{name: "three", attempts: 3},
		{name: "five", attempts: 5},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := &retryProbeHandler{failures: 10}
			srv := httptest.NewServer(h)
			t.Cleanup(srv.Close)
			swapMonitorHTTPClient(t)

			res := runCheckForModelWithRetry(
				context.Background(), MonitorProviderOpenAI, srv.URL, "sk-test", "gpt-test", nil, tc.attempts, 0,
			)
			require.Equal(t, MonitorStatusError, res.Status)
			h.mu.Lock()
			require.Equal(t, tc.attempts, h.calls)
			h.mu.Unlock()
		})
	}
}

func TestRunCheckForModelWithRetry_CancelStopsBeforeNextAttempt(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	h := &retryProbeHandler{failures: 10, cancelFirst: cancel}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	swapMonitorHTTPClient(t)

	res := runCheckForModelWithRetry(
		ctx, MonitorProviderOpenAI, srv.URL, "sk-test", "gpt-test", nil, 5, time.Hour,
	)
	require.Equal(t, MonitorStatusError, res.Status)
	require.Contains(t, res.Message, "取消")
	h.mu.Lock()
	require.Equal(t, 1, h.calls)
	h.mu.Unlock()
}

func TestFinalizeOperationalOrDegraded_SlowResponseIsDegraded(t *testing.T) {
	res := &CheckResult{Model: "gpt-test"}
	require.Equal(t, MonitorStatusDegraded, finalizeOperationalOrDegraded(res, monitorDegradedThreshold, 6000).Status)
}

func TestNormalizeMaxProbeAttempts(t *testing.T) {
	require.Equal(t, monitorDefaultMaxProbeAttempts, normalizeMaxProbeAttempts(0))
	require.NoError(t, validateMaxProbeAttempts(1))
	require.NoError(t, validateMaxProbeAttempts(5))
	require.Error(t, validateMaxProbeAttempts(0))
	require.Error(t, validateMaxProbeAttempts(6))
}

func TestChannelMonitorDegradedPolicyParsingFallsBackSafely(t *testing.T) {
	require.Equal(t, 6, parseChannelMonitorDegradedThreshold(""))
	require.Equal(t, 6, parseChannelMonitorDegradedThreshold("0"))
	require.Equal(t, 300, parseChannelMonitorDegradedThreshold("300"))
	require.Equal(t, 2, parseChannelMonitorDegradedRetryTolerance("bad"))
	require.Equal(t, 0, parseChannelMonitorDegradedRetryTolerance("0"))
	require.Equal(t, 4, parseChannelMonitorDegradedRetryTolerance("4"))
	require.Equal(t, 3, parseChannelMonitorDegradedSwitchTolerance("bad"))
	require.Equal(t, 0, parseChannelMonitorDegradedSwitchTolerance("0"))
	require.Equal(t, 5, parseChannelMonitorDegradedSwitchTolerance("5"))
}

func TestRunCheck_DecryptFailureIsUnknownAndPersisted(t *testing.T) {
	repo := &unknownMonitorRepo{monitor: &ChannelMonitor{
		ID:               42,
		Name:             "broken-key",
		Provider:         MonitorProviderOpenAI,
		Endpoint:         "https://api.example.com",
		APIKey:           "encrypted",
		PrimaryModel:     "gpt-test",
		MaxProbeAttempts: 3,
	}}
	svc := NewChannelMonitorService(repo, failingMonitorDecryptor{})
	svc.SetRuntimeReader(channelMonitorRuntimeStub{rt: ChannelMonitorRuntime{
		Enabled: true,
		Mode:    ChannelMonitorModeV1,
	}})

	results, err := svc.RunCheck(context.Background(), 42)
	require.NoError(t, err)
	require.Len(t, results, 1)
	require.Equal(t, MonitorStatusUnknown, results[0].Status)
	require.Contains(t, results[0].Message, "解密")
	require.Len(t, repo.rows, 1)
	require.Equal(t, MonitorStatusUnknown, repo.rows[0].Status)
}

func TestRunCheck_CancelledScheduledProbeSkipsPersistence(t *testing.T) {
	repo := &unknownMonitorRepo{monitor: &ChannelMonitor{
		ID:               43,
		Name:             "cancelled-probe",
		Provider:         MonitorProviderOpenAI,
		Endpoint:         "https://api.example.com",
		APIKey:           "encrypted",
		PrimaryModel:     "gpt-test",
		MaxProbeAttempts: 3,
	}}
	svc := NewChannelMonitorService(repo, failingMonitorDecryptor{})
	svc.SetRuntimeReader(channelMonitorRuntimeStub{rt: ChannelMonitorRuntime{
		Enabled: true,
		Mode:    ChannelMonitorModeV1,
	}})
	taskCtx, cancel := context.WithCancel(context.Background())
	cancel()
	ctx := withChannelMonitorRunnerTaskContext(context.Background(), taskCtx)

	results, err := svc.RunCheck(ctx, 43)
	require.NoError(t, err)
	require.Len(t, results, 1)
	require.Equal(t, MonitorStatusUnknown, results[0].Status)
	require.Empty(t, repo.rows, "cancelled scheduled probes must not create history")
	require.Zero(t, repo.insertCalls)
	require.Zero(t, repo.markCalls)
}

func TestRunCheck_ManualProbeStillPersistsAfterNormalRequestFailure(t *testing.T) {
	repo := &unknownMonitorRepo{monitor: &ChannelMonitor{
		ID:               44,
		Name:             "manual-probe",
		Provider:         MonitorProviderOpenAI,
		Endpoint:         "https://api.example.com",
		APIKey:           "encrypted",
		PrimaryModel:     "gpt-test",
		MaxProbeAttempts: 3,
	}}
	svc := NewChannelMonitorService(repo, failingMonitorDecryptor{})
	svc.SetRuntimeReader(channelMonitorRuntimeStub{rt: ChannelMonitorRuntime{
		Enabled: true,
		Mode:    ChannelMonitorModeV1,
	}})

	results, err := svc.RunCheck(context.Background(), 44)
	require.NoError(t, err)
	require.Len(t, results, 1)
	require.Equal(t, MonitorStatusUnknown, results[0].Status)
	require.Len(t, repo.rows, 1, "manual probes retain existing persistence behavior")
	require.Equal(t, 1, repo.insertCalls)
	require.Equal(t, 1, repo.markCalls)
}

func TestPersistCheckResults_RequestTimeoutStillPersistsWhenTaskIsNotCancelled(t *testing.T) {
	repo := &unknownMonitorRepo{}
	svc := NewChannelMonitorService(repo, failingMonitorDecryptor{})
	taskCtx := context.Background()
	requestCtx, cancel := context.WithCancel(withChannelMonitorRunnerTaskContext(context.Background(), taskCtx))
	cancel()

	svc.persistCheckResultsIfAllowed(requestCtx, &ChannelMonitor{ID: 45, Name: "timeout-probe"}, []*CheckResult{
		{Model: "gpt-test", Status: MonitorStatusError, Message: "request timeout"},
	})
	require.Len(t, repo.rows, 1, "request timeout must remain observable when scheduler task is alive")
	require.Equal(t, 1, repo.insertCalls)
	require.Equal(t, 1, repo.markCalls)
}
