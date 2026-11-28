//go:build unit

package service

import (
	"context"
	"encoding/json"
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
	res := finalizeOperationalOrDegraded(&CheckResult{RetryCount: 2, AccountSwitchCount: 3}, time.Second, 1000, policy)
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

func TestRunCheckForModelWithRetry_RetryWithinToleranceStaysOperational(t *testing.T) {
	h := &retryProbeHandler{failures: 1}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	swapMonitorHTTPClient(t)

	res := runCheckForModelWithRetry(
		context.Background(), MonitorProviderOpenAI, srv.URL, "sk-test", "gpt-test", nil, 3, time.Millisecond,
		channelMonitorDegradedPolicy{Threshold: 60 * time.Second, RetryTolerance: 2, SwitchTolerance: 3},
	)
	require.Equal(t, MonitorStatusOperational, res.Status)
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
			monitorID:    42,
			ExtraHeaders: map[string]string{"x-client-request-id": "custom"},
		}
		result := runCheckForModelWithRetry(ctx, MonitorProviderOpenAI, "https://monitor.invalid", "key", "model", options, 3, 500*time.Millisecond)
		require.Equal(t, 2, calls)
		require.Len(t, requestIDs, 2)
		require.NotEmpty(t, requestIDs[0])
		require.NotEqual(t, requestIDs[0], requestIDs[1])
		require.NotEqual(t, "custom", requestIDs[1])
		require.Equal(t, requestIDs[1], result.requestID)
		require.EqualValues(t, 42, result.monitorID)
		require.Equal(t, MonitorStatusError, result.Status)
		require.Contains(t, result.Message, "attempt 2")
		require.Equal(t, 1, result.RetryCount)
		require.Equal(t, 30_500, *result.LatencyMs)
		require.True(t, result.retryBudgetExhausted)
		deadline, _ := ctx.Deadline()
		require.Equal(t, 2*time.Second, time.Until(deadline))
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
		result := runCheckForModelWithRetry(ctx, MonitorProviderOpenAI, "https://monitor.invalid", "key", "model", nil, 3, 500*time.Millisecond)
		require.Equal(t, 500*time.Millisecond, time.Since(retryStarted))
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

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	result := runCheckForModelWithRetry(ctx, MonitorProviderOpenAI, srv.URL, "key", "model", nil, 3, time.Millisecond)
	require.Equal(t, MonitorStatusError, result.Status)
	require.Equal(t, 2, result.RetryCount)
	require.False(t, result.retryBudgetExhausted)
	require.Equal(t, http.StatusServiceUnavailable, result.httpStatus)
	require.Contains(t, result.Message, "upstream HTTP 503: unavailable 3")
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
