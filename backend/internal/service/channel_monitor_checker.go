package service

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/servertiming"
	"github.com/google/uuid"
	"github.com/tidwall/gjson"
)

// monitorHTTPClient 共享一个 http.Client，避免每次检测重建 transport。
// 自定义 Transport 在 dial 时强制再次校验 IP，防止 DNS rebinding 绕过 validateEndpoint。
var monitorHTTPClient = newSSRFSafeHTTPClient(monitorRequestTimeout)

// monitorPingHTTPClient 用于 endpoint origin 的 HEAD ping，超时更短。
var monitorPingHTTPClient = newSSRFSafeHTTPClient(monitorPingTimeout)

// channelMonitorProbeMinimumInputTokens keeps managed/local channel-monitor
// requests eligible for upstream accounts that reject short request bodies.
// The monitor does not know which account the gateway will select, so it uses
// a conservative shared floor with a small safety margin over the documented
// 2000-token minimum. Ordinary user requests are not padded.
const channelMonitorProbeMinimumInputTokens = 2200

// newSSRFSafeHTTPClient 返回一个使用 safeDialContext 的 http.Client。
// 仅供监控模块对外发起请求使用——所有目标都应是公网 endpoint。
func newSSRFSafeHTTPClient(timeout time.Duration) *http.Client {
	tr := &http.Transport{
		DialContext:           safeDialContext,
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          16,
		IdleConnTimeout:       monitorIdleConnTimeout,
		TLSHandshakeTimeout:   monitorTLSHandshakeTimeout,
		ResponseHeaderTimeout: monitorResponseHeaderTimeout,
	}
	return &http.Client{Timeout: timeout, Transport: servertiming.WrapRoundTripper(tr)}
}

// CheckOptions 承载一次检测的自定义入参。
// 所有字段都是可选（零值即等价于"用默认行为"）。
type CheckOptions struct {
	// APIMode 选择探针协议；空串等同 chat_completions。
	APIMode string
	// ExtraHeaders 用户自定义 HTTP 头（merge 到 adapter 默认 headers，用户优先）。
	ExtraHeaders map[string]string
	// BodyOverrideMode: off | merge | replace
	BodyOverrideMode string
	// BodyOverride 在 merge 模式下做浅合并（key 命中黑名单时静默丢弃），
	// 在 replace 模式下直接当作完整 body。
	BodyOverride map[string]any
	monitorID    int64
	requestID    string
	managedLocal bool
}

type monitorProviderResponse struct {
	Text         string
	RawBody      string
	Status       int
	SwitchCount  int
	TTFTMs       *int64
	FinishReason string
}

// Carry the termination reason across the atomic SSE frame parser while
// preserving the existing error and status for incomplete Responses events.
type monitorResponsesIncompleteError struct {
	finishReason string
}

func (e monitorResponsesIncompleteError) Error() string {
	return "monitor responses stream reported response.incomplete"
}

// runCheckForModel 对单个 (provider, model) 做一次完整检测。
// 不返回 error：所有失败都包装进 CheckResult.Status=error/failed。
//
// opts 承载模板 / 监控快照带来的自定义配置。nil 等同于 "off + 无 extra headers"。
func runCheckForModel(ctx context.Context, provider, endpoint, apiKey, model string, opts *CheckOptions, policies ...channelMonitorDegradedPolicy) *CheckResult {
	res := &CheckResult{
		Model:     model,
		Status:    MonitorStatusError,
		CheckedAt: time.Now(),
	}
	var requestOptions CheckOptions
	if opts != nil {
		requestOptions = *opts
	}
	requestOptions.requestID = uuid.NewString()
	res.monitorID = requestOptions.monitorID
	res.requestID = requestOptions.requestID

	challenge := generateChallenge()
	probePrompt := probeInputWithMinimumTokens(&Account{ProbeMinInputTokens: channelMonitorProbeMinimumInputTokens}, challenge.Prompt)
	mode := bodyOverrideMode(opts)

	start := time.Now()
	response, err := callProvider(ctx, provider, endpoint, apiKey, model, probePrompt, &requestOptions)
	res.AccountSwitchCount = response.SwitchCount
	res.httpStatus = response.Status
	res.finishReason = response.FinishReason
	if response.TTFTMs != nil {
		value := int(*response.TTFTMs)
		res.TTFTMs = &value
	}
	latency := time.Since(start)
	latencyMs := int(latency / time.Millisecond)
	res.LatencyMs = &latencyMs

	if err != nil {
		res.Status = MonitorStatusError
		res.Message = truncateMessage(sanitizeErrorMessage(err.Error()))
		res.failureStage = classifyMonitorRequestFailure(err, response.FinishReason)
		return res
	}
	if response.Status < 200 || response.Status >= 300 {
		// 错误路径：用 rawBody 而非 respText（gjson textPath 抽取在错误响应里通常为空，
		// 会丢掉真正的上游错误信息，例如 `{"error":{"message":"No available accounts ..."}}`）。
		res.Status = MonitorStatusError
		bodySnippet := truncateForErrorBody(response.RawBody)
		res.Message = truncateMessage(sanitizeErrorMessage(fmt.Sprintf("upstream HTTP %d: %s", response.Status, bodySnippet)))
		res.failureStage = "http_status"
		return res
	}

	// Replace 模式：跳过 challenge 校验（用户 body 是静态的，challenge 没法嵌入）。
	// 改用「HTTP 2xx + 响应文本（adapter.textPath 抽取）非空」作为 operational 判定。
	// 响应文本为空则降级为 failed（视为上游回了 200 但没实际内容）。
	if mode == MonitorBodyOverrideModeReplace {
		if strings.TrimSpace(response.Text) == "" {
			res.Status = MonitorStatusFailed
			res.Message = truncateMessage("replace-mode: upstream returned 2xx with empty text")
			res.failureStage = classifyMonitorChallengeFailure(response.Text, response.FinishReason)
			return res
		}
	} else if !validateChallenge(response.Text, challenge.Expected) {
		res.Status = MonitorStatusFailed
		res.Message = truncateMessage(sanitizeErrorMessage(fmt.Sprintf("challenge mismatch (expected %s, got %q)", challenge.Expected, response.Text)))
		res.failureStage = classifyMonitorChallengeFailure(response.Text, response.FinishReason)
		return res
	}

	res.failureStage = "success"
	return finalizeOperationalOrDegraded(res, latency, latencyMs, policies...)
}

