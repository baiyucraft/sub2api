//go:build unit

package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

// swapMonitorHTTPClient 临时替换 monitorHTTPClient 为不带 SSRF 校验的普通 client，
// 让 httptest (127.0.0.1) 能连通。测试结束后恢复。
func swapMonitorHTTPClient(t *testing.T) {
	t.Helper()
	orig := monitorHTTPClient
	monitorHTTPClient = &http.Client{Timeout: 5 * time.Second}
	t.Cleanup(func() { monitorHTTPClient = orig })
}

// captureHandler 把每次收到的请求 body 和 headers 存起来，测试断言用。
type captureHandler struct {
	lastBody    map[string]any
	lastHeaders http.Header
	respondText string // 写到 Anthropic content[0].text 里（校验用）
	status      int
}

func (h *captureHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	h.lastHeaders = r.Header.Clone()
	defer func() { _ = r.Body.Close() }()
	var parsed map[string]any
	_ = json.NewDecoder(r.Body).Decode(&parsed)
	h.lastBody = parsed

	if h.status == 0 {
		h.status = 200
	}
	if stream, ok := parsed["stream"].(bool); ok && stream {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(h.status)
		_, _ = fmt.Fprintf(w, "data: %s\n\n", monitorJSON(map[string]any{"type": "content_block_delta", "delta": map[string]any{"type": "text_delta", "text": h.respondText}}))
		_, _ = fmt.Fprintf(w, "data: %s\n\n", monitorJSON(map[string]any{"type": "message_stop"}))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(h.status)
	// 构造 Anthropic 格式的响应：content[0].text = h.respondText
	_ = json.NewEncoder(w).Encode(map[string]any{
		"content": []map[string]any{
			{"type": "text", "text": h.respondText},
		},
	})
}

func monitorJSON(v any) string { b, _ := json.Marshal(v); return string(b) }

func setupFakeAnthropic(t *testing.T, handler *captureHandler) string {
	t.Helper()
	swapMonitorHTTPClient(t)
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	return srv.URL
}

type openAICaptureHandler struct {
	lastBody                  map[string]any
	lastHeaders               http.Header
	lastPath                  string
	status                    int
	rawResponse               string
	responsesLeadingReasoning bool
}

func (h *openAICaptureHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	h.lastHeaders = r.Header.Clone()
	h.lastPath = r.URL.Path
	defer func() { _ = r.Body.Close() }()
	var parsed map[string]any
	_ = json.NewDecoder(r.Body).Decode(&parsed)
	h.lastBody = parsed

	if h.status == 0 {
		h.status = http.StatusOK
	}
	if h.rawResponse != "" {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(h.status)
		_, _ = w.Write([]byte(h.rawResponse))
		return
	}
	answer := answerFromOpenAIRequest(parsed)
	stream, _ := parsed["stream"].(bool)
	if stream {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(h.status)
		if h.lastPath == providerOpenAIResponsesPath {
			_, _ = fmt.Fprintf(w, "data: %s\n\n", monitorJSON(map[string]any{"type": "response.output_text.delta", "delta": answer}))
			_, _ = fmt.Fprintf(w, "data: %s\n\n", monitorJSON(map[string]any{"type": "response.completed", "response": map[string]any{"status": "completed"}}))
		} else {
			_, _ = fmt.Fprintf(w, "data: %s\n\n", monitorJSON(map[string]any{"choices": []map[string]any{{"delta": map[string]any{"content": answer}}}}))
			_, _ = fmt.Fprintf(w, "data: %s\n\n", monitorJSON(map[string]any{"choices": []map[string]any{{"finish_reason": "stop"}}}))
		}
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(h.status)
	if h.lastPath == providerOpenAIResponsesPath {
		output := []map[string]any{}
		if h.responsesLeadingReasoning {
			output = append(output, map[string]any{
				"type":    "reasoning",
				"summary": []any{},
			})
		}
		output = append(output, map[string]any{
			"type":   "message",
			"status": "completed",
			"role":   "assistant",
			"content": []map[string]any{
				{"type": "output_text", "text": answer},
			},
		})
		_ = json.NewEncoder(w).Encode(map[string]any{
			"output": output,
		})
		return
	}
	_ = json.NewEncoder(w).Encode(map[string]any{
		"choices": []map[string]any{{"message": map[string]any{"content": answer}}},
	})
}

func setupFakeOpenAI(t *testing.T, handler *openAICaptureHandler) string {
	t.Helper()
	swapMonitorHTTPClient(t)
	srv := httptest.NewTLSServer(handler)
	// RunCheck performs the same HTTPS endpoint validation as production. Use
	// the test server's transport so the self-signed certificate is trusted.
	monitorHTTPClient = srv.Client()
	t.Cleanup(srv.Close)
	return srv.URL
}

func TestPostRawMonitorStream_AllowsResponsesOverLegacy64KiBLimit(t *testing.T) {
	swapMonitorHTTPClient(t)
	var body strings.Builder
	body.WriteString("data: ")
	body.WriteString(monitorJSON(map[string]any{
		"type":    "response.created",
		"padding": strings.Repeat("x", 200*1024),
	}))
	body.WriteString("\n\n")
	body.WriteString("data: ")
	body.WriteString(monitorJSON(map[string]any{"type": "response.output_text.delta", "delta": "2"}))
	body.WriteString("\n\n")
	body.WriteString("data: ")
	body.WriteString(monitorJSON(map[string]any{
		"type":     "response.completed",
		"response": map[string]any{"status": "completed"},
	}))
	body.WriteString("\n\n")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte(body.String()))
	}))
	t.Cleanup(srv.Close)

	result, status, _, err := postRawMonitorStream(
		context.Background(), srv.URL, []byte("{}"), nil,
		MonitorProviderOpenAI, MonitorAPIModeResponses,
	)
	if err != nil {
		t.Fatalf("postRawMonitorStream returned error: %v", err)
	}
	if status != http.StatusOK || !result.Completed || result.Text != "2" || result.TTFTMs == nil {
		t.Fatalf("status = %d, completed = %t, text = %q, ttft = %v", status, result.Completed, result.Text, result.TTFTMs)
	}
}