func classifyMonitorRequestFailure(err error, finishReason string) string {
	message := err.Error()
	var networkErr net.Error
	timedOut := errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &networkErr) && networkErr.Timeout())
	switch {
	case errors.Is(err, context.Canceled):
		return "request_cancelled"
	case strings.HasPrefix(message, "do request:"):
		if strings.HasSuffix(message, "timeout awaiting response headers") {
			return "response_headers_timeout"
		}
		if timedOut {
			return "request_timeout_before_headers"
		}
		return "request_transport"
	case strings.HasPrefix(message, "read stream:"):
		if timedOut {
			return "stream_timeout"
		}
		return "stream_read"
	case strings.HasPrefix(message, "read body:"):
		if timedOut {
			return "response_body_timeout"
		}
		return "response_read"
	case strings.HasPrefix(message, "build request:"):
		return "request_build"
	case message == "monitor stream ended before completion":
		return "stream_incomplete"
	case strings.HasPrefix(message, "monitor SSE response exceeded"):
		return "stream_limit"
	case isMonitorOutputTruncated(finishReason):
		return "output_truncated"
	case strings.Contains(message, "stream reported"), strings.HasPrefix(message, "decode monitor"):
		return "stream_protocol"
	default:
		return "request_error"
	}
}

func classifyMonitorChallengeFailure(text, finishReason string) string {
	if isMonitorOutputTruncated(finishReason) {
		return "output_truncated"
	}
	if strings.TrimSpace(text) == "" {
		return "empty_response"
	}
	return "challenge_mismatch"
}

func isMonitorOutputTruncated(finishReason string) bool {
	switch safeMonitorFinishReason(finishReason) {
	case "length", "max_tokens", "max_output_tokens":
		return true
	default:
		return false
	}
}

// runCheckForModelWithRetry 在完整网关请求失败后重新发起独立探测。
// 每次尝试生成新的 challenge 和客户端请求 ID，供本站网关独立记录用量。
func runCheckForModelWithRetry(
	ctx context.Context,
	provider, endpoint, apiKey, model string,
	opts *CheckOptions,
	maxAttempts int,
	retryDelay time.Duration,
	policies ...channelMonitorDegradedPolicy,
) *CheckResult {
	policy := defaultChannelMonitorDegradedPolicy()
	if len(policies) > 0 {
		policy = normalizeChannelMonitorDegradedPolicy(policies[0])
	}
	maxAttempts = normalizeMaxProbeAttempts(maxAttempts)
	if maxAttempts < monitorMinProbeAttempts || maxAttempts > monitorMaxProbeAttempts {
		maxAttempts = monitorDefaultMaxProbeAttempts
	}
	var last *CheckResult
	var roundID string
	roundStart := time.Now()
	totalSwitches := 0
	for attempt := 1; attempt <= maxAttempts; attempt++ {
		attemptStart := time.Now()
		last = runCheckForModel(ctx, provider, endpoint, apiKey, model, opts, policy)
		if attempt == 1 {
			roundID = last.requestID
		}
		logChannelMonitorAttempt(ctx, last, roundID, attempt, time.Since(attemptStart))
		totalSwitches += last.AccountSwitchCount
		last.AccountSwitchCount = totalSwitches
		last.RetryCount = attempt - 1
		if last.Status == MonitorStatusOperational || last.Status == MonitorStatusDegraded {
			elapsed := time.Since(roundStart)
			latencyMs := int(elapsed / time.Millisecond)
			last.LatencyMs = &latencyMs
			last = finalizeOperationalOrDegraded(last, elapsed, latencyMs, policy)
			break
		}
		if attempt == maxAttempts {
			break
		}
		if !hasMonitorRetryBudget(ctx, retryDelay, monitorMinimumRetryAttemptBudget) {
			markMonitorRetryStopped(ctx, last)
			break
		}
		if !waitForProbeRetry(ctx, retryDelay) || !hasMonitorRetryBudget(ctx, 0, monitorMinimumRetryAttemptBudget) {
			markMonitorRetryStopped(ctx, last)
			break
		}
	}
	logChannelMonitorRound(ctx, last, roundID, time.Since(roundStart))
	return last
}

func markMonitorRetryStopped(ctx context.Context, result *CheckResult) {
	taskCtx := channelMonitorRunnerTaskContext(ctx)
	if errors.Is(ctx.Err(), context.Canceled) || (taskCtx != nil && taskCtx.Err() != nil) {
		result.Status = MonitorStatusError
		result.Message = "探测重试已取消"
		result.failureStage = "retry_cancelled"
		return
	}
	// The last failed request retains its status, message and history latency.
	result.retryBudgetExhausted = true
}

func hasMonitorRetryBudget(ctx context.Context, retryDelay, minimumAttempt time.Duration) bool {
	if ctx.Err() != nil {
		return false
	}
	deadline, ok := ctx.Deadline()
	if !ok {
		return true
	}
	return time.Until(deadline) >= retryDelay+minimumAttempt
}

func logChannelMonitorAttempt(ctx context.Context, result *CheckResult, roundID string, attempt int, elapsed time.Duration) {
	slog.InfoContext(ctx, "channel_monitor.probe_attempt",
		"monitor_id", result.monitorID,
		"model", result.Model,
		"request_id", result.requestID,
		"round_id", roundID,
		"attempt", attempt,
		"attempt_duration_ms", elapsed.Milliseconds(),
		"ttft_ms", result.TTFTMs,
		"status", result.Status,
		"failure_stage", result.failureStage,
		"http_status", result.httpStatus,
		"finish_reason", safeMonitorFinishReason(result.finishReason),
	)
}

func logChannelMonitorRound(ctx context.Context, result *CheckResult, roundID string, elapsed time.Duration) {
	slog.InfoContext(ctx, "channel_monitor.probe_round",
		"monitor_id", result.monitorID,
		"model", result.Model,
		"request_id", result.requestID,
		"round_id", roundID,
		"attempt_count", result.RetryCount+1,
		"round_duration_ms", elapsed.Milliseconds(),
		"status", result.Status,
		"failure_stage", result.failureStage,
		"http_status", result.httpStatus,
		"finish_reason", safeMonitorFinishReason(result.finishReason),
		"retry_budget_exhausted", result.retryBudgetExhausted,
	)
}

func safeMonitorFinishReason(value string) string {
	value = strings.ToLower(strings.TrimSpace(value))
	switch value {
	case "":
		return "unknown"
	case "stop", "end_turn", "stop_sequence", "length", "max_tokens", "max_output_tokens",
		"completed", "incomplete", "tool_use", "tool_calls", "function_call", "content_filter",
		"refusal", "safety", "recitation", "malformed_function_call":
		return value
	default:
		return "other"
	}
}

func waitForProbeRetry(ctx context.Context, delay time.Duration) bool {
	if delay <= 0 {
		return ctx.Err() == nil
	}
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

func probeRetrySuccessMessage(attempt int, detail string) string {
	prefix := fmt.Sprintf("第 %d 次探测成功", attempt)
	if strings.TrimSpace(detail) == "" {
		return truncateMessage(prefix)
	}
	return truncateMessage(prefix + "；" + detail)
}

// finalizeOperationalOrDegraded 负责走到最后一步的 operational/degraded 判定。
// 拆出来是为了让 runCheckForModel 不超过 30 行。
func finalizeOperationalOrDegraded(res *CheckResult, latency time.Duration, latencyMs int, policies ...channelMonitorDegradedPolicy) *CheckResult {
	policy := defaultChannelMonitorDegradedPolicy()
	if len(policies) > 0 {
		policy = normalizeChannelMonitorDegradedPolicy(policies[0])
	}
	reasons := make([]string, 0, 3)
	if latency >= policy.Threshold {
		reasons = append(reasons, fmt.Sprintf("慢响应 %dms", latencyMs))
	}
	if res.RetryCount > policy.RetryTolerance {
		reasons = append(reasons, fmt.Sprintf("重试 %d 次超出免降级次数 %d", res.RetryCount, policy.RetryTolerance))
	}
	if res.AccountSwitchCount > policy.SwitchTolerance {
		reasons = append(reasons, fmt.Sprintf("换号 %d 次超出免降级次数 %d", res.AccountSwitchCount, policy.SwitchTolerance))
	}
	if len(reasons) > 0 {
		res.Status = MonitorStatusDegraded
		res.Message = truncateMessage(strings.Join(reasons, "；"))
		return res
	}
	res.Status = MonitorStatusOperational
	res.Message = ""
	return res
}

// bodyOverrideMode 归一取 opts.BodyOverrideMode，nil opts / 空串都视为 off。
func bodyOverrideMode(opts *CheckOptions) string {
	if opts == nil || opts.BodyOverrideMode == "" {
		return MonitorBodyOverrideModeOff
	}
	return opts.BodyOverrideMode
}

// pingEndpointOrigin 对 endpoint 的 origin (scheme://host) 发起 HEAD 请求，返回耗时。
// 失败时返回 nil（不影响主状态判定）。
func pingEndpointOrigin(ctx context.Context, endpoint string) *int {
	origin, err := extractOrigin(endpoint)
	if err != nil || origin == "" {
		return nil
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodHead, origin, nil)
	if err != nil {
		return nil
	}
	start := time.Now()
	resp, err := monitorPingHTTPClient.Do(req)
	if err != nil {
		return nil
	}
	defer func() { _ = resp.Body.Close() }()
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, monitorPingDiscardMaxBytes))
	ms := int(time.Since(start) / time.Millisecond)
	return &ms
}

// providerAdapter 描述某个 provider 在 challenge 检测中需要的几件事：
//   - 拼出请求路径（含 model 占位）
//   - 序列化请求体
//   - 构造鉴权头
//   - 从响应 JSON 中提取文本（默认按 gjson path；需要时可自定义）
//
// 加新 provider 只需要在 providerAdapters 里增加一个条目，无需触碰 callProvider / validateProvider。
type providerAdapter struct {
	buildPath    func(model string) string
	buildBody    func(model, prompt string) ([]byte, error)
	buildHeaders func(apiKey string) map[string]string
	textPath     string // gjson 提取响应文本的 path
	extractText  func([]byte) string
}

// monitorStreamResult is the bounded result of an active SSE probe.  The raw
// stream is retained only for diagnostics; text is accumulated incrementally
// so TTFT is measured at the first non-empty text delta rather than after EOF.
type monitorStreamResult struct {
	Text         string
	RawBody      []byte
	TTFTMs       *int64
	Completed    bool
	FinishReason string
}

// providerAdapters 全部已支持的 provider。键值即 MonitorProvider* 字符串。
//
//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerAdapters = map[string]providerAdapter{
	MonitorProviderOpenAI: providerOpenAIChatAdapter,
	MonitorProviderGrok:   providerGrokChatAdapter,
	// 国产 provider 的监控探针统一走本站 OpenAI 兼容入口。
	MonitorProviderKimi:       providerKimiChatAdapter,
	MonitorProviderZhipu:      providerZhipuChatAdapter,
	MonitorProviderDeepseek:   providerDeepseekChatAdapter,
	MonitorProviderMiniMax:    providerMiniMaxChatAdapter,
	MonitorProviderOpenCodeGo: providerOpenCodeGoChatAdapter,
	MonitorProviderAnthropic: {
		buildPath: func(string) string { return providerAnthropicPath },
		buildBody: func(model, prompt string) ([]byte, error) {
			return json.Marshal(map[string]any{
				"model":      model,
				"messages":   []map[string]string{{"role": "user", "content": prompt}},
				"max_tokens": monitorChallengeMaxTokens,
				"stream":     true,
			})
		},
		buildHeaders: func(apiKey string) map[string]string {
			return map[string]string{
				"x-api-key":         apiKey,
				"anthropic-version": monitorAnthropicAPIVersion,
			}
		},
		extractText: extractAnthropicMonitorText,
	},
	MonitorProviderGemini: {
		// Gemini SSE endpoint uses streamGenerateContent with alt=sse.
		buildPath: func(model string) string { return fmt.Sprintf(providerGeminiPathTemplate, model) },
		buildBody: func(_, prompt string) ([]byte, error) {
			return json.Marshal(map[string]any{
				"contents": []map[string]any{
					{"role": "user", "parts": []map[string]any{{"text": prompt}}},
				},
				"generationConfig": map[string]any{"maxOutputTokens": monitorChallengeMaxTokens},
			})
		},
		// 使用 x-goog-api-key header 而不是 ?key= query，避免 *url.Error 把 key 回填到错误日志。
		buildHeaders: func(apiKey string) map[string]string {
			return map[string]string{"x-goog-api-key": apiKey}
		},
		textPath: "candidates.0.content.parts.0.text",
	},
}

//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerOpenAIChatAdapter = newOpenAICompatibleChatAdapter(providerOpenAIPath)

//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerGrokChatAdapter = newOpenAICompatibleChatAdapter(providerGrokPath)