func TestPostRawMonitorStream_ReportsResponseLimit(t *testing.T) {
	swapMonitorHTTPClient(t)
	var body strings.Builder
	for i := 0; i < 1300; i++ {
		body.WriteString("data: ")
		body.WriteString(monitorJSON(map[string]any{
			"type":    "response.created",
			"padding": strings.Repeat("x", 900),
		}))
		body.WriteString("\n\n")
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte(body.String()))
	}))
	t.Cleanup(srv.Close)

	_, status, _, err := postRawMonitorStream(
		context.Background(), srv.URL, []byte("{}"), nil,
		MonitorProviderOpenAI, MonitorAPIModeResponses,
	)
	if err == nil || !strings.Contains(err.Error(), "monitor SSE response exceeded") {
		t.Fatalf("error = %v, want explicit response limit error", err)
	}
	if status != http.StatusOK {
		t.Fatalf("status = %d, want %d", status, http.StatusOK)
	}
}

func TestPostRawMonitorStream_PreservesMalformedEventError(t *testing.T) {
	swapMonitorHTTPClient(t)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprint(w, "data: {\"type\":\n\n")
	}))
	t.Cleanup(srv.Close)

	_, _, _, err := postRawMonitorStream(
		context.Background(), srv.URL, []byte("{}"), nil,
		MonitorProviderOpenAI, MonitorAPIModeResponses,
	)
	if err == nil || !strings.Contains(err.Error(), "decode monitor responses event") {
		t.Fatalf("error = %v, want malformed event error", err)
	}
}

func answerFromOpenAIRequest(body map[string]any) string {
	prompt, _ := body["input"].(string)
	if prompt == "" {
		if messages, ok := body["messages"].([]any); ok && len(messages) > 0 {
			if msg, ok := messages[0].(map[string]any); ok {
				prompt, _ = msg["content"].(string)
			}
		}
	}
	return answerFromChallengePrompt(prompt)
}

var challengeQuestionRegex = regexp.MustCompile(`Q: (\d+) ([+-]) (\d+) = \?\nA:$`)

func answerFromChallengePrompt(prompt string) string {
	m := challengeQuestionRegex.FindStringSubmatch(prompt)
	if len(m) != 4 {
		return "0"
	}
	left, _ := strconv.Atoi(m[1])
	right, _ := strconv.Atoi(m[3])
	if m[2] == "+" {
		return strconv.Itoa(left + right)
	}
	return strconv.Itoa(left - right)
}

func TestRunCheckForModel_OffMode_PreservesDefaultBody(t *testing.T) {
	h := &captureHandler{respondText: "the answer is 42"}
	endpoint := setupFakeAnthropic(t, h)

	// 跑一次 off 模式（opts=nil），确认默认 body 行为未变
	_ = runCheckForModel(context.Background(), MonitorProviderAnthropic, endpoint, "sk-fake", "claude-x", nil)

	if h.lastBody["model"] != "claude-x" {
		t.Errorf("default body should contain model=claude-x, got %v", h.lastBody["model"])
	}
	if _, ok := h.lastBody["messages"]; !ok {
		t.Error("default body should contain messages")
	}
	if h.lastHeaders.Get("x-api-key") != "sk-fake" {
		t.Errorf("expected adapter's x-api-key header, got %q", h.lastHeaders.Get("x-api-key"))
	}
}

func TestRunCheckForModel_OpenAI_DefaultChatRequest(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderOpenAI, endpoint, "sk-openai", "gpt-test", nil)

	if res.Status != MonitorStatusOperational {
		t.Fatalf("default chat request should pass challenge, got status=%s message=%q", res.Status, res.Message)
	}
	if h.lastPath != providerOpenAIPath {
		t.Fatalf("expected chat completions path %q, got %q", providerOpenAIPath, h.lastPath)
	}
	if h.lastBody["model"] != "gpt-test" {
		t.Errorf("chat body should contain model=gpt-test, got %v", h.lastBody["model"])
	}
	if _, ok := h.lastBody["messages"]; !ok {
		t.Error("chat body should contain messages")
	}
	if _, ok := h.lastBody["instructions"]; ok {
		t.Error("chat body must not contain top-level instructions")
	}
	if h.lastBody["stream"] != true {
		t.Errorf("chat body should set stream=true, got %v", h.lastBody["stream"])
	}
	if h.lastHeaders.Get("Authorization") != "Bearer sk-openai" {
		t.Errorf("expected bearer auth header, got %q", h.lastHeaders.Get("Authorization"))
	}
}

func TestRunCheckForModel_PadsChannelMonitorChallengeInput(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderOpenAI, endpoint, "sk-openai", "gpt-test", nil)
	if res.Status != MonitorStatusOperational {
		t.Fatalf("expected operational result, got status=%s message=%q", res.Status, res.Message)
	}
	prompt, _ := h.lastBody["messages"].([]any)
	if len(prompt) == 0 {
		t.Fatal("expected padded channel-monitor messages")
	}
	message, _ := prompt[0].(map[string]any)
	content, _ := message["content"].(string)
	if len([]rune(content)) < channelMonitorProbeMinimumInputTokens*4 {
		t.Fatalf("expected padded prompt length >= %d runes, got %d", channelMonitorProbeMinimumInputTokens*4, len([]rune(content)))
	}
	if !strings.HasSuffix(content, "A:") {
		t.Fatalf("expected arithmetic challenge at end of padded prompt, got suffix %q", content[max(0, len(content)-8):])
	}
}

func TestZhipuMonitorConfigurationSupportsChatAndResponsesModes(t *testing.T) {
	if err := validateAPIMode(MonitorProviderZhipu, MonitorAPIModeChatCompletions); err != nil {
		t.Fatalf("zhipu chat_completions mode should be valid: %v", err)
	}
	if err := validateAPIMode(MonitorProviderZhipu, MonitorAPIModeResponses); err != nil {
		t.Fatalf("zhipu responses mode should be valid: %v", err)
	}
	if err := validateReplaceRequestBody(MonitorProviderZhipu, MonitorAPIModeChatCompletions, map[string]any{}); err == nil {
		t.Fatal("zhipu chat_completions replace body should require messages")
	}
	if err := validateReplaceRequestBody(MonitorProviderZhipu, MonitorAPIModeResponses, map[string]any{}); err == nil {
		t.Fatal("zhipu responses replace body should require instructions and input")
	}
	if err := validateAPIMode(MonitorProviderZhipu, MonitorAPIModeZhipuNative); err != nil {
		t.Fatalf("zhipu native mode should be valid: %v", err)
	}
	if err := validateAPIMode(MonitorProviderOpenAI, MonitorAPIModeZhipuNative); err == nil {
		t.Fatal("zhipu native mode should be rejected for OpenAI")
	}
	if err := validateReplaceRequestBody(MonitorProviderZhipu, MonitorAPIModeZhipuNative, map[string]any{}); err == nil {
		t.Fatal("zhipu native replace body should require messages")
	}

	chat, chatMode, ok := providerAdapterFor(MonitorProviderZhipu, MonitorAPIModeChatCompletions)
	if !ok || chatMode != MonitorAPIModeChatCompletions {
		t.Fatalf("zhipu chat adapter selection = (%v, %q, %v)", chat, chatMode, ok)
	}
	if got := chat.buildPath("glm-5.3"); got != providerOpenAIPath {
		t.Fatalf("zhipu chat path = %q, want %q", got, providerOpenAIPath)
	}

	responses, responsesMode, ok := providerAdapterFor(MonitorProviderZhipu, MonitorAPIModeResponses)
	if !ok || responsesMode != MonitorAPIModeResponses {
		t.Fatalf("zhipu responses adapter selection = (%v, %q, %v)", responses, responsesMode, ok)
	}
	if got := responses.buildPath("glm-5.3"); got != providerOpenAIResponsesPath {
		t.Fatalf("zhipu responses path = %q, want %q", got, providerOpenAIResponsesPath)
	}

	native, nativeMode, ok := providerAdapterFor(MonitorProviderZhipu, MonitorAPIModeZhipuNative)
	if !ok || nativeMode != MonitorAPIModeZhipuNative {
		t.Fatalf("zhipu native adapter selection = (%v, %q, %v)", native, nativeMode, ok)
	}
	if got := native.buildPath("glm-5.3"); got != providerZhipuPath {
		t.Fatalf("zhipu native path = %q, want %q", got, providerZhipuPath)
	}
}