//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerKimiChatAdapter = newOpenAICompatibleChatAdapter(providerOpenAIPath)

//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerZhipuChatAdapter = newOpenAICompatibleChatAdapter(providerOpenAIPath)

//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerZhipuNativeChatAdapter = newOpenAICompatibleChatAdapter(providerZhipuPath)

//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerDeepseekChatAdapter = newOpenAICompatibleChatAdapter(providerOpenAIPath)

//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerMiniMaxChatAdapter = newOpenAICompatibleChatAdapter(providerOpenAIPath)

//nolint:gochecknoglobals // OpenCode Go 的 Chat Completions 监控适配器是只读静态数据。
var providerOpenCodeGoChatAdapter = newOpenAICompatibleChatAdapter(providerOpenAIPath)

func newOpenAICompatibleChatAdapter(path string) providerAdapter {
	return providerAdapter{
		buildPath: func(string) string { return path },
		buildBody: func(model, prompt string) ([]byte, error) {
			return json.Marshal(map[string]any{
				"model":      model,
				"messages":   []map[string]string{{"role": "user", "content": prompt}},
				"max_tokens": monitorChallengeMaxTokens,
				"stream":     true,
			})
		},
		buildHeaders: func(apiKey string) map[string]string {
			return map[string]string{"Authorization": "Bearer " + apiKey}
		},
		textPath: "choices.0.message.content",
	}
}

//nolint:gochecknoglobals // 适配器表是只读静态数据，初始化后不变更。
var providerOpenAIResponsesAdapter = providerAdapter{
	buildPath: func(string) string { return providerOpenAIResponsesPath },
	buildBody: func(model, prompt string) ([]byte, error) {
		return json.Marshal(map[string]any{
			"model":             model,
			"instructions":      "You are a channel health-check endpoint. Answer the arithmetic challenge exactly and briefly.",
			"input":             prompt,
			"max_output_tokens": monitorChallengeMaxTokens,
			"stream":            true,
		})
	},
	buildHeaders: func(apiKey string) map[string]string {
		return map[string]string{"Authorization": "Bearer " + apiKey}
	},
	textPath: "output.0.content.0.text",
}

// providerAdapterFor 按 provider + api_mode 选择具体 adapter。
func providerAdapterFor(provider, apiMode string) (providerAdapter, string, bool) {
	apiMode = defaultAPIMode(apiMode)
	if (provider == MonitorProviderOpenAI || provider == MonitorProviderZhipu || provider == MonitorProviderOpenCodeGo) && apiMode == MonitorAPIModeResponses {
		return providerOpenAIResponsesAdapter, MonitorAPIModeResponses, true
	}
	if provider == MonitorProviderZhipu && apiMode == MonitorAPIModeZhipuNative {
		return providerZhipuNativeChatAdapter, MonitorAPIModeZhipuNative, true
	}
	adapter, ok := providerAdapters[provider]
	return adapter, apiMode, ok
}

// callProvider 通过 providerAdapters 分发到具体实现。
// opts 承载用户的自定义 headers / body 覆盖（可为 nil）。
func callProvider(ctx context.Context, provider, endpoint, apiKey, model, prompt string, opts *CheckOptions) (monitorProviderResponse, error) {
	requestedAPIMode := checkAPIMode(opts)
	if err := validateAPIMode(provider, requestedAPIMode); err != nil {
		return monitorProviderResponse{}, err
	}
	adapter, apiMode, ok := providerAdapterFor(provider, requestedAPIMode)
	if !ok {
		return monitorProviderResponse{}, fmt.Errorf("unsupported provider %q", provider)
	}
	body, err := buildRequestBody(adapter, provider, apiMode, model, prompt, opts)
	if err != nil {
		return monitorProviderResponse{}, err
	}
	headers := mergeHeaders(adapter.buildHeaders(apiKey), opts)
	requestID := ""
	managedLocal := false
	if opts != nil {
		requestID = opts.requestID
		managedLocal = opts.managedLocal
	}
	if requestID == "" {
		requestID = uuid.NewString()
	}
	if HasOperationalCostScope(ctx) {
		ctx = WithOperationalCostScope(ctx, OperationalCostScope{Model: model, RequestID: requestID})
	}
	for name := range headers {
		if strings.EqualFold(name, "X-Client-Request-ID") || (managedLocal && strings.EqualFold(name, "X-Request-ID")) {
			delete(headers, name)
		}
	}
	headers["X-Client-Request-ID"] = requestID
	if managedLocal {
		headers["X-Request-ID"] = requestID
	}
	if provider == MonitorProviderOpenCodeGo {
		// OpenCode Go requires a per-request session identifier on all native
		// protocol paths, including Chat Completions and Responses probes.
		headers["X-OpenCode-Session"] = uuid.NewString()
	}
	full := joinURL(endpoint, monitorRequestPath(provider, endpoint, adapter, model, apiMode))
	var response monitorProviderResponse
	var respBytes []byte
	usesResponses := (provider == MonitorProviderOpenAI || provider == MonitorProviderZhipu || provider == MonitorProviderOpenCodeGo) && apiMode == MonitorAPIModeResponses
	if modeUsesMonitorStreaming(body, opts) {
		var streamed monitorStreamResult
		streamed, response.Status, response.SwitchCount, err = postRawMonitorStream(ctx, full, body, headers, provider, apiMode)
		response.TTFTMs = streamed.TTFTMs
		response.FinishReason = streamed.FinishReason
		response.Text = streamed.Text
		respBytes = streamed.RawBody
	} else {
		respBytes, response.Status, response.SwitchCount, err = postRawJSON(ctx, full, body, headers)
	}
	if err != nil {
		var incomplete monitorResponsesIncompleteError
		if errors.As(err, &incomplete) {
			response.FinishReason = incomplete.finishReason
		}
		return response, err
	}
	if response.Status < 200 || response.Status >= 300 {
		response.RawBody = string(respBytes)
	} else if response.Text == "" && len(respBytes) > 0 {
		if usesResponses {
			response.Text = extractOpenAIResponsesText(respBytes)
		} else {
			response.Text = extractMonitorResponseText(adapter, respBytes)
		}
	}
	return response, nil
}

func modeUsesMonitorStreaming(body []byte, opts *CheckOptions) bool {
	if bodyOverrideMode(opts) != MonitorBodyOverrideModeReplace {
		return true
	}
	// Replace mode remains compatible with explicitly non-streaming bodies.
	if gjson.GetBytes(body, "stream").Exists() {
		return gjson.GetBytes(body, "stream").Bool()
	}
	return false
}