func TestOpenCodeGoMonitorConfigurationSupportsChatAndResponsesModes(t *testing.T) {
	if err := validateProvider(MonitorProviderOpenCodeGo); err != nil {
		t.Fatalf("opencode_go provider should be valid: %v", err)
	}
	if err := validateAPIMode(MonitorProviderOpenCodeGo, MonitorAPIModeChatCompletions); err != nil {
		t.Fatalf("opencode_go chat_completions mode should be valid: %v", err)
	}
	if err := validateAPIMode(MonitorProviderOpenCodeGo, MonitorAPIModeResponses); err != nil {
		t.Fatalf("opencode_go responses mode should be valid: %v", err)
	}
	if err := validateReplaceRequestBody(MonitorProviderOpenCodeGo, MonitorAPIModeChatCompletions, map[string]any{}); err == nil {
		t.Fatal("opencode_go chat_completions replace body should require messages")
	}
	if err := validateReplaceRequestBody(MonitorProviderOpenCodeGo, MonitorAPIModeResponses, map[string]any{}); err == nil {
		t.Fatal("opencode_go responses replace body should require instructions and input")
	}

	chat, chatMode, ok := providerAdapterFor(MonitorProviderOpenCodeGo, MonitorAPIModeChatCompletions)
	if !ok || chatMode != MonitorAPIModeChatCompletions {
		t.Fatalf("opencode_go chat adapter selection = (%v, %q, %v)", chat, chatMode, ok)
	}
	if got := chat.buildPath("glm-5.3"); got != providerOpenAIPath {
		t.Fatalf("opencode_go chat path = %q, want %q", got, providerOpenAIPath)
	}

	responses, responsesMode, ok := providerAdapterFor(MonitorProviderOpenCodeGo, MonitorAPIModeResponses)
	if !ok || responsesMode != MonitorAPIModeResponses {
		t.Fatalf("opencode_go responses adapter selection = (%v, %q, %v)", responses, responsesMode, ok)
	}
	if got := responses.buildPath("gpt-5.6-luna"); got != providerOpenAIResponsesPath {
		t.Fatalf("opencode_go responses path = %q, want %q", got, providerOpenAIResponsesPath)
	}
}

func TestRunCheckForModel_OpenCodeGoAddsSessionHeader(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderOpenCodeGo, endpoint, "opencode-key", "glm-5.3", &CheckOptions{
		APIMode: MonitorAPIModeChatCompletions,
	})

	if res.Status != MonitorStatusOperational {
		t.Fatalf("opencode_go probe should pass challenge, got status=%s message=%q", res.Status, res.Message)
	}
	if got := h.lastHeaders.Get("X-OpenCode-Session"); got == "" {
		t.Fatal("opencode_go probe must send X-OpenCode-Session")
	}
}

func TestRunCheckForModel_ZhipuChatCompletionsRequest(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderZhipu, endpoint, "zhipu-key", "glm-5.3", &CheckOptions{
		APIMode: MonitorAPIModeChatCompletions,
	})

	if res.Status != MonitorStatusOperational {
		t.Fatalf("zhipu Chat Completions request should pass challenge, got status=%s message=%q", res.Status, res.Message)
	}
	if h.lastPath != providerOpenAIPath {
		t.Fatalf("expected zhipu Chat Completions path %q, got %q", providerOpenAIPath, h.lastPath)
	}
	if h.lastBody["model"] != "glm-5.3" {
		t.Errorf("zhipu OpenAI-compatible body should contain model=glm-5.3, got %v", h.lastBody["model"])
	}
	if _, ok := h.lastBody["messages"]; !ok {
		t.Error("zhipu OpenAI-compatible body should contain messages")
	}
	if h.lastHeaders.Get("Authorization") != "Bearer zhipu-key" {
		t.Errorf("expected zhipu bearer auth header, got %q", h.lastHeaders.Get("Authorization"))
	}
}

func TestRunCheckForModel_ZhipuResponsesRequest(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderZhipu, endpoint, "zhipu-key", "glm-5.3", &CheckOptions{
		APIMode: MonitorAPIModeResponses,
	})

	if res.Status != MonitorStatusOperational {
		t.Fatalf("zhipu Responses request should pass challenge, got status=%s message=%q", res.Status, res.Message)
	}
	if h.lastPath != providerOpenAIResponsesPath {
		t.Fatalf("expected zhipu Responses path %q, got %q", providerOpenAIResponsesPath, h.lastPath)
	}
	if h.lastBody["model"] != "glm-5.3" {
		t.Errorf("zhipu Responses body should contain model=glm-5.3, got %v", h.lastBody["model"])
	}
	if h.lastBody["instructions"] == nil || h.lastBody["input"] == nil {
		t.Error("zhipu Responses body should contain instructions and input")
	}
	if res.TTFTMs == nil {
		t.Error("zhipu Responses request should record TTFT")
	}
}

func TestRunCheckForModel_ZhipuNativeRequest(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderZhipu, endpoint, "zhipu-key", "glm-5.3", &CheckOptions{
		APIMode: MonitorAPIModeZhipuNative,
	})

	if res.Status != MonitorStatusOperational {
		t.Fatalf("zhipu native request should pass challenge, got status=%s message=%q", res.Status, res.Message)
	}
	if h.lastPath != providerZhipuPath {
		t.Fatalf("expected zhipu native path %q, got %q", providerZhipuPath, h.lastPath)
	}
	if h.lastBody["model"] != "glm-5.3" {
		t.Errorf("zhipu native body should contain model=glm-5.3, got %v", h.lastBody["model"])
	}
	if _, ok := h.lastBody["messages"]; !ok {
		t.Error("zhipu native body should contain messages")
	}
}