func extractMonitorResponseText(adapter providerAdapter, respBytes []byte) string {
	if adapter.extractText != nil {
		return adapter.extractText(respBytes)
	}
	return gjson.GetBytes(respBytes, adapter.textPath).String()
}

func extractAnthropicMonitorText(respBytes []byte) string {
	content := gjson.GetBytes(respBytes, "content")
	if !content.IsArray() {
		return ""
	}

	parts := make([]string, 0, 1)
	content.ForEach(func(_, item gjson.Result) bool {
		if item.Get("type").String() != "text" {
			return true
		}
		text := strings.TrimSpace(item.Get("text").String())
		if text != "" {
			parts = append(parts, text)
		}
		return true
	})
	return strings.Join(parts, "\n")
}

// extractOpenAIResponsesText 聚合 Responses API 的最终 assistant 文本。
// Responses 的 output 数组顺序由模型决定：reasoning / tool-call item 可能排在 message 前面，
// 因此不能假设文本永远在 output.0.content.0.text。
func extractOpenAIResponsesText(respBytes []byte) string {
	if text := gjson.GetBytes(respBytes, "output_text").String(); strings.TrimSpace(text) != "" {
		return text
	}

	var texts []string
	outputs := gjson.GetBytes(respBytes, "output")
	if outputs.IsArray() {
		outputs.ForEach(func(_, output gjson.Result) bool {
			outputType := output.Get("type").String()
			if outputType != "" && outputType != "message" {
				return true
			}

			content := output.Get("content")
			if !content.IsArray() {
				return true
			}

			content.ForEach(func(_, block gjson.Result) bool {
				blockType := block.Get("type").String()
				if blockType != "" && blockType != "output_text" {
					return true
				}
				if text := block.Get("text").String(); strings.TrimSpace(text) != "" {
					texts = append(texts, text)
				}
				return true
			})
			return true
		})
	}

	if len(texts) > 0 {
		return strings.Join(texts, "")
	}
	return gjson.GetBytes(respBytes, providerOpenAIResponsesAdapter.textPath).String()
}

// mergeHeaders 把用户自定义 headers 合并到 adapter 默认 headers 上。
// 用户值覆盖默认；命中黑名单（hop-by-hop / 由 http.Client 自管的）的 key 静默丢弃。
func mergeHeaders(base map[string]string, opts *CheckOptions) map[string]string {
	if opts == nil || len(opts.ExtraHeaders) == 0 {
		return base
	}
	out := make(map[string]string, len(base)+len(opts.ExtraHeaders))
	for k, v := range base {
		out[k] = v
	}
	for k, v := range opts.ExtraHeaders {
		if IsForbiddenHeaderName(k) {
			continue
		}
		out[k] = v
	}
	return out
}

// buildRequestBody 根据 body_override_mode 构造请求 body。
//
//   - off:     adapter 默认 body
//   - merge:   adapter 默认 body 与 BodyOverride 浅合并；BodyOverride 中命中
//     bodyMergeKeyDenyList[provider] 的 key 会被静默丢弃，避免破坏 challenge / model 路由
//   - replace: 直接 marshal BodyOverride 作为完整 body
//
// 任何 mode 返回的 []byte 都已经是合法 JSON，可直接送入 postRawJSON。
func buildRequestBody(adapter providerAdapter, provider, apiMode, model, prompt string, opts *CheckOptions) ([]byte, error) {
	mode := bodyOverrideMode(opts)

	if mode == MonitorBodyOverrideModeReplace {
		if opts == nil || len(opts.BodyOverride) == 0 {
			return nil, fmt.Errorf("replace mode: body_override is empty")
		}
		if err := validateReplaceRequestBody(provider, apiMode, opts.BodyOverride); err != nil {
			return nil, err
		}
		body, err := json.Marshal(opts.BodyOverride)
		if err != nil {
			return nil, fmt.Errorf("marshal body_override (replace): %w", err)
		}
		return body, nil
	}

	defaultBody, err := adapter.buildBody(model, prompt)
	if err != nil {
		return nil, fmt.Errorf("marshal default body: %w", err)
	}
	if mode != MonitorBodyOverrideModeMerge || opts == nil || len(opts.BodyOverride) == 0 {
		return defaultBody, nil
	}

	var defaultMap map[string]any
	if err := json.Unmarshal(defaultBody, &defaultMap); err != nil {
		return nil, fmt.Errorf("unmarshal default body for merge: %w", err)
	}
	deny := bodyMergeKeyDenyList[bodyMergeDenyKey(provider, apiMode)]
	for k, v := range opts.BodyOverride {
		if deny[k] {
			continue
		}
		defaultMap[k] = v
	}
	merged, err := json.Marshal(defaultMap)
	if err != nil {
		return nil, fmt.Errorf("marshal merged body: %w", err)
	}
	return merged, nil
}

// bodyMergeKeyDenyList 在 merge 模式下，禁止用户覆盖这些 provider-specific 的关键字段。
// 思路抄 check-cx 的 EXCLUDED_METADATA_KEYS：保护 challenge / model 路由不被用户误伤。
// 用户想动这些字段就用 replace 模式（已知会跳 challenge 校验）。
//
//nolint:gochecknoglobals // 静态查表，初始化后不变。
var bodyMergeKeyDenyList = map[string]map[string]bool{
	MonitorProviderOpenAI + ":" + MonitorAPIModeChatCompletions: {"model": true, "messages": true, "stream": true},
	MonitorProviderOpenAI + ":" + MonitorAPIModeResponses:       {"model": true, "instructions": true, "input": true, "stream": true},
	MonitorProviderZhipu + ":" + MonitorAPIModeChatCompletions:  {"model": true, "messages": true, "stream": true},
	MonitorProviderZhipu + ":" + MonitorAPIModeResponses:        {"model": true, "instructions": true, "input": true, "stream": true},
	MonitorProviderZhipu + ":" + MonitorAPIModeZhipuNative:      {"model": true, "messages": true, "stream": true},
	MonitorProviderGrok:      {"model": true, "messages": true, "stream": true},
	MonitorProviderAnthropic: {"model": true, "messages": true},
	MonitorProviderGemini:    {"contents": true},
	// 国产兼容供应商与 OpenCode Go 的 Chat Completions 同构。
	MonitorProviderKimi:       {"model": true, "messages": true, "stream": true},
	MonitorProviderZhipu:      {"model": true, "messages": true, "stream": true},
	MonitorProviderDeepseek:   {"model": true, "messages": true, "stream": true},
	MonitorProviderMiniMax:    {"model": true, "messages": true, "stream": true},
	MonitorProviderOpenCodeGo: {"model": true, "messages": true, "stream": true},
}