func TestGrokMonitorConfiguration(t *testing.T) {
	if err := validateProvider(MonitorProviderGrok); err != nil {
		t.Fatalf("grok provider should be supported: %v", err)
	}
	if got := normalizeMonitorPrimaryModel(MonitorProviderGrok, MonitorCheckModeProbe, ""); got != MonitorDefaultGrokModel {
		t.Fatalf("expected default Grok model %q, got %q", MonitorDefaultGrokModel, got)
	}
	if err := validateAPIMode(MonitorProviderGrok, MonitorAPIModeChatCompletions); err != nil {
		t.Fatalf("grok chat_completions mode should be valid: %v", err)
	}
	if err := validateAPIMode(MonitorProviderGrok, MonitorAPIModeResponses); err == nil {
		t.Fatal("grok responses mode should be rejected by channel monitoring")
	}
	if err := validateReplaceRequestBody(MonitorProviderGrok, MonitorAPIModeChatCompletions, map[string]any{}); err == nil {
		t.Fatal("grok replace-mode body should require messages")
	}
}

// ollama_cloud 探活适配器与 OpenAI Chat 同构：replace 模式的请求体同样必须带 messages，
// 否则保存成功后每次探活都失败。
func TestValidateReplaceRequestBody_OllamaCloudRequiresMessages(t *testing.T) {
	if err := validateReplaceRequestBody(MonitorProviderOllamaCloud, MonitorAPIModeChatCompletions, map[string]any{}); err == nil {
		t.Fatal("ollama_cloud replace-mode body should require messages")
	}
}

func TestRunCheckForModel_Grok_DefaultChatRequest(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderGrok, endpoint, "xai-key", MonitorDefaultGrokModel, nil)

	if res.Status != MonitorStatusOperational {
		t.Fatalf("Grok request should pass challenge, got status=%s message=%q", res.Status, res.Message)
	}
	if res.LatencyMs == nil {
		t.Fatal("Grok request should record latency")
	}
	if h.lastPath != providerGrokPath {
		t.Fatalf("expected Grok chat completions path %q, got %q", providerGrokPath, h.lastPath)
	}
	if h.lastBody["model"] != MonitorDefaultGrokModel {
		t.Errorf("Grok body should contain model=%s, got %v", MonitorDefaultGrokModel, h.lastBody["model"])
	}
	if _, ok := h.lastBody["messages"]; !ok {
		t.Error("Grok body should contain messages")
	}
	if h.lastBody["stream"] != true {
		t.Errorf("Grok body should set stream=true, got %v", h.lastBody["stream"])
	}
	if h.lastHeaders.Get("Authorization") != "Bearer xai-key" {
		t.Errorf("expected Grok bearer auth header, got %q", h.lastHeaders.Get("Authorization"))
	}
}

func TestRunCheckForModel_Grok_UpstreamFailure(t *testing.T) {
	h := &openAICaptureHandler{status: http.StatusTooManyRequests}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderGrok, endpoint, "xai-key", MonitorDefaultGrokModel, nil)

	if res.Status != MonitorStatusError {
		t.Fatalf("Grok 429 should be recorded as error, got status=%s message=%q", res.Status, res.Message)
	}
	if !strings.Contains(res.Message, "upstream HTTP 429") {
		t.Fatalf("Grok failure should preserve upstream status, got %q", res.Message)
	}
	if res.LatencyMs == nil {
		t.Fatal("Grok failure should still record latency")
	}
}

func TestRunCheckForModel_StreamInterruptionPreservesTTFT(t *testing.T) {
	swapMonitorHTTPClient(t)
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		flusher, ok := w.(http.Flusher)
		if !ok {
			t.Fatal("test server does not support flushing")
		}
		_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"2\"}}]}\n\n")
		flusher.Flush()
		// Return without a finish event to model an HTTP 200 stream interruption.
	}))
	defer srv.Close()
	monitorHTTPClient = srv.Client()

	res := runCheckForModel(context.Background(), MonitorProviderOpenAI, srv.URL, "sk-openai", "gpt-test", nil)
	if res.Status != MonitorStatusError {
		t.Fatalf("interrupted stream should be error, got %s (%s)", res.Status, res.Message)
	}
	if res.TTFTMs == nil {
		t.Fatal("interrupted stream should preserve TTFT after first text delta")
	}
	if res.LatencyMs == nil {
		t.Fatal("interrupted stream should preserve total latency")
	}
}

func TestRunCheckForModel_TTFTIncludesResponseHeaderWait(t *testing.T) {
	swapMonitorHTTPClient(t)
	const headerWait = 45 * time.Millisecond
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(headerWait)
		defer func() { _ = r.Body.Close() }()
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		answer := answerFromOpenAIRequest(body)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprintf(w, "data: %s\n\n", monitorJSON(map[string]any{"choices": []map[string]any{{"delta": map[string]any{"content": answer}}}}))
		_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"finish_reason\":\"stop\"}]}\n\n")
	}))
	defer srv.Close()
	monitorHTTPClient = srv.Client()

	res := runCheckForModel(context.Background(), MonitorProviderOpenAI, srv.URL, "sk-openai", "gpt-test", nil)
	if res.Status != MonitorStatusOperational {
		t.Fatalf("delayed stream should be operational, got %s (%s)", res.Status, res.Message)
	}
	if res.TTFTMs == nil {
		t.Fatal("delayed stream should record TTFT")
	}
	if *res.TTFTMs < int(headerWait/time.Millisecond)-10 {
		t.Fatalf("TTFT=%dms does not include response-header wait of %s", *res.TTFTMs, headerWait)
	}
	if *res.TTFTMs <= 0 {
		t.Fatalf("TTFT=%dms must be positive", *res.TTFTMs)
	}
}

func TestSetMonitorTTFTClampsSubMillisecondToOne(t *testing.T) {
	result := &monitorStreamResult{}
	setMonitorTTFT(result, time.Now().Add(-time.Microsecond))
	if result.TTFTMs == nil || *result.TTFTMs < 1 {
		t.Fatalf("TTFT=%v, want positive minimum of 1ms", result.TTFTMs)
	}
}

func TestRunCheckForModel_Grok_RedactsXAIKeyFromUpstreamBody(t *testing.T) {
	h := &openAICaptureHandler{
		status:      http.StatusUnauthorized,
		rawResponse: `{"error":{"message":"invalid API key xai-secret"}}`,
	}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderGrok, endpoint, "request-key", MonitorDefaultGrokModel, nil)

	if res.Status != MonitorStatusError {
		t.Fatalf("Grok upstream failure should be recorded as error, got %s", res.Status)
	}
	if strings.Contains(res.Message, "xai-secret") {
		t.Fatalf("Grok error message leaked xAI key: %q", res.Message)
	}
	if !strings.Contains(res.Message, "xai-***REDACTED***") {
		t.Fatalf("Grok error message should contain redaction marker, got %q", res.Message)
	}
}

func TestSanitizeErrorMessage_RedactsGeminiAuthKey(t *testing.T) {
	authKey := "AQ." + "Ab" + strings.Repeat("Xy9_-z", 8)
	got := sanitizeErrorMessage(`{"error":{"message":"API key not valid: ` + authKey + `"}}`)
	if strings.Contains(got, authKey) {
		t.Fatalf("Gemini auth key leaked: %q", got)
	}
	if !strings.Contains(got, "AQ.***REDACTED***") {
		t.Fatalf("expected redaction marker, got %q", got)
	}
}

func TestRunCheckForModel_OpenAIResponses_DefaultRequest(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderOpenAI, endpoint, "sk-openai", "gpt-test", &CheckOptions{
		APIMode: MonitorAPIModeResponses,
	})

	if res.Status != MonitorStatusOperational {
		t.Fatalf("default responses request should pass challenge, got status=%s message=%q", res.Status, res.Message)
	}
	if h.lastPath != providerOpenAIResponsesPath {
		t.Fatalf("expected responses path %q, got %q", providerOpenAIResponsesPath, h.lastPath)
	}
	if h.lastBody["model"] != "gpt-test" {
		t.Errorf("responses body should contain model=gpt-test, got %v", h.lastBody["model"])
	}
	instructions, _ := h.lastBody["instructions"].(string)
	if strings.TrimSpace(instructions) == "" {
		t.Error("responses body should contain non-empty instructions")
	}
	input, _ := h.lastBody["input"].(string)
	if strings.TrimSpace(input) == "" {
		t.Error("responses body should contain non-empty input")
	}
	if _, ok := h.lastBody["messages"]; ok {
		t.Error("responses body must not contain chat messages")
	}
	if h.lastBody["stream"] != true {
		t.Errorf("responses body should set stream=true, got %v", h.lastBody["stream"])
	}
	if h.lastHeaders.Get("Authorization") != "Bearer sk-openai" {
		t.Errorf("expected bearer auth header, got %q", h.lastHeaders.Get("Authorization"))
	}
}

func TestRunCheckForModel_OpenAIResponses_SkipsLeadingReasoningItem(t *testing.T) {
	h := &openAICaptureHandler{responsesLeadingReasoning: true}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderOpenAI, endpoint, "sk-openai", "gpt-5.5", &CheckOptions{
		APIMode: MonitorAPIModeResponses,
	})

	if res.Status != MonitorStatusOperational {
		t.Fatalf("responses request should find text after leading reasoning item, got status=%s message=%q", res.Status, res.Message)
	}
	if h.lastPath != providerOpenAIResponsesPath {
		t.Fatalf("expected responses path %q, got %q", providerOpenAIResponsesPath, h.lastPath)
	}
}

func TestRunCheckForModel_OpenAIResponsesReplaceMissingInstructionsFailsLocally(t *testing.T) {
	h := &openAICaptureHandler{}
	endpoint := setupFakeOpenAI(t, h)

	res := runCheckForModel(context.Background(), MonitorProviderOpenAI, endpoint, "sk-openai", "gpt-test", &CheckOptions{
		APIMode:          MonitorAPIModeResponses,
		BodyOverrideMode: MonitorBodyOverrideModeReplace,
		BodyOverride: map[string]any{
			"model": "gpt-test",
			"input": "hello",
		},
	})

	if res.Status != MonitorStatusError {
		t.Fatalf("invalid responses replace body should fail locally as error, got status=%s", res.Status)
	}
	if !strings.Contains(res.Message, "instructions and input are required") {
		t.Errorf("expected local validation message about instructions/input, got %q", res.Message)
	}
	if h.lastPath != "" {
		t.Errorf("invalid replace body should fail before HTTP request, got path %q", h.lastPath)
	}
}