func checkAPIMode(opts *CheckOptions) string {
	if opts == nil {
		return MonitorAPIModeChatCompletions
	}
	return defaultAPIMode(opts.APIMode)
}

func bodyMergeDenyKey(provider, apiMode string) string {
	if provider == MonitorProviderOpenAI || provider == MonitorProviderZhipu || provider == MonitorProviderOpenCodeGo {
		return provider + ":" + defaultAPIMode(apiMode)
	}
	return provider
}

// isOpenAICompatibleChatProvider 该 provider 的探活请求是否为 OpenAI Chat
// Completions 同构（replace 模式的 body 校验按 messages 必填处理）。
func isOpenAICompatibleChatProvider(provider string) bool {
	switch provider {
	case MonitorProviderOpenAI, MonitorProviderGrok,
		MonitorProviderKimi, MonitorProviderZhipu, MonitorProviderDeepseek, MonitorProviderMiniMax,
		MonitorProviderOpenCodeGo:
		return true
	default:
		return false
	}
}

func validateReplaceRequestBody(provider, apiMode string, body map[string]any) error {
	if !isOpenAICompatibleChatProvider(provider) {
		return nil
	}
	switch defaultAPIMode(apiMode) {
	case MonitorAPIModeResponses:
		if strings.TrimSpace(stringFromAny(body["instructions"])) == "" || !hasNonEmptyBodyValue(body["input"]) {
			return fmt.Errorf("replace mode responses body: instructions and input are required")
		}
	case MonitorAPIModeChatCompletions, MonitorAPIModeZhipuNative:
		if !hasNonEmptyBodyValue(body["messages"]) {
			return fmt.Errorf("replace mode chat_completions body: messages are required")
		}
	}
	return nil
}

func stringFromAny(v any) string {
	s, _ := v.(string)
	return s
}

func hasNonEmptyBodyValue(v any) bool {
	switch val := v.(type) {
	case nil:
		return false
	case string:
		return strings.TrimSpace(val) != ""
	case []any:
		return len(val) > 0
	case []map[string]any:
		return len(val) > 0
	case []map[string]string:
		return len(val) > 0
	default:
		return true
	}
}