func TestRunCheckForModel_MergeMode_UserFieldsWinButDenyListProtects(t *testing.T) {
	h := &captureHandler{respondText: "the answer is 42"}
	endpoint := setupFakeAnthropic(t, h)

	opts := &CheckOptions{
		BodyOverrideMode: MonitorBodyOverrideModeMerge,
		BodyOverride: map[string]any{
			"system":     "You are Claude Code...",
			"max_tokens": float64(999),   // 应该覆盖默认 50
			"model":      "hacked-model", // 应该被黑名单挡住，保留原 model
			"messages":   []any{},        // 同上，被挡
		},
		ExtraHeaders: map[string]string{
			"User-Agent":     "claude-cli/1.0",
			"Content-Length": "999", // 黑名单
			"x-custom":       "ok",
		},
	}
	_ = runCheckForModel(context.Background(), MonitorProviderAnthropic, endpoint, "sk-fake", "claude-x", opts)

	if h.lastBody["system"] != "You are Claude Code..." {
		t.Errorf("merge mode should inject system, got %v", h.lastBody["system"])
	}
	// max_tokens 覆盖生效
	if mt, ok := h.lastBody["max_tokens"].(float64); !ok || mt != 999 {
		t.Errorf("merge mode should override max_tokens to 999, got %v", h.lastBody["max_tokens"])
	}
	// model 在黑名单 — 应该保留默认值
	if h.lastBody["model"] != "claude-x" {
		t.Errorf("model should be protected by deny list, got %v", h.lastBody["model"])
	}
	// messages 在黑名单 — 应该保留默认值（非空）
	msgs, _ := h.lastBody["messages"].([]any)
	if len(msgs) == 0 {
		t.Error("messages should be protected by deny list (kept default, non-empty)")
	}
	// header 合并
	if h.lastHeaders.Get("User-Agent") != "claude-cli/1.0" {
		t.Errorf("extra User-Agent should override, got %q", h.lastHeaders.Get("User-Agent"))
	}
	if h.lastHeaders.Get("x-custom") != "ok" {
		t.Errorf("extra custom header should be present, got %q", h.lastHeaders.Get("x-custom"))
	}
	// Content-Length 黑名单：会被 net/http 自动重算，但不应由用户的 "999" 决定。
	// 我们无法直接断言丢弃（http.Client 总会填上），只断言请求成功即可。
}

func TestRunCheckForModel_ReplaceMode_FullBodyUsedAndChallengeSkipped(t *testing.T) {
	// replace 模式下我们的 body 完全自定义，challenge 数学题不会出现在请求里，
	// 上游也不会回正确答案 — 但只要 2xx + 响应文本非空，就算 operational
	h := &captureHandler{respondText: "any non-empty text"}
	endpoint := setupFakeAnthropic(t, h)

	userBody := map[string]any{
		"model":      "user-forced-model",
		"messages":   []any{map[string]any{"role": "user", "content": "hi"}},
		"max_tokens": float64(10),
		"system":     "You are someone else",
	}
	opts := &CheckOptions{
		BodyOverrideMode: MonitorBodyOverrideModeReplace,
		BodyOverride:     userBody,
	}
	res := runCheckForModel(context.Background(), MonitorProviderAnthropic, endpoint, "sk-fake", "claude-x", opts)

	// 请求 body = 用户提供的原样
	if h.lastBody["model"] != "user-forced-model" {
		t.Errorf("replace mode should use user's model, got %v", h.lastBody["model"])
	}
	if h.lastBody["system"] != "You are someone else" {
		t.Errorf("replace mode should use user's system, got %v", h.lastBody["system"])
	}
	// challenge 虽然没命中，但由于 replace 模式跳过 challenge 校验 + 响应非空 → operational
	if res.Status != MonitorStatusOperational {
		t.Errorf("replace mode with 2xx + non-empty text should be operational, got status=%s message=%q",
			res.Status, res.Message)
	}
}

func TestRunCheckForModel_ReplaceMode_EmptyResponseIsFailed(t *testing.T) {
	h := &captureHandler{respondText: ""} // 上游 200 但 content[0].text 为空
	endpoint := setupFakeAnthropic(t, h)

	opts := &CheckOptions{
		BodyOverrideMode: MonitorBodyOverrideModeReplace,
		BodyOverride:     map[string]any{"model": "x", "messages": []any{}},
	}
	res := runCheckForModel(context.Background(), MonitorProviderAnthropic, endpoint, "sk-fake", "claude-x", opts)

	if res.Status != MonitorStatusFailed {
		t.Errorf("replace mode with empty text should be failed, got status=%s", res.Status)
	}
	if !strings.Contains(res.Message, "replace-mode") {
		t.Errorf("failure message should hint replace-mode, got %q", res.Message)
	}
}

func TestExtractAnthropicMonitorText(t *testing.T) {
	tests := []struct {
		name string
		body string
		want string
	}{
		{
			name: "text block after thinking",
			body: `{"content":[{"type":"thinking","thinking":""},{"type":"text","text":"2"}]}`,
			want: "2",
		},
		{
			name: "single text block",
			body: `{"content":[{"type":"text","text":"2"}]}`,
			want: "2",
		},
		{
			name: "thinking only",
			body: `{"content":[{"type":"thinking","thinking":""}]}`,
			want: "",
		},
		{
			name: "multiple text blocks",
			body: `{"content":[{"type":"text","text":"answer"},{"type":"tool_use","name":"x"},{"type":"text","text":"2"}]}`,
			want: "answer\n2",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := extractAnthropicMonitorText([]byte(tt.body))
			if got != tt.want {
				t.Fatalf("extractAnthropicMonitorText() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestValidateChallenge_AnthropicTextAfterThinking(t *testing.T) {
	body := []byte(`{"content":[{"type":"thinking","thinking":""},{"type":"text","text":"答案是 2"}]}`)
	respText := extractAnthropicMonitorText(body)

	if !validateChallenge(respText, "2") {
		t.Fatalf("validateChallenge(%q, %q) = false, want true", respText, "2")
	}
}

func TestGeminiMonitorBodyIncludesExplicitUserRole(t *testing.T) {
	adapter := providerAdapters[MonitorProviderGemini]
	body, err := adapter.buildBody("gemini-3.6-flash", "Reply with only 7.")
	if err != nil {
		t.Fatalf("buildBody() error = %v", err)
	}

	var payload struct {
		Contents []struct {
			Role string `json:"role"`
		} `json:"contents"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatalf("Unmarshal() error = %v", err)
	}
	if len(payload.Contents) != 1 {
		t.Fatalf("contents length = %d, want 1", len(payload.Contents))
	}
	if payload.Contents[0].Role != "user" {
		t.Fatalf("contents[0].role = %q, want user", payload.Contents[0].Role)
	}
}

type monitorProbeAccountReaderStub struct {
	accounts []Account
	err      error
}

func (s monitorProbeAccountReaderStub) ListSchedulableByGroupIDAndPlatforms(_ context.Context, groupID int64, platforms []string) ([]Account, error) {
	if groupID != 13 || len(platforms) != 2 || platforms[0] != PlatformGemini || platforms[1] != PlatformAntigravity {
		return nil, fmt.Errorf("unexpected account pool")
	}
	return s.accounts, s.err
}

func TestManagedGeminiMonitorProbeInput(t *testing.T) {
	swapMonitorHTTPClient(t)
	promptLengths := make(chan int, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodHead {
			return
		}
		var body struct {
			Contents []struct {
				Parts []struct{ Text string }
			}
		}
		if r.URL.Path != "/v1beta/models/gemini-3.8-flash:streamGenerateContent" || r.URL.Query().Get("alt") != "sse" ||
			json.NewDecoder(r.Body).Decode(&body) != nil || len(body.Contents) != 1 || len(body.Contents[0].Parts) != 1 {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		prompt := body.Contents[0].Parts[0].Text
		promptLengths <- len([]rune(prompt))
		w.Header().Set("Content-Type", "text/event-stream")
		answer := answerFromChallengePrompt(prompt)
		_, _ = fmt.Fprintf(w, "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":%q}]},\"finishReason\":\"STOP\"}]}\n\n", answer)
	}))
	t.Cleanup(srv.Close)

	groupID := int64(13)
	shortAccount := Account{ID: 1, Platform: PlatformGemini, Status: StatusActive, Schedulable: true}
	minimumAccount := shortAccount
	minimumAccount.ID = 2
	minimumAccount.ProbeMinInputTokens = 2000
	for _, tc := range []struct {
		name      string
		mode      string
		reader    monitorProbeAccountReaderStub
		minLength int
		maxLength int
	}{
		{"managed short", ChannelMonitorCredentialManagedLocal, monitorProbeAccountReaderStub{accounts: []Account{shortAccount}}, 1, 300},
		{"preserve fallback account", ChannelMonitorCredentialManagedLocal, monitorProbeAccountReaderStub{accounts: []Account{shortAccount, minimumAccount}}, 8000, 8100},
		{"read failure", ChannelMonitorCredentialManagedLocal, monitorProbeAccountReaderStub{err: errors.New("not available")}, 8800, 8900},
		{"manual routing", "manual", monitorProbeAccountReaderStub{accounts: []Account{shortAccount}}, 8800, 8900},
	} {
		t.Run(tc.name, func(t *testing.T) {
			svc := &ChannelMonitorService{probeAccounts: tc.reader}
			monitor := &ChannelMonitor{
				ID: 1, GroupID: &groupID, CredentialMode: tc.mode, Provider: MonitorProviderGemini,
				PrimaryModel: "gemini-3.8-flash", Endpoint: srv.URL, APIKey: "test", MaxProbeAttempts: 1,
			}
			results := svc.runChecksConcurrent(context.Background(), monitor, ChannelMonitorRuntime{})
			require.Len(t, results, 1)
			require.Equal(t, MonitorStatusOperational, results[0].Status, results[0].Message)
			n := <-promptLengths
			require.GreaterOrEqual(t, n, tc.minLength)
			require.LessOrEqual(t, n, tc.maxLength)
		})
	}
}