// postRawJSON 发送 POST + 已序列化好的 JSON 字节，限制响应体大小，返回响应字节、HTTP status、错误。
// adapter 自行 marshal 是为了精确控制字段顺序与类型，所以这里直接收 []byte 而不是 any。
func postRawJSON(ctx context.Context, fullURL string, payload []byte, headers map[string]string) ([]byte, int, int, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, fullURL, bytes.NewReader(payload))
	if err != nil {
		return nil, 0, 0, fmt.Errorf("build request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}

	resp, err := ObserveOperationalHTTPRequest(req, monitorHTTPClient.Do)
	if err != nil {
		return nil, 0, 0, fmt.Errorf("do request: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, monitorResponseMaxBytes))
	if err != nil {
		return nil, resp.StatusCode, 0, fmt.Errorf("read body: %w", err)
	}
	switchCount := 0
	if raw := strings.TrimSpace(resp.Header.Get("X-Sub2API-Monitor-Switches")); raw != "" {
		if parsed, parseErr := strconv.Atoi(raw); parseErr == nil && parsed > 0 {
			switchCount = parsed
		}
	}
	return respBody, resp.StatusCode, switchCount, nil
}

// postRawMonitorStream sends an active monitor probe as SSE and parses events
// while they arrive.  It deliberately keeps the request/response contract
// local to channel monitoring; ordinary gateway traffic does not use it.
func postRawMonitorStream(ctx context.Context, fullURL string, payload []byte, headers map[string]string, provider, apiMode string) (monitorStreamResult, int, int, error) {
	result := monitorStreamResult{}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, fullURL, bytes.NewReader(payload))
	if err != nil {
		return result, 0, 0, fmt.Errorf("build request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "text/event-stream")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	requestStartedAt := time.Now()
	resp, err := ObserveOperationalHTTPRequest(req, monitorHTTPClient.Do)
	if err != nil {
		return result, 0, 0, fmt.Errorf("do request: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()
	switchCount := 0
	if raw := strings.TrimSpace(resp.Header.Get("X-Sub2API-Monitor-Switches")); raw != "" {
		if parsed, parseErr := strconv.Atoi(raw); parseErr == nil && parsed > 0 {
			switchCount = parsed
		}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		body, readErr := io.ReadAll(io.LimitReader(resp.Body, monitorResponseMaxBytes))
		if readErr != nil {
			return result, resp.StatusCode, switchCount, fmt.Errorf("read body: %w", readErr)
		}
		result.RawBody = body
		return result, resp.StatusCode, switchCount, nil
	}
	if !strings.Contains(strings.ToLower(resp.Header.Get("Content-Type")), "text/event-stream") {
		body, readErr := io.ReadAll(io.LimitReader(resp.Body, monitorResponseMaxBytes))
		if readErr != nil {
			return result, resp.StatusCode, switchCount, fmt.Errorf("read body: %w", readErr)
		}
		result.RawBody = body
		result.Completed = true
		return result, resp.StatusCode, switchCount, nil
	}
	var output strings.Builder
	dataLines := make([]string, 0, 1)
	dispatch := func() error {
		if len(dataLines) == 0 {
			return nil
		}
		data := strings.Join(dataLines, "\n")
		result.RawBody = append(result.RawBody, []byte("data: "+data+"\n\n")...)
		frame, eventErr := parseMonitorSSEFrame(dataLines, provider, apiMode, requestStartedAt, result)
		dataLines = dataLines[:0]
		if eventErr != nil {
			return eventErr
		}
		output.WriteString(frame.Text)
		result.Text = output.String()
		result.TTFTMs = frame.TTFTMs
		result.Completed = frame.Completed
		result.FinishReason = frame.FinishReason
		return nil
	}
	// Read one byte beyond the limit so a truncated SSE event is distinguishable
	// from a naturally completed stream. The scanner must be able to consume
	// that extra byte without reporting a misleading token-too-long error.
	streamBody := &io.LimitedReader{R: resp.Body, N: monitorStreamMaxBytes + 1}
	scanner := bufio.NewScanner(streamBody)
	scanner.Buffer(make([]byte, 4096), monitorStreamMaxBytes+2)
	for scanner.Scan() {
		line := strings.TrimSuffix(scanner.Text(), "\r")
		if line == "" {
			if err := dispatch(); err != nil {
				return result, resp.StatusCode, switchCount, err
			}
			if result.Completed {
				break
			}
			continue
		}
		if strings.HasPrefix(line, "data:") {
			dataLines = append(dataLines, strings.TrimSpace(strings.TrimPrefix(line, "data:")))
		}
	}
	if err := scanner.Err(); err != nil {
		return result, resp.StatusCode, switchCount, fmt.Errorf("read stream: %w", err)
	}
	if !result.Completed && streamBody.N == 0 {
		return result, resp.StatusCode, switchCount, fmt.Errorf("monitor SSE response exceeded %d bytes", monitorStreamMaxBytes)
	}
	if !result.Completed {
		if err := dispatch(); err != nil {
			return result, resp.StatusCode, switchCount, err
		}
	}
	result.Text = output.String()
	if !result.Completed {
		return result, resp.StatusCode, switchCount, errors.New("monitor stream ended before completion")
	}
	return result, resp.StatusCode, switchCount, nil
}

func setMonitorTTFT(result *monitorStreamResult, started time.Time) {
	if result == nil || result.TTFTMs != nil {
		return
	}
	value := time.Since(started).Milliseconds()
	if value < 1 {
		value = 1
	}
	result.TTFTMs = &value
}

func parseMonitorChatEvent(data []byte, output *strings.Builder, result *monitorStreamResult, started time.Time) (bool, error) {
	var event struct {
		Error   json.RawMessage `json:"error"`
		Choices []struct {
			Delta struct {
				Content string `json:"content"`
			} `json:"delta"`
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
			FinishReason string `json:"finish_reason"`
		} `json:"choices"`
	}
	if err := json.Unmarshal(data, &event); err != nil {
		return false, fmt.Errorf("decode monitor chat event: %w", err)
	}
	if monitorSSEHasError(event.Error) {
		// Provider error bodies can contain credentials or request text. Keep the
		// monitor's persisted diagnostic fixed rather than echoing that payload.
		return false, errors.New("monitor chat stream reported error")
	}
	completed := false
	for _, choice := range event.Choices {
		text := choice.Delta.Content
		if text == "" {
			text = choice.Message.Content
		}
		if strings.TrimSpace(text) != "" {
			setMonitorTTFT(result, started)
			output.WriteString(text)
		}
		if strings.TrimSpace(choice.FinishReason) != "" {
			result.FinishReason = strings.TrimSpace(choice.FinishReason)
			completed = true
		}
	}
	return completed, nil
}

func parseMonitorResponsesEvent(data []byte, output *strings.Builder, result *monitorStreamResult, started time.Time) (bool, error) {
	var event struct {
		Type     string          `json:"type"`
		Delta    string          `json:"delta"`
		Error    json.RawMessage `json:"error"`
		Response struct {
			Status string `json:"status"`
		} `json:"response"`
	}
	if err := json.Unmarshal(data, &event); err != nil {
		return false, fmt.Errorf("decode monitor responses event: %w", err)
	}
	if event.Type == "error" || monitorSSEHasError(event.Error) {
		return false, errors.New("monitor responses stream reported error")
	}
	if event.Type == "response.output_text.delta" {
		if strings.TrimSpace(event.Delta) != "" {
			setMonitorTTFT(result, started)
			output.WriteString(event.Delta)
		}
	}
	if event.Type == "response.completed" || event.Type == "response.done" {
		result.FinishReason = event.Response.Status
		return true, nil
	}
	if event.Type == "response.incomplete" {
		return false, monitorResponsesIncompleteError{finishReason: gjson.GetBytes(data, "response.incomplete_details.reason").String()}
	}
	if event.Type == "response.failed" {
		return false, fmt.Errorf("monitor responses stream reported %s", event.Type)
	}
	return false, nil
}

func parseMonitorAnthropicEvent(data []byte, output *strings.Builder, result *monitorStreamResult, started time.Time) (bool, error) {
	var event struct {
		Type  string          `json:"type"`
		Error json.RawMessage `json:"error"`
		Delta struct {
			Type string `json:"type"`
			Text string `json:"text"`
		} `json:"delta"`
	}
	if err := json.Unmarshal(data, &event); err != nil {
		return false, fmt.Errorf("decode monitor Anthropic event: %w", err)
	}
	if event.Type == "error" || monitorSSEHasError(event.Error) {
		return false, errors.New("monitor Anthropic stream reported error")
	}
	if event.Type == "content_block_delta" && event.Delta.Type == "text_delta" && strings.TrimSpace(event.Delta.Text) != "" {
		setMonitorTTFT(result, started)
		output.WriteString(event.Delta.Text)
	}
	if event.Type == "message_delta" {
		if reason := strings.TrimSpace(gjson.GetBytes(data, "delta.stop_reason").String()); reason != "" {
			result.FinishReason = reason
		}
	}
	if event.Type == "message_stop" {
		if result.FinishReason == "" {
			result.FinishReason = "stop"
		}
		return true, nil
	}
	return false, nil
}

func parseMonitorGeminiEvent(data []byte, output *strings.Builder, result *monitorStreamResult, started time.Time) (bool, error) {
	var event struct {
		Error      json.RawMessage `json:"error"`
		Candidates []struct {
			Content struct {
				Parts []struct {
					Text string `json:"text"`
				} `json:"parts"`
			} `json:"content"`
			FinishReason string `json:"finishReason"`
		} `json:"candidates"`
	}
	if err := json.Unmarshal(data, &event); err != nil {
		return false, fmt.Errorf("decode monitor Gemini event: %w", err)
	}
	if monitorSSEHasError(event.Error) {
		return false, errors.New("monitor Gemini stream reported error")
	}
	completed := false
	for _, candidate := range event.Candidates {
		for _, part := range candidate.Content.Parts {
			if strings.TrimSpace(part.Text) != "" {
				setMonitorTTFT(result, started)
				output.WriteString(part.Text)
			}
		}
		if strings.TrimSpace(candidate.FinishReason) != "" {
			result.FinishReason = candidate.FinishReason
			completed = true
		}
	}
	return completed, nil
}

// monitorRequestPath 保留显式协议选择；智谱 Chat Completions 按 endpoint 区分：
//   - 已带 /paas/v4（含 Coding Plan 的 /api/coding/paas/v4）：只追加 /chat/completions
//   - 官方域名根地址：/api/paas/v4/chat/completions
//   - 中转站 / 本站网关：只暴露 OpenAI 兼容的 /v1/chat/completions，与 Kimi / DeepSeek 一致
//
// 显式 zhipu_native 对中转站也使用原生路径，responses 不套用 Chat 路径规则。
func monitorRequestPath(provider, endpoint string, adapter providerAdapter, model string, apiMode string) string {
	if provider != MonitorProviderZhipu {
		return adapter.buildPath(model)
	}
	if apiMode == MonitorAPIModeResponses {
		return adapter.buildPath(model)
	}
	u, err := url.Parse(strings.TrimSpace(endpoint))
	if err != nil {
		return adapter.buildPath(model)
	}
	if strings.HasSuffix(strings.TrimRight(u.EscapedPath(), "/"), "/paas/v4") {
		return "/chat/completions"
	}
	if apiMode == MonitorAPIModeZhipuNative || isZhipuOfficialHost(u) {
		return providerZhipuPath
	}
	return providerOpenAIPath
}

func isZhipuOfficialHost(u *url.URL) bool {
	host := strings.ToLower(u.Hostname())
	for _, official := range []string{"bigmodel.cn", "z.ai"} {
		if host == official || strings.HasSuffix(host, "."+official) {
			return true
		}
	}
	return false
}

// joinURL 保留 base 的上游路径前缀，并避免重复追加已有的 API 路径前缀。
// 使用 EscapedPath 匹配完整路径段，避免把 hostname 或编码斜杠当作路径。
func joinURL(base, path string) string {
	base = strings.TrimRight(base, "/")
	if !strings.HasPrefix(path, "/") {
		path = "/" + path
	}
	if u, err := url.Parse(base); err == nil {
		basePath := u.EscapedPath()
		for end := strings.LastIndex(path, "/"); end > 0; end = strings.LastIndex(path[:end], "/") {
			if strings.HasSuffix(basePath, path[:end]) {
				return base + path[end:]
			}
		}
	}
	return base + path
}

// extractOrigin 从一个 endpoint URL 中提取 scheme://host[:port] 部分。
func extractOrigin(endpoint string) (string, error) {
	u, err := url.Parse(endpoint)
	if err != nil {
		return "", err
	}
	if u.Scheme == "" || u.Host == "" {
		return "", errors.New("endpoint missing scheme or host")
	}
	return u.Scheme + "://" + u.Host, nil
}

// monitorSensitiveQueryParamRegex 匹配 URL query 中可能泄露凭证的参数：
// key / api_key / api-key / access_token / token / authorization / x-api-key。
// 大小写不敏感，匹配 `?name=value` 或 `&name=value` 形式（value 截到 & 或字符串末尾）。
var monitorSensitiveQueryParamRegex = regexp.MustCompile(`(?i)([?&](?:key|api[_-]?key|access[_-]?token|token|authorization|x-api-key)=)[^&\s"']+`)

// monitorAPIKeyPatterns 匹配常见 provider 的 API key 字面量。
// 顺序敏感：sk-ant- 必须放在 sk- 之前，否则会被通用 sk- 模式先消费。
var monitorAPIKeyPatterns = []struct {
	pattern *regexp.Regexp
	replace string
}{
	// Anthropic（带前缀，必须先匹配）：sk-ant-xxxxxxx
	{regexp.MustCompile(`sk-ant-[A-Za-z0-9_-]{20,}`), "sk-ant-***REDACTED***"},
	// OpenAI / Anthropic 通用 sk-: sk-xxxxxxx
	{regexp.MustCompile(`sk-[A-Za-z0-9-]{20,}`), "sk-***REDACTED***"},
	// xAI API Key：xai-xxxxxxx
	{regexp.MustCompile(`xai-[A-Za-z0-9_-]{6,}`), "xai-***REDACTED***"},
	// Gemini / Google API Key：固定前缀 + 35 位
	{regexp.MustCompile(`AIza[A-Za-z0-9_-]{35}`), "AIza***REDACTED***"},
	// Gemini auth key：AQ.Ab 前缀 + 48 位，长度放宽以覆盖格式变体
	{regexp.MustCompile(`AQ\.Ab[A-Za-z0-9_-]{40,}`), "AQ.***REDACTED***"},
	// JWT 三段式（Bearer 后常出现）：eyJxxx.eyJxxx.signature
	{regexp.MustCompile(`eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}`), "eyJ***REDACTED.JWT***"},
}

// sanitizeErrorMessage 擦除错误/响应文本中可能泄露的 API key。
// 处理两类来源：
//  1. URL query 中的 ?key= / ?api_key= 等（Go *url.Error 会回填完整 URL）
//  2. 上游 HTTP body 文本里直接出现的 sk-* / xai-* / AIza* / AQ.* / JWT 等密钥碎片
//
// 注意：与 gemini_messages_compat_service.go 的 sanitizeUpstreamErrorMessage 关注点类似但参数集更广，
// 监控模块独立维护，避免互相耦合。
func sanitizeErrorMessage(msg string) string {
	if msg == "" {
		return msg
	}
	msg = monitorSensitiveQueryParamRegex.ReplaceAllString(msg, `${1}REDACTED`)
	for _, p := range monitorAPIKeyPatterns {
		msg = p.pattern.ReplaceAllString(msg, p.replace)
	}
	return msg
}

// truncateMessage 把消息按 monitorMessageMaxBytes 截断，避免 DB 列溢出与日志过长。
func truncateMessage(msg string) string {
	if len(msg) <= monitorMessageMaxBytes {
		return msg
	}
	const ellipsis = "...(truncated)"
	cutoff := monitorMessageMaxBytes - len(ellipsis)
	if cutoff < 0 {
		cutoff = 0
	}
	return msg[:cutoff] + ellipsis
}

// truncateForErrorBody 把上游错误响应 body 压到 monitorErrorBodySnippetMaxBytes 以内，
// 并顺手把连续空白折成一个空格：上游 HTML 错误页常含大量缩进/换行，保留会浪费预算。
// 被 truncateMessage 做最终总截断兜底，所以这里只负责 body 自身的精简。
func truncateForErrorBody(body string) string {
	body = strings.Join(strings.Fields(body), " ")
	if len(body) <= monitorErrorBodySnippetMaxBytes {
		return body
	}
	const ellipsis = "...(body truncated)"
	cutoff := monitorErrorBodySnippetMaxBytes - len(ellipsis)
	if cutoff < 0 {
		cutoff = 0
	}
	return body[:cutoff] + ellipsis
}
